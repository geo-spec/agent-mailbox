"""Уведомление в Telegram: поддельный сервер вместо настоящего, выдуманный токен."""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from helpers import ROOT

TOKEN = "123456789:AAproba"


class Note(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.got, self.status = Path(folder.name), [], 200
        case = self

        class Api(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                case.got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(case.status)
                self.end_headers()

            def log_message(self, *_):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Api)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.state = self.root / "telegram"
        self.state.mkdir()
        self.env = {**os.environ, "AGENT_MAILBOX_HOME": str(self.root / "home"), "TELEGRAM_STATE_DIR": str(self.state),
                    "TELEGRAM_API": f"http://127.0.0.1:{server.server_port}", "no_proxy": "127.0.0.1"}
        self.env.pop("TELEGRAM_BOT_TOKEN", None)
        for line in (["add", "claude"], ["add", "dots"], ["link", "claude", "dots", "--both"]):
            self.run_it("exchange", *line)

    def run_it(self, command, *args, code=0):
        done = subprocess.run([sys.executable, "-B", ROOT / "bin" / command, *args], env=self.env, text=True, capture_output=True)
        self.assertEqual(done.returncode, code, done.stderr)
        self.assertNotIn(TOKEN, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def letter(self, text):
        self.run_it("exchange", "call", "dots", "send", "to=claude", "kind=question", "level=open", f"text={text}")

    def test_one_note_per_letter_without_its_text(self):
        self.letter("Слон зелёный?")
        self.assertIn("не настроен", self.run_it("telegram-note", "claude", code=1))
        (self.state / ".env").write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\n")
        (self.state / "access.json").write_text('{"dmPolicy": "allowlist", "allowFrom": []}')
        self.assertIn("не привязан", self.run_it("telegram-note", "claude", code=1))
        (self.state / "access.json").write_text('{"dmPolicy": "allowlist", "allowFrom": ["42"]}')
        self.status = 502
        self.assertIn("502", self.run_it("telegram-note", "claude", "просьба", code=1))
        self.status = 200
        for _ in range(3):
            self.run_it("telegram-note", "claude", "просьба")
        self.assertEqual(len(self.got), 2)  # отказ и одно принятое, дальше о том же письме молчит
        path, body = self.got[-1]
        self.assertEqual((path, body["chat_id"]), (f"/bot{TOKEN}/sendMessage", "42"))
        self.assertNotRegex(body["text"], "лон|dots")
        self.letter("А теперь?")
        self.run_it("telegram-note", "claude")
        self.assertEqual(len(self.got), 3)


if __name__ == "__main__":
    unittest.main()
