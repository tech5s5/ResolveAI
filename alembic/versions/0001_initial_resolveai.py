"""Initial ResolveAI enterprise multi-tenant schema + PostgreSQL RLS policies.

Revision ID: 0001_initial_resolveai
Revises:
Create Date: 2026-12-11
"""
from __future__ import annotations

from alembic import op
from sqlalchemy import text

from resolveai.db.models import Base
from resolveai.db.rls import TENANT_SCOPED_TABLES, build_rls_statements, ensure_app_role_grants

revision = "0001_initial_resolveai"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)
    if bind.dialect.name == "postgresql":
        for stmt in build_rls_statements():
            bind.execute(text(stmt))
        ensure_app_role_grants(bind)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for table in TENANT_SCOPED_TABLES:
            bind.execute(text(f"DROP POLICY IF EXISTS tenant_isolation_{table} ON {table};"))
            bind.execute(text(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY;"))
    Base.metadata.drop_all(bind=bind)
