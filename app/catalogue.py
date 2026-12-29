"""The store's 20 SKUs and their deliveries. Deterministic: the same seed gives the same batches.

Each SKU has one batch on the shelf at a time; the next one arrives the morning after it expires. Milk, bread and
salad arrive every morning, overstocked, and expire the same day: they are the near-expiry batches of day 1.
Every delivery is stored up front with its arrival hour, and the API shows a batch only once it has arrived.
"""
import random
from dataclasses import dataclass

from dsd_common.clock import CLOSE_HOUR, OPEN_HOUR


@dataclass(frozen=True)
class CatalogueItem:
    sku: str
    name: str
    category: str
    list_price: float
    unit_cost: float
    floor_price: float  # lowest price near expiry
    daily_units: int  # what the buyer expects to sell in a day
    shelf_days: int
    expiry_hour: int = CLOSE_HOUR
    stock: tuple[float, float] = (0.85, 1.1)  # units ordered / expected sales, drawn per batch


CATALOGUE: tuple[CatalogueItem, ...] = (
    CatalogueItem("MILK-1L", "Toned milk 1 L", "dairy", 60, 38, 30, 40, 1, stock=(1.4, 1.7)),
    CatalogueItem("BREAD-WHT", "White bread 400 g", "bakery", 45, 28, 20, 26, 1, expiry_hour=21, stock=(1.3, 1.6)),
    CatalogueItem("SALAD-200", "Salad bowl 200 g", "produce", 90, 52, 40, 16, 1, expiry_hour=20, stock=(1.3, 1.6)),
    CatalogueItem("CURD-400", "Curd 400 g", "dairy", 50, 32, 24, 20, 3),
    CatalogueItem("PANEER-200", "Paneer 200 g", "dairy", 95, 62, 48, 12, 4),
    CatalogueItem("EGGS-6", "Eggs (6)", "dairy", 48, 36, 28, 18, 10),
    CatalogueItem("BUTTER-100", "Butter 100 g", "dairy", 58, 44, 36, 8, 20),
    CatalogueItem("CHEESE-200", "Cheese slices 200 g", "dairy", 140, 98, 80, 6, 15),
    CatalogueItem("BERRIES-200", "Mixed berries 200 g", "produce", 180, 115, 90, 8, 2),
    CatalogueItem("BANANA-6", "Bananas (6)", "produce", 50, 28, 20, 22, 3),
    CatalogueItem("TOMATO-500", "Tomatoes 500 g", "produce", 40, 22, 16, 20, 4),
    CatalogueItem("SPINACH-250", "Spinach 250 g", "produce", 30, 15, 12, 18, 2),
    CatalogueItem("CHICKEN-500", "Chicken breast 500 g", "meat", 190, 135, 100, 10, 2),
    CatalogueItem("FISH-400", "Rohu fish 400 g", "meat", 260, 185, 140, 5, 2),
    CatalogueItem("BUN-4", "Burger buns (4)", "bakery", 40, 22, 16, 14, 2),
    CatalogueItem("CAKE-300", "Tea cake 300 g", "bakery", 120, 70, 55, 5, 5),
    CatalogueItem("OATS-500", "Rolled oats 500 g", "pantry", 120, 82, 70, 4, 30),
    CatalogueItem("COCOA-100", "Cocoa powder 100 g", "pantry", 90, 60, 50, 2, 30),
    CatalogueItem("PASTA-500", "Pasta 500 g", "pantry", 85, 55, 45, 6, 30),
    CatalogueItem("JAM-250", "Mixed fruit jam 250 g", "pantry", 110, 72, 60, 3, 30),
)


BY_SKU = {c.sku: c for c in CATALOGUE}
MIDDAY = 12


def restocked(c: CatalogueItem, batch_id: str, units: int, day: int, hour: int) -> dict:
    """Column values of an extra delivery that is on the shelf from this hour, at the original price.

    It is a batch of its own, because it has its own expiry date. One that comes after midday is dated from the next
    morning, so food with a one-day life is not almost out of date when it arrives.
    """
    first = day if hour < MIDDAY else day + 1
    return {
        "batch_id": batch_id, "sku": c.sku, "units_received": units, "units": units, "unit_cost": c.unit_cost,
        "list_price": c.list_price, "price": c.list_price, "floor_price": c.floor_price,
        "arrives_at_hour": (day - 1) * 24 + hour,
        "expires_at_hour": (first + c.shelf_days - 2) * 24 + c.expiry_hour,
    }


def deliveries(days: int, seed: int) -> list[dict]:
    """Column values of every batch arriving on days 1..days. Ids read `B-MILK-001`: SKU and arrival day."""
    rows = []
    for c in CATALOGUE:
        for day in range(1, days + 1, c.shelf_days):
            batch_id = f"B-{c.sku.rsplit('-', 1)[0]}-{day:03d}"
            units = round(c.daily_units * c.shelf_days * random.Random(f"{seed}:{batch_id}").uniform(*c.stock))
            rows.append({
                "batch_id": batch_id, "sku": c.sku, "units_received": units, "units": units,
                "unit_cost": c.unit_cost, "list_price": c.list_price, "price": c.list_price,
                "floor_price": c.floor_price,
                "arrives_at_hour": (day - 1) * 24 + OPEN_HOUR,
                "expires_at_hour": (day + c.shelf_days - 2) * 24 + c.expiry_hour,
            })
    return rows
