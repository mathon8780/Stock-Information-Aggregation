"""行情适配与准入：输出未复权价格、股/元、北京时间的分钟结束标签。"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

import requests

from app.database import SessionLocal
from app.models import CollectionState
from app.services.collection_control import collection_controls, require_data_collection, require_task_collection
from app.services.market_request_guard import RequestThrottle, SourceBlockedError


CHINA = timezone(timedelta(hours=8))
CAPABILITIES = {"sina": ["index_quote", "index_1m", "stock_1m", "stock_daily", "calendar", "market_snapshot"], "tencent": ["index_quote"], "eastmoney": []}
_guards = {name: RequestThrottle(interval=5, jitter=3) for name in CAPABILITIES}


def market_symbol(code: str) -> str:
    number, market = code.split(".")
    if market not in {"SH", "SZ", "BJ"} or not re.fullmatch(r"\d{6}", number):
        raise ValueError("无效证券代码")
    return market.lower() + number


def local_time(value: Any) -> datetime:
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.replace(tzinfo=CHINA) if dt.tzinfo is None else dt.astimezone(CHINA)


def latest_market_time(now: datetime) -> datetime:
    """盘后和午休时，以最近的交易时段结束时间判断行情是否陈旧。"""
    if now.time() >= time(15):
        return now.replace(hour=15, minute=0, second=0, microsecond=0)
    if time(11, 30) <= now.time() < time(13):
        return now.replace(hour=11, minute=30, second=0, microsecond=0)
    return now


def number(value: Any, optional: bool = False) -> Decimal | None:
    if optional and value in (None, "", "-", "None"):
        return None
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("行情包含非有限数值")
    return result


def validate_bar(item: dict[str, Any]) -> dict[str, Any]:
    for key in ("open", "high", "low", "close"):
        item[key] = number(item[key])
    if min(item[k] for k in ("open", "high", "low", "close")) <= 0:
        raise ValueError("无效价格或尚未开盘")
    if not item["low"] <= min(item["open"], item["close"]) <= max(item["open"], item["close"]) <= item["high"]:
        raise ValueError("OHLC 高低关系异常")
    for key in ("volume", "amount"):
        item[key] = number(item.get(key), optional=True)
        if item[key] is not None and item[key] < 0:
            raise ValueError("成交量额不能为负数")
    if item["volume"] is not None and item["volume"] != item["volume"].to_integral_value():
        raise ValueError("股单位成交量必须是整数")
    return item


def _get(source: str, url: str, **kwargs: Any):
    require_data_collection()
    if not collection_controls()[source]:
        raise RuntimeError(f"{source} 渠道已关闭")
    # 冷却状态持久化，进程重启不能绕过渠道限制。
    with SessionLocal() as db:
        state = db.get(CollectionState, "source:" + source)
        until = (state.summary or {}).get("cooldown_until") if state else None
        if until and local_time(until) > datetime.now(CHINA):
            raise SourceBlockedError("渠道处于冷却期", (local_time(until) - datetime.now(CHINA)).total_seconds())
    try:
        with requests.Session() as session:
            def checked_get(*args, **request_kwargs):
                require_data_collection()
                if not collection_controls()[source]:
                    raise RuntimeError(f"{source} 渠道已关闭")
                return session.get(*args, **request_kwargs)
            response = _guards[source].call(
                checked_get, url, timeout=15,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}, **kwargs,
            )
            response.raise_for_status()
        require_data_collection()
        if not collection_controls()[source]:
            raise RuntimeError(f"{source} 渠道已关闭，丢弃在途结果")
        with SessionLocal() as db:
            state = db.get(CollectionState, "source:" + source) or CollectionState(task="source:" + source)
            state.status = "success"
            state.last_success_at = datetime.now(timezone.utc)
            state.finished_at = state.last_success_at
            state.error_message = None
            state.summary = {"cooldown_until": None, "request_count": _guards[source].requests, "consecutive_failures": 0}
            db.add(state)
            db.commit()
        return response
    except Exception as exc:
        with SessionLocal() as db:
            state = db.get(CollectionState, "source:" + source) or CollectionState(task="source:" + source)
            failures = (state.summary or {}).get("consecutive_failures", 0) + 1
            wait = exc.retry_after_seconds if isinstance(exc, SourceBlockedError) else min(1800, 300 * (failures - 2)) if failures >= 3 else 0
            state.status = "cooldown" if wait else "failed"
            state.finished_at = datetime.now(timezone.utc)
            state.error_message = str(exc)
            state.summary = {"cooldown_until": (datetime.now(timezone.utc) + timedelta(seconds=wait)).isoformat() if wait else None,
                             "request_count": _guards[source].requests, "consecutive_failures": failures}
            db.add(state)
            db.commit()
        raise


def parse_sina_quotes(text: str) -> dict[str, dict[str, Any]]:
    result = {}
    for symbol, body in re.findall(r'hq_str_([a-z]{2}\d{6})="([^"]*)"', text):
        v = body.split(",")
        if len(v) < 32 or not v[0]:
            continue
        code = symbol[2:] + "." + symbol[:2].upper()
        try:
            result[code] = validate_bar({"code": code, "name": v[0], "open": v[1], "close": v[3], "high": v[4], "low": v[5],
                "volume": v[8], "amount": v[9], "previous_close": number(v[2]),
                "source_time": local_time(v[30] + " " + v[31]), "source": "sina"})
        except (ValueError, ArithmeticError):
            continue
    return result


def parse_tencent_quotes(text: str) -> dict[str, dict[str, Any]]:
    result = {}
    for symbol, body in re.findall(r'v_([a-z]{2}\d{6})="([^"]*)"', text):
        v = body.split("~")
        if len(v) < 38:
            continue
        code = symbol[2:] + "." + symbol[:2].upper()
        try:
            stamp = datetime.strptime(v[30], "%Y%m%d%H%M%S").replace(tzinfo=CHINA)
            result[code] = validate_bar({"code": code, "name": v[1], "open": v[5], "close": v[3], "high": v[33], "low": v[34],
                "volume": number(v[36]) * 100, "amount": number(v[37]) * 10000,
                "previous_close": number(v[4]), "source_time": stamp, "source": "tencent"})
        except (ValueError, ArithmeticError):
            continue
    return result


def parse_sina_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    """列表行情成交量为股、市值为万元；ticktime只有时分秒，不伪造来源日期。"""
    symbol = str(row.get("symbol", "")).lower()
    if not re.fullmatch(r"(?:sh6\d{5}|sz[03]\d{5}|bj[489]\d{5})", symbol):
        raise ValueError("非沪深京A股代码")
    name = str(row.get("name") or "").strip()
    if not name:
        raise ValueError("缺少股票名称")
    previous = number(row.get("settlement"), optional=True)
    item = {"code": symbol[2:] + "." + symbol[:2].upper(), "name": name,
            "market": symbol[:2].upper(), "security_type": "stock", "source": "sina",
            "open": row.get("open"), "high": row.get("high"), "low": row.get("low"),
            "close": row.get("trade"), "volume": row.get("volume"), "amount": row.get("amount")}
    volume = number(item["volume"], optional=True)
    # 停牌/当日无成交可以没有OHLC，保留有效最新价或昨收，不制造一根K线。
    no_trade = volume == 0 and all(number(item[k], optional=True) in (None, 0) for k in ("open", "high", "low"))
    if no_trade:
        close = number(item["close"], optional=True)
        item["close"] = close if close and close > 0 else previous
        checked = validate_bar({**item, "open": item["close"], "high": item["close"], "low": item["close"]})
        item.update(checked)
        item.update(open=None, high=None, low=None)
    else:
        validate_bar(item)
    item["no_trade"] = no_trade
    item["previous_close"] = previous
    item["change_amount"] = item["close"] - previous if previous and previous > 0 else None
    item["change_pct"] = (item["close"] / previous - 1) * 100 if previous and previous > 0 else None
    item["amplitude"] = (item["high"] - item["low"]) / previous * 100 if previous and previous > 0 and not no_trade else None
    for output, key, multiplier in (("turnover_rate", "turnoverratio", 1), ("pe", "per", 1),
                                     ("pb", "pb", 1), ("total_mv", "mktcap", 10000), ("circ_mv", "nmc", 10000)):
        value = number(row.get(key), optional=True)
        item[output] = value * multiplier if value is not None else None
    clock = str(row.get("ticktime") or "")
    if clock and not re.fullmatch(r"\d{2}:\d{2}:\d{2}", clock):
        raise ValueError("行情时间格式异常")
    if clock:
        time.fromisoformat(clock)
    item["source_clock"] = clock or None
    return item


class MarketSourceHub:
    def full_market_pages(self):
        """分页获取一轮沪深京A股快照；页数和请求数有界，任何限流立即退出。"""
        require_task_collection("closing_snapshot")
        base = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center."
        def stock_count():
            response = _get("sina", base + "getHQNodeStockCount", params={"node": "hs_a"})
            count = int(response.json())
            if not 1 <= count <= 12000:
                raise ValueError("全市场股票数量异常")
            return count
        expected = stock_count()
        pages = (expected + 79) // 80
        seen = set()
        raw_count = 0
        for page in range(1, pages + 1):
            require_task_collection("closing_snapshot")
            response = _get("sina", base + "getHQNodeData", params={"page": str(page), "num": "80",
                "sort": "symbol", "asc": "1", "node": "hs_a", "symbol": "", "_s_r_a": "page"})
            require_task_collection("closing_snapshot")
            data = response.json()
            if not isinstance(data, list) or not data or len(data) > 80:
                raise ValueError(f"全市场第{page}页响应异常")
            rows, rejected = [], []
            collected_at = datetime.now(timezone.utc)
            for raw in data:
                if not isinstance(raw, dict):
                    raise ValueError("全市场行情记录格式异常")
                symbol = raw.get("symbol")
                if not symbol or symbol in seen:
                    raise ValueError("全市场分页存在缺失或重复代码")
                seen.add(symbol)
                raw_count += 1
                try:
                    rows.append({**parse_sina_snapshot(raw), "collected_at": collected_at})
                except (ValueError, ArithmeticError, TypeError) as exc:
                    rejected.append({"code": str(symbol), "error": str(exc)})
            yield {"rows": rows, "rejected": rejected, "expected": expected, "page": page, "pages": pages}
        require_task_collection("closing_snapshot")
        if raw_count != expected or stock_count() != expected:
            raise ValueError("全市场分页数量发生变化或覆盖不完整，整轮不入库")

    def quotes(self, codes: list[str], now: datetime, allow_closed: bool = False) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        errors = []
        for source in ("sina", "tencent"):
            missing = [code for code in codes if code not in result]
            if not missing or not collection_controls()[source]:
                continue
            try:
                symbols = ",".join(market_symbol(code) for code in missing)
                response = _get(source, ("https://hq.sinajs.cn/list=" if source == "sina" else "https://qt.gtimg.cn/q=") + symbols)
                rows = (parse_sina_quotes if source == "sina" else parse_tencent_quotes)(response.content.decode("gb18030", errors="replace"))
                for code, row in rows.items():
                    if code not in missing:
                        continue
                    stamp = row["source_time"]
                    if stamp.date() != now.date() or stamp > now + timedelta(seconds=30):
                        continue
                    reference = latest_market_time(now) if allow_closed else now
                    if (reference - stamp).total_seconds() > 180:
                        continue
                    result[code] = row
            except Exception as exc:
                errors.append(f"{source}: {exc}")
        if not result:
            raise RuntimeError("; ".join(errors) or "没有可用的当日行情渠道")
        return result

    def minutes(self, code: str, limit: int = 5) -> list[dict[str, Any]]:
        # 新浪支持限制返回根数；返回中可能包含更早的 K 线，入库前仍须按订阅过滤。
        return [
            validate_bar({**row, "code": code, "source": "sina", "bar_time": local_time(row["day"])})
            for row in self._sina_klines(code, "1", max(2, min(limit, 240)))
        ]

    def daily(self, code: str, limit: int) -> list[dict[str, Any]]:
        require_task_collection("watchlist")
        return [
            validate_bar({**row, "trade_date": date.fromisoformat(row["day"])})
            for row in self._sina_klines(code, "240", max(2, min(limit, 500)))
        ]

    @staticmethod
    def _sina_klines(code: str, scale: str, limit: int) -> list[dict[str, Any]]:
        response = _get("sina", "https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData",
                        params={"symbol": market_symbol(code), "scale": scale, "ma": "no", "datalen": str(limit)})
        match = re.search(r"\((\s*\[.*\]\s*)\)\s*;?", response.text, re.S)
        if not match:
            raise ValueError("K 线响应格式异常")
        return json.loads(match.group(1))

    def calendar(self) -> list:
        import py_mini_racer
        from akshare.stock.cons import hk_js_decode
        response = _get("sina", "https://finance.sina.com.cn/realstock/company/klc_td_sh.txt")
        encoded = response.text.split("=", 1)[1].split(";", 1)[0].strip().strip('"')
        with py_mini_racer.MiniRacer() as runtime:
            runtime.eval(hk_js_decode)
            return sorted({local_time(value).date() for value in runtime.call("d", encoded)})
