"""Apply PostgreSQL schema revisions using the dedicated migration login."""

import os

from sqlalchemy import create_engine, inspect, text

from app.database import engine, init_db

SCHEMA_REVISION = 1

# Paper account resets and watchlist removals use DELETE on these tables.
DELETE_TABLES = """
    public.watchlist, public.notifications, public.paper_accounts,
    public.paper_sessions, public.paper_watchlist, public.paper_orders,
    public.paper_trades, public.paper_positions, public.paper_cash_flows,
    public.paper_equity_snapshots
"""
UPDATE_TABLES = """
    public.stocks, public.kline_daily, public.kline_intraday, public.market_snapshot,
    public.news, public.news_llm_config, public.watchlist, public.paper_watchlist,
    public.market_subscriptions, public.collection_state, public.collection_jobs, public.notifications,
    public.paper_accounts, public.paper_sessions, public.paper_orders,
    public.paper_positions, public.paper_equity_snapshots
"""
INSERT_ONLY_TABLES = """
    public.watch_snapshot, public.trading_advice, public.trading_calendar,
    public.paper_trades, public.paper_cash_flows
"""


def check_schema_revision() -> None:
    with engine.connect() as connection:
        if inspect(connection).has_table("schema_migrations", schema="public"):
            revision = connection.scalar(text("SELECT max(version) FROM public.schema_migrations"))
            if revision == SCHEMA_REVISION:
                return
    raise RuntimeError("数据库结构版本与应用不匹配，请先运行 python -m app.migrate。")


def main() -> None:
    migration_url = os.environ.get("DATABASE_MIGRATION_URL")
    if not migration_url:
        raise SystemExit("请通过 DATABASE_MIGRATION_URL 配置迁移账号连接。")
    migration_engine = create_engine(migration_url)
    if migration_engine.dialect.name != "postgresql":
        raise SystemExit("迁移命令只支持 PostgreSQL。")
    try:
        with migration_engine.begin() as connection:
            connection.execute(text("SET LOCAL ROLE market_owner"))
            connection.execute(text("SET LOCAL search_path TO public"))
            connection.execute(text("SET LOCAL lock_timeout TO '30s'"))
            connection.execute(text("SELECT pg_advisory_xact_lock(73192402)"))
            connection.execute(text("""
                CREATE TABLE IF NOT EXISTS public.schema_migrations (
                    version integer PRIMARY KEY,
                    applied_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """))
            version = connection.scalar(text("SELECT max(version) FROM public.schema_migrations"))
            if version is None:
                init_db(connection)
                connection.execute(text("INSERT INTO public.schema_migrations (version) VALUES (1)"))
            elif version != SCHEMA_REVISION:
                raise RuntimeError(f"不支持的数据库结构版本：{version}")
            connection.execute(text("GRANT SELECT ON public.schema_migrations TO market"))
            connection.execute(text("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO market"))
            connection.execute(text(f"GRANT INSERT, UPDATE ON {UPDATE_TABLES} TO market"))
            connection.execute(text(f"GRANT INSERT ON {INSERT_ONLY_TABLES} TO market"))
            connection.execute(text(f"GRANT DELETE ON {DELETE_TABLES} TO market"))
    finally:
        migration_engine.dispose()
    print(f"数据库结构版本 {SCHEMA_REVISION} 已就绪。")


if __name__ == "__main__":
    main()
