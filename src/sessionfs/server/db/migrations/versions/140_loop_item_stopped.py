"""Add `stopped` to the work-queue item status vocabulary (Review Loop A1).

Revision ID: 140
Revises: 139

``POST /projects/{p}/loops/{l}/children/{t}/stop`` parks a loop child: the
work-queue item moves to ``stopped`` (a constrained enum value on
``ck_work_queue_item_status``, so this widens the CHECK), and the stop
provenance is stored on four new nullable columns:

  ``stopped_at``          when the child was stopped;
  ``stopped_by_user_id``  who stopped it (a plain string; the FK is PG-only,
                          ``users.id`` ON DELETE SET NULL, like the ticket
                          ``assigned_user_id`` FK in migration 101);
  ``stop_prior_status``   the item status before the stop, so resume can
                          restore it;
  ``stop_prior_assignee`` the ticket's prior assignee as JSON
                          ``{"persona": …, "user_id": …, "contact_id": …}``.

PostgreSQL: drop + recreate the named CHECK, add the four columns and the FK.
SQLite cannot alter a CHECK in place, so the table is rebuilt with the
widened CHECK and the new columns (same pattern as 111); the ORM model
already carries them, so create_all covers fresh DBs.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "140"
down_revision = "139"
branch_labels = None
depends_on = None

_STATUS_OLD = (
    "item_status IN "
    "('pending', 'active', 'waiting', 'done', 'failed', 'needs_human')"
)
_STATUS_NEW = (
    "item_status IN "
    "('pending', 'active', 'waiting', 'done', 'failed', 'needs_human', 'stopped')"
)

_STOP_COLUMNS = [
    sa.Column("stopped_at", sa.DateTime(timezone=True), nullable=True),
    # No FK here: the PG-only FK is created in upgrade() below, and SQLite
    # never carries it (mirrors Ticket.assigned_user_id, migration 101).
    sa.Column("stopped_by_user_id", sa.String(length=64), nullable=True),
    sa.Column("stop_prior_status", sa.String(length=16), nullable=True),
    sa.Column("stop_prior_assignee", sa.Text(), nullable=True),
]


def _item_table(status_check: str) -> sa.Table:
    """The pre-stop ``work_queue_items`` shape for the SQLite table rebuild.

    ``copy_from`` describes the table being copied FROM, so its column list is
    always the 139 shape (no stop columns); the rebuild ADDS the stop columns
    with ``batch.add_column`` on upgrade and simply omits them on downgrade.
    Only the ``item_status`` CHECK differs between the two directions.
    """
    cols: list[sa.schema.SchemaItem] = [
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "work_queue_id",
            sa.String(length=64),
            sa.ForeignKey("work_queues.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ticket_id", sa.String(length=64), nullable=False),
        sa.Column(
            "item_status",
            sa.String(length=20),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("last_seen_comment_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_seen_comment_id", sa.String(length=64), nullable=True),
        sa.Column("last_acked_comment_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_acked_comment_id", sa.String(length=64), nullable=True),
        sa.Column("open_directive_id", sa.String(length=64), nullable=True),
        sa.Column("open_directive_run_id", sa.String(length=64), nullable=True),
        sa.Column("last_agent_run_id", sa.String(length=64), nullable=True),
        sa.Column("last_verdict", sa.String(length=20), nullable=True),
        sa.Column("implementer_service_key_id", sa.String(length=36), nullable=True),
        sa.Column("implementer_user_id", sa.String(length=64), nullable=True),
        sa.Column("prior_implementer_service_key_ids", sa.Text(), nullable=True),
        sa.Column("closed_by_service_key_id", sa.String(length=36), nullable=True),
        sa.Column("closed_by_user_id", sa.String(length=64), nullable=True),
        sa.Column("auto_close_review_kind", sa.String(length=20), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_eligible_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False,
            server_default=sa.func.now(),
        ),
    ]
    cols.extend(
        [
            sa.UniqueConstraint("work_queue_id", "ticket_id", name="uq_work_queue_item"),
            sa.CheckConstraint(status_check, name="ck_work_queue_item_status"),
            sa.CheckConstraint(
                "auto_close_review_kind IS NULL OR "
                "auto_close_review_kind IN ('resident_trusted', 'human')",
                name="ck_wqi_auto_close_review_kind",
            ),
            sa.Index("idx_wqi_claim", "work_queue_id", "item_status", "next_eligible_at"),
            sa.Index("idx_wqi_ticket", "ticket_id"),
        ]
    )
    return sa.Table("work_queue_items", sa.MetaData(), *cols)


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(
            "work_queue_items",
            recreate="always",
            copy_from=_item_table(_STATUS_NEW),
        ) as batch:
            for col in _STOP_COLUMNS:
                batch.add_column(col)
        return
    for col in _STOP_COLUMNS:
        op.add_column("work_queue_items", col)
    op.create_foreign_key(
        "fk_work_queue_items_stopped_by_user_id",
        "work_queue_items",
        "users",
        ["stopped_by_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_constraint("ck_work_queue_item_status", "work_queue_items", type_="check")
    op.create_check_constraint(
        "ck_work_queue_item_status", "work_queue_items", _STATUS_NEW
    )


def downgrade() -> None:
    # A stopped row would violate the narrower CHECK on the way down; it was
    # a parked wait before the stop, so parking it back at needs_human keeps
    # it resumable without losing the signal (same rule as 111).
    op.execute(
        sa.text(
            "UPDATE work_queue_items SET item_status = 'needs_human' "
            "WHERE item_status = 'stopped'"
        )
    )
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(
            "work_queue_items",
            recreate="always",
            copy_from=_item_table(_STATUS_OLD),
        ):
            pass
        return
    op.drop_constraint(
        "fk_work_queue_items_stopped_by_user_id",
        "work_queue_items",
        type_="foreignkey",
    )
    op.drop_constraint("ck_work_queue_item_status", "work_queue_items", type_="check")
    op.create_check_constraint(
        "ck_work_queue_item_status", "work_queue_items", _STATUS_OLD
    )
    op.drop_column("work_queue_items", "stopped_at")
    op.drop_column("work_queue_items", "stopped_by_user_id")
    op.drop_column("work_queue_items", "stop_prior_status")
    op.drop_column("work_queue_items", "stop_prior_assignee")
