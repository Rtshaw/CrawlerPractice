import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from host_ops import telegram_notify as tn

TOKEN = "123456:SECRET-TOKEN"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Opener:
    def __init__(self, body=b'{"ok": true}', error=None):
        self.body, self.error, self.requests = body, error, []

    def __call__(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.error:
            raise self.error
        return FakeResponse(self.body)


CREDS = {"token": TOKEN, "chat_id": "42", "thread_id": ""}


class LoadCredentialsTest(unittest.TestCase):
    def write_env(self, text):
        handle = tempfile.NamedTemporaryFile("w", suffix=".env", delete=False, encoding="utf-8")
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_environment_wins_over_file(self):
        path = self.write_env("TG_BOT_TOKEN=file\nTG_CHAT_ID=1\n")
        creds = tn.load_credentials(path, {"TG_BOT_TOKEN": "env", "TG_CHAT_ID": "9"})
        self.assertEqual(creds["token"], "env")

    def test_parses_env_file_with_comments_and_thread(self):
        path = self.write_env("# c\nTG_BOT_TOKEN=\"abc\"\nTG_CHAT_ID=5\nTG_THREAD_ID=7\n")
        creds = tn.load_credentials(path, {})
        self.assertEqual(creds, {"token": "abc", "chat_id": "5", "thread_id": "7"})

    def test_env_var_selects_file(self):
        path = self.write_env("TG_BOT_TOKEN=a\nTG_CHAT_ID=5\n")
        self.assertEqual(tn.load_credentials(None, {"TELEGRAM_ENV_FILE": path})["chat_id"], "5")

    def test_missing_file_or_values_returns_none(self):
        self.assertIsNone(tn.load_credentials("Z:\\nope\\x.env", {}))
        path = self.write_env("TG_BOT_TOKEN=\nTG_CHAT_ID=\n")
        self.assertIsNone(tn.load_credentials(path, {}))


class SendMessageTest(unittest.TestCase):
    def test_success_posts_sanitized_text(self):
        opener = Opener()
        self.assertTrue(tn.send_message("a\x00b\x1bc\nd", creds=dict(CREDS, thread_id="7"), opener=opener))
        request, timeout = opener.requests[0]
        self.assertEqual(timeout, 20)
        body = request.data.decode()
        self.assertIn("message_thread_id=7", body)
        self.assertIn("a+b+c%0Ad", body)

    def test_missing_credentials_returns_false(self):
        opener = Opener()
        self.assertIs(tn.send_message("x", creds={"token": "", "chat_id": ""}, opener=opener), False)
        self.assertEqual(opener.requests, [])

    def test_failures_return_false_without_leaking_token(self):
        for opener in (
            Opener(error=urllib.error.URLError("boom " + TOKEN)),
            Opener(error=RuntimeError(TOKEN)),
            Opener(body=b"not json"),
            Opener(body=b'{"ok": false}'),
        ):
            self.assertIs(tn.send_message("x", creds=CREDS, opener=opener), False)

    def test_failure_does_not_print_token(self):
        out, err = io.StringIO(), io.StringIO()
        old = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = out, err
        try:
            tn.send_message("x", creds=CREDS, opener=Opener(error=RuntimeError(TOKEN)))
        finally:
            sys.stdout, sys.stderr = old
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())


if __name__ == "__main__":
    unittest.main()
