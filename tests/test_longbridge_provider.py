import io
import json
import os
import sys
import unittest
from datetime import date, datetime, timezone
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from backend.longbridge_provider import LongbridgeProvider, normalize_symbol


class ProviderTests(unittest.TestCase):
    def test_symbols(self):
        self.assertEqual(normalize_symbol("soxl"), "SOXL.US")
        self.assertEqual(normalize_symbol("00700.HK"), "700.HK")
        self.assertEqual(normalize_symbol("600519"), "600519.SH")
        self.assertEqual(normalize_symbol("000001"), "000001.SZ")
        self.assertEqual(normalize_symbol("700"), "700.HK")
        for bad in ("00000.HK", "../a", "830001", "AAPL/US"):
            with self.assertRaises(ValueError):
                normalize_symbol(bad)

    def test_minute_history_no_current_day_and_no_future(self):
        queries = []
        def opener(req, timeout):
            q = {k:v[0] for k,v in parse_qs(urlsplit(req.full_url).query).items()}
            queries.append(q)
            self.assertEqual(req.get_header("Authorization"), "Bearer token")
            day = date.fromisoformat(q["start"])
            # EST regular session opening
            ts = int(datetime(day.year,day.month,day.day,14,30,tzinfo=timezone.utc).timestamp())
            rows = [dict(time=ts+i*60,open=10,high=11,low=9,close=10,volume=100,session="Intraday") for i in range(100)]
            return io.BytesIO(json.dumps(dict(symbol=q["symbol"],period=q["period"],adjust="none",session="intraday",contract="strict-v1",candles=rows)).encode())
        provider = LongbridgeProvider(token="token", opener=opener)
        frame = provider.load("SOXL.US","1m","2026-12-08",today=date(2026,12,9))
        self.assertEqual(len(frame),180)
        self.assertEqual(str(frame.iloc[-1].date), "2026-12-08 16:09:00")
        self.assertEqual(len(queries),2)
        self.assertTrue(all(q["contract"]=="strict-v1" for q in queries))
        with self.assertRaises(ValueError):
            provider.load("SOXL","1m","2026-12-09",today=date(2026,12,9))

    def test_asian_sessions_and_hk_lot(self):
        def opener(req, timeout):
            q = {k:v[0] for k,v in parse_qs(urlsplit(req.full_url).query).items()}
            if urlsplit(req.full_url).path == "/v1/static":
                return io.BytesIO(json.dumps({"items":[{"symbol":"700.HK","market":"HK","currency":"HKD","lotSize":100,"nameCn":"Tencent"}]}).encode())
            day = date.fromisoformat(q["start"])
            # 09:30, 11:29, 11:30, 12:00, 13:00, 15:00, 15:59 local
            minutes = [90,209,210,240,300,420,479]
            bars = [dict(time=int(datetime(day.year,day.month,day.day,m//60,m%60,tzinfo=timezone.utc).timestamp()),open=10,high=11,low=9,close=10,volume=100,session="Intraday") for m in minutes]
            return io.BytesIO(json.dumps(dict(symbol=q["symbol"],period=q["period"],adjust="none",session="intraday",contract="strict-v1",candles=bars)).encode())
        provider = LongbridgeProvider(opener=opener)
        d = date(2026,12,8)
        self.assertEqual(len(provider._history("600519.SH","1m",d,d)),3)
        self.assertEqual(len(provider._history("700.HK","1m",d,d)),6)
        self.assertEqual(provider.static_info("00700.HK")["lot_size"],100)

    def test_cap_is_rejected(self):
        def opener(req, timeout):
            return io.BytesIO(json.dumps(dict(symbol="SOXL.US",period="1d",adjust="none",session="intraday",contract="strict-v1",metadata={"atCap":True},candles=[])).encode())
        with self.assertRaisesRegex(ValueError,"上限"):
            LongbridgeProvider(opener=opener).load("SOXL","daily","2026-12-01",today=date(2026,12,9))

if __name__ == "__main__":
    unittest.main()
