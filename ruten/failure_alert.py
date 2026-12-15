"""Best-effort failure and recovery alerts; never affects the payment outcome."""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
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
    state_path.write_text(json.dumps({"failing": failing}), encoding="utf-8")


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
        failing = _is_failing(state_path)
        if status != "failed" and not failing:
            return
        send = sender or _default_sender
        if status == "failed":
            stage, exc_name = _failure_details(Path(log_path))
            text = _build_message(
                "Ruten payment FAILED", status, log_path, mode, slot, now_fn(),
                (f"stage: {stage}", f"exception: {exc_name}"),
            )
            _set_failing(state_path, True)
            send(text)
            return
        text = _build_message("Ruten payment recovered", status, log_path, mode, slot, now_fn())
        if send(text):
            _set_failing(state_path, False)
    except Exception as exc:
        print(f"[alert] notify skipped: {exc.__class__.__name__}", flush=True)
