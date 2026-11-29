"""Finding dismissals and checklist rewording/"Not useful" (Review Loop A2).

Revision ID: 141
Revises: 140

Three things land here:

* ``loop_finding_dismissals`` — one row per dismissed review finding, keyed by
  ``(run_id, finding_index)``. ``finding_title`` / ``reason`` are redacted
  text. A dismissal only feeds counts; readiness, verdict trust and review
  state never read it. ``dismissed_by_user_id`` is a plain string (the FK is
  PG-only, ``users.id`` ON DELETE SET NULL, like ``Ticket.assigned_user_id``).

* ``loop_checklist_revisions`` — one immutable wording version per checklist
  item. ``item_id`` FK CASCADE; ``actor_user_id`` is a plain string (PG-only
  FK to ``users.id`` ON DELETE SET NULL).

* five new columns on ``loop_checklist_items`` — ``version`` (int, default 1,
  not null), ``effective_since``, ``declined_at``, ``declined_by_user_id``
  (plain string, PG-only FK) and ``declined_at_times_found``.

SQLite rebuilds ``loop_checklist_items`` to add the five columns (no CHECK
changes here, but a table rebuild keeps the FK/CHECK/unique set intact); the
ORM model already carries them, so create_all covers fresh DBs. The two new
tables are created with ``op.create_table`` on both dialects.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "141"
down_revision = "140"
branch_labels = None
depends_on = None

_NEW_ITEM_COLUMNS = [
    sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
    sa.Column("effective_since", sa.DateTime(timezone=True), nullable=True),
    sa.Column("declined_at", sa.DateTime(timezone=True), nullable=True),
    # No FK here: the PG-only FK is created in upgrade() below, and SQLite
    # never carries it (mirrors Ticket.assigned_user_id, migration 101).
    sa.Column("declined_by_user_id", sa.String(length=64), nullable=True),
    sa.Column("declined_at_times_found", sa.Integer(), nullable=True),
]


def _item_table() -> sa.Table:
    """The pre-141 ``loop_checklist_items`` shape for the SQLite rebuild.

    ``copy_from`` describes the table being copied FROM, so its column list is
    always the 140 shape (no version/effective_since/declined columns); the
    rebuild ADDS those with ``batch.add_column`` on upgrade and simply omits
    them on downgrade.
    """
    return sa.Table(
        "loop_checklist_items",
        sa.MetaData(),
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=64),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("check_text", sa.Text(), nullable=False),
        sa.Column(
            "status", sa.String(length=20), nullable=False, server_default="proposed"
        ),
        sa.Column(
            "source", sa.String(length=20), nullable=False, server_default="manual"
        ),
        sa.Column("source_finding_refs", sa.Text(), nullable=True),
        sa.Column("times_found", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_found_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_by_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "accepted_by_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_actor_type",
            sa.String(length=20),
            nullable=False,
            server_default="user",
        ),
        sa.Column("created_service_key_id", sa.String(length=36), nullable=True),
        sa.Column("created_service_key_name", sa.String(length=100), nullable=True),
        sa.Column("accepted_actor_type", sa.String(length=20), nullable=True),
        sa.Column("accepted_service_key_id", sa.String(length=36), nullable=True),
        sa.Column("accepted_service_key_name", sa.String(length=100), nullable=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "project_id", "slug", name="uq_loop_checklist_project_slug"
        ),
        sa.CheckConstraint(
            "status IN ('proposed', 'active', 'retired')",
            name="ck_loop_checklist_status",
        ),
        sa.CheckConstraint(
            "source IN ('seed', 'finding', 'manual')",
            name="ck_loop_checklist_source",
        ),
        sa.Index("idx_loop_checklist_project_status", "project_id", "status"),
    )


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        # Rebuild loop_checklist_items first (adds the five columns) so the
        # revisions table below never references a table that is mid-rebuild.
        with op.batch_alter_table(
            "loop_checklist_items",
            recreate="always",
            copy_from=_item_table(),
        ) as batch:
            for col in _NEW_ITEM_COLUMNS:
                batch.add_column(col)
    else:
        for col in _NEW_ITEM_COLUMNS:
            op.add_column("loop_checklist_items", col)
        op.create_foreign_key(
            "fk_loop_checklist_items_declined_by_user_id",
            "loop_checklist_items",
            "users",
            ["declined_by_user_id"],
            ["id"],
            ondelete="SET NULL",
        )

    op.create_table(
        "loop_finding_dismissals",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("ticket_id", sa.String(64), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("finding_index", sa.Integer(), nullable=False),
        sa.Column("finding_title", sa.String(200), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("dismissed_by_user_id", sa.String(64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "run_id", "finding_index", name="uq_loop_finding_dismissal"
        ),
        sa.Index("idx_loop_finding_dismissal_ticket", "ticket_id"),
    )

    op.create_table(
        "loop_checklist_revisions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "item_id",
            sa.String(64),
            sa.ForeignKey("loop_checklist_items.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("check_text", sa.Text(), nullable=False),
        sa.Column("actor_user_id", sa.String(64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "item_id", "version", name="uq_loop_checklist_revision"
        ),
    )

    if op.get_bind().dialect.name != "sqlite":
        op.create_foreign_key(
            "fk_loop_finding_dismissals_dismissed_by_user_id",
            "loop_finding_dismissals",
            "users",
            ["dismissed_by_user_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_foreign_key(
            "fk_loop_checklist_revisions_actor_user_id",
            "loop_checklist_revisions",
            "users",
            ["actor_user_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint(
            "fk_loop_finding_dismissals_dismissed_by_user_id",
            "loop_finding_dismissals",
            type_="foreignkey",
        )
        op.drop_constraint(
            "fk_loop_checklist_revisions_actor_user_id",
            "loop_checklist_revisions",
            type_="foreignkey",
        )
    op.drop_table("loop_checklist_revisions")
    op.drop_table("loop_finding_dismissals")

    if op.get_bind().dialect.name == "sqlite":
        # Rebuild without the five new columns (the copy_from shape omits them).
        with op.batch_alter_table(
            "loop_checklist_items",
            recreate="always",
            copy_from=_item_table(),
        ):
            pass
        return
    op.drop_constraint(
        "fk_loop_checklist_items_declined_by_user_id",
        "loop_checklist_items",
        type_="foreignkey",
    )
    op.drop_column("loop_checklist_items", "version")
    op.drop_column("loop_checklist_items", "effective_since")
    op.drop_column("loop_checklist_items", "declined_at")
    op.drop_column("loop_checklist_items", "declined_by_user_id")
    op.drop_column("loop_checklist_items", "declined_at_times_found")
