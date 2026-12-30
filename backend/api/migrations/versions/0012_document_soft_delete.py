"""Soft delete for documents, purged after a 30-day window

Revision ID: 0012_document_soft_delete
Revises: 0011_usage_reservations

M10 / KNOW-11 implements the operator's ruling (PLAN §8.60, 2026-12-30): *"Delete is
a soft delete with a 30-day window ... a worker job hard-purges payload, chunks and
embeddings at day 30."*

``documents.deleted_at`` is the only schema the ruling authorises. A nullable
timestamp rather than a boolean because the purge needs to know *when* the window
started; existing rows stay NULL (not deleted), so no backfill.

No RLS or grant change: the column lives on ``documents``, which migration ``0001``
already gives a tenant policy and table-level grants to (a table-level grant covers a
new column).
"""

import sqlalchemy as sa
from alembic import op

revision = "0012_document_soft_delete"
down_revision = "0011_usage_reservations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("documents", "deleted_at")
