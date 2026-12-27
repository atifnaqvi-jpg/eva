"""Record when a password last changed, and reject sessions older than it

Revision ID: 0010_password_changed_at
Revises: 0009_knowledge_set_history

M6: a login could verify the old password while a concurrent password change was
revoking sessions, then insert its new session after the revocation passed — a
session holding the old credentials that outlived the change. The row lock added
in ``login``/``change_password`` serialises the two operations; this column is the
persistent half of the same invariant, so a session whose ``created_at`` predates
the recorded change is refused by ``auth_session_by_token`` even if a revocation
somehow missed it.

**No backfill, deliberately.** ``password_changed_at`` is nullable and existing
rows stay NULL (no recorded change). Backfilling to ``now()`` would log every
existing session out on upgrade, and backfilling to ``created_at`` would invent a
change that never happened. NULL accepts earlier sessions, which is the state the
database was actually in before this revision.

The caller's own session on a password change is kept valid by stamping its
``created_at`` to the same timestamp as ``password_changed_at`` (equality is
accepted; only strictly older sessions are rejected).
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_password_changed_at"
down_revision = "0009_knowledge_set_history"
branch_labels = None
depends_on = None

APP_ROLE = "eva_app"

_NEW_FUNCTION = """
CREATE OR REPLACE FUNCTION auth_session_by_token(p_token_hash text)
RETURNS TABLE (session_id uuid, tenant_id uuid, user_id uuid, role text,
               email text, expires_at timestamptz)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
    SELECT s.id, s.tenant_id, s.user_id, u.role, u.email, s.expires_at
    FROM public.sessions s
    JOIN public.users u ON u.id = s.user_id
    JOIN public.tenants t ON t.id = s.tenant_id
    WHERE s.token_hash = p_token_hash
      AND s.revoked_at IS NULL
      AND s.expires_at > now()
      AND (u.password_changed_at IS NULL OR s.created_at >= u.password_changed_at)
      AND t.status = 'active'
$$
"""

_OLD_FUNCTION = """
CREATE OR REPLACE FUNCTION auth_session_by_token(p_token_hash text)
RETURNS TABLE (session_id uuid, tenant_id uuid, user_id uuid, role text,
               email text, expires_at timestamptz)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
    SELECT s.id, s.tenant_id, s.user_id, u.role, u.email, s.expires_at
    FROM public.sessions s
    JOIN public.users u ON u.id = s.user_id
    JOIN public.tenants t ON t.id = s.tenant_id
    WHERE s.token_hash = p_token_hash
      AND s.revoked_at IS NULL
      AND s.expires_at > now()
      AND t.status = 'active'
$$
"""


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(_NEW_FUNCTION)
    for fn in ("auth_session_by_token(text)",):
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn} TO {APP_ROLE}")


def downgrade() -> None:
    op.execute(_OLD_FUNCTION)
    for fn in ("auth_session_by_token(text)",):
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn} TO {APP_ROLE}")
    op.drop_column("users", "password_changed_at")
