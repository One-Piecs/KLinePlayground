"""Read-only historical data from Longbridge Hub; no brokerage credentials in UI."""
import json
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import pandas as pd

MARKET_ZONES = {"US": ZoneInfo("America/New_York"), "HK": ZoneInfo("Asia/Hong_Kong"), "CN": ZoneInfo("Asia/Shanghai")}
REGULAR_SESSIONS = {"US": ((570, 960),), "HK": ((570, 720), (780, 960)), "CN": ((570, 690), (780, 900))}
PERIODS = {"daily": "1d", "1m": "1m", "5m": "5m"}


def normalize_symbol(value):
    symbol = str(value or "").strip().upper()
    if not symbol.endswith((".US", ".HK", ".SH", ".SZ")):
        if re.fullmatch(r"[0-9]{1,5}", symbol):
            symbol += ".HK"
        elif re.fullmatch(r"[0-9]{6}", symbol):
            if symbol.startswith(("60", "68")):
                symbol += ".SH"
            elif symbol.startswith(("00", "30")):
                symbol += ".SZ"
            else:
                raise ValueError("无法自动识别 A 股交易所，请输入完整 .SH 或 .SZ 代码")
        elif re.fullmatch(r"[A-Z][A-Z0-9._-]{0,24}", symbol) and "." not in symbol:
            symbol += ".US"
    code, _, suffix = symbol.rpartition(".")
    if suffix == "HK" and re.fullmatch(r"[0-9]{1,5}", code) and int(code) > 0:
        return str(int(code)) + ".HK"
    if suffix in ("SH", "SZ") and re.fullmatch(r"[0-9]{6}", code):
        return symbol
    if suffix == "US" and re.fullmatch(r"[A-Z][A-Z0-9._-]{0,24}", code):
        return symbol
    raise ValueError("请输入有效股票代码，如 SOXL.US、600519.SH、000001.SZ、700.HK")


def market_of(symbol):
    suffix = normalize_symbol(symbol).rsplit(".", 1)[1]
    return "CN" if suffix in ("SH", "SZ") else suffix


class LongbridgeProvider:
    def __init__(self, base_url=None, token=None, opener=None):
        self.base_url = (base_url or os.getenv("KLINE_LB_HUB_URL", "http://127.0.0.1:44130")).rstrip("/")
        self.token = token if token is not None else os.getenv("KLINE_LB_HUB_TOKEN", os.getenv("LB_HUB_API_TOKEN", ""))
        self.opener = opener or urlopen

    def static_info(self, symbol):
        """HK board lot size must come from security metadata, not a fixed assumption."""
        symbol = normalize_symbol(symbol)
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        try:
            url = self.base_url + "/v1/static?" + urlencode({"symbols": symbol})
            with self.opener(Request(url, headers=headers), timeout=20) as response:
                payload = json.load(response)
            item = next(x for x in payload["items"] if x["symbol"] == symbol)
            lot = item["lotSize"]
            if type(lot) is not int or lot <= 0 or item.get("market") != "HK" or item.get("currency") != "HKD":
                raise ValueError()
            return {"lot_size": lot, "name": item.get("nameCn") or item.get("nameHk") or symbol}
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, KeyError, TypeError, StopIteration, AttributeError):
            raise ValueError("无法获得港股每手股数或港币标的信息，拒绝使用错误的交易单位") from None

    def _history(self, symbol, period, start, end):
        market = market_of(symbol)
        zone = MARKET_ZONES[market]
        query = urlencode(dict(symbol=symbol, period=period, adjust="none", session="intraday",
                               mode="date", start=start.isoformat(), end=end.isoformat(),
                               count=1000, contract="strict-v1"))
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        try:
            with self.opener(Request(self.base_url + "/v1/kline/history?" + query, headers=headers), timeout=20) as response:
                payload = json.load(response)
        except HTTPError as exc:
            raise ValueError(f"Longbridge Hub 历史行情请求失败 (HTTP {exc.code})；检查权限、历史配额及 strict-v1 契约") from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise ValueError("无法读取 Longbridge Hub，请检查服务地址、连接和响应格式") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("candles"), list):
            raise ValueError("Longbridge Hub 返回无效历史行情")
        if payload.get("symbol") != symbol or payload.get("period") != period or payload.get("adjust") != "none" or payload.get("session") != "intraday" or payload.get("contract") != "strict-v1":
            raise ValueError("Longbridge Hub 响应与请求契约不一致")
        metadata = payload.get("metadata") or {}
        if metadata.get("atCap") or len(payload["candles"]) >= 1000:
            raise ValueError("Longbridge 历史数据达到单页上限，拒绝静默截断")
        rows = {}
        for candle in payload["candles"]:
            try:
                ts = candle["time"]
                if isinstance(ts, bool) or not isinstance(ts, int):
                    raise ValueError()
                utc = datetime.fromtimestamp(ts, timezone.utc)
                local = utc.astimezone(zone)
                # Daily bars may be represented as UTC calendar midnight or exchange-local midnight.
                trading_day = (utc.date() if period == "1d" and utc.hour == utc.minute == utc.second == 0
                               else local.date())
                if not start <= trading_day <= end:
                    continue
                if period != "1d":
                    minute = local.hour * 60 + local.minute
                    window = next((begin for begin, end_minute in REGULAR_SESSIONS[market] if begin <= minute < end_minute), None)
                    if candle.get("session") != "Intraday" or local.weekday() >= 5 or window is None:
                        continue
                    if local.second or (minute - window) % int(period[:-1]):
                        raise ValueError()
                    stamp = pd.Timestamp(utc.replace(tzinfo=None))
                else:
                    stamp = pd.Timestamp(trading_day)
                if candle.get("quality") == "PROVISIONAL":
                    raise ValueError()
                o, h, l, c, v = (float(candle[k]) for k in ("open", "high", "low", "close", "volume"))
                if not all(math.isfinite(x) for x in (o, h, l, c, v)) or min(o,h,l,c) <= 0 or v < 0 or l > min(o,c) or h < max(o,c):
                    raise ValueError()
                row = dict(date=stamp, open=o, high=h, low=l, close=c, volume=v)
                if stamp in rows and rows[stamp] != row:
                    raise ValueError()
                rows[stamp] = row
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                raise ValueError("Longbridge 历史行情包含非法或冲突的 K 线") from None
        return sorted(rows.values(), key=lambda row: row["date"])

    def load(self, symbol, interval, start_date, today=None):
        symbol = normalize_symbol(symbol)
        if interval not in PERIODS:
            raise ValueError("Longbridge 支持日K、1分钟、5分钟训练")
        try:
            start = date.fromisoformat(str(start_date))
        except ValueError:
            raise ValueError("请输入 YYYY-MM-DD 格式的起始日期") from None
        today = today or datetime.now(MARKET_ZONES[market_of(symbol)]).date()
        if start >= today:
            raise ValueError("请选择已结束的当地历史交易日")
        period = PERIODS[interval]
        if interval == "daily":
            # A bounded date request, comfortably below the upstream 1000-bar cap.
            rows = self._history(symbol, period, start - timedelta(days=180),
                                 min(today - timedelta(days=1), start + timedelta(days=365)))
        else:
            # Replay exactly one completed regular session; fetch prior bars for indicator warmup.
            rows = self._history(symbol, period, start, start)
            if not rows:
                raise ValueError("所选日期无可用常规盘分钟行情（休市、权限或数据缺失）")
            warmup = []
            for offset in range(1, 8):
                prior = start - timedelta(days=offset)
                if prior.weekday() >= 5:
                    continue
                warmup = self._history(symbol, period, prior, prior) + warmup
                if len(warmup) >= 80:
                    break
            rows = warmup[-80:] + rows
        if not rows or not any(row["date"] >= pd.Timestamp(start) for row in rows):
            raise ValueError("所选日期及之后没有可用历史行情")
        return pd.DataFrame(rows).sort_values("date").reset_index(drop=True)
