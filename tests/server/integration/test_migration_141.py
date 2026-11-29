"""Migration 141: finding dismissals + checklist reword/"Not useful" columns."""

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
# The rebuilt checklist table and the two new tables stay out of create_all:
# loop_checklist_items is hand-built at its 140 shape, and the two new tables
# are created by the migration (create_all would otherwise pre-create them).
_TABLES = (
    "loop_checklist_items",
    "loop_finding_dismissals",
    "loop_checklist_revisions",
)
_NEW_ITEM_COLUMNS = {
    "version",
    "effective_since",
    "declined_at",
    "declined_by_user_id",
    "declined_at_times_found",
}
_DISMISSAL_COLUMNS = {
    "id",
    "project_id",
    "ticket_id",
    "run_id",
    "finding_index",
    "finding_title",
    "reason",
    "dismissed_by_user_id",
    "created_at",
}
_REVISION_COLUMNS = {
    "id",
    "item_id",
    "version",
    "title",
    "check_text",
    "actor_user_id",
    "created_at",
}

_STATUS = "status IN ('proposed', 'active', 'retired')"
_SOURCE = "source IN ('seed', 'finding', 'manual')"

# The 140-shape loop_checklist_items table — structurally identical to what
# migration 141's downgrade produces (no version/effective_since/declined cols).
_ITEMS_140 = f"""
CREATE TABLE loop_checklist_items (
    id VARCHAR(64) PRIMARY KEY,
    project_id VARCHAR(64) NOT NULL
        REFERENCES projects(id) ON DELETE CASCADE,
    slug VARCHAR(64) NOT NULL,
    title VARCHAR(200) NOT NULL,
    check_text TEXT NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'proposed',
    source VARCHAR(20) NOT NULL DEFAULT 'manual',
    source_finding_refs TEXT,
    times_found INTEGER NOT NULL DEFAULT '0',
    last_found_at DATETIME,
    created_by_user_id VARCHAR(64)
        REFERENCES users(id) ON DELETE SET NULL,
    accepted_by_user_id VARCHAR(64)
        REFERENCES users(id) ON DELETE SET NULL,
    created_actor_type VARCHAR(20) NOT NULL DEFAULT 'user',
    created_service_key_id VARCHAR(36),
    created_service_key_name VARCHAR(100),
    accepted_actor_type VARCHAR(20),
    accepted_service_key_id VARCHAR(36),
    accepted_service_key_name VARCHAR(100),
    accepted_at DATETIME,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_loop_checklist_project_slug UNIQUE (project_id, slug),
    CONSTRAINT ck_loop_checklist_status CHECK ({_STATUS}),
    CONSTRAINT ck_loop_checklist_source CHECK ({_SOURCE})
)
"""

_SEED = [
    "INSERT INTO users (id, email, email_verified, tier, created_at, is_active) "
    "VALUES ('u_seed', 'seed@example.com', {t}, 'free', CURRENT_TIMESTAMP, {t})",
    "INSERT INTO projects (id, name, git_remote_normalized, context_document, owner_id) "
    "VALUES ('proj_seed', 'seed', 'acme/seed', '', 'u_seed')",
    "INSERT INTO loop_checklist_items (id, project_id, slug, title, check_text) "
    "VALUES ('lci_seed', 'proj_seed', 'seed-trap', 'Seed trap', 'Check it.')",
]


def _cfg(url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", _MIGRATIONS)
    config.set_main_option("sqlalchemy.url", url)
    return config


def _columns(engine: sa.Engine, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(engine).get_columns(table)}


def _has_table(engine: sa.Engine, table: str) -> bool:
    return sa.inspect(engine).has_table(table)


def test_upgrade_and_downgrade_on_sqlite(tmp_path: Path) -> None:
    path = tmp_path / "m141.db"
    engine = sa.create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(
        engine,
        tables=[t for name, t in Base.metadata.tables.items() if name not in _TABLES],
    )
    # The checklist table in its 140 shape (create_all would build the 141 one).
    with engine.begin() as conn:
        conn.execute(sa.text(_ITEMS_140))
        for stmt in _SEED:
            conn.execute(sa.text(stmt.format(t=1)))
    engine.dispose()

    config = _cfg(f"sqlite+aiosqlite:///{path}")
    command.stamp(config, "140")
    command.upgrade(config, "141")
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        assert _NEW_ITEM_COLUMNS <= _columns(engine, "loop_checklist_items")
        assert _has_table(engine, "loop_finding_dismissals")
        assert _has_table(engine, "loop_checklist_revisions")
        assert _DISMISSAL_COLUMNS <= _columns(engine, "loop_finding_dismissals")
        assert _REVISION_COLUMNS <= _columns(engine, "loop_checklist_revisions")
        with engine.begin() as conn:
            # The pre-existing row keeps its wording and gains version=1 with
            # NULL decline/reword provenance.
            row = conn.execute(sa.text(
                "SELECT version, effective_since, declined_at, "
                "declined_by_user_id, declined_at_times_found "
                "FROM loop_checklist_items WHERE id = 'lci_seed'"
            )).one()
            assert tuple(row) == (1, None, None, None, None)
    finally:
        engine.dispose()

    command.downgrade(config, "140")
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        assert not (_NEW_ITEM_COLUMNS & _columns(engine, "loop_checklist_items"))
        assert not _has_table(engine, "loop_finding_dismissals")
        assert not _has_table(engine, "loop_checklist_revisions")
        with engine.begin() as conn:
            # The pre-existing row survives the rebuild.
            assert conn.execute(sa.text(
                "SELECT slug FROM loop_checklist_items WHERE id = 'lci_seed'"
            )).scalar_one() == "seed-trap"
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


def _pg_tables():
    def work(conn) -> set[str]:
        return set(conn.execute(sa.text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        )).scalars().all())

    return work


@pytest.mark.skipif(not os.environ.get("SFS_TEST_PG_URL"), reason="needs SFS_TEST_PG_URL")
def test_upgrade_downgrade_upgrade_on_postgres() -> None:
    """Against the full real prior chain on PostgreSQL."""
    reset_pg_schema()
    url = os.environ["SFS_TEST_PG_URL"]
    config = _cfg(url)
    command.upgrade(config, "140")

    def seed(conn):
        for stmt in _SEED:
            conn.execute(sa.text(stmt.format(t="true")))

    _pg(url, seed)
    assert not (_NEW_ITEM_COLUMNS & _pg(url, _pg_columns("loop_checklist_items")))
    assert "loop_finding_dismissals" not in _pg(url, _pg_tables())
    assert "loop_checklist_revisions" not in _pg(url, _pg_tables())

    command.upgrade(config, "141")
    assert _NEW_ITEM_COLUMNS <= _pg(url, _pg_columns("loop_checklist_items"))
    assert "loop_finding_dismissals" in _pg(url, _pg_tables())
    assert "loop_checklist_revisions" in _pg(url, _pg_tables())
    assert "fk_loop_checklist_items_declined_by_user_id" in _pg(
        url, _pg_constraints("loop_checklist_items")
    )
    assert "fk_loop_finding_dismissals_dismissed_by_user_id" in _pg(
        url, _pg_constraints("loop_finding_dismissals")
    )
    assert "fk_loop_checklist_revisions_actor_user_id" in _pg(
        url, _pg_constraints("loop_checklist_revisions")
    )

    # Deleting the decliner nulls declined_by_user_id (ON DELETE SET NULL).
    _pg(url, lambda conn: conn.execute(sa.text(
        "INSERT INTO users (id, email, email_verified, tier, created_at, is_active) "
        "VALUES ('u_gone', 'gone@example.com', true, 'free', CURRENT_TIMESTAMP, true)"
    )))
    _pg(url, lambda conn: conn.execute(sa.text(
        "UPDATE loop_checklist_items SET declined_by_user_id = 'u_gone', "
        "declined_at = CURRENT_TIMESTAMP WHERE id = 'lci_seed'"
    )))
    _pg(url, lambda conn: conn.execute(sa.text("DELETE FROM users WHERE id = 'u_gone'")))
    declined_by = _pg(url, lambda conn: conn.execute(sa.text(
        "SELECT declined_by_user_id FROM loop_checklist_items WHERE id = 'lci_seed'"
    )).scalar_one())
    assert declined_by is None

    command.downgrade(config, "140")
    assert not (_NEW_ITEM_COLUMNS & _pg(url, _pg_columns("loop_checklist_items")))
    assert "loop_finding_dismissals" not in _pg(url, _pg_tables())
    assert "loop_checklist_revisions" not in _pg(url, _pg_tables())
    assert "fk_loop_checklist_items_declined_by_user_id" not in _pg(
        url, _pg_constraints("loop_checklist_items")
    )
    assert _pg(url, lambda conn: conn.execute(sa.text(
        "SELECT slug FROM loop_checklist_items WHERE id = 'lci_seed'"
    )).scalar_one()) == "seed-trap"

    command.upgrade(config, "140")
    command.upgrade(config, "head")
