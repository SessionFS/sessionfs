"""Migration 143: base_ref on pull_requests and review_requests.

SQLite: the prior schema is the real metadata with the two new columns
dropped, stamped at 142. PostgreSQL: ``test_upgrade_on_postgres`` runs the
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

_TABLES = ("pull_requests", "review_requests")

_SEED = [
    "INSERT INTO users (id, email, email_verified, tier, created_at, is_active) "
    "VALUES ('u_br', 'br@example.com', {t}, 'free', CURRENT_TIMESTAMP, {t})",
    "INSERT INTO projects (id, name, git_remote_normalized, context_document, owner_id) "
    "VALUES ('proj_br', 'br', 'acme/br', '', 'u_br')",
    "INSERT INTO pull_requests (id, project_id, provider, repo, number, title, state, branch) "
    "VALUES ('pr_br', 'proj_br', 'github', 'acme/br', 1, 't', 'open', 'feat')",
]


def _cfg(url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", _MIGRATIONS)
    config.set_main_option("sqlalchemy.url", url)
    return config


def _has_base_ref(engine: sa.Engine, table: str) -> bool:
    return "base_ref" in {c["name"] for c in sa.inspect(engine).get_columns(table)}


def test_upgrade_and_downgrade_on_sqlite(tmp_path: Path) -> None:
    path = tmp_path / "m143.db"
    engine = sa.create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        for table in _TABLES:
            conn.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN base_ref"))
        for stmt in _SEED:
            conn.execute(sa.text(stmt.format(t=1)))
    engine.dispose()

    config = _cfg(f"sqlite+aiosqlite:///{path}")
    command.stamp(config, "142")
    command.upgrade(config, "143")
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        assert all(_has_base_ref(engine, t) for t in _TABLES)
        with engine.begin() as conn:
            # Existing rows keep NULL (never guessed).
            assert conn.execute(sa.text(
                "SELECT base_ref FROM pull_requests WHERE id = 'pr_br'"
            )).scalar_one() is None
            conn.execute(sa.text("UPDATE pull_requests SET base_ref = 'main' WHERE id = 'pr_br'"))
            assert conn.execute(sa.text(
                "SELECT base_ref FROM pull_requests WHERE id = 'pr_br'"
            )).scalar_one() == "main"
    finally:
        engine.dispose()

    command.downgrade(config, "142")
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        assert not any(_has_base_ref(engine, t) for t in _TABLES)
        with engine.begin() as conn:
            assert conn.execute(sa.text(
                "SELECT branch FROM pull_requests WHERE id = 'pr_br'"
            )).scalar_one() == "feat"
    finally:
        engine.dispose()
    command.upgrade(config, "143")


@pytest.mark.skipif(not os.environ.get("SFS_TEST_PG_URL"), reason="SFS_TEST_PG_URL not set")
def test_upgrade_on_postgres() -> None:
    import asyncio

    from sqlalchemy.ext.asyncio import create_async_engine

    reset_pg_schema()
    url = os.environ["SFS_TEST_PG_URL"]
    config = _cfg(url)
    command.upgrade(config, "142")

    async def _run(fn) -> None:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(fn)
        finally:
            await engine.dispose()

    def seed(conn) -> None:
        for stmt in _SEED:
            conn.execute(sa.text(stmt.format(t="true")))

    asyncio.run(_run(seed))
    command.upgrade(config, "143")

    def check(conn) -> None:
        for table in _TABLES:
            cols = {
                r[0]: (r[1], r[2])
                for r in conn.execute(sa.text(
                    "SELECT column_name, data_type, character_maximum_length "
                    "FROM information_schema.columns "
                    f"WHERE table_schema = 'public' AND table_name = '{table}'"
                ))
            }
            assert cols["base_ref"] == ("character varying", 200)
        assert conn.execute(sa.text(
            "SELECT base_ref FROM pull_requests WHERE id = 'pr_br'"
        )).scalar_one() is None

    asyncio.run(_run(check))
    command.downgrade(config, "142")

    def gone(conn) -> None:
        for table in _TABLES:
            cols = {
                r[0]
                for r in conn.execute(sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    f"WHERE table_schema = 'public' AND table_name = '{table}'"
                ))
            }
            assert "base_ref" not in cols

    asyncio.run(_run(gone))
    command.upgrade(config, "head")
