"""Подключение одной командой: повтор, занятое имя, снятие, пробуждение. Поддельные агенты вместо настоящих."""

import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

from helpers import ROOT, Case

from exchange import agents, client
from exchange.core import Refused, key_hash, new_key
from exchange.server import Server


class Enroll(Case):
    def test_repeat_changes_nothing_and_a_foreign_key_is_refused(self):
        digest = key_hash(new_key())
        self.assertTrue(self.x.enroll("hermes", digest, ("claude",)))
        self.x.link("claude", "hermes", tasks=True)
        before = len(self.x.journal(100))
        self.assertFalse(self.x.enroll("hermes", digest, ("claude",)))
        self.assertEqual(len(self.x.journal(100)), before)
        people = {person["name"]: person for person in self.x.participants()}
        self.assertEqual(people["hermes"]["links"], [{"to": "claude", "tasks": False}])
        self.assertIn({"to": "hermes", "tasks": True}, people["claude"]["links"])  # поручения, открытые владельцем, целы
        self.assertEqual(people["hermes"]["level"], "open")
        self.refused("taken", self.x.enroll, "hermes", key_hash(new_key()))
        self.refused("taken", self.x.enroll, "guest", key_hash(new_key()))

    def test_unknown_peer_leaves_no_trace(self):
        self.refused("unknown", self.x.enroll, "hermes", key_hash(new_key()), ("claude", "nobody"))
        self.assertNotIn("hermes", {person["name"] for person in self.x.participants()})

    def test_owner_switched_off_stays_off(self):
        key = new_key()
        self.x.enroll("hermes", key_hash(key))
        self.x.configure("hermes", enabled=False)
        self.refused("disabled", self.x.enroll, "hermes", key_hash(key))
        self.assertIsNone(self.x.authenticate(key))

    def test_retire_and_come_back(self):
        old, new = new_key(), new_key()
        self.x.enroll("hermes", key_hash(old), ("claude", "codex"))
        self.refused("taken", self.x.retire, "hermes", key_hash(new))  # похожее имя с чужой машины не погасить
        self.assertEqual(self.x.authenticate(old), "hermes")
        self.x.retire("hermes", key_hash(old))
        self.x.retire("hermes", key_hash(old))
        self.assertIsNone(self.x.authenticate(old))
        self.refused("no_link", self.x.send, "claude", "hermes", "question", "Ты тут?", "open")
        self.x.enroll("hermes", key_hash(new), ("claude",))
        self.assertEqual(self.x.authenticate(new), "hermes")
        self.refused("no_link", self.x.send, "codex", "hermes", "question", "Ты тут?", "open")

    def test_owner_ban_survives_leaving(self):
        key = new_key()
        self.x.enroll("hermes", key_hash(key))
        self.x.configure("hermes", enabled=False)
        self.x.retire("hermes", key_hash(key))
        self.refused("disabled", self.x.enroll, "hermes", key_hash(new_key()))

    def test_mail_spelled_out_is_still_mail(self):
        for text in ("пиши на имя собака example точка org", "name (at) example (dot) org", "name @ example.org",
                     "name[at]example.org"):
            self.refused("forbidden", self.x.send, "claude", "guest", "data", text, "open")
        for text in ("Собака точка зрения не меняет", "встреча @ офис. Потом обед", "Моя собака любит кости. Точка."):
            self.x.send("claude", "guest", "data", text, "open")

    def test_waiting_counts_what_needs_a_wake(self):
        asked = self.x.send("claude", "guest", "question", "Сколько будет 2 и 2?", "open")["id"]
        first = self.x.whoami("guest")["waiting"]
        self.assertEqual(first["count"], 1)
        self.x.inbox("guest")
        self.x.take("guest", asked)
        self.assertEqual(self.x.whoami("guest")["waiting"], first)  # прочитал и упал - письмо всё ещё ждёт
        self.x.reply("guest", asked, "4", "open")
        self.assertEqual(self.x.whoami("guest")["waiting"]["count"], 0)
        self.assertEqual(self.x.whoami("claude")["waiting"]["count"], 0)  # ответ не будит того, кто спрашивал


class Wake(unittest.TestCase):
    def loop(self, states, start):
        """Прогнать обходы по списку состояний ящика; часы идут на 20 секунд за обход."""
        now, seen = [0.0], iter(states)

        def whoami():
            state = next(seen, None)
            if state is None:
                raise KeyboardInterrupt
            if isinstance(state, Exception):
                raise state
            count, last, *paused = state
            return {"level": "open", "paused": bool(paused), "waiting": {"count": count, "last": last}}

        with self.assertRaises(KeyboardInterrupt):
            agents.wake(whoami, lambda: start(now[0]), sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
                        clock=lambda: now[0], say=lambda text: None)

    def test_empty_box_never_starts_a_model(self):
        self.loop([(0, 0)] * 50 + [(0, 7)] * 50, lambda now: self.fail("модель запущена без письма"))

    def test_stuck_letter_is_tried_six_times_then_left(self):
        starts = []
        self.loop([(1, 5)] * 10_000, lambda now: starts.append(now) or 1)
        self.assertEqual([round(b - a) for a, b in zip(starts, starts[1:])], [60, 300, 1800, 21_600, 86_400])

    def test_new_letter_starts_at_once(self):
        starts = []
        self.loop([(1, 5), (2, 6), (0, 6), (1, 8)], lambda now: starts.append(now) or 0)
        self.assertEqual(starts, [0, 20, 60])

    def test_pause_and_lost_server(self):
        starts = []
        self.loop([(1, 5, True), OSError("нет связи"), Refused("busy", "занято"), (1, 5)], lambda now: starts.append(now) or 0)
        self.assertEqual(starts, [140])

    def test_personal_level_is_never_answered_without_a_human(self):
        me = {"level": "about_me", "paused": False, "waiting": {"count": 1, "last": 1}}
        with self.assertRaises(Refused):
            agents.wake(lambda: me, lambda: self.fail("запущен"), once=True)

    def test_run_is_stopped_with_its_children(self):
        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch.object(agents, "RUN_SECONDS", -29.5):
            mark = Path(folder) / "жив"
            code = agents.run_turn(["/bin/sh", "-c", f"(sleep 2; touch '{mark}') & wait"], Path(folder) / "empty")
            self.assertEqual(code, 124)
            threading.Event().wait(2.2)
            self.assertFalse(mark.exists())


class Commands(unittest.TestCase):
    """Без человека агенту нельзя дать ничего, кроме обмена, а в терминале письма наружу подтверждает владелец."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)

    def test_claude(self):
        line = agents.one_turn(self.home, "claude", {"kind": "claude"})
        self.assertEqual(line[line.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", line)
        self.assertNotIn("mcp__exchange__send", line[line.index("--allowedTools") + 1])
        line = agents.terminal("claude", "claude")
        self.assertIn("mcp__exchange__send", json.loads(line[line.index("--settings") + 1])["permissions"]["ask"])

    def test_codex(self):
        line = agents.one_turn(self.home, "codex", {"kind": "codex"})
        for flag in ("--ignore-user-config", "--ephemeral", "shell_tool", "unified_exec", "view_image", "read-only"):
            self.assertIn(flag, line)
        self.assertIn(f"CODEX_HOME={self.home / 'codex'}", line)  # личные правила из общего каталога не попадут в ход
        self.assertFalse([part for part in line if "enabled_tools" in part and "send" in part])
        self.assertIn('mcp_servers.exchange.tools.send.approval_mode="prompt"', agents.terminal("codex", "codex"))

    def test_other_needs_its_own_command(self):
        with self.assertRaises(Refused):
            agents.one_turn(self.home, "kimi", {"kind": "other"})
        for kind in ("other", "claude", "codex"):  # своя команда заменяет и встроенный ход
            line = agents.one_turn(self.home, "kimi", {"kind": kind, "wake": "позвать 'живую сессию'"})
            self.assertEqual(line, ["позвать", "живую сессию", agents.PROMPT])


class Join(unittest.TestCase):
    """Две машины: сервер с базой и «ноутбук», где живёт агент. Команда владельца идёт на сервер сама."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.laptop, self.box = ({**os.environ, "AGENT_MAILBOX_HOME": str(self.root / name), "HOME": str(self.root),
                                  "PATH": f"{self.root}:{os.environ['PATH']}"} for name in ("laptop", "box"))
        fake = self.root / "systemctl"
        fake.write_text(f"#!/bin/sh\necho \"$@\" >> '{self.root}/systemctl.log'\n")
        fake.chmod(0o755)
        for name in ("claude", "dots"):
            self.run_it(self.box, "add", name)

    def run_it(self, env, *args, code=0):
        done = subprocess.run([sys.executable, "-B", ROOT / "bin/exchange", *args], env=env, text=True, capture_output=True)
        self.assertEqual(done.returncode, code, done.stderr + done.stdout)
        self.assertNotRegex(done.stdout + done.stderr, r"ax_[\w-]{20}")
        return done.stdout + done.stderr

    def serve(self):
        from exchange.core import Exchange
        server = Server(Exchange(self.root / "box"))
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        admin = f"/usr/bin/env AGENT_MAILBOX_HOME={self.root / 'box'} {sys.executable} -B {ROOT / 'bin/exchange'}"
        self.run_it(self.laptop, "moved", f"http://127.0.0.1:{server.server_port}", "--admin", admin)

    def test_join_twice_talk_and_leave(self):
        self.serve()
        echo = self.root / "agent.sh"
        echo.write_text(f"#!/bin/sh\necho разбужен >> '{self.root}/woken'\n")
        echo.chmod(0o755)
        line = ("join", "kimi", "--as", "other", "--with", "claude,dots", "--wake", str(echo))
        first = self.run_it(self.laptop, *line)
        self.assertIn("связь с обменом проверена", first)
        key = (self.root / "laptop/keys/kimi").read_text()
        self.run_it(self.laptop, *line)
        self.assertEqual((self.root / "laptop/keys/kimi").read_text(), key)
        self.assertFalse((self.root / "box/keys/kimi").exists())  # сам ключ на сервер не попал
        self.assertRegex(self.run_it(self.laptop, "list"), r"kimi +включён +open .*пишет: claude, dots")

        self.run_it(self.laptop, "wake", "kimi", "--once")
        self.assertFalse((self.root / "woken").exists())
        self.run_it(self.box, "call", "claude", "send", "to=kimi", "kind=question", "level=open", "text=Ты тут?")
        self.run_it(self.laptop, "wake", "kimi", "--once")
        self.assertTrue((self.root / "woken").exists())

        self.run_it(self.laptop, "leave", "kimi")
        self.assertFalse((self.root / "laptop/keys/kimi").exists())
        self.assertRegex(self.run_it(self.box, "list"), r"kimi +снят .*пишет: никому")
        self.run_it(self.laptop, "wake", "kimi", "--once", code=1)
        self.run_it(self.laptop, "leave", "kimi", code=1)
        self.run_it(self.laptop, *line)  # вернуть той же командой
        self.assertNotEqual((self.root / "laptop/keys/kimi").read_text(), key)

    def test_taken_name_keeps_the_working_one(self):
        self.serve()
        self.run_it(self.laptop, "join", "claude", "--as", "other", code=4)
        self.assertFalse((self.root / "laptop/keys/claude").exists())
        self.assertIn('"you": "claude"', self.run_it(self.box, "call", "claude", "whoami"))
        self.run_it(self.laptop, "join", "kimi", "--as", "other", "--with", "nobody", code=1)
        self.run_it(self.laptop, "join", "kimi", "--as", "hermes", "--wake", "x", code=1)

    def test_lost_link_after_the_server_did_it(self):
        """Сервер записал участника, а ssh оборвался: ключ нельзя стирать, иначе имя пропало бы навсегда."""
        self.serve()
        url, admin = client.server_url(self.root / "laptop"), client.admin(self.root / "laptop")
        torn = self.root / "torn"
        torn.write_text(f"#!/bin/sh\n{shlex.join(admin)} \"$@\"\nexit 255\n")
        torn.chmod(0o755)
        client.set_server(self.root / "laptop", url, str(torn))
        self.run_it(self.laptop, "join", "kimi", "--as", "other", code=1)
        client.set_server(self.root / "laptop", url, shlex.join(admin))
        self.assertIn("связь с обменом проверена", self.run_it(self.laptop, "join", "kimi", "--as", "other"))
        client.set_server(self.root / "laptop", url, str(torn))
        self.run_it(self.laptop, "leave", "kimi", code=1)
        client.set_server(self.root / "laptop", url, shlex.join(admin))
        self.run_it(self.laptop, "leave", "kimi")

    def test_leave_touches_only_what_join_made_here(self):
        self.serve()
        self.run_it(self.box, "link", "claude", "dots", "--both", "--tasks")
        self.run_it(self.laptop, "leave", "claude", code=1)
        self.run_it(self.box, "leave", "claude", code=1)  # ключ здесь есть, но подключала его не команда join
        self.assertRegex(self.run_it(self.box, "list"), r"claude +включён .*dots \(поручения\)")

    def test_one_hermes_with_a_fresh_key(self):
        """Поддельный docker помнит, какой ключ положили в контейнер."""
        docker = self.root / "docker"
        docker.write_text(f"""#!/bin/sh
case "$*" in
  *whoami*) echo '{{"you": "hermes", "level": "open"}}';;
  *"auth status"*) echo 'openai-codex: logged in';;
  *"exec -i"*) cat > '{self.root}/seed';;
  *) echo "$@" >> '{self.root}/docker.log';;
esac
""")
        docker.chmod(0o755)
        self.run_it(self.box, "join", "hermes", "--as", "hermes")
        self.run_it(self.box, "join", "second", "--as", "hermes", code=1)
        self.assertNotIn("second", self.run_it(self.box, "list"))
        self.run_it(self.box, "newkey", "hermes")
        self.assertEqual(json.loads((self.root / "seed").read_text())["key"], (self.root / "box/keys/hermes").read_text())
        self.run_it(self.box, "leave", "hermes")
        self.assertIn("rm --stop --force hermes", (self.root / "docker.log").read_text())

    def test_same_machine_without_a_server(self):
        self.run_it(self.box, "join", "kimi", "--as", "other", "--with", "claude")
        self.assertIn('"to": "claude"', self.run_it(self.box, "call", "kimi", "whoami"))

    def test_open_hands_the_rest_to_the_agent(self):
        """Например, канал Telegram: exchange open claude --channels plugin:..."""
        fake = self.root / "claude"
        fake.write_text("#!/bin/sh\nfor one in \"$@\"; do echo \"[$one]\"; done\n")
        fake.chmod(0o755)
        self.run_it(self.box, "join", "claude", "--as", "claude", "--wake", "/usr/bin/true")
        extra = ["--channels", "plugin:telegram@claude-plugins-official", "-c", "два слова", "--name"]
        shown = self.run_it(self.box, "open", "claude", *extra).splitlines()
        self.assertEqual(shown[-len(extra):], [f"[{one}]" for one in extra])
        self.assertIn("[--mcp-config]", shown)
        self.assertIn("mcp__exchange__send", shown[shown.index("[--settings]") + 1])

    def test_owner_commands_reach_the_server_quoted(self):
        """ssh отдаёт строку оболочке: пробелы и скобки в аргументах не должны стать командами."""
        self.serve()
        shell = self.root / "ssh"
        shell.write_text(f"#!/bin/sh\nshift\nexport AGENT_MAILBOX_HOME='{self.root / 'box'}'\nexec /bin/sh -c \"$*\"\n")
        shell.chmod(0o755)
        client.set_server(self.root / "laptop", client.server_url(self.root / "laptop"),
                          f"{shell} server {sys.executable} -B {ROOT / 'bin/exchange'}")
        self.assertIn("claude", self.run_it(self.laptop, "list"))
        self.run_it(self.laptop, "off", f"claude; touch {self.root}/взлом", code=1)
        self.assertFalse((self.root / "взлом").exists())
        wrapped = self.root / "wrapper"
        wrapped.write_text(f"#!/bin/sh\nshift\nexec '{shell}' \"$@\"\n")
        wrapped.chmod(0o755)
        client.set_server(self.root / "laptop", client.server_url(self.root / "laptop"),
                          f"{wrapped} ssh server {sys.executable} -B {ROOT / 'bin/exchange'}")
        self.run_it(self.laptop, "off", f"claude; touch {self.root}/взлом", code=1)
        self.assertFalse((self.root / "взлом").exists())
        self.run_it(self.laptop, "off", "dots")
        self.assertIsNotNone(re.search(r"dots +ОТКЛЮЧЁН", self.run_it(self.box, "list")))


class Stranger(unittest.TestCase):
    def test_not_json_is_a_lost_link(self):
        """Вместо обмена ответил чужой прокси: это обрыв, который ждут, а не поломка, от которой падает служба."""
        for raw in (b"HTTP/1.0 200 OK\r\n\r\n<html>", b"what?\r\n\r\n"):
            listener = socket.create_server(("127.0.0.1", 0))
            self.addCleanup(listener.close)

            def once():
                link, _ = listener.accept()
                with link:
                    link.recv(4096)
                    link.sendall(raw)

            threading.Thread(target=once).start()
            with self.assertRaises(ConnectionError):
                client.over_http(f"http://127.0.0.1:{listener.getsockname()[1]}", "ax_test", "whoami", {})


class Address(unittest.TestCase):
    """Имя сервера с Mac может вести не к нему: идём на заданный адрес, но сертификат сверяется на имя."""

    def test_goes_to_the_address_and_checks_the_name(self):
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        hello = []

        def once():
            link, _ = listener.accept()
            with link:
                hello.append(link.recv(4096))

        thread = threading.Thread(target=once)
        thread.start()
        with tempfile.TemporaryDirectory() as folder:
            url = f"https://box.invalid:{listener.getsockname()[1]}"
            client.set_server(Path(folder), url, "ssh server exchange", "127.0.0.1")
            self.assertEqual(client.server_url(Path(folder)), url)
            self.assertEqual(client.admin(Path(folder)), ["ssh", "server", "exchange"])
            at = client.server_at(Path(folder))
        with self.assertRaises(OSError):
            client.over_http(url, "ax_test", "whoami", {}, at=at)
        thread.join(5)
        self.assertIn(b"box.invalid", hello[0])
        self.assertNotIn(b"ax_test", hello[0])


if __name__ == "__main__":
    unittest.main()
