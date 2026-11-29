"""Migration 142: no-progress acknowledgement columns on work_queue_items.

SQLite: the prior schema is the real metadata with the two new columns
dropped, stamped at 141. PostgreSQL: ``test_upgrade_on_postgres`` runs the
real chain when SFS_TEST_PG_URL is set.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from sessionfs.server.db.models import Base
from tests.pg_helpers import reset_pg_schema

_MIGRATIONS = str(
    Path(__file__).resolve().parents[3] / "src" / "sessionfs" / "server" / "db" / "migrations"
)

_ACK_COLUMNS = ("progress_ack_tokens", "progress_ack_head_sha")

# Minimal parent chain: users -> projects -> work_queues -> work_queue_items.
_SEED = [
    "INSERT INTO users (id, email, email_verified, tier, created_at, is_active) "
    "VALUES ('u_ack', 'ack@example.com', {t}, 'free', CURRENT_TIMESTAMP, {t})",
    "INSERT INTO projects (id, name, git_remote_normalized, context_document, owner_id) "
    "VALUES ('proj_ack', 'ack', 'acme/ack', '', 'u_ack')",
    "INSERT INTO work_queues (id, project_id, name, mode, created_by_user_id) "
    "VALUES ('wq_ack', 'proj_ack', 'ack loop', 'review_until_clean', 'u_ack')",
    "INSERT INTO work_queue_items (id, work_queue_id, ticket_id) "
    "VALUES ('wqi_ack', 'wq_ack', 'tk_ack')",
]


def _cfg(url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", _MIGRATIONS)
    config.set_main_option("sqlalchemy.url", url)
    return config


def _columns(engine: sa.Engine) -> set[str]:
    return {c["name"] for c in sa.inspect(engine).get_columns("work_queue_items")}


def _drop_ack_columns(engine: sa.Engine) -> None:
    with engine.begin() as conn:
        conn.execute(sa.text("ALTER TABLE work_queue_items DROP COLUMN progress_ack_head_sha"))
        conn.execute(sa.text("ALTER TABLE work_queue_items DROP COLUMN progress_ack_tokens"))


def test_upgrade_and_downgrade_on_sqlite(tmp_path: Path) -> None:
    path = tmp_path / "m142.db"
    engine = sa.create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    _drop_ack_columns(engine)
    with engine.begin() as conn:
        for stmt in _SEED:
            conn.execute(sa.text(stmt.format(t=1)))
    engine.dispose()

    config = _cfg(f"sqlite+aiosqlite:///{path}")
    command.stamp(config, "141")
    command.upgrade(config, "142")
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        assert set(_ACK_COLUMNS) <= _columns(engine)
        with engine.begin() as conn:
            cols = [
                r[1]
                for r in conn.execute(sa.text(
                    "PRAGMA table_info(work_queue_items)"
                ))
                if r[1] in _ACK_COLUMNS
            ]
        # Existing rows keep NULL (never guessed); columns are plain and nullable.
        with engine.begin() as conn:
            row = conn.execute(sa.text(
                "SELECT progress_ack_tokens, progress_ack_head_sha "
                "FROM work_queue_items WHERE id = 'wqi_ack'"
            )).one()
            assert tuple(row) == (None, None)
            conn.execute(sa.text(
                "UPDATE work_queue_items SET progress_ack_tokens = 50000, "
                "progress_ack_head_sha = 'abc' WHERE id = 'wqi_ack'"
            ))
            updated = conn.execute(sa.text(
                "SELECT progress_ack_tokens, progress_ack_head_sha "
                "FROM work_queue_items WHERE id = 'wqi_ack'"
            )).one()
            assert tuple(updated) == (50000, "abc")
    finally:
        engine.dispose()

    command.downgrade(config, "141")
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        assert not (set(_ACK_COLUMNS) & _columns(engine))
        with engine.begin() as conn:
            assert conn.execute(sa.text(
                "SELECT item_status FROM work_queue_items WHERE id = 'wqi_ack'"
            )).scalar_one() == "pending"
    finally:
        engine.dispose()
    command.upgrade(config, "142")


@pytest.mark.skipif(not os.environ.get("SFS_TEST_PG_URL"), reason="SFS_TEST_PG_URL not set")
def test_upgrade_on_postgres() -> None:
    import asyncio

    from sqlalchemy.ext.asyncio import create_async_engine

    reset_pg_schema()
    url = os.environ["SFS_TEST_PG_URL"]
    config = _cfg(url)
    command.upgrade(config, "141")

    def seed(conn) -> None:
        for stmt in _SEED:
            conn.execute(sa.text(stmt.format(t="true")))

    async def _seed():
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(seed)
        finally:
            await engine.dispose()

    asyncio.run(_seed())

    command.upgrade(config, "142")

    def check(conn) -> None:
        cols = {
            r[0]: r[1]
            for r in conn.execute(sa.text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'work_queue_items'"
            ))
        }
        assert set(_ACK_COLUMNS) <= set(cols)
        assert cols["progress_ack_tokens"] == "integer"
        assert cols["progress_ack_head_sha"] == "character varying"
        row = conn.execute(sa.text(
            "SELECT progress_ack_tokens, progress_ack_head_sha "
            "FROM work_queue_items WHERE id = 'wqi_ack'"
        )).one()
        assert tuple(row) == (None, None)

    async def _check():
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(check)
        finally:
            await engine.dispose()

    asyncio.run(_check())

    command.downgrade(config, "141")

    async def _gone():
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(_no_ack_columns_pg)
        finally:
            await engine.dispose()

    def _no_ack_columns_pg(conn) -> None:
        cols = {
            r[0]
            for r in conn.execute(sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'work_queue_items'"
            ))
        }
        assert not (set(_ACK_COLUMNS) & cols)

    asyncio.run(_gone())
    command.upgrade(config, "142")
    command.upgrade(config, "head")
