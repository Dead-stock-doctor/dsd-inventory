from app.watchdog import on_tick
from dsd_common import clock
from dsd_common.clock import SimNow

KEY = {"Idempotency-Key": "restock-1"}


async def restock(api, sku="MILK-1L", units=20, key=KEY):
    return await api.post(f"/stock/{sku}/restock", json={"units": units}, headers=key)


async def units_of(api, sku):
    return next(s["units"] for s in (await api.get("/stock")).json() if s["sku"] == sku)


async def test_a_restock_is_a_new_batch_at_the_original_price_and_counts_once(api):
    before = await units_of(api, "MILK-1L")
    first, again = await restock(api), await restock(api)
    assert first.status_code == 201 and first.json() == again.json()
    b = first.json()
    assert (b["units"], b["price"], b["list_price"], b["status"]) == (20, 60, 60, "active")
    assert await units_of(api, "MILK-1L") == before + 20
    await restock(api, key={"Idempotency-Key": "restock-2"})
    assert await units_of(api, "MILK-1L") == before + 40


async def test_food_restocked_after_midday_does_not_expire_the_same_evening(api):
    assert (await restock(api)).json()["hours_to_expiry"] == 14  # at 8:00
    await clock.set_now(SimNow(1, 22))
    late = await restock(api, key={"Idempotency-Key": "restock-2"})
    assert late.json()["hours_to_expiry"] == 24 and late.json()["status"] == "active"


async def test_a_restock_needs_a_known_product_a_sensible_number_and_a_key(api):
    assert (await restock(api, "NOPE")).status_code == 404
    for units in (0, -1, 1001):
        assert (await restock(api, units=units)).status_code == 422
    assert (await restock(api, key={})).status_code == 422


async def test_popular_counts_every_channel_over_the_last_days(api, sale):
    await api.post("/sales", json=sale(units=2))
    await api.post("/sales", json=sale(units=5, channel="b2b"), headers=KEY)
    await api.post("/sales", json=sale("B-JAM-001", units=3))
    assert (await api.get("/stock/popular")).json() == [{"sku": "MILK-1L", "units": 7}, {"sku": "JAM-250", "units": 3}]
    await clock.set_now(SimNow(3, 8))
    assert (await api.get("/stock/popular", params={"days": 1})).json() == []


async def outcomes(events):
    return {e.payload["batch_id"]: e.payload for e in await events("outcome.recorded")}


async def test_learning_never_hears_of_a_batch_that_was_not_there_at_opening(api, events, sale):
    """The simulator cannot replay such a batch, and one it does not know fails learning's whole night."""
    await clock.set_now(SimNow(1, 11))
    extra = (await restock(api, "SALAD-200", 5)).json()["batch_id"]
    await api.post("/sales", json=sale(extra, units=5, hour=12))
    await clock.set_now(SimNow(1, 22))
    await on_tick(SimNow(1, 22))
    assert extra not in await outcomes(events) and "B-SALAD-001" in await outcomes(events)
    # After closing, a web order buys the last jam. Next day there was none to sell from the shelf.
    jam = next(b for b in (await api.get("/batches")).json() if b["batch_id"] == "B-JAM-001")
    await api.post("/sales", json=sale("B-JAM-001", units=jam["units"], hour=22, channel="b2b"), headers=KEY)
    await clock.set_now(SimNow(2, 22))
    await on_tick(SimNow(2, 22))
    assert "B-JAM-001" not in await outcomes(events) and "B-MILK-002" in await outcomes(events)


async def test_a_restocked_batch_is_an_ordinary_one_the_next_day(api, events, sale):
    await clock.set_now(SimNow(1, 20))
    extra = (await restock(api, "MILK-1L", 5)).json()["batch_id"]
    await clock.set_now(SimNow(2, 22))
    await api.post("/sales", json=sale(extra, units=2, day=2, hour=9))
    await on_tick(SimNow(2, 22))
    found = (await outcomes(events))[extra]
    assert (found["units_sold"], found["units_wasted"]) == (2, 3)
