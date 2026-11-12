"""有限、只读的 AKShare 行情诊断；不会启用项目后台采集或写入数据库。"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import functools
import json
from pathlib import Path
import random
import sys
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
TZ = ZoneInfo("Asia/Shanghai")
SAMPLES = [
    ("SH", "600000", "沪市主板"),
    ("SZ", "000001", "深市主板"),
    ("SZ", "300308", "创业板"),
    ("SH", "688981", "科创板"),
    ("BJ", "920002", "北交所"),
]


class ProbeStop(BaseException):
    """穿过上游接口的内部重试，保证限制响应后立即停止该来源。"""


class HttpGuard:
    def __init__(self, output: Path, budget: int):
        self.output, self.budget = output, budget
        self.last_finished = None
        self.count = 0
        self.source = ""
        self.blocked: set[str] = set()
        self.depth = 0

    def wrap(self, function):
        @functools.wraps(function)
        def guarded(*args, **kwargs):
            if self.depth:
                return function(*args, **kwargs)
            if self.source in self.blocked:
                raise ProbeStop("source already restricted")
            if self.count >= self.budget:
                raise ProbeStop("probe HTTP budget exhausted")
            if self.last_finished is not None:
                delay = random.uniform(5, 8)
                if self.count and self.count % 50 == 0:
                    delay = max(delay, 60)
                time.sleep(max(0, self.last_finished + delay - time.monotonic()))
            self.count += 1
            url = kwargs.get("url") or next((v for v in args if isinstance(v, str) and v.startswith("http")), "")
            parsed = urlsplit(url)
            event = {"number": self.count, "source": self.source, "host": parsed.hostname, "path": parsed.path, "started_at": datetime.now(TZ).isoformat()}
            start = time.monotonic()
            self.depth += 1
            try:
                kwargs["timeout"] = 20
                response = function(*args, **kwargs)
                event["status"] = response.status_code
                html = "text/html" in response.headers.get("Content-Type", "").lower()
                restricted = response.status_code in {403, 412, 429} or (html and any(x in response.text[:16000].lower() for x in ["captcha", "验证码", "安全验证", "access denied", "访问过于频繁"]))
                if restricted:
                    self.blocked.add(self.source)
                    raise ProbeStop(f"access restricted: HTTP {response.status_code}")
                return response
            except Exception as exc:
                from app.services.market_request_guard import is_rate_limit_error
                event["error_type"] = type(exc).__name__
                if is_rate_limit_error(exc):
                    self.blocked.add(self.source)
                    raise ProbeStop(f"access restricted: {type(exc).__name__}") from exc
                raise
            finally:
                self.depth -= 1
                self.last_finished = time.monotonic()
                event["elapsed_seconds"] = round(time.monotonic() - start, 3)
                with (self.output / "http.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps(event, ensure_ascii=False) + "\n")
        return guarded


def analyze(frame, kind, start, end):
    import pandas as pd
    result = {"rows": len(frame), "columns": list(frame.columns), "dtypes": {str(k): str(v) for k, v in frame.dtypes.items()}}
    if frame.empty:
        result["usable"] = False
        result["reason"] = "empty response"
        return result
    if kind in {"symbols", "calendar"}:
        result["usable"] = True
        if kind == "symbols":
            for col in ["证券代码", "A股代码", "code"]:
                if col in frame:
                    result["unique_codes"] = int(frame[col].astype(str).nunique())
                    break
        else:
            dates = pd.to_datetime(frame.iloc[:, 0], errors="coerce")
            result.update(first_time=str(dates.min()), last_time=str(dates.max()))
        return result
    aliases = {"open": ["open", "开盘"], "high": ["high", "最高"], "low": ["low", "最低"], "close": ["close", "收盘"], "volume": ["volume", "成交量"], "amount": ["amount", "成交额"]}
    fields = {key: next((col for col in columns if col in frame), None) for key, columns in aliases.items()}
    time_col = next((col for col in ["日期", "时间", "date", "day", "time"] if col in frame), None)
    result["field_mapping"] = fields
    if time_col is None or any(fields[k] is None for k in ["open", "high", "low", "close"]):
        result.update(usable=False, reason="missing OHLC or time fields")
        return result
    dates = pd.to_datetime(frame[time_col], errors="coerce")
    result["returned_first_time"], result["returned_last_time"] = str(dates.min()), str(dates.max())
    selected = dates.between(pd.Timestamp(start), pd.Timestamp(end))
    dates = dates[selected]
    candles = pd.DataFrame({key: pd.to_numeric(frame.loc[selected, fields[key]], errors="coerce") for key in ["open", "high", "low", "close"]})
    missing = candles.isna().any(axis=1)
    invalid = (candles.high < candles.max(axis=1)) | (candles.low > candles.min(axis=1)) | (candles <= 0).any(axis=1)
    result.update(in_window_rows=int(selected.sum()), first_time=str(dates.min()), last_time=str(dates.max()), null_ohlc_rows=int(missing.sum()), invalid_ohlc_rows=int(invalid.sum()), duplicate_times=int(dates.duplicated().sum()), invalid_time_rows=int(pd.to_datetime(frame[time_col], errors="coerce").isna().sum()))
    result["missing_volume_rows"] = int(pd.to_numeric(frame.loc[selected, fields["volume"]], errors="coerce").isna().sum()) if fields["volume"] else int(selected.sum())
    result["missing_amount_rows"] = int(pd.to_numeric(frame.loc[selected, fields["amount"]], errors="coerce").isna().sum()) if fields["amount"] else int(selected.sum())
    if kind == "5m":
        result["off_grid_rows"] = int(((dates.dt.minute % 5 != 0) | (dates.dt.second != 0)).sum())
        result["per_day_rows"] = {str(k): int(v) for k, v in dates.groupby(dates.dt.date).size().items()}
    result["usable"] = bool(
        len(candles)
        and not missing.any()
        and not invalid.any()
        and not dates.duplicated().any()
        and not result["invalid_time_rows"]
        and not result.get("off_grid_rows", 0)
    )
    return result


def cases(ak, start, end):
    for market, code, label in SAMPLES:
        yield "sina", "5m", f"{code}.{market}", "stock_zh_a_minute", {"symbol": market.lower() + code, "period": "5", "adjust": ""}
    for source, function in [("sina", "stock_zh_a_daily"), ("tencent", "stock_zh_a_hist_tx"), ("eastmoney", "stock_zh_a_hist")]:
        for market, code, label in SAMPLES:
            params = {"symbol": market.lower() + code if source != "eastmoney" else code, "start_date": start.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d"), "adjust": "qfq"}
            if source == "eastmoney":
                params["period"] = "daily"
            yield source, "daily", f"{code}.{market}", function, params
    for market, code, label in SAMPLES:
        yield "eastmoney", "5m", f"{code}.{market}", "stock_zh_a_hist_min_em", {"symbol": code, "start_date": (end - timedelta(days=7)).strftime("%Y-%m-%d 09:30:00"), "end_date": end.strftime("%Y-%m-%d 15:00:00"), "period": "5", "adjust": ""}
    for function, params, source, code in [
        ("stock_info_sh_name_code", {"symbol": "主板A股"}, "sse", "SH-main"),
        ("stock_info_sh_name_code", {"symbol": "科创板"}, "sse", "SH-star"),
        ("stock_info_sz_name_code", {"symbol": "A股列表"}, "szse", "SZ"),
        ("stock_info_bj_name_code", {}, "bse", "BJ"),
        ("tool_trade_date_hist_sina", {}, "sina", "calendar"),
    ]:
        yield source, "calendar" if code == "calendar" else "symbols", code, function, params


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="执行本次有限网络诊断，不改变后台采集开关")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--http-budget", type=int, default=80)
    args = parser.parse_args()
    if not args.live:
        parser.error("network diagnostics require --live")
    args.output.mkdir(parents=True, exist_ok=True)
    if (args.output / "results.json").exists():
        parser.error("choose a new output directory to preserve existing evidence")
    import akshare as ak
    from akshare.utils import http
    from akshare.utils.context import config
    from app.services.market_history_lock import history_import_lock
    guard = HttpGuard(args.output, args.http_budget)
    config.timeout = 20
    for target, name in [(http, "request"), (http, "curl_request"), (http.Session, "request"), (http.CurlSession, "request")]:
        setattr(target, name, guard.wrap(getattr(target, name)))
    now = datetime.now(TZ)
    end = min(now.replace(tzinfo=None), now.replace(tzinfo=None, hour=15, minute=0, second=0, microsecond=0))
    start = (end - timedelta(days=365)).replace(hour=0)
    control = ROOT / "data/runtime/data_collection_control.json"
    state_before = control.read_text(encoding="utf-8") if control.exists() else None
    report = {"started_at": now.isoformat(), "akshare_version": ak.__version__, "python": sys.version.split()[0], "daily_start": start.isoformat(), "daily_end": end.isoformat(), "sample_scope": SAMPLES, "control_before": state_before, "database_writes": False, "results": []}
    with history_import_lock():
        for source, kind, code, name, params in cases(ak, start, end):
            item = {"source": source, "kind": kind, "code": code, "function": name, "params": params}
            guard.source = source
            first_request = guard.count
            begin = time.monotonic()
            if source in guard.blocked:
                item.update(status="skipped_restricted", reason="earlier restriction on same upstream")
            elif guard.count >= args.http_budget:
                item.update(status="skipped_budget")
            else:
                print(f"START {source} {kind} {code}", flush=True)
                try:
                    frame = getattr(ak, name)(**params)
                    if frame is None:
                        raise ValueError("interface returned None")
                    item.update(analyze(frame, kind, start if kind == "daily" else end - timedelta(days=7), end))
                    item["status"] = "success" if item["usable"] else "invalid_or_empty"
                    filename = f"{len(report['results']):02}_{source}_{kind}_{code.replace('.', '_')}.csv"
                    frame.to_csv(args.output / filename, index=False, encoding="utf-8")
                    item["evidence_file"] = filename
                except ProbeStop as exc:
                    item.update(status="restricted", error=str(exc))
                except Exception as exc:
                    item.update(status="error", error_type=type(exc).__name__, error=str(exc)[:1600])
            item.update(elapsed_seconds=round(time.monotonic() - begin, 3), http_requests=guard.count - first_request)
            report["results"].append(item)
            report["http_requests"] = guard.count
            report["finished_at"] = datetime.now(TZ).isoformat()
            report["control_unchanged"] = (control.read_text(encoding="utf-8") if control.exists() else None) == state_before
            (args.output / "results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            print(f"END {source} {kind} {code}: {item['status']} rows={item.get('rows')} in_window={item.get('in_window_rows')} requests={item['http_requests']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
