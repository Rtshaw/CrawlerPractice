"""Cross-platform scheduled entry point with a non-overlapping process lock."""

from __future__ import annotations

import contextlib
import argparse
import datetime as dt
import os
import re
import sys
import time
from pathlib import Path
from typing import Callable, Iterable, Optional, TextIO, Tuple
from zoneinfo import ZoneInfo

PROJECT_DIR = Path(__file__).resolve().parent
TAIPEI = ZoneInfo("Asia/Taipei")
DEFAULT_SLOTS: Tuple[str, ...] = ("01:35", "02:00", "02:14", "02:31", "02:40")


class ProcessLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.file: Optional[TextIO] = None

    def __enter__(self) -> "ProcessLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+")
        self.file.seek(0, os.SEEK_END)
        if self.file.tell() == 0:
            self.file.write("0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError) as exc:
            self.file.close()
            self.file = None
            raise RuntimeError("another fee payment process is already running") from exc
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if self.file is None:
            return
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()
            self.file = None


def _taipei_datetime(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=TAIPEI)
    return value.astimezone(TAIPEI)


def select_due_slot(
    now: dt.datetime,
    slots: Iterable[str] = DEFAULT_SLOTS,
    *,
    grace_seconds: int = 300,
) -> Optional[dt.datetime]:
    """Return the most recent Taipei slot if it is no more than five minutes old."""
    local_now = _taipei_datetime(now)
    candidates = []
    for slot_text in slots:
        parsed = dt.datetime.strptime(slot_text, "%H:%M").time()
        for day_offset in (0, -1):
            slot_date = local_now.date() + dt.timedelta(days=day_offset)
            candidate = dt.datetime.combine(slot_date, parsed, tzinfo=TAIPEI)
            if candidate <= local_now:
                candidates.append(candidate)
    if not candidates:
        return None
    latest = max(candidates)
    age_seconds = (local_now - latest).total_seconds()
    return latest if 0 <= age_seconds <= grace_seconds else None


def claim_slot(state_dir: Path, slot: dt.datetime) -> bool:
    """Atomically claim one local slot; a claim remains after every outcome."""
    local_slot = _taipei_datetime(slot)
    claim_dir = state_dir / "claims" / local_slot.strftime("%Y-%m-%d")
    claim_dir.mkdir(parents=True, exist_ok=True)
    claim_path = claim_dir / f"{local_slot.strftime('%H%M')}.claim"
    try:
        with claim_path.open("x", encoding="utf-8") as claim_file:
            claim_file.write(local_slot.isoformat())
    except FileExistsError:
        return False
    return True


def _report(status: str, log_path: Path) -> None:
    """One machine-readable line: process exit 0 alone never proves a payment happened."""
    print(f"RUTEN_OUTCOME status={status} log={log_path}", flush=True)


class SlotBusy(Exception):
    """worker.lock was busy, so no claim was attempted and the slot may be polled again."""


def _alert(status: str, log_path: Path, mode: str, slot: Optional[str], state_dir: Path) -> None:
    try:
        from failure_alert import notify_outcome

        notify_outcome(status, log_path, mode, slot=slot, state_dir=state_dir)
    except Exception as exc:
        try:
            print(f"[alert] unavailable: {exc.__class__.__name__}", flush=True)
        except Exception:
            pass


def _write_guard_status(state_dir: Path, now: dt.datetime, status: str) -> None:
    log_dir = state_dir.parent / "logs" / now.strftime("%Y%m%d")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{now.strftime('%H%M%S')}.log"
    with log_path.open("a", encoding="utf-8") as log_file:
        print(f"[{now.isoformat()}] {status}", file=log_file)
    _report(status.split()[0], log_path)


def _dry_run() -> int:
    print("DRY_RUN_OK: payment runner was not imported or executed")
    return 0


def run_guarded(
    *,
    state_dir: Path,
    now: Optional[dt.datetime] = None,
    slots: Iterable[str] = DEFAULT_SLOTS,
    dry_run: bool = False,
    runner: Optional[Callable[[], int]] = None,
    raise_on_overlap: bool = False,
) -> int:
    timestamp = _taipei_datetime(now or dt.datetime.now(tz=TAIPEI))
    slot = select_due_slot(timestamp, slots)
    if slot is None:
        _write_guard_status(state_dir, timestamp, "skipped_not_due")
        return 0
    worker_lock = ProcessLock(state_dir / "worker.lock")
    try:
        worker_lock.__enter__()
    except RuntimeError:
        if raise_on_overlap:
            raise SlotBusy()
        _write_guard_status(state_dir, timestamp, f"skipped_overlap slot={slot:%Y-%m-%d/%H:%M}")
        return 0
    try:
        if not claim_slot(state_dir, slot):
            _write_guard_status(state_dir, timestamp, f"skipped_already_claimed slot={slot:%Y-%m-%d/%H:%M}")
            return 0
        result, alert_args = _run_scheduled(
            _dry_run if dry_run else runner,
            project_dir=state_dir.parent,
            lock_path=state_dir / "payment.lock",
            now=timestamp,
            alert_mode="guarded",
            slot_label=f"{slot:%Y-%m-%d %H:%M}",
        )
    finally:
        worker_lock.__exit__(None, None, None)
    if alert_args:
        _alert(*alert_args)
    return result


def run_scheduled(
    runner: Optional[Callable[[], int]] = None,
    *,
    project_dir: Path = PROJECT_DIR,
    lock_path: Optional[Path] = None,
    now: Optional[dt.datetime] = None,
    mode: str = "scheduled",
    alert_mode: Optional[str] = None,
    slot_label: Optional[str] = None,
) -> int:
    result, alert_args = _run_scheduled(
        runner,
        project_dir=project_dir,
        lock_path=lock_path,
        now=now,
        mode=mode,
        alert_mode=alert_mode,
        slot_label=slot_label,
    )
    if alert_args:
        _alert(*alert_args)
    return result


def _run_scheduled(
    runner: Optional[Callable[[], int]] = None,
    *,
    project_dir: Path = PROJECT_DIR,
    lock_path: Optional[Path] = None,
    now: Optional[dt.datetime] = None,
    mode: str = "scheduled",
    alert_mode: Optional[str] = None,
    slot_label: Optional[str] = None,
) -> Tuple[int, Optional[tuple]]:
    timestamp = now or dt.datetime.now()
    log_dir = project_dir / "logs" / timestamp.strftime("%Y%m%d")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{timestamp.strftime('%H%M%S')}.log"
    lock_path = lock_path or (project_dir / ".fee.lock")
    process_lock = ProcessLock(lock_path)
    try:
        process_lock.__enter__()
    except RuntimeError as exc:
        with log_path.open("a", encoding="utf-8") as log_file:
            print(f"[{dt.datetime.now().isoformat()}] skipped: {exc}", file=log_file)
        _report("skipped_overlap", log_path)
        return (MANUAL_EXIT_CODES["skipped_overlap"] if mode == "manual" else 0), None

    result = 1
    previous_diag_dir = os.environ.get("RUTEN_DIAG_DIR")
    os.environ["RUTEN_DIAG_DIR"] = str(log_dir)
    try:
        with log_path.open("a", encoding="utf-8", buffering=1) as log_file:
            with contextlib.redirect_stdout(log_file), contextlib.redirect_stderr(log_file):
                print(f"[{timestamp.isoformat()}] {mode} payment started")
                try:
                    if runner is None:
                        from fee import run

                        runner = run
                    result = int(runner())
                    print(f"[{dt.datetime.now().isoformat()}] {mode} payment exited: {result}")
                except Exception as exc:
                    print(
                        f"[{dt.datetime.now().isoformat()}] {mode} payment failed: "
                        f"{exc.__class__.__name__}"
                    )
                    result = 1
    finally:
        if previous_diag_dir is None:
            os.environ.pop("RUTEN_DIAG_DIR", None)
        else:
            os.environ["RUTEN_DIAG_DIR"] = previous_diag_dir
        process_lock.__exit__(None, None, None)
    status = _outcome(log_path, result)
    _report(status, log_path)
    code = MANUAL_EXIT_CODES.get(status, 1) if mode == "manual" else result
    return code, (status, log_path, alert_mode or mode, slot_label, lock_path.parent)


# Manual-only exit codes so Task Scheduler "Last Run Result" shows the outcome.
MANUAL_EXIT_CODES = {
    "paid": 0, "no_fee": 10, "skipped_overlap": 11,
    "completed_unverified": 21, "paid_unconfirmed": 20, "failed": 1,
}


def _outcome(log_path: Path, result: int) -> str:
    if result != 0:
        return "failed"
    text = log_path.read_text(encoding="utf-8", errors="replace")
    if "DRY_RUN_OK" in text:
        return "dry_run"
    found = re.findall(r"^PAYMENT_OUTCOME=(\w+)$", text, re.M)
    return found[-1] if found else "completed_unverified"


def run_loop(
    state_dir: Path,
    *,
    poll_seconds: float = 30,
    now_fn: Callable[[], dt.datetime] = lambda: dt.datetime.now(tz=TAIPEI),
    sleep_fn: Callable[[float], None] = time.sleep,
    guarded: Callable[..., int] = run_guarded,
    should_stop: Callable[[], bool] = lambda: False,
) -> None:
    """Poll for due slots; call the guarded runner once per slot so claims stay the only payment gate."""
    last_slot = None
    busy_logged_for = None
    print(f"[{now_fn().isoformat()}] loop started poll={poll_seconds}s", flush=True)
    while not should_stop():
        now = now_fn()
        slot = select_due_slot(now)
        if slot is not None and slot != last_slot:
            last_slot = slot
            try:
                guarded(state_dir=state_dir, now=now, raise_on_overlap=True)
            except SlotBusy:
                last_slot = None
                if busy_logged_for != slot:
                    busy_logged_for = slot
                    print(f"[{now.isoformat()}] loop slot busy, will re-check slot={slot:%Y-%m-%d/%H:%M}", flush=True)
            except Exception as exc:  # keep polling; the next slot must still get its chance
                print(f"[{now.isoformat()}] loop slot failed: {exc.__class__.__name__}", file=sys.stderr, flush=True)
        sleep_fn(poll_seconds)


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Ruten fee worker safely")
    parser.add_argument("--guarded", action="store_true", help="enforce the production slot gate")
    parser.add_argument(
        "--manual",
        action="store_true",
        help="run now, skipping the slot gate; keeps the payment lock and fee.py protections",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="stay running and pay in each due slot (guarded: claims and locks still apply)",
    )
    parser.add_argument("--dry-run", action="store_true", help="never import or execute the payment runner")
    parser.add_argument("--state-dir", type=Path, default=PROJECT_DIR / "runtime" / "state")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.loop:
        if args.manual or args.dry_run:
            parser.error("--loop cannot be combined with --manual or --dry-run (dry-run would burn the slot claim)")
        try:
            run_loop(args.state_dir)
        except KeyboardInterrupt:
            pass
        return 0
    if args.manual:
        result = run_scheduled(
            _dry_run if args.dry_run else None,
            project_dir=args.state_dir.parent,
            lock_path=args.state_dir / "payment.lock",
            mode="manual",
        )
    elif args.guarded:
        result = run_guarded(state_dir=args.state_dir, dry_run=args.dry_run)
    elif args.dry_run:
        result = run_scheduled(
            _dry_run,
            project_dir=args.state_dir.parent,
            lock_path=args.state_dir / "payment.lock",
        )
    else:
        result = run_scheduled(
            project_dir=args.state_dir.parent,
            lock_path=args.state_dir / "payment.lock",
        )
    if args.dry_run and result == 0:
        print("DRY_RUN_OK")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
