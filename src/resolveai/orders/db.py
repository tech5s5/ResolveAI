from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from resolveai.orders.models import Base


def build_engine(db_path: Path | str) -> Engine:
    if isinstance(db_path, str) and ("://" in db_path):
        url = db_path
        kwargs = {"pool_pre_ping": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
    else:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        url = f"sqlite:///{path}"
        kwargs = {"connect_args": {"check_same_thread": False}}
    engine = create_engine(url, **kwargs)
    Base.metadata.create_all(engine)
    return engine


def build_session_factory(db_path: Path | str) -> sessionmaker[Session]:
    engine = build_engine(db_path)
    return sessionmaker(bind=engine, expire_on_commit=False)
