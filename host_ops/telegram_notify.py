from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Mapping, Optional

DEFAULT_ENV_FILE = r"C:\ProgramData\yurishop\secrets\telegram.env"
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def parse_env_file(path: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    with open(path, encoding="utf-8-sig") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip("\"'")
    return values


def load_credentials(
    env_file: Optional[str] = None, environ: Optional[Mapping[str, str]] = None
) -> Optional[Dict[str, str]]:
    environ = os.environ if environ is None else environ
    values: Mapping[str, str] = environ
    if not (environ.get("TG_BOT_TOKEN") and environ.get("TG_CHAT_ID")):
        path = env_file or environ.get("TELEGRAM_ENV_FILE") or DEFAULT_ENV_FILE
        try:
            values = parse_env_file(path)
        except OSError:
            return None
    token = values.get("TG_BOT_TOKEN", "")
    chat_id = values.get("TG_CHAT_ID", "")
    if not token or not chat_id:
        return None
    return {"token": token, "chat_id": chat_id, "thread_id": values.get("TG_THREAD_ID", "")}


def send_message(
    text: str,
    *,
    creds: Optional[Dict[str, str]] = None,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> bool:
    try:
        if creds is None:
            creds = load_credentials()
        if not creds or not creds.get("token") or not creds.get("chat_id"):
            return False
        fields = {
            "chat_id": creds["chat_id"],
            "text": _CONTROL.sub(" ", text),
            "disable_web_page_preview": "true",
        }
        if re.fullmatch(r"-?\d+", creds.get("thread_id") or ""):
            fields["message_thread_id"] = creds["thread_id"]
        request = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendMessage" % creds["token"],
            data=urllib.parse.urlencode(fields).encode("utf-8"),
            method="POST",
        )
        with opener(request, timeout=20) as response:
            payload = json.loads(response.read(4096).decode("utf-8"))
        return payload.get("ok") is True
    except Exception:
        return False
