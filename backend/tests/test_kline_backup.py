from io import BytesIO
from argparse import Namespace
import os
from pathlib import Path
import re
from uuid import uuid4

import pytest

from tools.restore_kline_backup import COLUMNS, copy_blocks, run


def dump_bytes(*, truncated=False, duplicate=False):
    pieces = [b"DROP TABLE public.stocks;\n", b"COPY public.news (title) FROM stdin;\n", b"private data\n", b"\\.\n"]
    for table, columns in COLUMNS.items():
        pieces.append(f"COPY public.{table} ({', '.join(columns)}) FROM stdin;\n".encode())
        pieces.append(b"value\\twith_escape\tvalue\n")
        pieces.append(b"\\.\n")
    if truncated:
        pieces.pop()
    if duplicate:
        pieces.extend([f"COPY public.stocks ({', '.join(COLUMNS['stocks'])}) FROM stdin;\n".encode(), b"\\.\n"])
    return b"".join(pieces)


def test_only_whitelisted_data_is_emitted_without_executing_sql():
    events = list(copy_blocks(BytesIO(dump_bytes())))
    assert [e[1] for e in events if e[0] == "start"] == list(COLUMNS)
    assert len([e for e in events if e[0] == "row"]) == 3
    assert all(e[2] == b"value\\twith_escape\tvalue\n" for e in events if e[0] == "row")
    assert len([e for e in events if e[0] == "end"]) == 3


@pytest.mark.parametrize("kwargs", [{"truncated": True}, {"duplicate": True}])
def test_rejects_incomplete_or_duplicate_copy_blocks(kwargs):
    with pytest.raises(ValueError):
        list(copy_blocks(BytesIO(dump_bytes(**kwargs))))


def test_rejects_unexpected_columns_and_missing_tables():
    body = dump_bytes().replace(b"(id, code, name,", b"(id, password, name,")
    with pytest.raises(ValueError, match="Unexpected"):
        list(copy_blocks(BytesIO(body)))
    with pytest.raises(ValueError, match="missing"):
        list(copy_blocks(BytesIO(b"-- no data\n")))


@pytest.fixture
def pg_fixture():
    if os.getenv("KLINE_BACKUP_TEST_PG") != "1":
        pytest.skip("Explicit opt-in required for PostgreSQL temporary-table integration tests")
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    from app.config import settings

    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5}, poolclass=NullPool)
    raw = engine.raw_connection()
    conn = raw.driver_connection
    path = Path(__file__).resolve().parents[2] / "data/runtime" / ("backup-test-" + uuid4().hex)
    path.mkdir(parents=True)
    try:
        with conn.cursor() as cur:
            for table in COLUMNS:
                cur.execute(f"CREATE TEMP TABLE fixture_{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute("CREATE TEMP SEQUENCE fixture_stock_sequence START 900")
            cur.execute("ALTER TABLE fixture_stocks ALTER COLUMN id SET DEFAULT nextval('pg_temp.fixture_stock_sequence')")
            cur.execute("INSERT INTO fixture_stocks(code,name,market,security_type,is_active,created_at,updated_at) VALUES ('000001.SZ','Current','SZ','stock',true,now(),now())")
            cur.execute("INSERT INTO fixture_kline_daily(stock_id,trade_date,open,high,low,close,volume,source,created_at) VALUES (900,'2026-01-01',10,12,9,11,123,'current',now())")
        conn.commit()

        class CursorProxy:
            def __init__(self, cursor):
                self.cursor = cursor
            def __enter__(self):
                self.cursor.__enter__()
                return self
            def __exit__(self, *args):
                return self.cursor.__exit__(*args)
            def execute(self, query, params=None):
                query = query.as_string(conn) if not isinstance(query, str) else query
                query = re.sub(r'public\."?(stocks|kline_daily|kline_intraday)"?', r'pg_temp.fixture_\1', query)
                return self.cursor.execute(query, params)
            def __iter__(self):
                return iter(self.cursor)
            def __getattr__(self, name):
                return getattr(self.cursor, name)

        class ConnectionProxy:
            def cursor(self, *args, **kwargs):
                return CursorProxy(conn.cursor(*args, **kwargs))
            def commit(self):
                conn.commit()
            def rollback(self):
                conn.rollback()

        yield ConnectionProxy(), conn, path
    finally:
        conn.rollback()
        raw.close()
        engine.dispose()
        for child in path.iterdir():
            child.unlink()
        path.rmdir()


def make_fixture_dump(path):
    stock = dict(id="7", code="000001.SZ", name="Legacy", market="SZ", security_type="stock", is_active="t", created_at="2026-01-01+00", updated_at="2026-01-01+00")
    other = {**stock, "id": "8", "code": "600000.SH", "market": "SH"}
    daily = dict(stock_id="7", trade_date="2026-01-01", open="10", high="12", low="9", close="8", volume="12300", source="legacy", created_at="2026-01-01+00")
    new_daily = {**daily, "trade_date": "2026-01-02", "close": "11"}
    intraday = dict(stock_id="8", period_minutes="5", bar_time="2026-01-02 09:35:00", open="10", high="12", low="9", close="11", source="legacy", created_at="2026-01-01+00")
    data = {"stocks": [stock, other], "kline_daily": [daily, new_daily], "kline_intraday": [intraday]}
    body = ["DROP TABLE public.stocks;\n"]
    for table, rows in data.items():
        body.append(f"COPY public.{table} ({', '.join(COLUMNS[table])}) FROM stdin;\n")
        body.extend("\t".join(row.get(c, "\\N") for c in COLUMNS[table]) + "\n" for row in rows)
        body.append("\\.\n")
    target = path / "fixture.sql"
    target.write_text("".join(body), encoding="utf-8")
    return target


def test_postgres_inserts_missing_maps_codes_and_preserves_conflicts(pg_fixture):
    proxy, conn, path = pg_fixture
    args = Namespace(backup=make_fixture_dump(path), sha256=None, apply=True, report=path / "report.json")
    report = {}
    run(proxy, args, report)
    assert report["status"] == "committed"
    assert report["inserted"] == {"stocks": 1, "kline_daily": 1, "kline_intraday": 1}
    assert report["audit"]["kline_daily"]["different"] == 1
    assert report["audit"]["kline_daily"]["backup_volume_100x"] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT close,volume,source FROM fixture_kline_daily WHERE stock_id=900 AND trade_date='2026-01-01'")
        assert tuple(cur.fetchone()) == (11, 123, "current")
        cur.execute("SELECT stock_id FROM fixture_kline_intraday")
        assert cur.fetchone()[0] != 8
    # A second import must insert nothing and retain the same differences.
    again = {}
    run(proxy, args, again)
    assert again["inserted"] == {"stocks": 0, "kline_daily": 0, "kline_intraday": 0}
    assert again["audit"]["kline_daily"]["different"] == 1


def test_postgres_audit_does_not_insert_and_bad_hash_stops(pg_fixture):
    proxy, conn, path = pg_fixture
    args = Namespace(backup=make_fixture_dump(path), sha256=None, apply=False, report=path / "report.json")
    report = {}
    run(proxy, args, report)
    assert report["status"] == "audit_only"
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM fixture_kline_daily")
        assert cur.fetchone()[0] == 1
    args.sha256 = "0" * 64
    with pytest.raises(ValueError, match="SHA-256"):
        run(proxy, args, {})
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM fixture_stocks")
        assert cur.fetchone()[0] == 1
