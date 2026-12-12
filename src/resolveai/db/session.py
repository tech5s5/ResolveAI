from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from resolveai.config import EnvironmentSettings, ResolveAIConfig
from resolveai.db.models import Base

logger = logging.getLogger(__name__)


def resolve_database_url(config: ResolveAIConfig, settings: EnvironmentSettings) -> str:
    url = settings.database_url
    if url:
        return url
    db_path = Path(config.paths.orders_db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{db_path}"


def build_db_engine(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 20,
    create_tables: bool = True,
) -> Engine:
    if database_url.startswith("sqlite"):
        if database_url != "sqlite:///:memory:" and ":///" in database_url:
            path_part = database_url.split(":///", 1)[1]
            if path_part and path_part != ":memory:":
                Path(path_part).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(
            database_url,
            connect_args={"check_same_thread": False},
            pool_pre_ping=True,
        )
    else:
        engine = create_engine(
            database_url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_pre_ping=True,
        )

    if create_tables:
        if engine.dialect.name == "postgresql" and inspect(engine).has_table("organizations"):
            logger.debug("PostgreSQL schema already present; skipping create_all")
        else:
            Base.metadata.create_all(engine)
    return engine


def build_db_session_factory(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 20,
    create_tables: bool = True,
) -> sessionmaker[Session]:
    engine = build_db_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        create_tables=create_tables,
    )
    return sessionmaker(bind=engine, expire_on_commit=False)


def set_tenant_context(
    session: Session,
    organization_id: str | None,
    *,
    is_super_admin: bool = False,
    user_id: str | None = None,
    invite_token_hash: str | None = None,
) -> None:
    """Propagate tenant/user context into PostgreSQL transaction-local GUCs for Row-Level Security."""
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    session.execute(
        text("SELECT set_config('app.is_super_admin', :sa, true)"),
        {"sa": "true" if is_super_admin else "false"},
    )
    session.execute(
        text("SELECT set_config('app.current_organization_id', :org_id, true)"),
        {"org_id": organization_id or ""},
    )
    if user_id is not None:
        session.execute(
            text("SELECT set_config('app.current_user_id', :uid, true)"),
            {"uid": user_id},
        )
    if invite_token_hash is not None:
        session.execute(
            text("SELECT set_config('app.invite_token_hash', :ith, true)"),
            {"ith": invite_token_hash},
        )


@contextmanager
def tenant_session(
    session_factory: sessionmaker[Session],
    organization_id: str | None,
    *,
    is_super_admin: bool = False,
    user_id: str | None = None,
    invite_token_hash: str | None = None,
) -> Iterator[Session]:
    with session_factory() as session:
        set_tenant_context(
            session,
            organization_id,
            is_super_admin=is_super_admin,
            user_id=user_id,
            invite_token_hash=invite_token_hash,
        )
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise


def check_database_health(session_factory: sessionmaker[Session]) -> bool:
    try:
        with session_factory() as session:
            session.execute(text("SELECT 1"))
        return True
    except Exception:
        logger.exception("Database health check failed")
        return False
