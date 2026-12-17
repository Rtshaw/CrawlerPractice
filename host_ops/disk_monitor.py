from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from telegram_notify import send_message
else:
    from .telegram_notify import send_message

GB = 1024 ** 3
WARNING_GB = 20
CRITICAL_GB = 10
DEFAULT_PATH = "C:\\"
DEFAULT_STATE = r"C:\ProgramData\yurishop\state\disk_monitor.json"
TAIPEI = timezone(timedelta(hours=8))
_RANK = {"ok": 0, "warning": 1, "critical": 2}


def classify(free_bytes: int) -> str:
    if free_bytes < CRITICAL_GB * GB:
        return "critical"
    if free_bytes < WARNING_GB * GB:
        return "warning"
    return "ok"


def load_state(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        level, notified = data.get("level"), data.get("last_notified")
        if isinstance(level, str) and level in _RANK and (notified is None or isinstance(notified, str)):
            return {"level": level, "last_notified": notified}
    except (OSError, ValueError, AttributeError):
        pass
    return {"level": "ok", "last_notified": None}


def save_state(path: str, state: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(tmp, path)


def build_message(kind: str, level: str, path: str, free_bytes: int, now: datetime) -> str:
    title = {
        "ok": "Disk space recovered",
        "warning": "Disk space WARNING",
        "critical": "Disk space CRITICAL",
    }[level]
    suffix = " (daily reminder)" if kind == "reminder" else ""
    return "\n".join(
        [
            "%s%s" % (title, suffix),
            "Host: %s" % socket.gethostname(),
            "Disk: %s" % path,
            "Free: %.1f GB" % (free_bytes / GB),
            "Thresholds: warning < %d GB, critical < %d GB" % (WARNING_GB, CRITICAL_GB),
            "Time: %s (Asia/Taipei)" % now.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M"),
        ]
    )


def decide(state: Dict[str, Any], level: str, today: str) -> Optional[str]:
    previous = state["level"]
    if level == "ok":
        return "recovery" if previous != "ok" else None
    if previous == "ok" or _RANK[level] > _RANK[previous]:
        return "alert"
    if _RANK[level] < _RANK[previous]:
        return None
    return "reminder" if state["last_notified"] != today else None


def run_check(
    path: str = DEFAULT_PATH,
    state_path: str = DEFAULT_STATE,
    *,
    dry_run: bool = False,
    now_fn: Callable[[], datetime] = lambda: datetime.now(TAIPEI),
    disk_fn: Callable[[str], Any] = shutil.disk_usage,
    sender: Callable[[str], bool] = send_message,
) -> str:
    now = now_fn()
    today = now.astimezone(TAIPEI).strftime("%Y-%m-%d")
    free = disk_fn(path).free
    level = classify(free)
    state = load_state(state_path)
    kind = decide(state, level, today)
    if kind is None:
        if not dry_run and level != state["level"]:
            save_state(state_path, {"level": level, "last_notified": state["last_notified"]})
        return "none"
    if dry_run:
        return kind
    if not sender(build_message(kind, level, path, free, now)):
        return "send_failed"
    save_state(state_path, {"level": level, "last_notified": None if level == "ok" else today})
    return kind


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", default=DEFAULT_PATH)
    parser.add_argument("--state", default=DEFAULT_STATE)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.dry_run:
        free = shutil.disk_usage(args.path).free
        print("free_gb=%.1f level=%s action=%s" % (
            free / GB, classify(free), run_check(args.path, args.state, dry_run=True)))
        return 0
    result = run_check(args.path, args.state)
    print("action=%s" % result)
    return 1 if result == "send_failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
