"""Best-effort failure and recovery alerts; never affects the payment outcome."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

PROJECT_DIR = Path(__file__).resolve().parent
TAIPEI = ZoneInfo("Asia/Taipei")
STATE_FILE = "alert_state.json"
_FAILURE_LINE = re.compile(r"^PAYMENT_FAILURE stage=(\S+) exc=(\S+)", re.M)
_SAFE_TOKEN = re.compile(r"[^\w.-]")


def _default_sender(text: str) -> bool:
    if str(PROJECT_DIR.parent) not in sys.path:
        sys.path.insert(0, str(PROJECT_DIR.parent))
    from host_ops.telegram_notify import send_message

    return send_message(text)


def _is_failing(state_path: Path) -> bool:
    try:
        return json.loads(state_path.read_text(encoding="utf-8")).get("failing") is True
    except Exception:
        return False


def _set_failing(state_path: Path, failing: bool) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = state_path.with_name(f"{state_path.name}.{os.getpid()}.tmp")
    temp_path.write_text(json.dumps({"failing": failing}), encoding="utf-8")
    os.replace(temp_path, state_path)


@contextlib.contextmanager
def _state_lock(state_dir: Path, wait_seconds: float = 2.0):
    lock = None
    try:
        from scheduled_run import ProcessLock

        deadline = time.monotonic() + wait_seconds
        while lock is None:
            candidate = ProcessLock(Path(state_dir) / "alert_state.lock")
            try:
                candidate.__enter__()
                lock = candidate
            except RuntimeError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
    except Exception:
        lock = None
    try:
        yield
    finally:
        if lock is not None:
            lock.__exit__(None, None, None)


def _failure_details(log_path: Path) -> tuple:
    try:
        found = _FAILURE_LINE.findall(log_path.read_text(encoding="utf-8", errors="replace"))
        if found:
            return _SAFE_TOKEN.sub("", found[-1][0]) or "unknown", _SAFE_TOKEN.sub("", found[-1][1]) or "unknown"
    except Exception:
        pass
    return "unknown", "unknown"


def _build_message(title: str, status: str, log_path: Path, mode: str, slot: Optional[str], now: dt.datetime, lines=()) -> str:
    local = now.astimezone(TAIPEI) if now.tzinfo else now.replace(tzinfo=TAIPEI)
    parts = [title, f"time: {local:%Y-%m-%d %H:%M:%S} (Taipei)", f"mode: {mode}"]
    if slot:
        parts.append(f"slot: {slot}")
    parts.append(f"status: {status}")
    parts.extend(lines)
    parts.append(f"log: {Path(log_path).parent.name}\\{Path(log_path).name}")
    return "\n".join(parts)


def notify_outcome(
    status: str,
    log_path: Path,
    mode: str,
    slot: Optional[str] = None,
    state_dir: Path = PROJECT_DIR / "runtime" / "state",
    sender: Optional[Callable[[str], bool]] = None,
    now_fn: Callable[[], dt.datetime] = lambda: dt.datetime.now(tz=TAIPEI),
) -> None:
    try:
        if status not in ("failed", "paid", "no_fee"):
            return
        state_path = Path(state_dir) / STATE_FILE
        send = sender or _default_sender
        if status == "failed":
            stage, exc_name = _failure_details(Path(log_path))
            text = _build_message(
                "Ruten payment FAILED", status, log_path, mode, slot, now_fn(),
                (f"stage: {stage}", f"exception: {exc_name}"),
            )
            with _state_lock(state_dir):
                try:
                    _set_failing(state_path, True)
                except Exception:
                    pass
            send(text)
            return
        with _state_lock(state_dir):
            if not _is_failing(state_path):
                return
            try:
                _set_failing(state_path, False)
            except Exception:
                return
        text = _build_message("Ruten payment recovered", status, log_path, mode, slot, now_fn())
        delivered = False
        try:
            delivered = bool(send(text))
        finally:
            if not delivered:
                with _state_lock(state_dir):
                    _set_failing(state_path, True)
    except Exception as exc:
        try:
            print(f"[alert] notify skipped: {exc.__class__.__name__}", flush=True)
        except Exception:
            pass
