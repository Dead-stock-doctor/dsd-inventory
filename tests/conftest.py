"""SQLite and fakeredis by default. Set TEST_DATABASE_URL to run the same tests, and the races, on Postgres.

The tests empty the `inventory` schema: never point TEST_DATABASE_URL at a store you want to keep.
"""
import os
import tempfile
from pathlib import Path

_db = Path(tempfile.mkdtemp()) / "test.db"
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{_db.as_posix()}"

import httpx  # noqa: E402
import pytest  # noqa: E402
from fakeredis import FakeAsyncRedis  # noqa: E402

from app import store  # noqa: E402
from app.main import app  # noqa: E402
from dsd_common import redis_client  # noqa: E402
from dsd_contracts import from_stream, stream_name  # noqa: E402

on_postgres = pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="needs TEST_DATABASE_URL")


@pytest.fixture
async def redis():
    r = FakeAsyncRedis(decode_responses=True)
    redis_client.set_redis(r)
    yield r
    redis_client.set_redis(None)
    await r.aclose()


@pytest.fixture
async def api(redis):
    await store.reseed(days=3, seed=42)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://inventory") as c:
        yield c
    await store.engine.dispose()  # connections belong to this test's event loop


@pytest.fixture
def events(redis):
    async def read(event_type):
        return [from_stream(fields) for _, fields in await redis.xrange(stream_name(event_type))]
    return read


@pytest.fixture
def proposal():
    def make(pid="p-1", batch_id="B-MILK-001", status="pending", price=48.0, **kw):
        return {"proposal_id": pid, "run_id": f"run-{pid}", "batch_id": batch_id, "agent": "shelf_price",
                "action": "markdown", "price": price, "discount": 0.2, "expected_recovery": 900, "confidence": 0.8,
                "rationale": "slow morning", "tier": "auto" if status == "auto" else "manager", "status": status,
                "idempotency_key": f"run-{pid}:{batch_id}:shelf:decision", "sim_day": 1, "sim_hour": 11, **kw}
    return make


@pytest.fixture
def sale():
    def make(batch_id="B-MILK-001", units=1, price=60.0, channel="shelf", day=1, hour=8):
        return {"batch_id": batch_id, "units": units, "price": price, "channel": channel, "sim_day": day,
                "sim_hour": hour}
    return make
