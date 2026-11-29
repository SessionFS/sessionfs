"""Migration 140: `stopped` work-queue item status + stop provenance columns."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from sessionfs.server.db.models import Base
from tests.pg_helpers import reset_pg_schema

_MIGRATIONS = str(
    Path(__file__).resolve().parents[3]
    / "src"
    / "sessionfs"
    / "server"
    / "db"
    / "migrations"
)
# work_queue_runs references work_queue_items, so both stay out of create_all.
_TABLES = ("work_queue_items", "work_queue_runs")
_STOP_COLUMNS = {
    "stopped_at",
    "stopped_by_user_id",
    "stop_prior_status",
    "stop_prior_assignee",
}

_STATUS_OLD = (
    "item_status IN "
    "('pending', 'active', 'waiting', 'done', 'failed', 'needs_human')"
)

# The 139-shape work_queue_items table (the old CHECK, no stop columns) —
# structurally identical to what migration 140's downgrade produces.
_ITEMS_139 = f"""
CREATE TABLE work_queue_items (
    id VARCHAR(64) PRIMARY KEY,
    work_queue_id VARCHAR(64) NOT NULL
        REFERENCES work_queues(id) ON DELETE CASCADE,
    ticket_id VARCHAR(64) NOT NULL,
    item_status VARCHAR(20) NOT NULL DEFAULT 'pending',
    last_seen_comment_at DATETIME,
    last_seen_comment_id VARCHAR(64),
    last_acked_comment_at DATETIME,
    last_acked_comment_id VARCHAR(64),
    open_directive_id VARCHAR(64),
    open_directive_run_id VARCHAR(64),
    last_agent_run_id VARCHAR(64),
    last_verdict VARCHAR(20),
    implementer_service_key_id VARCHAR(36),
    implementer_user_id VARCHAR(64),
    prior_implementer_service_key_ids TEXT,
    closed_by_service_key_id VARCHAR(36),
    closed_by_user_id VARCHAR(64),
    auto_close_review_kind VARCHAR(20),
    attempts INTEGER NOT NULL DEFAULT '0',
    next_eligible_at DATETIME,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_work_queue_item UNIQUE (work_queue_id, ticket_id),
    CONSTRAINT ck_work_queue_item_status CHECK ({_STATUS_OLD}),
    CONSTRAINT ck_wqi_auto_close_review_kind CHECK (
        auto_close_review_kind IS NULL OR
        auto_close_review_kind IN ('resident_trusted', 'human')
    )
)
"""

_SEED = [
    "INSERT INTO users (id, email, email_verified, tier, created_at, is_active) "
    "VALUES ('u_seed', 'seed@example.com', {t}, 'free', CURRENT_TIMESTAMP, {t})",
    "INSERT INTO projects (id, name, git_remote_normalized, context_document, owner_id) "
    "VALUES ('proj_seed', 'seed', 'acme/seed', '', 'u_seed')",
    "INSERT INTO work_queues (id, project_id, name, mode, created_by_user_id) "
    "VALUES ('wq_seed', 'proj_seed', 'seed', 'review_until_clean', 'u_seed')",
    "INSERT INTO work_queue_items (id, work_queue_id, ticket_id, item_status) "
    "VALUES ('wqi_seed', 'wq_seed', 'tk_seed', 'pending')",
]


def _cfg(url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", _MIGRATIONS)
    config.set_main_option("sqlalchemy.url", url)
    return config


def _columns(engine: sa.Engine, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(engine).get_columns(table)}


def test_upgrade_and_downgrade_on_sqlite(tmp_path: Path) -> None:
    path = tmp_path / "m140.db"
    engine = sa.create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(
        engine,
        tables=[t for name, t in Base.metadata.tables.items() if name not in _TABLES],
    )
    # The items table in its 139 shape (create_all would build the 140 one).
    with engine.begin() as conn:
        conn.execute(sa.text(_ITEMS_139))
        for stmt in _SEED:
            conn.execute(sa.text(stmt.format(t=1)))
    engine.dispose()

    config = _cfg(f"sqlite+aiosqlite:///{path}")
    command.stamp(config, "139")
    command.upgrade(config, "140")
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        assert _STOP_COLUMNS <= _columns(engine, "work_queue_items")
        with engine.begin() as conn:
            # The pre-existing row keeps its status and gains NULL provenance.
            row = conn.execute(sa.text(
                "SELECT item_status, stopped_at, stopped_by_user_id, "
                "stop_prior_status, stop_prior_assignee FROM work_queue_items "
                "WHERE id = 'wqi_seed'"
            )).one()
            assert tuple(row) == ("pending", None, None, None, None)
            # The widened CHECK now accepts `stopped` …
            conn.execute(sa.text(
                "UPDATE work_queue_items SET item_status = 'stopped', "
                "stopped_by_user_id = 'u_seed', stop_prior_status = 'pending' "
                "WHERE id = 'wqi_seed'"
            ))
    finally:
        engine.dispose()

    command.downgrade(config, "139")
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        assert not (_STOP_COLUMNS & _columns(engine, "work_queue_items"))
        with engine.begin() as conn:
            # The stopped row was parked back at needs_human (same rule as 111).
            assert conn.execute(sa.text(
                "SELECT item_status FROM work_queue_items WHERE id = 'wqi_seed'"
            )).scalar_one() == "needs_human"
    finally:
        engine.dispose()


def _pg(url: str, work) -> Any:
    import asyncio

    from sqlalchemy.ext.asyncio import create_async_engine

    async def _go():
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                return await conn.run_sync(work)
        finally:
            await engine.dispose()

    return asyncio.run(_go())


def _pg_columns(table: str):
    def work(conn) -> set[str]:
        return set(conn.execute(sa.text(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
            f"AND table_name = '{table}'"
        )).scalars().all())

    return work


def _pg_constraints(table: str):
    def work(conn) -> set[str]:
        return set(conn.execute(sa.text(
            f"SELECT conname FROM pg_constraint WHERE conrelid = '{table}'::regclass"
        )).scalars().all())

    return work


def _pg_raises(url: str, stmt: str) -> bool:
    def work(conn):
        try:
            with conn.begin_nested():
                conn.execute(sa.text(stmt))
        except sa.exc.IntegrityError:
            return True
        return False

    return bool(_pg(url, work))


@pytest.mark.skipif(not os.environ.get("SFS_TEST_PG_URL"), reason="needs SFS_TEST_PG_URL")
def test_upgrade_downgrade_upgrade_on_postgres() -> None:
    """Against the full real prior chain on PostgreSQL."""
    reset_pg_schema()
    url = os.environ["SFS_TEST_PG_URL"]
    config = _cfg(url)
    command.upgrade(config, "139")

    def seed(conn):
        for stmt in _SEED:
            conn.execute(sa.text(stmt.format(t="true")))

    _pg(url, seed)
    assert not (_STOP_COLUMNS & _pg(url, _pg_columns("work_queue_items")))

    command.upgrade(config, "140")
    assert _STOP_COLUMNS <= _pg(url, _pg_columns("work_queue_items"))
    assert "fk_work_queue_items_stopped_by_user_id" in _pg(
        url, _pg_constraints("work_queue_items")
    )
    assert "ck_work_queue_item_status" in _pg(
        url, _pg_constraints("work_queue_items")
    )

    # The widened CHECK accepts `stopped`; an unknown status still fails.
    assert _pg_raises(
        url, "UPDATE work_queue_items SET item_status = 'bogus' WHERE id = 'wqi_seed'"
    )
    _pg(url, lambda conn: conn.execute(sa.text(
        "UPDATE work_queue_items SET item_status = 'stopped', "
        "stopped_by_user_id = 'u_seed', stop_prior_status = 'pending' "
        "WHERE id = 'wqi_seed'"
    )))

    # Deleting the stopper nulls stopped_by_user_id (ON DELETE SET NULL).
    _pg(url, lambda conn: conn.execute(sa.text(
        "INSERT INTO users (id, email, email_verified, tier, created_at, is_active) "
        "VALUES ('u_gone', 'gone@example.com', true, 'free', CURRENT_TIMESTAMP, true)"
    )))
    _pg(url, lambda conn: conn.execute(sa.text(
        "UPDATE work_queue_items SET stopped_by_user_id = 'u_gone' WHERE id = 'wqi_seed'"
    )))
    _pg(url, lambda conn: conn.execute(sa.text("DELETE FROM users WHERE id = 'u_gone'")))
    stopped_by = _pg(url, lambda conn: conn.execute(sa.text(
        "SELECT stopped_by_user_id FROM work_queue_items WHERE id = 'wqi_seed'"
    )).scalar_one())
    assert stopped_by is None

    command.downgrade(config, "139")
    assert not (_STOP_COLUMNS & _pg(url, _pg_columns("work_queue_items")))
    assert "fk_work_queue_items_stopped_by_user_id" not in _pg(
        url, _pg_constraints("work_queue_items")
    )
    status = _pg(url, lambda conn: conn.execute(sa.text(
        "SELECT item_status FROM work_queue_items WHERE id = 'wqi_seed'"
    )).scalar_one())
    assert status == "needs_human"

    command.upgrade(config, "139")
    command.upgrade(config, "head")
