"""In-flight budget reservations for concurrent turns

Revision ID: 0011_usage_reservations
Revises: 0010_password_changed_at

M8. ``check_budget`` read the month's ``usage_records`` and then let the turn call
the provider, so two turns starting together both saw the same "used" total and both
passed a budget that could only afford one; a client that disconnected mid-stream
recorded nothing at all.

A reservation is a short-lived claim on the remaining budget, taken under a
per-tenant advisory lock and committed *before* the provider is called, then deleted
when the turn settles (usage recorded, or the provider failed). Rows older than the
reservation TTL are dropped on the next check, which is the crash recovery for a
process that died between reserving and settling.

Kept in its own table rather than a ``usage_records`` kind so the billing ledger
(``WHERE kind = 'chat'``) and every reporting query never see a reservation: only
the budget check sums this table, and only while the row is live.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011_usage_reservations"
down_revision = "0010_password_changed_at"
branch_labels = None
depends_on = None

APP_ROLE = "eva_app"


def upgrade() -> None:
    op.create_table(
        "usage_reservations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reserved_units", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint(
            "reserved_units >= 0", name="ck_usage_reservations_units"
        ),
    )
    op.create_index(
        "ix_usage_reservations_tenant_created",
        "usage_reservations",
        ["tenant_id", "created_at"],
    )

    op.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON usage_reservations TO {APP_ROLE}"
    )
    # Same fail-closed predicate as every other tenant table (§16.3).
    predicate = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
    op.execute("ALTER TABLE usage_reservations ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE usage_reservations FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY usage_reservations_tenant_isolation ON usage_reservations
        USING ({predicate})
        WITH CHECK ({predicate})
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS usage_reservations_tenant_isolation"
        " ON usage_reservations"
    )
    op.drop_index(
        "ix_usage_reservations_tenant_created", table_name="usage_reservations"
    )
    op.drop_table("usage_reservations")
