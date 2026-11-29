"""No-progress acknowledgement columns (Review Loop redesign, item 8).

Revision ID: 142
Revises: 141

``POST …/loops/{loop}/children/{ticket}/keep-going`` records a person's
"keep going" acknowledgement of the no-progress warning on two new nullable
``work_queue_items`` columns:

  ``progress_ack_tokens``   tokens since the last change at ack time;
  ``progress_ack_head_sha`` the last change's head at ack time (plain string,
                            no FK).

No CHECK change and no FK: both are plain nullable columns, so SQLite takes
the native ``ALTER TABLE … ADD COLUMN`` path (no table rebuild) and
PostgreSQL just adds them. The ORM model already carries them, so
``create_all`` covers fresh DBs.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "142"
down_revision = "141"
branch_labels = None
depends_on = None

_COLUMNS = [
    sa.Column("progress_ack_tokens", sa.Integer(), nullable=True),
    sa.Column("progress_ack_head_sha", sa.String(length=64), nullable=True),
]


def upgrade() -> None:
    for col in _COLUMNS:
        op.add_column("work_queue_items", col)


def downgrade() -> None:
    op.drop_column("work_queue_items", "progress_ack_head_sha")
    op.drop_column("work_queue_items", "progress_ack_tokens")
