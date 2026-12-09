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
    @patch.object(s, "universe", return_value=[{"code": "sh.600000", "name": "Example"}])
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
