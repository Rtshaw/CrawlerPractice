import contextlib
import io
import os
import datetime as dt
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from zoneinfo import ZoneInfo

from scheduled_run import ProcessLock, claim_slot, main, run_guarded, run_loop, run_scheduled, select_due_slot


import scheduled_run

REAL_ALERT = scheduled_run._alert


def setUpModule():
    patcher = unittest.mock.patch("scheduled_run._alert")
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.taipei = ZoneInfo("Asia/Taipei")

    def test_scheduled_runner_writes_dated_log_and_exit_code(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)

            def runner():
                print("simulated payment")
                return 0

            result = run_scheduled(
                runner,
                project_dir=project,
                now=dt.datetime(2026, 8, 30, 2, 3, 4),
            )
            self.assertEqual(result, 0)
            log = project / "logs" / "20260830" / "020304.log"
            self.assertTrue(log.exists())
            content = log.read_text(encoding="utf-8")
            self.assertIn("simulated payment", content)
            self.assertIn("scheduled payment exited: 0", content)

    def test_scheduled_runner_can_keep_lock_in_state_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            lock_path = project / "state" / "payment.lock"

            result = run_scheduled(
                lambda: 0,
                project_dir=project,
                lock_path=lock_path,
                now=dt.datetime(2026, 8, 30, 2, 3, 4),
            )

            self.assertEqual(result, 0)
            self.assertTrue(lock_path.exists())
            self.assertFalse((project / ".fee.lock").exists())

    def test_scheduled_runner_returns_nonzero_for_runtime_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)

            def failing_runner():
                raise RuntimeError("sensitive payment detail")

            result = run_scheduled(
                failing_runner,
                project_dir=project,
                now=dt.datetime(2026, 8, 30, 2, 3, 4),
            )

            self.assertEqual(result, 1)
            content = (project / "logs" / "20260830" / "020304.log").read_text(
                encoding="utf-8"
            )
            self.assertIn("scheduled payment failed: RuntimeError", content)
            self.assertNotIn("sensitive payment detail", content)

    def test_process_lock_rejects_overlapping_run(self):
        with tempfile.TemporaryDirectory() as temp:
            lock_path = Path(temp) / ".fee.lock"
            with ProcessLock(lock_path):
                with self.assertRaises(RuntimeError):
                    with ProcessLock(lock_path):
                        pass

    def test_select_due_slot_accepts_exact_slot(self):
        now = dt.datetime(2026, 8, 31, 2, 14, tzinfo=self.taipei)

        result = select_due_slot(now, ("01:35", "02:00", "02:14", "02:31", "02:40"))

        self.assertEqual(result, now)

    def test_select_due_slot_includes_five_minute_boundary(self):
        now = dt.datetime(2026, 8, 31, 2, 19, tzinfo=self.taipei)

        result = select_due_slot(now, ("02:14",))

        self.assertEqual(result, dt.datetime(2026, 8, 31, 2, 14, tzinfo=self.taipei))

    def test_select_due_slot_rejects_one_second_past_grace(self):
        now = dt.datetime(2026, 8, 31, 2, 19, 1, tzinfo=self.taipei)

        result = select_due_slot(now, ("02:14",))

        self.assertIsNone(result)

    def test_select_due_slot_can_use_previous_day_across_midnight(self):
        now = dt.datetime(2026, 9, 1, 0, 2, tzinfo=self.taipei)

        result = select_due_slot(now, ("23:58",))

        self.assertEqual(result, dt.datetime(2026, 8, 31, 23, 58, tzinfo=self.taipei))

    def test_claim_slot_is_atomic_and_rejects_duplicate(self):
        with tempfile.TemporaryDirectory() as temp:
            slot = dt.datetime(2026, 8, 31, 2, 14, tzinfo=self.taipei)

            self.assertTrue(claim_slot(Path(temp), slot))
            self.assertFalse(claim_slot(Path(temp), slot))

    def test_claiming_failed_slot_does_not_block_later_slot(self):
        with tempfile.TemporaryDirectory() as temp:
            state_dir = Path(temp)
            first = dt.datetime(2026, 8, 31, 2, 14, tzinfo=self.taipei)
            later = dt.datetime(2026, 8, 31, 2, 31, tzinfo=self.taipei)

            self.assertTrue(claim_slot(state_dir, first))
            self.assertTrue(claim_slot(state_dir, later))

    def test_guarded_dry_run_never_calls_payment_runner(self):
        with tempfile.TemporaryDirectory() as temp:
            state_dir = Path(temp) / "state"
            now = dt.datetime(2026, 8, 31, 2, 14, tzinfo=self.taipei)

            result = run_guarded(
                state_dir=state_dir,
                now=now,
                slots=("02:14",),
                dry_run=True,
                runner=lambda: self.fail("payment runner must not be called in dry-run"),
            )

            self.assertEqual(result, 0)
            logs = list((state_dir.parent / "logs" / "20260831").glob("*.log"))
            self.assertEqual(len(logs), 1)
            self.assertIn("DRY_RUN_OK", logs[0].read_text(encoding="utf-8"))


class AlertIsolationTests(unittest.TestCase):
    def test_raising_notifier_does_not_change_exit_code(self):
        with tempfile.TemporaryDirectory() as temp, unittest.mock.patch(
            "scheduled_run._alert", REAL_ALERT
        ), unittest.mock.patch(
            "failure_alert.notify_outcome", side_effect=RuntimeError("boom")
        ) as notify:
            result = run_scheduled(
                lambda: 1,
                project_dir=Path(temp),
                lock_path=Path(temp) / "state" / "payment.lock",
                now=dt.datetime(2026, 8, 30, 2, 3, 4),
            )
        self.assertEqual(result, 1)
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "failed")

if __name__ == "__main__":
    unittest.main()


class ManualModeTests(unittest.TestCase):
    taipei = ZoneInfo("Asia/Taipei")

    def _run(self, temp, argv_runner=None, **kw):
        state = Path(temp) / "state"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = run_scheduled(
                argv_runner, project_dir=state.parent, lock_path=state / "payment.lock", mode="manual", **kw
            )
        return code, buf.getvalue()

    def test_manual_runs_outside_any_slot_but_auto_gate_still_skips(self):
        with tempfile.TemporaryDirectory() as temp:
            noon = dt.datetime(2026, 8, 31, 12, 0, tzinfo=self.taipei)
            called = []
            run_guarded(state_dir=Path(temp) / "g", now=noon, runner=lambda: called.append(1) or 0)
            self.assertEqual(called, [])
            code, out = self._run(temp, lambda: called.append(1) or 0)
            self.assertEqual((code, called), (21, [1]))
            self.assertIn("RUTEN_OUTCOME status=completed_unverified", out)

    def test_auto_runs_in_slot_and_second_claim_is_skipped(self):
        with tempfile.TemporaryDirectory() as temp:
            at = dt.datetime(2026, 8, 31, 2, 0, 30, tzinfo=self.taipei)
            called = []
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                run_guarded(state_dir=Path(temp) / "s", now=at, runner=lambda: called.append(1) or 0)
                run_guarded(state_dir=Path(temp) / "s", now=at, runner=lambda: called.append(1) or 0)
            self.assertEqual(called, [1])
            logs = "".join(p.read_text() for p in (Path(temp) / "logs" / "20260831").glob("*.log"))
            self.assertIn("skipped_already_claimed", logs)

    def test_exit_zero_is_not_payment_success(self):
        with tempfile.TemporaryDirectory() as temp:
            code, out = self._run(temp, lambda: print("PAYMENT_OUTCOME=no_fee") or 0)
            self.assertEqual(code, 10)
            self.assertIn("status=no_fee", out)
            self.assertNotIn("status=paid", out)

    def test_diag_dir_is_set_during_run_and_cleared_after(self):
        seen = []
        with tempfile.TemporaryDirectory() as temp:
            self._run(temp, lambda: seen.append(os.environ.get("RUTEN_DIAG_DIR")) or 0)
            self.assertEqual(len(seen), 1)
            self.assertTrue(Path(seen[0]).is_dir())
        self.assertNotIn("RUTEN_DIAG_DIR", os.environ)

    def test_preexisting_diag_dir_is_restored_even_when_runner_raises(self):
        def boom():
            raise RuntimeError("x")
        with tempfile.TemporaryDirectory() as temp, \
                unittest.mock.patch.dict(os.environ, {"RUTEN_DIAG_DIR": "ORIGINAL"}):
            self._run(temp, boom)
            self.assertEqual(os.environ["RUTEN_DIAG_DIR"], "ORIGINAL")

    def test_paid_and_failure_outcomes(self):
        with tempfile.TemporaryDirectory() as temp:
            code, out = self._run(temp, lambda: print("PAYMENT_OUTCOME=paid") or 0)
            self.assertEqual(code, 0)
            self.assertIn("status=paid", out)
            code, out = self._run(temp, lambda: print("PAYMENT_OUTCOME=paid_unconfirmed") or 0)
            self.assertEqual(code, 20)
            self.assertIn("status=paid_unconfirmed", out)
            code, out = self._run(temp, lambda: 1)
            self.assertEqual(code, 1)
            self.assertIn("status=failed", out)
            code, out = self._run(temp, lambda: (_ for _ in ()).throw(ValueError("boom")))
            self.assertEqual(code, 1)
            self.assertIn("status=failed", out)

    def test_manual_blocked_while_payment_lock_held(self):
        with tempfile.TemporaryDirectory() as temp:
            with ProcessLock(Path(temp) / "state" / "payment.lock"):
                code, out = self._run(temp, lambda: self.fail("must not run"))
            self.assertEqual(code, 11)
            self.assertIn("status=skipped_overlap", out)

    def test_worker_output_secret_is_not_copied_to_outcome_line(self):
        with tempfile.TemporaryDirectory() as temp:
            os.environ["OTP_CONSUMER_TOKEN"] = "s3cret-token"
            try:
                _, out = self._run(temp, lambda: print("PAYMENT_OUTCOME=paid") or 0)
            finally:
                del os.environ["OTP_CONSUMER_TOKEN"]
            self.assertNotIn("s3cret-token", out)


class LoopTests(unittest.TestCase):
    TZ = ZoneInfo("Asia/Taipei")

    def _drive(self, times, guarded):
        """Run run_loop over a scripted clock; one sleep per timestamp, then stop."""
        clock = iter(times)
        state = {"now": None, "left": len(times) - 1}  # first timestamp is the startup banner

        def now_fn():
            state["now"] = next(clock)
            return state["now"]

        def sleep_fn(_):
            state["left"] -= 1

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            run_loop(
                Path("unused"),
                now_fn=now_fn,
                sleep_fn=sleep_fn,
                guarded=guarded,
                should_stop=lambda: state["left"] <= 0,
            )

    def _at(self, h, m, s=0, day=25):
        return dt.datetime(2026, 11, day, h, m, s, tzinfo=self.TZ)

    def test_calls_guarded_once_per_slot_not_every_poll(self):
        calls = []
        self._drive(
            [self._at(1, 0), self._at(2, 0, 5), self._at(2, 0, 35), self._at(2, 1, 5)],
            lambda **kw: calls.append(kw["now"]) or 0,
        )
        self.assertEqual(len(calls), 1)

    def test_not_due_never_calls_guarded(self):
        calls = []
        self._drive([self._at(12, 0), self._at(12, 0, 30), self._at(12, 1)], lambda **kw: calls.append(1) or 0)
        self.assertEqual(calls, [])

    def test_each_new_slot_gets_its_own_call(self):
        calls = []
        self._drive(
            [self._at(1, 0), self._at(2, 0, 5), self._at(2, 14, 5), self._at(2, 14, 35)],
            lambda **kw: calls.append(kw["now"]) or 0,
        )
        self.assertEqual(len(calls), 2)

    def test_guarded_exception_does_not_stop_loop_or_retry_same_slot(self):
        calls = []

        def boom(**kw):
            calls.append(1)
            raise RuntimeError("boom")

        self._drive([self._at(1, 0), self._at(2, 0, 5), self._at(2, 0, 35), self._at(2, 14, 5)], lambda **kw: boom(**kw))
        self.assertEqual(len(calls), 2)  # 02:00 failed once (no retry), 02:14 still attempted

    def test_real_guarded_second_poll_after_restart_is_blocked_by_claim(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "state"
            slot = self._at(2, 0)
            self.assertTrue(claim_slot(state, slot))  # e.g. the pre-restart loop already paid this slot
            ran = []
            with contextlib.redirect_stdout(io.StringIO()):
                code = run_guarded(state_dir=state, now=self._at(2, 2), runner=lambda: ran.append(1) or 0)
            self.assertEqual(code, 0)
            self.assertEqual(ran, [])

    def test_loop_flag_rejects_manual_and_dry_run(self):
        for extra in ("--manual", "--dry-run"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                main(["--loop", extra])
            self.assertEqual(ctx.exception.code, 2)


class LoopSlotBusyTests(unittest.TestCase):
    TZ = ZoneInfo("Asia/Taipei")

    def _at(self, h, m, s=0):
        return dt.datetime(2026, 11, 25, h, m, s, tzinfo=self.TZ)

    def _loop(self, state, times, runner, lock_class=ProcessLock):
        clock = iter(times)
        left = {"n": len(times) - 1}

        def guarded(**kw):
            return run_guarded(runner=runner, **kw)

        def sleep_fn(_):
            left["n"] -= 1

        with unittest.mock.patch("scheduled_run.ProcessLock", lock_class), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            run_loop(state, now_fn=lambda: next(clock), sleep_fn=sleep_fn, guarded=guarded,
                     should_stop=lambda: left["n"] <= 0)
        return out.getvalue()

    def test_busy_worker_lock_is_rechecked_and_slot_paid_once(self):
        class BusyOnce(ProcessLock):
            busy = [True]

            def __enter__(self):
                if self.path.name == "worker.lock" and self.busy[0]:
                    self.busy[0] = False
                    raise RuntimeError("busy")
                return super().__enter__()

        ran = []
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "state"
            out = self._loop(
                state,
                [self._at(1, 0), self._at(2, 0, 5), self._at(2, 0, 35), self._at(2, 1, 5), self._at(2, 1, 35)],
                lambda: ran.append(1) or 0,
                BusyOnce,
            )
            self.assertEqual(len(ran), 1)
            self.assertEqual(len(list((state / "claims").rglob("*.claim"))), 1)
            self.assertEqual(out.count("loop slot busy"), 1)
            self.assertFalse(list((Path(temp) / "logs").rglob("*.log")) and "skipped_overlap" in "".join(
                f.read_text(encoding="utf-8") for f in (Path(temp) / "logs").rglob("*.log")))

    def test_failed_run_is_not_repeated_in_same_slot(self):
        ran = []
        with tempfile.TemporaryDirectory() as temp:
            self._loop(
                Path(temp) / "state",
                [self._at(1, 0), self._at(2, 0, 5), self._at(2, 0, 35), self._at(2, 1, 5)],
                lambda: ran.append(1) or 1,
            )
        self.assertEqual(len(ran), 1)

    def test_runtime_error_after_worker_lock_is_not_slot_busy(self):
        with tempfile.TemporaryDirectory() as temp, \
                unittest.mock.patch("scheduled_run._run_scheduled", side_effect=RuntimeError("after claim")):
            state = Path(temp) / "state"
            with self.assertRaisesRegex(RuntimeError, "after claim"):
                run_guarded(state_dir=state, now=self._at(2, 0, 5), runner=lambda: 0, raise_on_overlap=True)
            self.assertEqual(len(list((state / "claims").rglob("*.claim"))), 1)
            with ProcessLock(state / "worker.lock"):
                pass

    def test_alert_runs_after_both_locks_are_released(self):
        seen = []

        def alert(status, log_path, mode, slot, state_dir):
            for name in ("worker.lock", "payment.lock"):
                with ProcessLock(state_dir / name):
                    seen.append(name)

        with tempfile.TemporaryDirectory() as temp, unittest.mock.patch("scheduled_run._alert", alert), \
                contextlib.redirect_stdout(io.StringIO()):
            run_guarded(state_dir=Path(temp) / "state", now=self._at(2, 0, 5), runner=lambda: 0)
        self.assertEqual(seen, ["worker.lock", "payment.lock"])


class AlertBoundaryTests(unittest.TestCase):
    def test_alert_survives_broken_stdout(self):
        class Broken:
            def write(self, _):
                raise BrokenPipeError()

            def flush(self):
                raise BrokenPipeError()

        with unittest.mock.patch("failure_alert.notify_outcome", side_effect=RuntimeError("x")), \
                contextlib.redirect_stdout(Broken()):
            REAL_ALERT("failed", Path("log"), "manual", None, Path("state"))
