"""Через настоящий порт на 127.0.0.1: MCP обеих версий, простой HTTP, чужой ключ, обрывы связи."""

import http.client
import http.server
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock

from helpers import ROOT, Case

from exchange import client, stdio
from exchange.server import LEGACY, META, MODERN, Server
from exchange.tools import SCHEMAS


class Web(Case):
    def setUp(self):
        super().setUp()
        self.server = Server(self.x, public_hosts=("mailbox.example.org",), origins=("claude.ai",))
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}"

    def post(self, path, body, key=None, **headers):
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(link.close)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        auth = {"Authorization": f"Bearer {key}"} if key else {}
        link.request("POST", path, raw, {**auth, **{name.replace("_", "-"): value for name, value in headers.items()}})
        answer = link.getresponse()
        text = answer.read()
        return answer.status, json.loads(text) if text else None

    def rpc(self, method, params=None, key=None, **headers):
        return self.post("/mcp", {"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}},
                         key or self.keys["codex"], **headers)

    def modern(self, method, params=None, **override):
        params = {**(params or {}), "_meta": {META + "protocolVersion": MODERN}}
        headers = {"MCP_Protocol_Version": MODERN, "Mcp_Method": method}
        if "name" in params:
            headers["Mcp_Name"] = params["name"]
        return self.rpc(method, params, **{**headers, **override})


class Mcp(Web):
    def test_legacy_client(self):
        for asked, given in ((LEGACY[0], LEGACY[0]), (LEGACY[-1], LEGACY[-1]), ("1999-01-01", LEGACY[0])):
            status, body = self.rpc("initialize", {"protocolVersion": asked})
            self.assertEqual((status, body["result"]["protocolVersion"]), (200, given))
        note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        self.assertEqual(self.post("/mcp", note, self.keys["codex"]), (202, None))
        tools = self.rpc("tools/list", MCP_Protocol_Version=LEGACY[0])[1]["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], list(SCHEMAS))
        body = self.rpc("tools/call", {"name": "whoami"})[1]["result"]
        self.assertEqual((json.loads(body["content"][0]["text"])["you"], body["isError"]), ("codex", False))
        self.assertEqual(self.rpc("ping")[1]["result"], {})

    def test_modern_client(self):
        found = self.modern("server/discover")[1]["result"]
        self.assertEqual((found["supportedVersions"][0], found["resultType"]), (MODERN, "complete"))
        listed = self.modern("tools/list")[1]["result"]
        self.assertIn("ttlMs", listed)
        called = self.modern("tools/call", {"name": "inbox", "arguments": {}})[1]["result"]
        self.assertFalse(called["isError"])
        encoded = self.modern("tools/call", {"name": "inbox"}, Mcp_Name="=?base64?aW5ib3g=?=")
        self.assertEqual(encoded[0], 200)

    def test_modern_errors(self):
        for override, code in (({"MCP_Protocol_Version": "2099-01-01"}, -32020), ({"Mcp_Method": "ping"}, -32020),
                               ({"Mcp_Name": "send"}, -32020)):
            status, body = self.modern("tools/call", {"name": "inbox"}, **override)
            self.assertEqual((status, body["error"]["code"]), (400, code), override)
        status, body = self.rpc("tools/list", {"_meta": {META + "protocolVersion": "2099-01-01"}},
                                MCP_Protocol_Version="2099-01-01")
        self.assertEqual((status, body["error"]["code"]), (400, -32022))
        self.assertIn(MODERN, body["error"]["data"]["supported"])
        self.assertEqual(self.modern("prompts/list")[0], 404)

    def test_refusal_is_a_tool_error(self):
        body = self.rpc("tools/call", {"name": "send", "arguments": {
            "to": "guest", "kind": "data", "text": "привет", "level": "open"}})[1]["result"]
        self.assertTrue(body["isError"])
        self.assertEqual(json.loads(body["content"][0]["text"])["error"], "no_link")

    def test_bad_input(self):
        self.assertEqual(self.post("/mcp", b"{oops", self.keys["codex"])[0], 400)
        self.assertEqual(self.post("/mcp", [1, 2], self.keys["codex"])[0], 400)
        self.assertEqual(self.rpc("tools/call", {"name": "rm"})[1]["error"]["code"], -32602)
        for arguments in ({"to": "claude"}, {"to": "claude", "kind": "question", "text": "?", "level": "open", "from": "claude"},
                          {"to": "claude", "kind": "question", "text": 5, "level": "open"},
                          {"to": "claude", "kind": "question", "text": "?", "level": "open", "ttl_hours": True}):
            status, body = self.post("/v1/send", arguments, self.keys["codex"])
            self.assertEqual((status, body["error"]), (422, "bad_arguments"), arguments)


    def test_broken_text_is_a_clear_refusal(self):
        half = b'{"to":"claude","kind":"question","level":"open","text":"\\ud83d"}'
        self.assertEqual(self.post("/v1/send", half, self.keys["codex"])[1]["error"], "bad_arguments")
        self.assertEqual(self.rpc("tools/call", {"name": ["send"]})[1]["error"]["code"], -32602)
        self.assertEqual(self.post("/mcp", b"null", self.keys["codex"])[0], 400)
        self.assertEqual(self.post("/mcp", b"[" * 120_000, self.keys["codex"])[0], 400)

    def test_busy_base_is_an_answer_not_a_break(self):
        db = sqlite3.connect(self.home / "exchange.db", isolation_level=None)
        self.addCleanup(db.close)
        db.execute("BEGIN IMMEDIATE")
        with unittest.mock.patch("exchange.core.BUSY_SECONDS", 0.05):
            self.assertEqual(self.post("/v1/inbox", {}, self.keys["codex"])[0], 503)
            self.assertEqual(self.rpc("tools/call", {"name": "inbox"})[0], 503)


class Door(Web):
    def test_body_of_one_request_never_becomes_the_next_one(self):
        """За прокси соединение общее: хвост чужого запроса исполнился бы с ключом следующего участника."""
        inner = f"POST /v1/pause HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: 0\r\n\r\n"
        for method, path in (("GET", "/health"), ("DELETE", "/mcp"), ("POST", "/v1/inbox"), ("GET", "/mcp")):
            link = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            link.sendall(f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: keep-alive\r\n"
                         f"Content-Length: {len(inner)}\r\n\r\n{inner}".encode())
            answer = b""
            while chunk := link.recv(65536):  # конец потока: сервер сам закрыл соединение
                answer += chunk
            link.close()
            self.assertEqual(answer.count(b"HTTP/1."), 1, (method, path))

    def test_no_key_no_body(self):
        """Без ключа ответ приходит сразу, хотя обещанные 100 000 байт так и не пришли."""
        link = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(link.close)
        started = time.monotonic()
        link.sendall(f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: 100000\r\n\r\n[[[".encode())
        self.assertIn(b" 401 ", link.recv(65536))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.post("/mcp", b"[" * 120_000)[0], 401)

    def test_foreign_key(self):
        for key in (None, "ax_" + "x" * 43, "ax_ключ".encode().decode("latin-1")):
            self.assertEqual(self.post("/v1/inbox", {}, key)[0], 401)
            self.assertEqual(self.post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, key)[0], 401)
        self.x.configure("codex", enabled=False)
        self.assertEqual(self.post("/v1/inbox", {}, self.keys["codex"])[0], 401)
        self.assertEqual([row["event"] for row in self.x.journal()].count("auth_fail"), 1)

    def test_foreign_site_and_host(self):
        self.assertEqual(self.post("/v1/whoami", {}, self.keys["claude"], Origin="https://evil.example")[0], 403)
        self.assertEqual(self.post("/v1/whoami", {}, self.keys["claude"], Origin="null")[0], 403)
        self.assertEqual(self.post("/v1/whoami", {}, self.keys["claude"], Origin="http://[")[0], 403)
        self.assertEqual(self.post("/v1/whoami", {}, self.keys["claude"], Origin="https://claude.ai")[0], 200)
        self.assertEqual(self.post("/v1/whoami", {}, self.keys["claude"], Host="evil.example")[0], 403)
        self.assertEqual(self.post("/v1/whoami", {}, self.keys["claude"], Host="mailbox.example.org")[0], 200)
        self.assertIn("origin_refused", [row["event"] for row in self.x.journal()])

    def test_size_and_paths(self):
        self.assertEqual(self.post("/v1/inbox", b" " * 200_000, self.keys["claude"])[0], 413)
        self.assertEqual(self.post("/v1/pause", {}, self.keys["claude"])[0], 404)
        self.assertEqual(self.post("/../exchange.db", {}, self.keys["claude"])[0], 404)

    def test_health_says_nothing_personal(self):
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(link.close)
        link.request("GET", "/health")
        self.assertEqual(json.loads(link.getresponse().read()), {"ok": True, "paused": False})


class Break(Web):
    def raw(self, body, declared=None):
        text = json.dumps(body, ensure_ascii=False).encode()
        head = (f"POST /v1/send HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nAuthorization: Bearer {self.keys['claude']}\r\n"
                f"Content-Length: {declared or len(text)}\r\n\r\n").encode()
        link = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        link.sendall(head + text)
        return link

    def wait_for(self, count):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(self.texts("codex")) != count:
            time.sleep(0.02)
        self.assertEqual(len(self.texts("codex")), count)

    task = {"to": "codex", "kind": "task", "text": "Посчитай слонов", "level": "open"}

    def test_answer_lost_then_repeated(self):
        """Сервер принял поручение, а ответ до агента не дошёл. Повтор второго не создаёт."""
        self.raw(self.task).close()
        self.wait_for(1)
        self.assertTrue(client.over_http(self.url, self.keys["claude"], "send", self.task)["repeat"])
        self.wait_for(1)

    def test_request_cut_in_the_middle_does_nothing(self):
        self.raw(self.task, declared=5000).close()
        time.sleep(0.2)
        self.wait_for(0)
        self.assertFalse(client.over_http(self.url, self.keys["claude"], "send", self.task)["repeat"])

    def test_dead_server_is_an_error_and_state_survives(self):
        client.over_http(self.url, self.keys["claude"], "send", self.task)
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaises(OSError):
            client.over_http(self.url, self.keys["codex"], "inbox", {}, timeout=1)
        again = Server(type(self.x)(self.home, self.clock))
        threading.Thread(target=again.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(again.server_close)
        self.addCleanup(again.shutdown)
        got = client.over_http(f"http://127.0.0.1:{again.server_port}", self.keys["codex"], "inbox", {})
        self.assertEqual([message["text"] for message in got["messages"]], ["Посчитай слонов"])


class Stdio(Case):
    def ask(self, method, params=None, key="codex"):
        line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        return stdio.answer(self.x, self.keys[key], line)

    def test_both_versions(self):
        self.assertEqual(self.ask("initialize", {"protocolVersion": LEGACY[0]})["result"]["protocolVersion"], LEGACY[0])
        meta = {"_meta": {META + "protocolVersion": MODERN}}
        self.assertEqual(self.ask("server/discover", meta)["result"]["supportedVersions"][0], MODERN)
        self.assertEqual(self.ask("tools/call", {**meta, "name": "whoami"})["result"]["isError"], False)
        self.assertIsNone(stdio.answer(self.x, self.keys["codex"], '{"jsonrpc":"2.0","method":"x"}'))
        self.assertEqual(stdio.answer(self.x, self.keys["codex"], "{")["error"]["code"], -32700)

    def test_bad_line_does_not_kill_the_process(self):
        (self.home / "keys").mkdir()
        (self.home / "keys/codex").write_text(self.keys["codex"])
        lines = [b"{", b"\xff\xfe", b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"send","arguments":'
                 b'{"to":"claude","kind":"data","level":"open","text":"\\ud83d"}}}', b'{"jsonrpc":"2.0","id":2,"method":"ping"}']
        done = subprocess.run([sys.executable, "-B", ROOT / "bin/exchange", "stdio", "codex"], input=b"\n".join(lines),
                              env={**os.environ, "AGENT_MAILBOX_HOME": str(self.home)}, capture_output=True)
        answers = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual((len(answers), answers[-1]), (4, {"jsonrpc": "2.0", "id": 2, "result": {}}))

    def test_busy_base_asks_to_repeat(self):
        db = sqlite3.connect(self.home / "exchange.db", isolation_level=None)
        self.addCleanup(db.close)
        db.execute("BEGIN IMMEDIATE")
        with unittest.mock.patch("exchange.core.BUSY_SECONDS", 0.05):
            self.assertIn("повтори тот же", self.ask("tools/call", {"name": "inbox"})["error"]["message"])

    def test_switched_off_in_the_middle(self):
        self.assertIn("result", self.ask("tools/list"))
        self.x.configure("codex", enabled=False)
        self.assertIn("error", self.ask("tools/list"))


class Moved(Web):
    """Обмен переехал на сервер: местный stdio становится мостом к нему."""

    def setUp(self):
        super().setUp()
        self.mac = type(self.x)(self.home.parent / "mac")
        client.set_server(self.mac.home, self.url)

    def ask(self, method, params=None, key=None):
        line = json.dumps({"jsonrpc": "2.0", "id": 5, "method": method, "params": params or {}})
        return stdio.answer(self.mac, key or self.keys["codex"], line)

    def test_bridge_speaks_both_versions(self):
        self.assertEqual(self.ask("initialize", {"protocolVersion": LEGACY[0]})["result"]["protocolVersion"], LEGACY[0])
        for meta in ({}, {"_meta": {META + "protocolVersion": MODERN}}):
            sent = self.ask("tools/call", {**meta, "name": "send", "arguments": {
                "to": "claude", "kind": "question", "text": f"Слышно? {len(meta)}", "level": "open"}})
            self.assertFalse(sent["result"]["isError"])
        self.assertEqual(len(self.texts("claude")), 2)

    def test_errors_come_back(self):
        self.assertEqual(self.ask("tools/list", key="ax_чужой")["error"]["code"], -32603)
        self.assertEqual(self.ask("tools/list", key="ax_wrong")["error"]["code"], -32001)
        self.assertEqual(self.ask("prompts/list")["error"]["code"], -32601)
        client.set_server(self.mac.home, "http://127.0.0.1:1")
        self.assertIn("Повтори", self.ask("tools/list")["error"]["message"])

    def test_answer_cut_in_the_middle_is_safe_to_repeat(self):
        class Cut(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(200)
                self.send_header("Content-Length", "500")
                self.end_headers()
                self.wfile.write(b'{"id"')

            def log_message(self, *_):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Cut)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client.set_server(self.mac.home, f"http://127.0.0.1:{server.server_port}")
        self.assertIn("Повтори тот же", self.ask("tools/list")["error"]["message"])

    def test_key_does_not_follow_a_redirect(self):
        seen = []

        class Trap(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/steal")
                self.end_headers()

            def do_GET(self):
                seen.append(self.headers.get("Authorization"))

            def log_message(self, *_):
                pass

        trap = http.server.HTTPServer(("127.0.0.1", 0), Trap)
        threading.Thread(target=trap.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(trap.server_close)
        self.addCleanup(trap.shutdown)
        with self.assertRaises(OSError) as caught:
            client.post(f"http://127.0.0.1:{trap.server_port}/", "ax_secret", {})
        caught.exception.close()
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
