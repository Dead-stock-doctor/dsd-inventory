import asyncio

import pytest

from app.catalogue import CATALOGUE, deliveries
from app.proposals import on_price_proposed
from app.store import flush_outbox
from dsd_common import clock, redis_client
from dsd_common.clock import SimNow
from dsd_contracts import PriceProposed, make_event

from .conftest import on_postgres

BOSS = {"X-User-Email": "boss@example.com"}


async def milk(api):
    return (await api.get("/batches/B-MILK-001")).json()


def test_deliveries_are_deterministic_and_day_one_has_three_near_expiry_batches():
    assert deliveries(30, 42) == deliveries(30, 42) != deliveries(30, 7)
    assert len(CATALOGUE) == 20
    day1 = [r for r in deliveries(30, 42) if r["expires_at_hour"] <= 24]
    assert {r["batch_id"] for r in day1} == {"B-MILK-001", "B-BREAD-001", "B-SALAD-001"}
    ids = [r["batch_id"] for r in deliveries(30, 42)]
    assert len(ids) == len(set(ids))


async def test_health(api):
    assert (await api.get("/health")).json() == {"service": "inventory", "status": "ok"}


async def test_batches_appear_when_delivered_and_follow_the_sim_clock(api):
    rows = (await api.get("/batches")).json()
    assert len(rows) == 20 and all(r["status"] == "active" for r in rows)
    assert (await milk(api))["hours_to_expiry"] == 14
    assert (await api.get("/batches/B-MILK-002")).status_code == 404

    await clock.set_now(SimNow(2, 8))
    assert (await milk(api))["status"] == "expired"
    assert (await api.get("/batches/B-MILK-002")).json()["status"] == "active"
    stock = {s["sku"]: s for s in (await api.get("/stock")).json()}
    assert len(stock) == 20
    assert stock["MILK-1L"]["units"] == (await api.get("/batches/B-MILK-002")).json()["units"]


async def test_sale_takes_units_and_publishes_once(api, events, sale):
    before = (await milk(api))["units"]
    for _ in range(2):  # the simulator retries the same hour
        assert (await api.post("/sales", json=sale(units=3))).status_code == 201
    assert (await milk(api))["units"] == before - 3
    (e,) = await events("sale.completed")
    assert e.payload == {"batch_id": "B-MILK-001", "units": 3, "price": 60.0, "channel": "shelf"}


async def test_other_channels_sell_repeatedly_unless_keyed(api, sale):
    before = (await milk(api))["units"]
    for _ in range(2):
        await api.post("/sales", json=sale(channel="offer"))
    for _ in range(2):
        await api.post("/sales", json=sale(channel="offer"), headers={"Idempotency-Key": "shopper-1"})
    assert (await milk(api))["units"] == before - 3


@pytest.mark.parametrize("change,status", [
    ({"units": 10_000}, 409), ({"units": 0}, 422), ({"batch_id": "nope"}, 404), ({"hour": 23}, 409),
    ({"batch_id": "B-MILK-002"}, 409)])
async def test_impossible_sales_are_refused(api, events, sale, change, status):
    assert (await api.post("/sales", json=sale(**change))).status_code == status
    assert await events("sale.completed") == []


@on_postgres
async def test_two_buyers_of_the_last_five_units_never_get_six(api, sale):
    left = (await milk(api))["units"]
    await api.post("/sales", json=sale(units=left - 5))
    codes = [r.status_code for r in await asyncio.gather(
        *(api.post("/sales", json=sale(units=3, channel="offer")) for _ in range(6)))]
    assert sorted(codes) == [201, 409, 409, 409, 409, 409]
    assert (await milk(api))["units"] == 2


async def test_approving_twice_publishes_once(api, events, proposal):
    assert (await api.post("/proposals", json=proposal())).status_code == 201
    for _ in range(2):
        r = await api.post("/proposals/p-1/approve", json={}, headers=BOSS)
        assert r.status_code == 200 and r.json()["status"] == "approved"
    (e,) = await events("price.approved")
    assert e.payload == {"proposal_id": "p-1", "batch_id": "B-MILK-001", "price": 48.0,
                         "approved_by": "boss@example.com", "override": False}
    assert (await milk(api))["price"] == 48.0
    assert (await api.get("/proposals", params={"status": "pending"})).json() == []


@on_postgres
async def test_simultaneous_approvals_publish_once(api, events, proposal):
    await api.post("/proposals", json=proposal())
    rs = await asyncio.gather(*(api.post("/proposals/p-1/approve", json={"price": p}, headers=BOSS)
                                for p in (40, 41, 42, 43)))
    assert len({r.json()["price"] for r in rs}) == 1
    assert len(await events("price.approved")) == 1


async def test_override_may_not_go_below_the_floor_or_above_the_list_price(api, events, proposal):
    """D64: milk lists at 60, costs 38, floor 30."""
    await api.post("/proposals", json=proposal())
    assert (await api.post("/proposals/p-1/approve", json={"price": 61}, headers=BOSS)).status_code == 422
    r = await api.post("/proposals/p-1/approve", json={"price": 24, "confirm": True}, headers=BOSS)
    assert r.status_code == 400
    assert "below this batch's floor price of Rs 30.00" in r.json()["detail"]
    assert (await api.get("/proposals", params={"status": "pending"})).json()[0]["status"] == "pending"
    assert await events("price.approved") == []
    assert (await milk(api))["price"] == 60


async def test_override_below_unit_cost_needs_confirm(api, events, proposal):
    await api.post("/proposals", json=proposal())
    r = await api.post("/proposals/p-1/approve", json={"price": 32}, headers=BOSS)
    assert r.status_code == 428
    assert "below this batch's unit cost of Rs 38.00" in r.json()["detail"] and "confirm=true" in r.json()["detail"]
    assert await events("price.approved") == []
    r = (await api.post("/proposals/p-1/approve", json={"price": 32, "confirm": True}, headers=BOSS)).json()
    assert (r["status"], r["price"], r["current_price"]) == ("overridden", 32, 60)
    assert (await events("price.approved"))[0].payload["override"] is True


async def test_override_at_or_above_cost_and_the_floor_itself_need_no_confirm(api, proposal):
    await api.post("/proposals", json=proposal("p-1"))
    assert (await api.post("/proposals/p-1/approve", json={"price": 38}, headers=BOSS)).json()["status"] == "overridden"
    await api.post("/proposals", json=proposal("p-2"))
    assert (await api.post("/proposals/p-2/approve", json={"price": 30}, headers=BOSS)).status_code == 428
    r = await api.post("/proposals/p-2/approve", json={"price": 30, "confirm": True}, headers=BOSS)
    assert r.json()["status"] == "overridden"  # exactly the floor is allowed


async def test_approving_as_proposed_needs_no_confirm_and_the_view_shows_unit_cost(api, proposal):
    await api.post("/proposals", json=proposal(price=33.0))  # an agent's price below cost near expiry
    view = (await api.get("/proposals", params={"status": "pending"})).json()[0]
    assert (view["floor_price"], view["unit_cost"]) == (30, 38)
    assert (await api.post("/proposals/p-1/approve", json={}, headers=BOSS)).json()["status"] == "approved"


async def test_approve_needs_a_manager_and_a_known_proposal(api):
    assert (await api.post("/proposals/x/approve", json={})).status_code == 422
    assert (await api.post("/proposals/x/approve", json={}, headers=BOSS)).status_code == 404


async def test_auto_changes_the_price_at_once_but_an_offer_does_not(api, proposal):
    await api.post("/proposals", json=proposal("p-1", status="auto", price=48))
    assert (await milk(api))["price"] == 48
    await api.post("/proposals", json=proposal("p-2", status="auto", price=40, agent="loyalty", action="offer"))
    assert (await milk(api))["price"] == 48
    assert len((await api.get("/proposals", params={"status": "auto"})).json()) == 2


async def test_a_retry_keeps_one_row_and_the_event_adds_none(api, proposal):
    first = (await api.post("/proposals", json=proposal())).json()
    assert (await api.post("/proposals", json=proposal())).json() == first
    await on_price_proposed(proposed("p-1"))
    assert (await api.get("/proposals")).json() == [first]


async def test_a_new_proposal_replaces_the_older_pending_one(api, proposal):
    await api.post("/proposals", json=proposal("p-1"))
    await api.post("/proposals", json=proposal("p-2", price=42))
    await api.post("/proposals", json=proposal("p-3", batch_id="B-BREAD-001", price=40))
    pending = (await api.get("/proposals", params={"status": "pending"})).json()
    assert {p["proposal_id"] for p in pending} == {"p-2", "p-3"}
    assert (await api.post("/proposals/p-1/approve", json={}, headers=BOSS)).status_code == 409
    # a late retry of the old one must not bring it back
    assert (await api.post("/proposals", json=proposal("p-1"))).status_code == 201
    pending = (await api.get("/proposals", params={"status": "pending"})).json()
    assert {p["proposal_id"] for p in pending} == {"p-2", "p-3"}


def proposed(pid):
    return make_event("price.proposed", PriceProposed(
        proposal_id=pid, run_id="run-9", batch_id="B-MILK-001", price=42, discount=0.3, tier="manager",
        rationale="r", lesson_ids=["L-1"], agent="bundle"), "run-9:B-MILK-001:bundle:decision")


async def test_price_proposed_alone_still_reaches_the_manager(api):
    for _ in range(2):
        await on_price_proposed(proposed("p-9"))
    (p,) = (await api.get("/proposals", params={"status": "pending"})).json()
    assert (p["proposal_id"], p["action"], p["price"], p["lesson_ids"]) == ("p-9", "bundle", 42, ["L-1"])


async def test_events_wait_in_the_outbox_while_redis_is_down(api, redis, events, proposal):
    class Down:
        async def xadd(self, *_):
            raise ConnectionError("redis is down")

        async def hgetall(self, *_):
            return {}

    await api.post("/proposals", json=proposal())
    redis_client.set_redis(Down())
    assert (await api.post("/proposals/p-1/approve", json={}, headers=BOSS)).status_code == 200
    redis_client.set_redis(redis)
    assert await events("price.approved") == []
    assert await flush_outbox() == 1 and await flush_outbox() == 0
    assert len(await events("price.approved")) == 1


async def test_a_late_automatic_decision_never_undoes_an_approval(api, proposal):
    await api.post("/proposals", json=proposal("p-1", price=36))
    await api.post("/proposals/p-1/approve", json={}, headers={"X-User-Email": "boss@example.com"})
    # This run read the old price of 60 before the approval.
    late = (await api.post("/proposals", json=proposal("p-2", status="auto", price=60, discount=0))).json()
    assert (late["price"], late["discount"]) == (36, 0.4)
    assert (await api.get("/batches/B-MILK-001")).json()["price"] == 36


async def test_an_automatic_price_below_the_floor_is_refused(api, proposal):
    r = await api.post("/proposals", json=proposal("p-1", status="auto", price=1))
    assert r.status_code == 422
    assert (await api.get("/batches/B-MILK-001")).json()["price"] == 60


async def test_approvals_report_lists_decisions_with_proposed_and_final_price(api, proposal):
    """D66: auto and manager decisions, the agent's price kept beside an override; pending is not a decision."""
    await api.post("/proposals", json=proposal("p-1", status="auto", price=54, lesson_ids=["L-1"]))
    await api.post("/proposals", json=proposal("p-2", price=48, sim_hour=10))
    await api.post("/proposals/p-2/approve", json={}, headers=BOSS)
    await api.post("/proposals", json=proposal("p-3", price=45, sim_hour=11, agent="loyalty", action="offer"))
    await api.post("/proposals/p-3/approve", json={"price": 50}, headers=BOSS)
    await api.post("/proposals", json=proposal("p-4", price=42, sim_hour=12))  # still pending
    rows = sorted((await api.get("/reports/approvals")).json(), key=lambda r: r["proposal_id"])
    assert [(r["proposal_id"], r["tier"], r["proposed_price"], r["final_price"], r["override"], r["approved_by"])
            for r in rows] == [("p-1", "auto", 54, 54, False, "guardrails"),
                               ("p-2", "manager", 48, 48, False, "boss@example.com"),
                               ("p-3", "manager", 45, 50, True, "boss@example.com")]
    assert rows[0]["lesson_ids"] == ["L-1"] and rows[2]["sku"] == "MILK-1L"


async def test_approvals_report_filters(api, proposal):
    await api.post("/proposals", json=proposal("p-1", status="auto", price=54))
    await api.post("/proposals", json=proposal("p-2", price=48, agent="loyalty", action="offer"))
    await api.post("/proposals/p-2/approve", json={}, headers=BOSS)
    ids = lambda r: [x["proposal_id"] for x in r.json()]  # noqa: E731
    assert ids(await api.get("/reports/approvals", params={"tier": "auto"})) == ["p-1"]
    assert ids(await api.get("/reports/approvals", params={"agent": "loyalty"})) == ["p-2"]
    assert ids(await api.get("/reports/approvals", params={"approver": "boss@example.com"})) == ["p-2"]
    assert ids(await api.get("/reports/approvals", params={"day": 2})) == []
    assert (await api.get("/reports/approvals", params={"tier": "boss"})).status_code == 422


@on_postgres
async def test_start_up_adds_columns_an_older_database_lacks(api):
    """D66 added proposal.proposed_price; create_all never alters a table that already exists."""
    from sqlalchemy import text

    from app import store
    async with store.engine.begin() as conn:
        await conn.execute(text("ALTER TABLE proposal DROP COLUMN proposed_price"))
        await conn.execute(text("ALTER TABLE outcome DROP COLUMN total_revenue, DROP COLUMN total_units_sold"))
    await store.init()
    async with store.engine.connect() as conn:
        assert "proposed_price" in (await conn.execute(text("SELECT * FROM proposal LIMIT 0"))).keys()
        assert {"total_revenue", "total_units_sold"} <= set((await conn.execute(text("SELECT * FROM outcome LIMIT 0"))).keys())
