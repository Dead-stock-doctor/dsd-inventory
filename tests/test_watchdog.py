from app.watchdog import on_tick
from dsd_common import clock
from dsd_common.clock import CLOSE_HOUR, OPEN_HOUR, SimNow
from dsd_contracts import CheckpointDue, OutcomeRecorded, payload_of

BOSS = {"X-User-Email": "boss@example.com"}


async def run_hours(api, sale, first=OPEN_HOUR, last=CLOSE_HOUR, day=1, units=1):
    """A slow day: one milk an hour, nothing else."""
    for h in range(first, last):
        r = await api.post("/sales", json=sale(f"B-MILK-{day:03d}", units, day=day, hour=h))
        assert r.status_code == 201, r.text
        await clock.set_now(SimNow(day, h + 1))
        await on_tick(SimNow(day, h + 1))


async def checkpoints(events) -> list[CheckpointDue]:
    return [payload_of(e) for e in await events("checkpoint.due")]


async def test_slow_milk_is_flagged_at_least_six_hours_before_it_expires(api, events, sale):
    await run_hours(api, sale, last=12)
    first = (await checkpoints(events))[0]
    assert "B-MILK-001" in first.batch_ids and first.at_risk_units > 0
    assert 22 - first.sim_hour >= 6
    risky = (await api.get("/batches", params={"at_risk": True})).json()
    assert set(first.batch_ids) <= {b["batch_id"] for b in risky}
    safe = (await api.get("/batches", params={"at_risk": False})).json()
    assert len(risky) + len(safe) == 20


async def test_no_repeat_within_two_hours_and_a_repeated_tick_changes_nothing(api, events, sale):
    await run_hours(api, sale, last=16)
    hours = [c.sim_hour for c in await checkpoints(events) if "B-MILK-001" in c.batch_ids]
    assert hours == [11, 13, 15]
    await on_tick(SimNow(1, 15))
    assert len([c for c in await checkpoints(events) if "B-MILK-001" in c.batch_ids]) == 3


async def test_a_fast_seller_and_a_long_dated_batch_are_not_flagged(api, events, sale):
    await run_hours(api, sale, last=11, units=5)
    flagged = {b for c in await checkpoints(events) for b in c.batch_ids}
    assert "B-MILK-001" not in flagged and "B-BREAD-001" in flagged
    assert "B-OATS-001" not in flagged  # sold nothing, but has four weeks left


async def test_day_close_records_one_outcome_per_finished_batch(api, events, sale, proposal):
    start = (await api.get("/batches/B-MILK-001")).json()["units"]
    await api.post("/proposals", json=proposal("p-0", sim_hour=9))
    await api.post("/proposals", json=proposal("p-1", status="auto", price=48, lesson_ids=["L-1"]))
    await api.post("/proposals", json=proposal("p-2", price=30, sim_hour=13))
    await api.post("/proposals/p-2/approve", json={"price": 36, "confirm": True}, headers=BOSS)  # below cost (D64)
    await api.post("/proposals", json=proposal("p-3", price=30, sim_hour=15))  # nobody answers
    await run_hours(api, sale)
    await on_tick(SimNow(1, CLOSE_HOUR))
    await on_tick(SimNow(1, 24))

    outcomes = {o.batch_id: o for o in map(payload_of, await events("outcome.recorded"))}
    assert set(outcomes) == {"B-MILK-001", "B-BREAD-001", "B-SALAD-001"}
    milk: OutcomeRecorded = outcomes["B-MILK-001"]
    assert (milk.units_sold, milk.units_wasted, milk.revenue) == (14, start - 14, 14 * 60)
    assert (milk.total_units_sold, milk.total_revenue) == (14, 14 * 60)  # a one-day batch: its life is that day
    assert [(a.proposal_id, a.tier, a.price, a.approved_by) for a in milk.actions] == [
        ("p-1", "auto", 48, "guardrails"), ("p-2", "manager", 36, "boss@example.com")]
    assert milk.actions[0].category == "dairy" and milk.actions[0].hours_to_expiry == 11
    assert milk.actions[0].lesson_ids == ["L-1"] and milk.actions[1].discount == 0.4
    assert [e.payload["sim_day"] for e in await events("day.closed")] == [1]
    # the unanswered proposal leaves the queue with its batch
    assert (await api.get("/proposals", params={"status": "pending"})).json() == []


async def test_next_day_closes_only_its_own_batches(api, events, sale):
    await run_hours(api, sale)
    await clock.set_now(SimNow(2, OPEN_HOUR))
    await run_hours(api, sale, day=2)
    day2 = {o.batch_id for o in map(payload_of, await events("outcome.recorded")) if o.sim_day == 2}
    assert {"B-MILK-002", "B-BREAD-002", "B-SALAD-002", "B-FISH-001"} <= day2
    assert not any(b.endswith("-001") and b.startswith("B-MILK") for b in day2)


async def test_a_sold_out_batch_has_an_outcome_without_waste(api, events, sale):
    units = (await api.get("/batches/B-CURD-001")).json()["units"]
    await api.post("/sales", json=sale("B-CURD-001", units, 50))
    await run_hours(api, sale)
    curd = next(o for o in map(payload_of, await events("outcome.recorded")) if o.batch_id == "B-CURD-001")
    assert (curd.units_sold, curd.units_wasted) == (units, 0)


async def test_an_outcome_keeps_the_last_day_for_the_replay_and_the_whole_life_for_money(api, events, sale):
    """D68: fish sells on day 1 and finishes on day 2."""
    await api.post("/sales", json=sale("B-FISH-001", 2, 300.0, day=1, hour=10))
    await run_hours(api, sale)
    await clock.set_now(SimNow(2, OPEN_HOUR))
    await api.post("/sales", json=sale("B-FISH-001", 1, 250.0, day=2, hour=10))
    await run_hours(api, sale, day=2)
    fish = next(o for o in map(payload_of, await events("outcome.recorded")) if o.batch_id == "B-FISH-001")
    assert fish.sim_day == 2
    assert (fish.units_sold, fish.revenue) == (1, 250.0)
    assert (fish.total_units_sold, fish.total_revenue) == (3, 850.0)
