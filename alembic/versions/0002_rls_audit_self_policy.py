"""Update PostgreSQL RLS policy on audit_logs to support self null-org auth events.

Revision ID: 0002_rls_audit_self_policy
Revises: 0001_initial_resolveai
Create Date: 2026-12-11
"""
from __future__ import annotations

from alembic import op
from sqlalchemy import text

from resolveai.db.rls import build_rls_statements, ensure_app_role_grants

revision = "0002_rls_audit_self_policy"
down_revision = "0001_initial_resolveai"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in build_rls_statements():
            bind.execute(text(stmt))
        ensure_app_role_grants(bind)


def downgrade() -> None:
    # RLS policies remain backward compatible and safe.
    pass
