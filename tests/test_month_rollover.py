"""Check that the new year rolls the confirmed monthly series forward once."""
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import screener


class CompletedMonthTest(unittest.TestCase):
    def test_december_enters_only_in_january(self):
        records = [
            {"date": "2026-11-30", "close": "10"},
            {"date": "2026-12-31", "close": "11"},
            {"date": "2027-01-04", "close": "12"},
        ]
        shanghai = ZoneInfo("Asia/Shanghai")
        cases = [
            (datetime(2026, 12, 31, 23, 59, tzinfo=shanghai), ["2026-11-30"]),
            (datetime(2027, 1, 1, tzinfo=shanghai), ["2026-11-30", "2026-12-31"]),
            (datetime(2027, 1, 4, tzinfo=shanghai), ["2026-11-30", "2026-12-31"]),
        ]
        with patch.object(screener.bs, "query_history_k_data_plus"), \
                patch.object(screener, "rows", return_value=records):
            for now, expected in cases:
                with self.subTest(now=now):
                    bars = screener.monthly_bars("sh.600000", now)
                    self.assertEqual([bar["date"] for bar in bars], expected)
                    self.assertEqual(bars[-1]["date"][:7], screener.last_completed_month(now))
