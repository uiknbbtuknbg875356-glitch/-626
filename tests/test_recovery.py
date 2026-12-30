import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import screener as s


def response(code="0", msg=""):
    return SimpleNamespace(error_code=code, error_msg=msg)


class RecoveryTest(unittest.TestCase):
    @patch.object(s.time, "sleep")
    @patch.object(s.bs, "logout")
    @patch.object(s.bs, "login", return_value=response())
    def test_retries_same_symbol_after_disconnect(self, login, logout, sleep):
        session = s.MarketSession()
        error = s.BaoStockError(response("10002007", "网络接收错误"))
        answers = [error, ["complete"], ["next"]]

        def request(_code):
            result = answers.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        self.assertEqual(session.call(request, "sh.600000"), ["complete"])
        self.assertEqual(session.call(request, "sh.600001"), ["next"])
        self.assertEqual(login.call_count, 2)
        logout.assert_called_once()
        sleep.assert_called_once_with(1)

    @patch.object(s.time, "sleep")
    @patch.object(s.bs, "logout")
    @patch.object(s.bs, "login", return_value=response())
    def test_aborts_after_four_transport_failures(self, login, logout, sleep):
        def broken():
            raise BrokenPipeError("connection lost")

        with self.assertRaisesRegex(RuntimeError, "重连仍失败"):
            s.MarketSession().call(broken)
        self.assertEqual(login.call_count, 4)
        self.assertEqual(logout.call_count, 4)
        self.assertEqual([x.args[0] for x in sleep.call_args_list], [1, 2, 4])

    def test_cursor_error_after_first_page_is_not_silent(self):
        class Cursor:
            error_code = "0"
            error_msg = ""
            fields = ["code"]
            n = 0

            def next(self):
                self.n += 1
                if self.n == 1:
                    return True
                self.error_code = "10002007"
                return False

            def get_row_data(self):
                return ["sh.600000"]

        with self.assertRaises(s.BaoStockError):
            s.rows(Cursor())

    @patch.object(s, "datetime")
    @patch.object(s.bs, "logout")
    @patch.object(s.bs, "login", return_value=response())
    @patch.object(s, "resolve_universe", return_value=([{"code": "sh.600000", "name": "Example"}], "BaoStock"))
    def test_stale_input_rejected_and_fresh_zero_match_valid(self, universe, login, logout, clock):
        clock.now.return_value = datetime(2026, 12, 9)
        history = [{"date": f"{2020 + i // 12:04}-{i % 12 + 1:02}-28", "close": 10}
                   for i in range(40)]
        with patch.object(s, "monthly_bars", return_value=history):
            with self.assertRaisesRegex(RuntimeError, "2026-11 完整月线覆盖不足"):
                s.scan()
        with patch.object(s, "monthly_bars", return_value=history + [{"date": "2026-11-30", "close": 10}]):
            report = s.scan()
        self.assertEqual(report["last_completed_month"], "2026-11")
        self.assertEqual(report["current_month_data_count"], 1)
        self.assertEqual(report["stocks"], [])

    @unittest.skipUnless(hasattr(s.signal, "setitimer"), "POSIX timer required")
    def test_deadline_interrupts_blocking_sdk(self):
        with self.assertRaises(s.BaoStockTimeout):
            s.with_deadline(s.time.sleep, 1, seconds=0.01)

    def test_january_previous_month(self):
        self.assertEqual(s.last_completed_month(datetime(2027, 1, 1)), "2026-12")

    def test_full_last_page_without_error_is_treated_as_truncated(self):
        class Cursor:
            error_code = "0"
            error_msg = ""
            fields = ["code"]
            per_page_count = 2
            data = [["sh.600000"], ["sh.600004"]]
            n = 0

            def next(self):
                self.n += 1
                return self.n <= 2

            def get_row_data(self):
                return self.data[self.n - 1]

        with self.assertRaisesRegex(s.BaoStockError, "分页中断"):
            s.rows(Cursor())

    def test_normalize_universe_filters_boards_and_st(self):
        rows = [
            {"code": "sh.600000", "name": "浦发银行"},
            {"code": "sz.300001", "name": "特锐德"},
            {"code": "sh.688001", "name": "华兴源创"},
            {"code": "sz.200001", "name": "深B"},
            {"code": "sh.600001", "name": "*ST示例"},
            {"code": "bj.430047", "name": "北交所示例"},
        ]
        got = s.normalize_universe(rows)
        self.assertEqual([x["code"] for x in got], ["sh.600000", "sh.688001", "sz.300001"])

    def test_resolve_universe_falls_back_to_sina_then_cache(self):
        sina_rows = [{"code": f"sh.{600000 + i}", "name": f"股票{i}"} for i in range(s.MIN_UNIVERSE)]
        with patch.object(s, "sina_universe", return_value=sina_rows), \
             patch.object(s, "load_cached_universe", side_effect=AssertionError("cache should not run")):
            session = s.MarketSession()
            with patch.object(session, "call", side_effect=RuntimeError("baostock down")):
                stocklist, source = s.resolve_universe(session)
        self.assertEqual(source, "Sina")
        self.assertEqual(len(stocklist), s.MIN_UNIVERSE)

        cached = [{"code": f"sz.{1 + i:06d}", "name": f"深市{i}"} for i in range(s.MIN_UNIVERSE)]
        with patch.object(s, "sina_universe", side_effect=RuntimeError("sina down")), \
             patch.object(s, "load_cached_universe", return_value=cached):
            stocklist, source = s.resolve_universe(None)
        self.assertEqual(source, "cache")
        self.assertEqual(stocklist[0]["code"], "sz.000001")

    def test_hardened_send_msg_stops_on_closed_socket(self):
        class ClosedSocket:
            def settimeout(self, _value):
                return None

            def sendall(self, _payload):
                return None

            def recv(self, _n):
                return b""

        with patch.object(s.context, "default_socket", ClosedSocket(), create=True):
            self.assertIsNone(s.hardened_send_msg("ping"))

    def test_universe_deadline_covers_paginated_baostock_fetch(self):
        self.assertGreaterEqual(s.UNIVERSE_DEADLINE, 120)
        self.assertGreaterEqual(s.MIN_UNIVERSE, 4000)
