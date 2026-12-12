from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import Engine, text

logger = logging.getLogger(__name__)

TENANT_SCOPED_TABLES = (
    "organization_memberships",
    "organization_invitations",
    "customers",
    "orders",
    "refunds",
    "conversations",
    "messages",
    "tickets",
    "ai_agents",
    "agent_executions",
    "customer_memories",
    "knowledge_bases",
    "documents",
    "tool_integrations",
    "tool_execution_logs",
    "approval_requests",
    "escalations",
    "audit_logs",
    "usage_records",
    "evaluation_datasets",
    "evaluation_runs",
    "evaluation_results",
    "voice_sessions",
)


def build_rls_statements() -> list[str]:
    """Generate idempotent PostgreSQL Row-Level Security policies for all tenant tables."""
    statements: list[str] = []
    for table in TENANT_SCOPED_TABLES:
        policy_name = f"tenant_isolation_{table}"
        statements.append(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        statements.append(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;")
        statements.append(f"DROP POLICY IF EXISTS {policy_name} ON {table};")

        if table == "organization_memberships":
            using_clause = """(
                current_setting('app.is_super_admin', true) = 'true'
                OR organization_id = current_setting('app.current_organization_id', true)
                OR user_id = current_setting('app.current_user_id', true)
            )"""
        elif table == "organization_invitations":
            using_clause = """(
                current_setting('app.is_super_admin', true) = 'true'
                OR organization_id = current_setting('app.current_organization_id', true)
                OR token_hash = current_setting('app.invite_token_hash', true)
            )"""
        else:
            using_clause = """(
                current_setting('app.is_super_admin', true) = 'true'
                OR organization_id = current_setting('app.current_organization_id', true)
            )"""

        with_check_clause = """(
            current_setting('app.is_super_admin', true) = 'true'
            OR organization_id = current_setting('app.current_organization_id', true)
        )"""
        if table == "audit_logs":
            with_check_clause = """(
                current_setting('app.is_super_admin', true) = 'true'
                OR organization_id = current_setting('app.current_organization_id', true)
                OR (
                    organization_id IS NULL
                    AND actor_user_id = current_setting('app.current_user_id', true)
                )
            )"""

        statements.append(
            f"CREATE POLICY {policy_name} ON {table} USING {using_clause} WITH CHECK {with_check_clause};"
        )
    return statements


def ensure_app_role_grants(conn_or_engine: Engine | Any, app_role: str = "resolveai_app") -> None:
    """Ensure a non-superuser application role exists in PostgreSQL so RLS is strictly enforced."""
    if conn_or_engine.dialect.name != "postgresql":
        return

    def _run(conn: Any) -> None:
        conn.execute(
            text(
                f"""
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{app_role}') THEN
                        CREATE ROLE {app_role} LOGIN PASSWORD 'resolveai_app_pass' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
                    END IF;
                END
                $$;
                """
            )
        )
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {app_role};"))
        conn.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {app_role};"))
        conn.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {app_role};"))
        conn.execute(
            text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {app_role};")
        )
        conn.execute(
            text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {app_role};")
        )

    if isinstance(conn_or_engine, Engine):
        with conn_or_engine.begin() as conn:
            _run(conn)
    else:
        _run(conn_or_engine)


def apply_postgres_rls(engine: Engine) -> int:
    """Apply PostgreSQL Row-Level Security policies and app role grants when connected to PostgreSQL."""
    if engine.dialect.name != "postgresql":
        logger.debug("Skipping RLS setup on non-PostgreSQL dialect (%s)", engine.dialect.name)
        return 0
    statements = build_rls_statements()
    with engine.begin() as conn:
        for stmt in statements:
            conn.execute(text(stmt))
    ensure_app_role_grants(engine)
    logger.info("Applied PostgreSQL RLS policies across %s tenant tables", len(TENANT_SCOPED_TABLES))
    return len(TENANT_SCOPED_TABLES)
