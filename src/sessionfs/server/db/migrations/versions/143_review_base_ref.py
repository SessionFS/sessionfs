"""Base branch for pull requests and review requests (auto-reviewer).

Revision ID: 143
Revises: 142

A pull request's target branch (GitHub ``base.ref``, GitLab
``target_branch``) is now recorded on ``pull_requests.base_ref`` when a PR
is ingested, and copied onto ``review_requests.base_ref`` when a review is
started from a ticket. The review runner fetches that branch's tip and
reviews from the merge base to the head (the whole pull request), not just
the last commit.

Both are plain nullable String(200) columns with no CHECK and no FK, so
SQLite takes the native ``ALTER TABLE … ADD COLUMN`` path and PostgreSQL
just adds them. Existing rows keep NULL (never guessed): the runner then
marks such a review incomplete. The ORM models already carry the columns,
so ``create_all`` covers fresh DBs.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "143"
down_revision = "142"
branch_labels = None
depends_on = None

_TABLES = ("pull_requests", "review_requests")


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column("base_ref", sa.String(length=200), nullable=True))


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_column(table, "base_ref")
