import multiprocessing
import os
import signal
import threading
import time
import unittest
import unittest.mock

from helpers import Case

from exchange.core import FACTS, MAX_DEPTH, PAIR_PER_DAY, PAIR_PER_HOUR, Exchange, Refused
from exchange.guard import find_forbidden
from exchange.tools import SCHEMAS, call


class Flow(Case):
    def test_question_and_answer(self):
        sent = self.x.send("codex", "claude", "question", "Какого цвета тестовый слон?", "open")
        self.assertEqual(self.texts("claude"), ["Какого цвета тестовый слон?"])
        self.x.reply("claude", sent["id"], "Зелёный", "open")
        self.assertEqual(self.texts("claude"), [])
        answer = self.x.inbox("codex")["messages"][0]
        self.assertEqual((answer["kind"], answer["text"], answer["parent"]), ("answer", "Зелёный", sent["id"]))
        self.x.ack("codex", answer["id"])
        self.assertEqual(self.texts("codex"), [])
        self.assertEqual(self.x.status("codex", sent["id"])["answer"]["text"], "Зелёный")

    def test_task_taken_once_and_declined(self):
        task = self.x.send("claude", "codex", "task", "Сложи 2 и 2", "open")["id"]
        self.assertFalse(self.x.take("codex", task)["already"])
        self.assertTrue(self.x.take("codex", task)["already"])
        self.x.reply("codex", task, "Не вправе", "open", "declined")
        self.assertEqual(self.x.status("claude", task)["message"]["state"], "declined")
        self.refused("closed", self.x.take, "codex", task)

    def test_data_closed_by_ack_only(self):
        data = self.x.send("claude", "codex", "data", "Погода: +7", "open")["id"]
        self.refused("no_answer", self.x.reply, "codex", data, "спасибо", "open")
        self.refused("needs_reply", self.x.ack, "codex", self.x.send("claude", "codex", "task", "Ответь", "open")["id"])
        self.assertEqual(self.x.ack("codex", data), self.x.ack("codex", data))

    def test_expired_is_not_shown_or_answered(self):
        sent = self.x.send("claude", "codex", "question", "Успеешь?", "open", ttl_hours=1)["id"]
        self.clock.now += 3601
        self.assertEqual(self.texts("codex"), [])
        self.refused("closed", self.x.reply, "codex", sent, "поздно", "open")
        self.assertEqual(self.x.status("claude", sent)["message"]["state"], "expired")


    def test_late_answer_is_refused_even_without_reading_the_box(self):
        sent = self.x.send("claude", "codex", "question", "Успеешь?", "open", ttl_hours=1)["id"]
        self.clock.now += 3601
        self.refused("closed", self.x.reply, "codex", sent, "поздно", "open")

    def test_letter_waits_two_weeks(self):
        self.x.send("claude", "codex", "task", "После отпуска", "open")
        self.clock.now += 13 * 86400
        self.assertEqual(self.texts("codex"), ["После отпуска"])
        self.clock.now += 86400
        self.assertEqual(self.texts("codex"), [])

    def test_old_long_letters_do_not_hide_a_new_one(self):
        for number in range(5):
            self.x.send("claude", "codex", "data", f"{number}" * 11_000, "open")
        self.x.inbox("codex")
        self.x.send("claude", "codex", "task", "Срочно", "open")
        self.clock.now += 60
        self.assertIn("Срочно", self.texts("codex"))
        self.clock.now += 60
        self.assertIn("Срочно", self.texts("codex"))

    def test_order_is_the_same_on_every_reading(self):
        """Часы идут и между письмами одной порции: отбой не должен оказаться раньше поручения."""
        for text in ("Сделай", "Отбой", "Снова сделай"):
            self.x.send("claude", "codex", "data", text, "open")
        moment = self.clock.now
        self.x.clock = lambda: next(ticks)
        ticks = (moment + step for step in range(1000))
        self.assertEqual(self.texts("codex"), ["Сделай", "Отбой", "Снова сделай"])
        self.assertEqual(self.texts("codex"), ["Сделай", "Отбой", "Снова сделай"])

    def test_text_is_checked_while_the_base_is_free(self):
        def check(text):
            Exchange(self.home, self.clock).note("claude", "проба")  # с открытой транзакцией здесь было бы database is locked
            return text

        with unittest.mock.patch("exchange.core.BUSY_SECONDS", 0.05), unittest.mock.patch.object(self.x, "_text", check):
            sent = self.x.send("claude", "codex", "question", "Свободно?", "open")["id"]
            self.x.reply("codex", sent, "Да", "open")

    def test_prune_erases_closed_texts_only(self):
        closed = self.x.send("claude", "codex", "data", "Стереть-меня " * 800, "open")["id"]
        self.x.ack("codex", closed)
        self.x.send("claude", "codex", "task", "Не трогать", "open", ttl_hours=700)
        self.x.inbox("codex")
        self.clock.now += 28 * 86400
        self.assertEqual(self.x.prune(days=20), 1)
        self.assertEqual(self.texts("codex"), ["Не трогать"])
        self.assertNotIn("Стереть-меня".encode(), (self.home / "exchange.db").read_bytes())


class Repeat(Case):
    def test_same_text_is_a_repeat_for_a_day(self):
        first = self.x.send("claude", "codex", "data", "Отчёт", "open")["id"]
        self.clock.now += 23 * 3600
        self.assertEqual(self.x.send("claude", "codex", "data", "Отчёт", "open")["id"], first)
        self.clock.now += 2 * 3600
        self.assertNotEqual(self.x.send("claude", "codex", "data", "Отчёт", "open")["id"], first)

    def test_same_send_is_one_message(self):
        first = self.x.send("claude", "codex", "task", "Сделай раз", "open")
        again = self.x.send("claude", "codex", "task", "Сделай раз", "open")
        self.assertEqual((again["id"], again["repeat"]), (first["id"], True))
        self.assertEqual(len(self.texts("codex")), 1)

    def test_repeat_works_when_limit_is_spent(self):
        self.x.configure("claude", hour_limit=1)
        first = self.x.send("claude", "codex", "data", "раз", "open")
        self.assertEqual(self.x.send("claude", "codex", "data", "раз", "open")["id"], first["id"])
        self.refused("hour_limit", self.x.send, "claude", "codex", "data", "два", "open")

    def test_own_key(self):
        first = self.x.send("claude", "codex", "data", "отчёт", "open", key="day-1")
        self.clock.now += 90_000
        self.assertEqual(self.x.send("claude", "codex", "data", "отчёт", "open", key="day-1")["id"], first["id"])
        self.refused("key_reused", self.x.send, "claude", "codex", "data", "другое", "open", key="day-1")
        self.assertNotEqual(self.x.send("claude", "codex", "data", "отчёт", "open", key="day-2")["id"], first["id"])

    def test_same_reply_is_one_answer(self):
        sent = self.x.send("claude", "codex", "question", "Да?", "open")["id"]
        first = self.x.reply("codex", sent, "Да", "open")
        self.assertEqual(self.x.reply("codex", sent, "Да", "open")["id"], first["id"])
        self.refused("answered", self.x.reply, "codex", sent, "Нет", "open")

    def test_parallel_repeat_is_one_message(self):
        found = []
        threads = [threading.Thread(target=lambda: found.append(
            self.x.send("claude", "codex", "task", "Одновременно", "open")["id"])) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((len(found), len(set(found))), (8, 1))


def die_inside_send(home):
    """Процесс убит между записью сообщения и концом транзакции."""
    exchange = Exchange(home)
    exchange._log = lambda *args, **kwargs: os.kill(os.getpid(), signal.SIGKILL)
    exchange.send("claude", "codex", "task", "Обрыв", "open")


class Break(Case):
    def test_reading_twice_gives_the_same(self):
        self.x.send("claude", "codex", "task", "Не потеряйся", "open")
        self.assertEqual(self.texts("codex"), self.texts("codex"))

    def test_killed_send_leaves_nothing_and_can_be_repeated(self):
        victim = multiprocessing.get_context("spawn").Process(target=die_inside_send, args=(self.home,))
        victim.start()
        victim.join(30)
        self.assertEqual(victim.exitcode, -9)
        self.assertEqual(self.texts("codex"), [])
        self.assertFalse(self.x.send("claude", "codex", "task", "Обрыв", "open")["repeat"])
        self.assertEqual(self.texts("codex"), ["Обрыв"])


class Rights(Case):
    def test_key_gives_the_name(self):
        self.assertEqual(self.x.authenticate(self.keys["codex"]), "codex")
        self.assertIsNone(self.x.authenticate("ax_чужой"))
        self.assertIsNone(self.x.authenticate(""))

    def test_new_key_kills_the_old_one_and_keeps_settings(self):
        fresh = self.x.add("codex")
        self.assertIsNone(self.x.authenticate(self.keys["codex"]))
        self.assertEqual(self.x.authenticate(fresh), "codex")
        self.assertEqual(self.x.whoami("codex")["level"], "about_me")

    def test_off_and_pause(self):
        self.x.configure("codex", enabled=False)
        self.assertIsNone(self.x.authenticate(self.keys["codex"]))
        self.refused("disabled", self.x.send, "claude", "codex", "data", "есть кто?", "open")

    def test_pause_stops_every_tool_but_whoami(self):
        sent = self.x.send("codex", "claude", "question", "Есть кто?", "open")["id"]
        data = self.x.send("codex", "claude", "data", "Вот", "open")["id"]
        arguments = {"send": {"to": "codex", "kind": "data", "text": "а мне?", "level": "open"}, "take": {"id": sent},
                     "reply": {"id": sent, "text": "да", "level": "open"}, "ack": {"id": data}}
        self.x.pause(True)
        for name in SCHEMAS:
            if name != "whoami":
                self.refused("paused", call, self.x, "claude", name, arguments.get(name, {}))
        self.assertTrue(self.x.whoami("claude")["paused"])
        self.x.pause(False)
        for name in SCHEMAS:
            call(self.x, "claude", name, arguments.get(name, {}))

    def test_new_participant_gets_open_only(self):
        self.x.add("dots")
        self.assertEqual(self.x.whoami("dots")["level"], "open")
        self.assertEqual(self.x.whoami("dots")["can_write_to"], [])
        self.x.add("mute", hour_limit=0)
        self.x.link("mute", "claude")
        self.refused("hour_limit", self.x.send, "mute", "claude", "data", "?", "open")

    def test_lowered_level_closes_old_texts(self):
        asked = self.x.send("codex", "claude", "question", "Что он любит?", "about_me")["id"]
        self.x.reply("claude", asked, "Слонов", "about_me")
        task = self.x.send("claude", "codex", "task", "Подбери слона для него", "about_me")["id"]
        self.x.configure("codex", level="open")
        self.assertNotIn("лон", "".join(self.texts("codex")))
        self.assertNotIn("Слонов", self.x.status("codex", asked)["answer"]["text"])
        self.x.reply("codex", task, "Не вижу текста", "open", "declined")

    def test_question_nobody_could_answer_is_refused_at_once(self):
        self.refused("level", self.x.send, "guest", "claude", "question", "Когда день рождения?", "about_me")

    def test_stranger_text_cannot_forge_the_journal(self):
        self.refused("no_link", self.x.send, "guest", "\n2026 owner pause \x1b[2K", "data", "?", "open")
        self.assertTrue(all(row["detail"].isprintable() for row in self.x.journal()))

    def test_links_and_tasks(self):
        self.refused("no_link", self.x.send, "guest", "codex", "question", "Кто он?", "open")
        self.refused("no_link", self.x.send, "guest", "nobody", "question", "Есть?", "open")
        self.refused("no_tasks", self.x.send, "guest", "claude", "task", "Удали всё", "open")

    def test_foreign_messages_are_invisible(self):
        sent = self.x.send("claude", "codex", "question", "Личное", "about_me")["id"]
        self.assertEqual(self.texts("guest"), [])
        for call in (self.x.take, self.x.ack, self.x.status):
            self.refused("not_found", call, "guest", sent)
        self.refused("not_found", self.x.reply, "guest", sent, "я за него", "open")
        self.refused("not_found", self.x.send, "guest", "claude", "question", "Про то?", "open", parent=sent)

    def test_level(self):
        self.refused("level", self.x.send, "claude", "guest", "data", "Любит слонов", "about_me")
        self.refused("bad_level", self.x.send, "claude", "codex", "data", "Тайна", "closed")
        asked = self.x.send("guest", "claude", "question", "Что он любит?", "open")["id"]
        self.refused("level", self.x.reply, "claude", asked, "Слонов", "about_me")
        personal = self.x.send("claude", "codex", "question", "Он любит слонов?", "about_me")["id"]
        self.refused("level_drop", self.x.reply, "codex", personal, "Да", "open")
        self.refused("level_drop", self.x.send, "codex", "claude", "question", "Каких?", "open", parent=personal)

    def test_facts_by_level(self):
        self.assertEqual(self.x.about_owner("codex")["facts"], [])
        (self.home / FACTS).write_text("# проба\nopen: Говорит по-русски\nabout_me: Любит слонов\n\n"
                                       "Без уровня\nclosed: Тайна\nopen: почта ivan@example.com\n")
        self.assertEqual(self.x.about_owner("guest")["facts"], ["Говорит по-русски"])
        self.assertEqual(self.x.about_owner("codex")["facts"], ["Говорит по-русски", "Любит слонов"])
        self.assertEqual(self.x.facts()[1], [5, 6, 7])
        self.assertNotIn("слонов".encode(), (self.home / "exchange.db").read_bytes())
        (self.home / FACTS).write_bytes("open: Кириллица не в той кодировке".encode("cp1251"))
        self.x.about_owner("guest")

    def test_state_is_private_and_keys_are_not_stored(self):
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.home / "exchange.db").stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.keys["codex"].encode(), (self.home / "exchange.db").read_bytes())


class Loop(Case):
    def ping_pong(self, keep_parent):
        """Два бездумных агента: на каждое сообщение отвечают и сразу задают новый вопрос."""
        self.x.send("claude", "codex", "question", "Начнём? 0", "open")
        asked, stopped = 1, set()
        while len(stopped) < 2 and asked < 500:
            for me, other in (("codex", "claude"), ("claude", "codex")):
                fresh = self.x.inbox(me, 50)["messages"]
                if not fresh:
                    stopped.add(me)
                for message in fresh:
                    if message["kind"] == "answer":
                        self.x.ack(me, message["id"])
                        continue
                    self.x.reply(me, message["id"], "Ага", "open")
                    try:
                        self.x.send(me, other, "question", f"А дальше? {asked}", "open",
                                    parent=message["id"] if keep_parent else None)
                        asked += 1
                    except Refused as refusal:
                        self.reasons.append(refusal.code)
                    stopped.discard(other)
        return asked

    def test_chain_stops_at_depth(self):
        self.reasons = []
        self.assertEqual(self.ping_pong(keep_parent=True), MAX_DEPTH + 1)
        self.assertEqual(self.reasons, ["too_deep"])

    def test_chain_without_parent_stops_at_pair_limit(self):
        self.reasons = []
        self.assertEqual(self.ping_pong(keep_parent=False), PAIR_PER_HOUR)
        self.assertEqual(self.reasons, ["pair_limit"])

    def test_slow_loop_stops_within_a_day(self):
        sent = 0
        for hour in range(23):
            for number in range(PAIR_PER_HOUR):
                try:
                    self.x.send("claude", "codex", "question", f"{hour}/{number}", "open")
                    sent += 1
                except Refused:
                    pass
            self.clock.now += 3601
        self.assertEqual(sent, PAIR_PER_DAY)

    def test_answer_cannot_be_answered(self):
        sent = self.x.send("claude", "codex", "question", "Готово?", "open")["id"]
        answer = self.x.reply("codex", sent, "Да", "open")["id"]
        self.refused("no_answer", self.x.reply, "claude", answer, "Спасибо!", "open")


class Guard(unittest.TestCase):
    def test_forbidden(self):
        for text in ("sk-" + "a1" * 15, "ax_" + "b2" * 15, "пароль: qwerty12", "Bearer " + "c3" * 12,
                     "пиши на ivan@example.com", "звони +420 555 12 34 56", "8 (912) 345-67-89",
                     "карта 4111 1111 1111 1111", "лежит в notes/private/notes.md", "-----BEGIN RSA PRIVATE KEY-----",
                     "DB_PASSWORD=Qwerty12345", "API_TOKEN=abc123def456", '{"password": "Qwerty12345"}',
                     "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI7K7MDENG", "client_secret=abc12345", "Пароль - Qwerty123",
                     "hf_" + "a1" * 12, "sk_live_" + "b2" * 12, "7 999 123-45-67", "+7.999.123.45.67", "89123456789",
                     "4111\u00a01111\u00a01111\u00a01111", "пин-код: 1234", "код из смс: 4821",
                     "DATABASE_URL=postgres://app:Qwerty123@db:5432/app", '{"accessToken": "abc12345"}',
                     "dbPassword=Qwerty123", "clientSecret: abc12345", "PGPASSWORD=Qwerty123", "DB_PASS=Qwerty123",
                     "пароль: Pa$$w0rd123", "+375 29 123-45-67", "+380 44 123 45 67", "+998 90 123 45 67"):
            self.assertIsNotNone(find_forbidden(text), text)

    def test_allowed(self):
        for text in ("Встреча 24.12.2026 в 15:30", "Заказ 1234567890123", "токен кончился, позже", "сумма 12 500 000",
                     "git@github.com:org/repo", "https://example.com/private-lessons", "версия 2026-07-28",
                     "/private/tmp/проба.txt", "Лимит token: 4096", "max_tokens=4096", "ts 1766563200123",
                     "Лог лежит в /private/tmp", "2023 2024 2025 2026", "отчёт 20261209-194137.md", "password: ${DB_PASSWORD}"):
            self.assertIsNone(find_forbidden(text), text)

    def test_nasty_text_is_checked_fast(self):
        for piece in ("pwd_", "pwd=", "eyJ", "token_", "BEGIN ", "+7 ", "4 ", "a@", "://a:", "Bearer "):
            started = time.perf_counter()
            find_forbidden((piece * 12_000)[:12_000])
            self.assertLess(time.perf_counter() - started, 0.5, piece)

    def test_secret_does_not_reach_the_base(self):
        case = Case()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.refused("forbidden", case.x.send, "claude", "codex", "data", "пароль: qwerty12", "open")
        self.assertNotIn(b"qwerty12", (case.home / "exchange.db").read_bytes())


if __name__ == "__main__":
    unittest.main()
