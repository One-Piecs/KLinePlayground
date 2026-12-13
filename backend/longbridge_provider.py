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

NY = ZoneInfo("America/New_York")
PERIODS = {"daily": "1d", "1m": "1m", "5m": "5m"}


def normalize_symbol(value):
    symbol = str(value or "").strip().upper()
    if "." not in symbol:
        symbol += ".US"
    if not re.fullmatch(r"[A-Z][A-Z0-9-]{0,14}\.US", symbol):
        raise ValueError("Longbridge 首版仅支持美股，请输入 SOXL.US、AAPL.US 等完整代码")
    return symbol


class LongbridgeProvider:
    def __init__(self, base_url=None, token=None, opener=None):
        self.base_url = (base_url or os.getenv("KLINE_LB_HUB_URL", "http://127.0.0.1:44130")).rstrip("/")
        self.token = token if token is not None else os.getenv("KLINE_LB_HUB_TOKEN", os.getenv("LB_HUB_API_TOKEN", ""))
        self.opener = opener or urlopen

    def _history(self, symbol, period, start, end):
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
                local = utc.astimezone(NY)
                # Daily bars may be represented as UTC calendar midnight or exchange-local midnight.
                trading_day = (utc.date() if period == "1d" and utc.hour == utc.minute == utc.second == 0
                               else local.date())
                if not start <= trading_day <= end:
                    continue
                if period != "1d":
                    if candle.get("session") != "Intraday" or local.weekday() >= 5 or not (570 <= local.hour * 60 + local.minute < 960):
                        continue
                    if local.second or (local.hour * 60 + local.minute - 570) % int(period[:-1]):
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
        today = today or datetime.now(NY).date()
        if start >= today:
            raise ValueError("请选择已结束的美股历史交易日")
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
