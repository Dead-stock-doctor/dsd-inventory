"""scripts/seed.py --reset empties the orchestrator too, and --reset-learning asks memory and learning to forget (D60)."""
import importlib.util
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

from app import store

from .conftest import on_postgres

SEED = Path(__file__).resolve().parents[3] / "scripts" / "seed.py"
_spec = importlib.util.spec_from_file_location("seed_script", SEED)
seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed)


def test_reset_learning_calls_both_admin_resets():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    seed.reset_learning("http://memory:8005/", "http://learning:8006", transport=httpx.MockTransport(handler))
    assert calls == ["http://memory:8005/admin/reset", "http://learning:8006/admin/reset"]


def test_reset_learning_stops_when_a_service_refuses():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "reset allowed only when ENV=dev"})

    with pytest.raises(SystemExit, match="memory refused"):
        seed.reset_learning("http://memory:8005", "http://learning:8006", transport=httpx.MockTransport(handler))


@on_postgres
async def test_clear_orchestrator_empties_runs_actions_offers_and_checkpoints():
    async with store.engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA IF EXISTS orchestrator CASCADE"))
        await conn.execute(text("CREATE SCHEMA orchestrator"))
        await conn.execute(text("CREATE TABLE orchestrator.run (run_id text PRIMARY KEY)"))
        await conn.execute(text("CREATE TABLE orchestrator.action (proposal_id text PRIMARY KEY,"
                                " run_id text NOT NULL REFERENCES orchestrator.run, status text)"))
        await conn.execute(text("CREATE TABLE orchestrator.offer_sale (event_id text PRIMARY KEY,"
                                " proposal_id text NOT NULL REFERENCES orchestrator.action)"))
        await conn.execute(text("CREATE TABLE orchestrator.checkpoints (thread_id text)"))
        await conn.execute(text("CREATE TABLE orchestrator.checkpoint_migrations (v int)"))
        await conn.execute(text("INSERT INTO orchestrator.run VALUES ('r1')"))
        await conn.execute(text("INSERT INTO orchestrator.action VALUES ('p1', 'r1', 'open')"))
        await conn.execute(text("INSERT INTO orchestrator.offer_sale VALUES ('e1', 'p1')"))
        await conn.execute(text("INSERT INTO orchestrator.checkpoints VALUES ('r1')"))
        await conn.execute(text("INSERT INTO orchestrator.checkpoint_migrations VALUES (1), (2)"))

    cleared = await seed.clear_orchestrator(store.engine)

    assert set(cleared) == {"run", "action", "offer_sale", "checkpoints"}
    async with store.engine.begin() as conn:
        for t in ("run", "action", "offer_sale", "checkpoints"):
            assert await conn.scalar(text(f"SELECT count(*) FROM orchestrator.{t}")) == 0
        # LangGraph's migration record stays, or its setup would replay migrations on restart.
        assert await conn.scalar(text("SELECT count(*) FROM orchestrator.checkpoint_migrations")) == 2
        await conn.execute(text("DROP SCHEMA orchestrator CASCADE"))
    await store.engine.dispose()


@on_postgres
async def test_clear_orchestrator_without_the_schema_does_nothing():
    async with store.engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA IF EXISTS orchestrator CASCADE"))
    assert await seed.clear_orchestrator(store.engine) == []
    await store.engine.dispose()
