import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

import failure_alert
import fee
from failure_alert import notify_outcome

NOW = dt.datetime(2026, 12, 16, 2, 0, 0, tzinfo=failure_alert.TAIPEI)
SECRET_LOG_LINES = (
    "PAYMENT_FAILURE stage=payfee exc=TimeoutException url=https://point.ruten.com.tw/account/fee.php\n"
    "Cookie: login=SECRETCOOKIE\n"
)


class SanitizerTests(unittest.TestCase):
    def test_url_query_and_fragment_stripped(self):
        out = fee.sanitize_text("at https://a.example.com/p/x?token=ABC&id=9#frag done")
        self.assertIn("https://a.example.com/p/x", out)
        self.assertNotIn("ABC", out)
        self.assertNotIn("frag", out)

    def test_secrets_redacted(self):
        text = (
            "Authorization: Bearer abc.def.ghi\n"
            "Cookie: login=SECRETCOOKIE; sid=zzz\n"
            "access_token=TOKENVALUE session_id: SESS1\n"
            "card 4311 9500 1234 5678 and 431195001234567\n"
            "otp is 123456 code=654321 驗證碼：998877"
        )
        out = fee.sanitize_text(text)
        for forbidden in ("abc.def.ghi", "SECRETCOOKIE", "zzz", "TOKENVALUE", "SESS1", "5678",
                          "431195001234567", "123456", "654321", "998877"):
            self.assertNotIn(forbidden, out)

    def test_hardened_synthetic_cases(self):
        cases = {
            "https://user:pw@h.example:8443/a?x=1#f": "pw",
            "see (https://h.example/a)b?token=LEAK) end": "LEAK",
            "{'cookie': 'COOKIEVAL', \"token\": \"TOKENVAL\"}": "VAL",
            "Authorization: Basic dXNlcjpwYXNz": "dXNlcjpwYXNz",
            "received OTP value: 123456": "123456",
            "驗證碼 is 112233": "112233",
        }
        for text, leaked in cases.items():
            out = fee.sanitize_text(text)
            self.assertNotIn(leaked, out, text)

    def test_message_capped_and_userinfo_dropped(self):
        self.assertLessEqual(len(fee.sanitize_text("x" * 1000)), 200)
        self.assertEqual(fee.sanitize_url("https://u:p@h.example:8/a/b?q#f"), "https://h.example/a/b")
        self.assertEqual(fee.sanitize_url("ftp://h.example/a"), "unknown")

    def test_sanitize_url_falls_back(self):
        self.assertEqual(fee.sanitize_url(None), "unknown")
        self.assertEqual(fee.sanitize_url("about:blank"), "unknown")
        self.assertEqual(fee.sanitize_url("https://h.example/a?x=1"), "https://h.example/a")


class PaymentFailureLineTests(unittest.TestCase):
    def test_failure_line_and_sanitized_traceback(self):
        class Driver:
            current_url = "https://point.ruten.com.tw/account/fee.php?token=SECRET#x"

        stub = type("Stub", (), {"stage": "payfee", "driver": Driver()})()
        try:
            raise ValueError("boom token=SECRET")
        except ValueError as exc:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                fee._report_payment_failure(stub, exc)
        text = err.getvalue()
        self.assertIn(
            "PAYMENT_FAILURE stage=payfee exc=ValueError url=https://point.ruten.com.tw/account/fee.php\n", text
        )
        self.assertNotIn("SECRET", text)
        self.assertNotIn("boom", text)
        self.assertIn("test_failure_alert.py", text)
        self.assertNotIn("raise ValueError", text)

    def test_url_lookup_failure_does_not_raise(self):
        class Driver:
            @property
            def current_url(self):
                raise RuntimeError("dead")

        stub = type("Stub", (), {"stage": "restore_session", "driver": Driver()})()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            fee._report_payment_failure(stub, KeyError("k"))
        self.assertIn("stage=restore_session exc=KeyError url=unknown", err.getvalue())

    def test_run_prints_failure_without_browser(self):
        err = io.StringIO()
        with unittest.mock.patch.object(fee, "Ruten", side_effect=RuntimeError("no chrome")), \
                contextlib.redirect_stderr(err):
            self.assertEqual(fee.run(), 1)
        text = err.getvalue()
        self.assertIn("[ERROR]", text)
        self.assertIn("PAYMENT_FAILURE stage=browser_start exc=RuntimeError url=unknown", text)

    def _run_capturing(self, ruten):
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch.object(fee, "Ruten", return_value=ruten), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(fee.run(), 1)
        return out.getvalue() + err.getvalue()

    def test_run_output_has_no_exception_message_or_unknown_url_path(self):
        ruten = unittest.mock.Mock(stage="complete_3ds", keep_browser_on_error=False)
        ruten.driver.current_url = "https://acs.example/callback/PATHTOKEN?x=1"
        ruten.main.side_effect = RuntimeError(
            "Gateway response contained verification value 482931 at https://acs.example/callback/PATHTOKEN"
        )
        text = self._run_capturing(ruten)
        self.assertIn("PAYMENT_FAILURE stage=complete_3ds exc=RuntimeError url=https://acs.example\n", text)
        self.assertIn("[ERROR]", text)
        for forbidden in ("482931", "PATHTOKEN", "/callback", "Gateway"):
            self.assertNotIn(forbidden, text)

    def test_known_route_path_is_kept(self):
        self.assertEqual(fee._diagnostic_url(fee.FEE_CENTER_URL + "?t=1"), fee.FEE_CENTER_URL)
        self.assertEqual(fee._diagnostic_url("about:blank"), "unknown")

    def test_payfee_timeout_is_locatable(self):
        ruten = fee.Ruten.__new__(fee.Ruten)
        ruten.keep_browser_on_error = False
        ruten.config_path = ruten.cookies_path = "unused"
        ruten.driver = unittest.mock.Mock(current_url=fee.FEE_CENTER_URL)
        ruten.driver.find_elements.return_value = []
        ruten._read_accumulated_fee = lambda: 20
        with unittest.mock.patch.multiple(
            fee.Ruten, _restore_session_from_cookies=unittest.mock.DEFAULT,
            _cookie_login_snapshot=unittest.mock.DEFAULT, go_to_fee_center=unittest.mock.DEFAULT,
            _click=unittest.mock.Mock(side_effect=fee.TimeoutException()),
        ):
            text = self._run_capturing(ruten)
        self.assertIn("PAYMENT_FAILURE stage=payfee exc=TimeoutException", text)
        self.assertRegex(text, r'fee\.py(:|", line )\d+,? in payfee')

    def _failure_stub(self, stage, button):
        class Driver:
            current_url = fee.FEE_CENTER_URL
            shots = []

            def find_elements(self, by, value):
                return [button] if button else []

            def save_screenshot(self, path):
                self.full_page_shots.append(path)

            def find_element(self, by, value):
                if self.summary_missing or value != "fee_content":
                    raise fee.NoSuchElementException()
                return type("E", (), {"screenshot": lambda e, path: self.shots.append(path)})()

        driver = Driver()
        driver.shots = []
        driver.full_page_shots = []
        driver.summary_missing = False
        stub = type("Stub", (), {"stage": stage, "driver": driver,
                                 "fee_state": {"login": True, "fee": "20"}})()
        return stub, driver

    def test_fee_stage_failure_has_diag_line_and_screenshot_without_secrets(self):
        button = type("B", (), {"is_displayed": lambda s: False, "is_enabled": lambda s: True})()
        stub, driver = self._failure_stub("payfee", button)
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, \
                unittest.mock.patch.dict("os.environ", {"RUTEN_DIAG_DIR": temp}), \
                contextlib.redirect_stderr(err):
            fee._report_payment_failure(stub, fee.TimeoutException())
        text = err.getvalue()
        self.assertIn(
            "PAYMENT_DIAG fee=20 login=True button_present=True "
            "button_displayed=False button_enabled=True", text)
        self.assertEqual(len(driver.shots), 1)
        self.assertTrue(driver.shots[0].startswith(temp) and driver.shots[0].endswith(".png"))
        self.assertEqual(driver.full_page_shots, [])
        for forbidden in ("cookie", "card", "otp"):
            self.assertNotIn(forbidden, text.split("PAYMENT_DIAG", 1)[1].lower())

    def test_screenshot_skipped_when_redirected_to_login_page(self):
        stub, driver = self._failure_stub("payfee", None)
        driver.current_url = "https://member.ruten.com.tw/user/login.htm?x=1"
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, \
                unittest.mock.patch.dict("os.environ", {"RUTEN_DIAG_DIR": temp}), \
                contextlib.redirect_stderr(err):
            fee._report_payment_failure(stub, RuntimeError("x"))
        self.assertEqual(driver.shots, [])
        self.assertIn("PAYMENT_DIAG", err.getvalue())

    def test_screenshot_skipped_for_wrong_origin_port_path_or_missing_summary(self):
        for url in (
            "https://point.ruten.com.tw:444/account/fee.php",
            "http://point.ruten.com.tw/account/fee.php",
            "https://point.ruten.com.tw.evil.example/account/fee.php",
            "https://point.ruten.com.tw/account/fee.php/other",
        ):
            with self.subTest(url=url):
                stub, driver = self._failure_stub("payfee", None)
                driver.current_url = url
                with tempfile.TemporaryDirectory() as temp, \
                        unittest.mock.patch.dict("os.environ", {"RUTEN_DIAG_DIR": temp}), \
                        contextlib.redirect_stderr(io.StringIO()):
                    fee._report_payment_failure(stub, RuntimeError("x"))
                self.assertEqual(driver.shots + driver.full_page_shots, [])
        stub, driver = self._failure_stub("payfee", None)
        driver.summary_missing = True
        with tempfile.TemporaryDirectory() as temp, \
                unittest.mock.patch.dict("os.environ", {"RUTEN_DIAG_DIR": temp}), \
                contextlib.redirect_stderr(io.StringIO()):
            fee._report_payment_failure(stub, RuntimeError("x"))
        self.assertEqual(driver.shots + driver.full_page_shots, [])

    def test_screenshot_allows_default_port_and_query(self):
        stub, driver = self._failure_stub("payfee", None)
        driver.current_url = fee.FEE_CENTER_URL.replace(".tw/", ".tw:443/") + "?a=1#f"
        with tempfile.TemporaryDirectory() as temp, \
                unittest.mock.patch.dict("os.environ", {"RUTEN_DIAG_DIR": temp}), \
                contextlib.redirect_stderr(io.StringIO()):
            fee._report_payment_failure(stub, RuntimeError("x"))
        self.assertEqual(len(driver.shots), 1)
        self.assertEqual(driver.full_page_shots, [])

    def test_payment_form_stage_failure_has_no_diag_or_screenshot(self):
        for stage in ("payment_form", "otp_relay", "complete_3ds"):
            with self.subTest(stage=stage):
                stub, driver = self._failure_stub(stage, None)
                err = io.StringIO()
                with tempfile.TemporaryDirectory() as temp, \
                        unittest.mock.patch.dict("os.environ", {"RUTEN_DIAG_DIR": temp}), \
                        contextlib.redirect_stderr(err):
                    fee._report_payment_failure(stub, RuntimeError("x"))
                self.assertNotIn("PAYMENT_DIAG", err.getvalue())
                self.assertEqual(driver.shots, [])

    def test_screenshot_skipped_without_diag_dir_and_errors_swallowed(self):
        stub, driver = self._failure_stub("payfee", None)
        err = io.StringIO()
        with unittest.mock.patch.dict("os.environ", {}, clear=False) as env, \
                contextlib.redirect_stderr(err):
            env.pop("RUTEN_DIAG_DIR", None)
            fee._report_payment_failure(stub, RuntimeError("x"))
        self.assertEqual(driver.shots, [])
        self.assertIn("PAYMENT_DIAG fee=20 login=True button_present=False", err.getvalue())
        driver.find_element = lambda by, value: type(
            "E", (), {"screenshot": lambda e, path: (_ for _ in ()).throw(OSError())})()
        with tempfile.TemporaryDirectory() as temp, \
                unittest.mock.patch.dict("os.environ", {"RUTEN_DIAG_DIR": temp}), \
                contextlib.redirect_stderr(io.StringIO()):
            fee._report_payment_failure(stub, RuntimeError("x"))

    def test_runtime_line_never_raises(self):
        self.assertTrue(fee._runtime_info_line(None).endswith("chrome=unknown"))
        self.assertIn("chrome=126", fee._runtime_info_line(126))


class NotifyOutcomeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name) / "state"
        self.log = Path(tmp.name) / "logs" / "20261216" / "020000.log"
        self.log.parent.mkdir(parents=True)
        self.log.write_text(SECRET_LOG_LINES, encoding="utf-8")
        self.sent = []

    def call(self, status, sender=None, **kw):
        notify_outcome(status, self.log, "guarded", slot="2026-12-16 02:00", state_dir=self.state_dir,
                       sender=sender or self.ok, now_fn=lambda: NOW, **kw)

    def ok(self, text):
        self.sent.append(text)
        return True

    def failing(self):
        path = self.state_dir / "alert_state.json"
        return json.loads(path.read_text())["failing"] if path.exists() else None

    def test_failed_always_sends_and_message_is_safe(self):
        self.call("failed")
        self.call("failed")
        self.assertEqual(len(self.sent), 2)
        text = self.sent[0]
        for expected in ("2026-12-16 02:00:00 (Taipei)", "mode: guarded", "slot: 2026-12-16 02:00",
                         "stage: payfee", "exception: TimeoutException", "20261216\\020000.log"):
            self.assertIn(expected, text)
        for forbidden in ("SECRETCOOKIE", "Cookie", "?", "http", str(self.log.parent.parent.parent)):
            self.assertNotIn(forbidden, text)
        self.assertTrue(self.failing())

    def test_missing_failure_line_falls_back_to_unknown(self):
        self.log.write_text("nothing", encoding="utf-8")
        self.call("failed")
        self.assertIn("stage: unknown", self.sent[0])
        self.assertIn("exception: unknown", self.sent[0])

    def test_recovery_sent_once(self):
        self.call("failed")
        self.call("paid")
        self.call("paid")
        self.call("no_fee")
        self.assertEqual(len(self.sent), 2)
        self.assertIn("recovered", self.sent[1])
        self.assertFalse(self.failing())

    def test_no_recovery_without_prior_failure(self):
        self.call("paid")
        self.call("no_fee")
        self.assertEqual(self.sent, [])

    def test_other_statuses_send_nothing_and_keep_state(self):
        self.call("failed")
        for status in ("paid_unconfirmed", "completed_unverified", "dry_run", "skipped_overlap"):
            self.call(status)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.failing())

    def test_failed_send_still_marks_failing_so_recovery_is_sent(self):
        self.call("failed", sender=lambda text: False)
        self.assertTrue(self.failing())
        self.call("paid")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("recovered", self.sent[0])

    def test_failed_recovery_send_retries_later(self):
        self.call("failed")
        self.call("paid", sender=lambda text: False)
        self.assertTrue(self.failing())
        self.call("no_fee")
        self.assertFalse(self.failing())

    def test_sender_raising_is_swallowed(self):
        def boom(text):
            raise RuntimeError("net")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.call("failed", sender=boom)
        self.assertIn("RuntimeError", out.getvalue())

    def test_concurrent_successes_send_one_recovery(self):
        self.call("failed")

        def racing_sender(text):
            self.sent.append(text)
            self.call("paid")
            return True

        self.sent.clear()
        self.call("paid", sender=racing_sender)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.failing())

    def test_new_failure_during_recovery_is_not_overwritten(self):
        self.call("failed")
        other = threading.Thread(target=self.call, args=("failed",))

        def sender(text):
            other.start()
            time.sleep(0.5)
            return True

        self.call("paid", sender=sender)
        other.join()
        self.assertTrue(self.failing())

    def test_recovery_is_skipped_when_alert_lock_is_busy(self):
        from scheduled_run import ProcessLock

        self.call("failed")
        self.sent.clear()
        with ProcessLock(self.state_dir / "alert_state.lock"):
            self.call("paid")
        self.assertEqual(self.sent, [])
        self.assertTrue(self.failing())

    def test_failing_is_cleared_only_after_delivery(self):
        self.call("failed")
        during = []

        def killed(text):
            during.append(self.failing())
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self.call("paid", sender=killed)
        self.assertEqual(during, [True])
        self.assertTrue(self.failing())

    def test_lock_release_error_does_not_cancel_failure_send(self):
        from scheduled_run import ProcessLock

        real_exit = ProcessLock.__exit__

        def broken_exit(lock, *args):
            real_exit(lock, *args)
            raise OSError("unlock failed")

        with unittest.mock.patch.object(ProcessLock, "__exit__", broken_exit), \
                contextlib.redirect_stdout(io.StringIO()):
            self.call("failed")
        self.assertEqual(len(self.sent), 1)

    def test_state_write_error_does_not_cancel_failure_send(self):
        with unittest.mock.patch("failure_alert._set_failing", side_effect=PermissionError("denied")):
            self.call("failed")
            self.call("failed")
        self.assertEqual(len(self.sent), 2)

    def test_broken_stdout_in_error_handler_is_swallowed(self):
        class Broken:
            def write(self, _):
                raise BrokenPipeError()

            def flush(self):
                raise BrokenPipeError()

        def boom(text):
            raise RuntimeError("net")

        with contextlib.redirect_stdout(Broken()):
            self.call("failed", sender=boom)

    def test_corrupt_state_is_not_failing(self):
        self.state_dir.mkdir(parents=True)
        (self.state_dir / "alert_state.json").write_text("{not json", encoding="utf-8")
        self.call("paid")
        self.assertEqual(self.sent, [])

    def test_missing_host_ops_degrades(self):
        out = io.StringIO()
        with unittest.mock.patch.dict(sys.modules, {"host_ops": None, "host_ops.telegram_notify": None}), \
                contextlib.redirect_stdout(out):
            notify_outcome("failed", self.log, "manual", state_dir=self.state_dir, now_fn=lambda: NOW)
        self.assertIn("[alert]", out.getvalue())

    def test_missing_credentials_degrade(self):
        sys.path.insert(0, str(failure_alert.PROJECT_DIR.parent))
        self.addCleanup(sys.path.remove, str(failure_alert.PROJECT_DIR.parent))
        with unittest.mock.patch("host_ops.telegram_notify.load_credentials", return_value=None):
            notify_outcome("failed", self.log, "manual", state_dir=self.state_dir, now_fn=lambda: NOW)
        self.assertTrue(self.failing())


if __name__ == "__main__":
    unittest.main()


class RunToAlertChainTests(unittest.TestCase):
    def run_chain(self, **driver_kwargs):
        from tests.test_fee_flow import FakeFeeDriver
        import scheduled_run

        sent = []
        ruten = fee.Ruten.__new__(fee.Ruten)
        ruten.driver = FakeFeeDriver(**driver_kwargs)
        ruten.driver.set_window_size = lambda w, h: None
        ruten.config_path = ruten.cookies_path = "unused"
        ruten.keep_browser_on_error = False
        ruten.quit_driver = lambda: None
        ruten._restore_session_from_cookies = lambda: None
        ruten._cookie_login_snapshot = lambda: "x"
        ruten.go_to_fee_center = lambda: None
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, \
                unittest.mock.patch.object(fee, "Ruten", return_value=ruten), \
                unittest.mock.patch.object(fee, "WAIT_TIMEOUT_SECONDS", 0.02), \
                unittest.mock.patch.object(fee, "WAIT_POLL_SECONDS", 0.01), \
                unittest.mock.patch.object(failure_alert, "_default_sender",
                                           lambda text: sent.append(text) or True), \
                contextlib.redirect_stdout(out):
            state = Path(temp) / "state"
            code = scheduled_run.run_scheduled(
                fee.run, project_dir=Path(temp), lock_path=state / "payment.lock", mode="manual")
        return code, out.getvalue(), sent, ruten

    def test_zero_fee_is_no_fee_and_sends_no_alert(self):
        code, out, sent, ruten = self.run_chain(text="0 元", button=None)
        self.assertEqual(code, 10)
        self.assertIn("status=no_fee", out)
        self.assertEqual(sent, [])

    def test_positive_fee_with_unclickable_button_alerts_once(self):
        from tests.test_fee_flow import FakeElement
        code, out, sent, ruten = self.run_chain(text="20 元", button=FakeElement(displayed=False))
        self.assertNotEqual(code, 0)
        self.assertIn("status=failed", out)
        self.assertEqual(len(sent), 1)
        self.assertIn("TimeoutException", sent[0])

    def test_blank_fee_alerts_once(self):
        code, out, sent, ruten = self.run_chain(text="", button=None)
        self.assertIn("status=failed", out)
        self.assertEqual(len(sent), 1)
        self.assertIn("PaymentFlowError", sent[0])
