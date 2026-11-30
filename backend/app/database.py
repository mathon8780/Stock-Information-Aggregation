from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    pass


def _connect_args() -> dict[str, object]:
    if settings.database_url.startswith("sqlite"):
        return {"check_same_thread": False}
    return {}


if settings.database_url.startswith("sqlite:///"):
    db_path = Path(settings.database_url.replace("sqlite:///", "", 1))
    db_path.parent.mkdir(parents=True, exist_ok=True)

engine = create_engine(settings.database_url, connect_args=_connect_args(), future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


def init_db(bind: Engine | Connection | None = None) -> None:
    from app.models import entities  # noqa: F401

    if bind is None:
        bind = engine
    transaction = bind.begin() if isinstance(bind, Engine) else nullcontext(bind)
    with transaction as connection:
        Base.metadata.create_all(bind=connection)
        _upgrade_existing_schema(connection)


def _upgrade_existing_schema(connection: Connection) -> None:
    inspector = inspect(connection)
    table_names = set(inspector.get_table_names())
    if "market_subscriptions" in table_names:
        existing = {column["name"] for column in inspector.get_columns("market_subscriptions")}
        for name, ddl_type in {"initial_trade_date": "DATE", "initial_status": "VARCHAR(16) NOT NULL DEFAULT 'pending'",
                               "initial_attempted_at": "TIMESTAMPTZ" if connection.dialect.name == "postgresql" else "TIMESTAMP",
                               "initial_error": "TEXT"}.items():
            if name not in existing:
                connection.execute(text(f"ALTER TABLE market_subscriptions ADD COLUMN {name} {ddl_type}"))
    if "market_snapshot" in table_names:
        existing = {column["name"] for column in inspector.get_columns("market_snapshot")}
        for name, ddl_type in {"trade_date": "DATE", "source": "VARCHAR(64) NOT NULL DEFAULT 'unknown'", "source_clock": "VARCHAR(8)",
                               "source_time": "TIMESTAMPTZ" if engine.dialect.name == "postgresql" else "TIMESTAMP"}.items():
            if name not in existing:
                connection.execute(text(f"ALTER TABLE market_snapshot ADD COLUMN {name} {ddl_type}"))
        connection.execute(text("CREATE INDEX IF NOT EXISTS ix_market_snapshot_trade_date ON market_snapshot (trade_date)"))
    for table in ("kline_daily", "kline_intraday"):
        if table not in table_names:
            continue
        existing = {column["name"] for column in inspector.get_columns(table)}
        for name, ddl_type in {
            "updated_at": "TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
            "source_time": "TIMESTAMP",
            "is_final": "BOOLEAN NOT NULL DEFAULT TRUE",
            "adjustment": "VARCHAR(16) NOT NULL DEFAULT 'none'",
        }.items():
            if name not in existing:
                timestamp_type = ddl_type.replace("TIMESTAMP", "TIMESTAMPTZ", 1) if connection.dialect.name == "postgresql" else ddl_type
                connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {timestamp_type}"))
    if "news" in table_names:
        existing = {column["name"] for column in inspector.get_columns("news")}
        columns = {
            "original_title": "VARCHAR(240)",
            "simplification_status": "VARCHAR(16) NOT NULL DEFAULT 'pending'",
            "simplified_at": "TIMESTAMPTZ",
            "llm_provider": "VARCHAR(64)",
            "llm_model": "VARCHAR(128)",
            "prompt_name": "VARCHAR(64)",
            "error_message": "TEXT",
        }
        for name, ddl_type in columns.items():
            if name not in existing:
                connection.execute(text(f"ALTER TABLE news ADD COLUMN {name} {ddl_type}"))
        connection.execute(text("UPDATE news SET original_title = substr(title, 1, 240) WHERE original_title IS NULL OR original_title = ''"))

    if "paper_accounts" in table_names:
        existing = {column["name"] for column in inspector.get_columns("paper_accounts")}
        if "phone" not in existing:
            connection.execute(text("ALTER TABLE paper_accounts ADD COLUMN phone VARCHAR(20)"))
        connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_paper_accounts_phone ON paper_accounts (phone)"))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
