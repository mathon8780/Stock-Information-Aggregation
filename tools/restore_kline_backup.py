from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.config import settings  # noqa: E402
from app.services.market_history_lock import history_import_lock  # noqa: E402


PRICE_FIELDS = ("open", "high", "low", "close")
DAILY_FIELDS = (*PRICE_FIELDS, "volume", "amount", "amplitude", "change_pct", "turnover_rate")
INTRADAY_FIELDS = (*DAILY_FIELDS, "change_amount")
STOCK_COLUMNS = ("id", "code", "name", "market", "security_type", "industry", "is_active", "created_at", "updated_at")
KEYS = {"kline_daily": ("stock_id", "trade_date"), "kline_intraday": ("stock_id", "period_minutes", "bar_time")}
COLUMNS = {
    "stocks": STOCK_COLUMNS,
    "kline_daily": (*KEYS["kline_daily"], *DAILY_FIELDS, "source", "created_at"),
    "kline_intraday": (*KEYS["kline_intraday"], *INTRADAY_FIELDS, "source", "created_at"),
}
COPY_HEADER = re.compile(rb"COPY public\.(stocks|kline_daily|kline_intraday) \(([^)]+)\) FROM stdin;\r?\n?$")


def copy_blocks(stream: BinaryIO):
    """Yield only whitelisted COPY blocks; never execute SQL from the dump."""
    active = None
    seen: set[str] = set()
    for raw in stream:
        if active:
            if raw.rstrip(b"\r\n") == b"\\.":
                yield "end", active, None
                active = None
            else:
                yield "row", active, raw
        else:
            match = COPY_HEADER.fullmatch(raw)
            if match:
                active = match[1].decode("ascii")
                columns = tuple(match[2].decode("ascii").split(", "))
                if active in seen or len(columns) != len(set(columns)) or set(columns) != set(COLUMNS[active]):
                    raise ValueError(f"Unexpected or duplicate COPY block: {active}")
                seen.add(active)
                yield "start", active, columns
    if active or seen != set(COLUMNS):
        raise ValueError("Truncated dump or missing required COPY blocks")


def scalar(cur, query, params=None):
    cur.execute(query, params)
    return cur.fetchone()[0]


def stage_dump(conn, path: Path, expected_sha256: str | None):
    counts = {table: 0 for table in COLUMNS}
    digest = hashlib.sha256()
    with conn.cursor() as cur:
        for table in COLUMNS:
            cur.execute(sql.SQL("CREATE TEMP TABLE {} (LIKE public.{} INCLUDING DEFAULTS) ON COMMIT DROP").format(
                sql.Identifier("backup_" + table), sql.Identifier(table)))
        with path.open("rb") as source:
            class HashedLines:
                def __iter__(self):
                    for line in source:
                        digest.update(line)
                        yield line

            context = None
            try:
                for kind, table, data in copy_blocks(HashedLines()):
                    if kind == "start":
                        query = sql.SQL("COPY {} ({}) FROM STDIN").format(
                            sql.Identifier("backup_" + table), sql.SQL(", ").join(map(sql.Identifier, data)))
                        context = cur.copy(query)
                        writer = context.__enter__()
                        buffer = bytearray()
                    elif kind == "row":
                        counts[table] += 1
                        buffer.extend(data)
                        if len(buffer) >= 4 * 1024 * 1024:
                            writer.write(buffer)
                            buffer.clear()
                    else:
                        if buffer:
                            writer.write(buffer)
                        context.__exit__(None, None, None)
                        context = None
            except BaseException:
                if context is not None:
                    context.__exit__(*sys.exc_info())
                raise
        if expected_sha256 and digest.hexdigest() != expected_sha256.lower():
            raise ValueError("Backup SHA-256 does not match; no public data changed")
        for table, keys in {"stocks": ("id",), **KEYS}.items():
            cur.execute(sql.SQL("CREATE UNIQUE INDEX ON {} ({})").format(
                sql.Identifier("backup_" + table), sql.SQL(", ").join(map(sql.Identifier, keys))))
        cur.execute("CREATE UNIQUE INDEX ON backup_stocks (code)")
        for table in KEYS:
            if scalar(cur, sql.SQL("SELECT count(*) FROM {} b LEFT JOIN backup_stocks s ON s.id=b.stock_id WHERE s.id IS NULL").format(sql.Identifier("backup_" + table))):
                raise ValueError(f"Unknown backup stock_id in {table}")
        for table in COLUMNS:
            cur.execute(sql.SQL("ANALYZE {}").format(sql.Identifier("backup_" + table)))
    return {"rows": counts, "sha256": digest.hexdigest()}


def fields_for(table):
    return DAILY_FIELDS if table == "kline_daily" else INTRADAY_FIELDS


def joined(table, *, left=False):
    """Backup numeric IDs never serve as public IDs; code is the mapping key."""
    keys = KEYS[table][1:]
    conditions = " AND ".join(["c.stock_id=m.current_id", *(f"c.{k}=b.{k}" for k in keys)])
    return (f"FROM backup_{table} b JOIN backup_stock_map m ON m.backup_id=b.stock_id "
            f"{'LEFT JOIN' if left else 'JOIN'} public.{table} c ON {conditions}")


def different(table):
    return "ROW(" + ",".join(f"b.{f}" for f in fields_for(table)) + ") IS DISTINCT FROM ROW(" + ",".join(f"c.{f}" for f in fields_for(table)) + ")"


def stock_map(cur):
    cur.execute("""CREATE TEMP TABLE backup_stock_map ON COMMIT DROP AS
        SELECT b.id AS backup_id, b.code, c.id AS current_id FROM backup_stocks b
        LEFT JOIN public.stocks c ON c.code=b.code
        WHERE EXISTS (SELECT 1 FROM backup_kline_daily k WHERE k.stock_id=b.id)
           OR EXISTS (SELECT 1 FROM backup_kline_intraday k WHERE k.stock_id=b.id)""")
    cur.execute("CREATE UNIQUE INDEX ON backup_stock_map (backup_id)")
    cur.execute("ANALYZE backup_stock_map")


def audit_table(cur, table):
    fields = fields_for(table)
    expressions = [f"count(*) FILTER (WHERE b.{f} IS DISTINCT FROM c.{f}) AS {f}" for f in fields]
    query = ("SELECT count(*) AS overlap, count(*) FILTER (WHERE " + different(table) + ") AS different, "
             "count(*) FILTER (WHERE b.source IS DISTINCT FROM c.source) AS source_different, " + ",".join(expressions)
             + ", count(*) FILTER (WHERE b.volume > 0 AND c.volume > 0 AND b.volume::numeric=c.volume::numeric*100) AS backup_volume_100x, "
             "count(*) FILTER (WHERE b.volume > 0 AND c.volume > 0 AND c.volume::numeric=b.volume::numeric*100) AS current_volume_100x " + joined(table))
    cur.execute(query)
    names = [d.name for d in cur.description]
    values = dict(zip(names, cur.fetchone()))
    field_counts = {f: values.pop(f) for f in fields}
    total = scalar(cur, f"SELECT count(*) FROM backup_{table}")
    return {**values, "backup_rows": total, "missing": total - values["overlap"],
            "equal": values["overlap"] - values["different"], "field_differences": field_counts}


def export_differences(conn, table, output: Path):
    fields = fields_for(table)
    keys = KEYS[table][1:]
    payload = "jsonb_build_object(" + ",".join(
        ["'code',m.code", *(f"'{k}',b.{k}" for k in keys),
         "'backup',jsonb_build_object(" + ",".join(f"'{f}',b.{f}" for f in (*fields, "source")) + ")",
         "'current',jsonb_build_object(" + ",".join(f"'{f}',c.{f}" for f in (*fields, "source")) + ")"]) + ")::text"
    samples = []
    count = 0
    with gzip.open(output, "wt", encoding="utf-8", newline="\n") as stream:
        with conn.cursor(name="backup_diff_" + table) as cur:
            cur.itersize = 2000
            cur.execute("SELECT " + payload + " " + joined(table) + " WHERE " + different(table))
            for (line,) in cur:
                stream.write(line + "\n")
                count += 1
                if len(samples) < 5:
                    samples.append(json.loads(line))
    return {"path": str(output), "rows": count, "samples": samples}


def counts(cur):
    return {table: scalar(cur, f"SELECT count(*) FROM public.{table}") for table in COLUMNS}


def run(conn, args, report):
    with conn.cursor() as cur:
        cur.execute("SET lock_timeout='15s'")
        cur.execute("SET statement_timeout='180s'")
    report["backup"] = stage_dump(conn, args.backup, args.sha256)
    print(json.dumps({"event": "staged", **report["backup"]}), flush=True)
    with conn.cursor() as cur:
        # Reads remain available; serialize writes for stable audit and insertion counts.
        cur.execute("LOCK TABLE public.stocks, public.kline_daily, public.kline_intraday IN SHARE ROW EXCLUSIVE MODE")
        stock_map(cur)
        report["before"] = counts(cur)
        report["missing_stocks"] = scalar(cur, "SELECT count(*) FROM backup_stock_map WHERE current_id IS NULL")
        report["audit"] = {table: audit_table(cur, table) for table in KEYS}
        report["stock_metadata_differences"] = scalar(cur, """SELECT count(*) FROM backup_stock_map m
            JOIN backup_stocks b ON b.id=m.backup_id JOIN public.stocks c ON c.id=m.current_id
            WHERE ROW(b.name,b.market,b.security_type,b.industry,b.is_active)
               IS DISTINCT FROM ROW(c.name,c.market,c.security_type,c.industry,c.is_active)""")
    for table in KEYS:
        diff_file = args.report.with_name(args.report.stem + "-" + table + "-differences.jsonl.gz")
        report["audit"][table]["details"] = export_differences(conn, table, diff_file)
        if report["audit"][table]["details"]["rows"] != report["audit"][table]["different"]:
            raise RuntimeError("Difference export count mismatch")
        print(json.dumps({"event": "audited", "table": table, **{k:v for k,v in report["audit"][table].items() if k != "details"}}), flush=True)
    if not args.apply:
        report["status"] = "audit_only"
        conn.rollback()
        return
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO public.stocks (code,name,market,security_type,industry,is_active,created_at,updated_at)
            SELECT b.code,b.name,b.market,b.security_type,b.industry,b.is_active,b.created_at,b.updated_at
            FROM backup_stocks b JOIN backup_stock_map m ON m.backup_id=b.id
            WHERE m.current_id IS NULL ON CONFLICT (code) DO NOTHING""")
        report["inserted"] = {"stocks": cur.rowcount}
        cur.execute("UPDATE backup_stock_map m SET current_id=c.id FROM public.stocks c WHERE c.code=m.code")
        if scalar(cur, "SELECT count(*) FROM backup_stock_map WHERE current_id IS NULL"):
            raise RuntimeError("Stock mapping incomplete")
        for table, keys in KEYS.items():
            columns = COLUMNS[table]
            selected = ",".join("m.current_id" if c == "stock_id" else "b." + c for c in columns)
            query = (f"INSERT INTO public.{table} ({','.join(columns)}) SELECT {selected} " + joined(table, left=True)
                     + f" WHERE c.stock_id IS NULL ON CONFLICT ({','.join(keys)}) DO NOTHING")
            cur.execute(query)
            report["inserted"][table] = cur.rowcount
        report["after"] = counts(cur)
        report["verification"] = {}
        for table in KEYS:
            result = audit_table(cur, table)
            original = report["audit"][table]
            if result["missing"] or result["different"] != original["different"] or result["field_differences"] != original["field_differences"]:
                raise RuntimeError(f"Post-import consistency failed for {table}")
            if report["inserted"][table] != original["missing"] or report["after"][table] - report["before"][table] != original["missing"]:
                raise RuntimeError(f"Post-import row count failed for {table}")
            report["verification"][table] = {k:v for k,v in result.items() if k != "field_differences"}
        report["date_ranges"] = {}
        for table, column in [("kline_daily", "trade_date"), ("kline_intraday", "bar_time")]:
            cur.execute(f"SELECT min({column}),max({column}),count(DISTINCT stock_id) FROM public.{table}")
            first, last, securities = cur.fetchone()
            report["date_ranges"][table] = {"first": str(first), "last": str(last), "securities": securities}
    conn.commit()
    report["status"] = "committed"


def main(argv=None):
    parser = argparse.ArgumentParser(description="仅增量导入 SQL 备份的 K 线数据，并核查已有记录；默认只审计。")
    parser.add_argument("backup", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--sha256")
    parser.add_argument("--apply", action="store_true", help="事务内仅插入缺失记录，保留现有数据")
    args = parser.parse_args(argv)
    if args.report.exists():
        parser.error("Report already exists; choose a new report path")
    if not settings.database_url.startswith("postgresql"):
        parser.error("PostgreSQL is required")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    report = {"status": "starting", "started_at": datetime.now(timezone.utc).isoformat(),
              "backup_path": str(args.backup.resolve()), "apply": args.apply,
              "policy": "insert missing only; preserve existing values and backup units; compare market fields excluding created_at; source compared separately"}
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 10}, poolclass=NullPool)
    try:
        with history_import_lock():
            raw = engine.raw_connection()
            try:
                conn = raw.driver_connection
                try:
                    run(conn, args, report)
                except BaseException:
                    conn.rollback()
                    raise
            finally:
                raw.close()
    except BaseException as exc:
        report.update(status="failed_rolled_back", error_type=type(exc).__name__, error=str(exc))
        raise
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        engine.dispose()
    print(json.dumps({"status": report["status"], "report": str(args.report), "inserted": report.get("inserted")}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
