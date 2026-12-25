"""Точка обмена: участники, права, сообщения, пределы. Всё состояние - один файл SQLite."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path

from .guard import find_forbidden

LEVELS = ("open", "about_me")  # «закрытое» через обмен не ходит вовсе, поэтому здесь его нет
KINDS = ("question", "data", "task")
ANSWERED = ("question", "task")
ACTIVE = ("new", "seen", "taken")
OUTCOMES = ("done", "declined")

MAX_TEXT = 12_000
MAX_DEPTH = 3
PAIR_PER_HOUR = 12
PAIR_PER_DAY = 40
HOUR_LIMIT = 20
REPEAT_WINDOW = 24 * 3600
BUSY_SECONDS = 15
TTL_HOURS = 24 * 14
MAX_TTL_HOURS = 24 * 30
INBOX_CHARS = 40_000
KEEP_DAYS = 30
FACTS = "about-me.txt"

NAME = re.compile(r"[a-z][a-z0-9-]{1,30}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS participants(
  name TEXT PRIMARY KEY, key_hash TEXT UNIQUE, level TEXT NOT NULL DEFAULT 'open',
  hour_limit INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS links(
  src TEXT NOT NULL, dst TEXT NOT NULL, tasks INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(src, dst));
CREATE TABLE IF NOT EXISTS messages(
  n INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL,
  kind TEXT NOT NULL, level TEXT NOT NULL, text TEXT NOT NULL, parent TEXT, depth INTEGER NOT NULL,
  dedup TEXT, digest TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'new', outcome TEXT,
  created REAL NOT NULL, expires REAL NOT NULL, seen REAL, taken REAL, closed REAL);
CREATE UNIQUE INDEX IF NOT EXISTS one_dedup ON messages(src, dedup) WHERE dedup IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS one_answer ON messages(parent) WHERE kind = 'answer';
CREATE INDEX IF NOT EXISTS inbox ON messages(dst, state);
CREATE TABLE IF NOT EXISTS journal(
  n INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, who TEXT NOT NULL, event TEXT NOT NULL,
  ref TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS journal_event ON journal(event, ts);
CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Refused(Exception):
    """Отказ, который агент должен увидеть: код для программы, текст для модели."""

    def __init__(self, code: str, text: str):
        super().__init__(text)
        self.code = code
        self.text = text


def default_home() -> Path:
    return Path(os.environ.get("AGENT_MAILBOX_HOME", Path.home() / ".local/share/agent-mailbox"))


def new_key() -> str:
    return f"ax_{secrets.token_urlsafe(32)}"


def check_name(name: str) -> None:
    if not NAME.fullmatch(name) or name in ("owner", "exchange"):
        raise Refused("bad_name", "имя: латиница в нижнем регистре, цифры, дефис, от 2 знаков")


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def stamp(moment: float | None) -> str | None:
    if moment is None:
        return None
    return dt.datetime.fromtimestamp(moment).astimezone().isoformat(timespec="seconds")


class Exchange:
    def __init__(self, home: Path | None = None, clock=time.time):
        self.home = Path(home or default_home())
        self.clock = clock
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.home.chmod(0o700)
        self.path = self.home / "exchange.db"
        self.path.touch(mode=0o600)
        with self._db() as db:
            db.executescript(SCHEMA)

    @contextlib.contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=BUSY_SECONDS, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")  # стёртый текст затирается и в файле, а не только в таблице
        try:
            yield db
        finally:
            db.close()

    @contextlib.contextmanager
    def _write(self):
        """Одна операция - одна транзакция: обрыв посередине не оставляет следов."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    def _log(self, db, who: str, event: str, ref: str | None = None, detail: str = "") -> None:
        # В отказах сюда попадают чужие строки: перевод строки в них выглядел бы отдельной записью.
        clean = "".join(char if char.isprintable() else "?" for char in detail[:300])
        db.execute("INSERT INTO journal(ts, who, event, ref, detail) VALUES(?,?,?,?,?)",
                   (self.clock(), who, event, ref, clean))

    # ---------- владелец ----------

    def add(self, name: str, level: str | None = None, hour_limit: int | None = None, digest: str | None = None) -> str:
        """Завести участника или сменить ему ключ. Ключ возвращается один раз, в базе только отпечаток.

        digest - отпечаток ключа, созданного на другой машине: сам ключ сюда тогда не попадает.
        """
        check_name(name)
        if digest is not None and not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise Refused("bad_hash", "отпечаток: 64 знака из 0-9 и a-f, его печатает exchange hash")
        if level is not None:
            self._level(level)
        key = "" if digest else new_key()
        digest = digest or key_hash(key)
        with self._write() as db:
            old = db.execute("SELECT * FROM participants WHERE name=?", (name,)).fetchone()
            if old:
                db.execute("UPDATE participants SET key_hash=?, level=?, hour_limit=? WHERE name=?",
                           (digest, level or old["level"], old["hour_limit"] if hour_limit is None else hour_limit, name))
            else:
                db.execute("INSERT INTO participants(name, key_hash, level, hour_limit, created) VALUES(?,?,?,?,?)",
                           (name, digest, level or "open", HOUR_LIMIT if hour_limit is None else hour_limit, self.clock()))
            self._log(db, "owner", "new_key" if old else "add", name)
        return key

    def enroll(self, name: str, digest: str, peers: tuple[str, ...] = ()) -> bool:
        """Подключить агента и открыть ему связи в обе стороны, без поручений. Повтор ничего не меняет.

        Чужой ключ под занятым именем не принимается: иначе новая машина молча отрезала бы работающего участника.
        """
        check_name(name)
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise Refused("bad_hash", "отпечаток: 64 знака из 0-9 и a-f, его печатает exchange hash")
        with self._write() as db:
            old = db.execute("SELECT * FROM participants WHERE name=?", (name,)).fetchone()
            if old and old["key_hash"] not in (None, digest):
                raise Refused("taken", f"имя «{name}» занято другим ключом. Возьми другое имя или смени ключ: "
                                       f"exchange newkey {name}")
            if old and not old["enabled"]:
                raise Refused("disabled", f"«{name}» отключён владельцем, вернуть: exchange on {name}")
            if old is None:
                db.execute("INSERT INTO participants(name, key_hash, level, hour_limit, created) VALUES(?,?,'open',?,?)",
                           (name, digest, HOUR_LIMIT, self.clock()))
            elif old["key_hash"] is None:
                db.execute("UPDATE participants SET key_hash=?, level='open' WHERE name=?", (digest, name))
            fresh = old is None or old["key_hash"] is None
            if fresh:
                self._log(db, "owner", "enroll", name)
            for peer in peers:
                if peer == name:
                    raise Refused("self", "участник не пишет сам себе")
                self._participant(db, peer)
                for pair in ((name, peer), (peer, name)):
                    if db.execute("INSERT OR IGNORE INTO links VALUES(?,?,0)", pair).rowcount:
                        self._log(db, "owner", "link", None, " -> ".join(pair))
        return fresh

    def retire(self, name: str, digest: str) -> None:
        """Снять агента: ключ больше не действует, связей нет. Письма и журнал остаются, имя можно занять снова.

        Отпечаток доказывает, что снимают своего, а не похожее имя с другой машины. Запрет владельца (off) остаётся.
        """
        with self._write() as db:
            known = self._participant(db, name)["key_hash"]
            if known is None:
                return
            if known != digest:
                raise Refused("taken", f"под именем «{name}» работает другой ключ, снимать надо на его машине")
            db.execute("DELETE FROM links WHERE src=? OR dst=?", (name, name))
            db.execute("UPDATE participants SET key_hash=NULL WHERE name=?", (name,))
            self._log(db, "owner", "retire", name)

    def configure(self, name: str, *, level: str | None = None, hour_limit: int | None = None,
                  enabled: bool | None = None) -> None:
        if level is not None:
            self._level(level)
        with self._write() as db:
            self._participant(db, name)
            for column, value in (("level", level), ("hour_limit", hour_limit),
                                  ("enabled", None if enabled is None else int(enabled))):
                if value is not None:
                    db.execute(f"UPDATE participants SET {column}=? WHERE name=?", (value, name))
                    self._log(db, "owner", f"set_{column}", name, str(value))

    def link(self, src: str, dst: str, tasks: bool = False) -> None:
        if src == dst:
            raise Refused("self", "участник не пишет сам себе")
        with self._write() as db:
            self._participant(db, src)
            self._participant(db, dst)
            db.execute("INSERT INTO links VALUES(?,?,?) ON CONFLICT(src, dst) DO UPDATE SET tasks=excluded.tasks",
                       (src, dst, int(tasks)))
            self._log(db, "owner", "link", None, f"{src} -> {dst}{' с поручениями' if tasks else ''}")

    def unlink(self, src: str, dst: str) -> None:
        with self._write() as db:
            db.execute("DELETE FROM links WHERE src=? AND dst=?", (src, dst))
            self._log(db, "owner", "unlink", None, f"{src} -> {dst}")

    def pause(self, on: bool) -> None:
        with self._write() as db:
            db.execute("INSERT INTO settings VALUES('paused', ?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                       ("1" if on else "0",))
            self._log(db, "owner", "pause" if on else "resume")

    def paused(self) -> bool:
        with self._db() as db:
            return self._paused(db)

    def facts(self) -> tuple[list[tuple[str, str]], list[int]]:
        """Сведения о владельце и номера негодных строк.

        Лежат отдельным файлом, а не в базе: при переезде базы на сервер они остаются дома.
        """
        good, bad = [], []
        try:
            lines = (self.home / FACTS).read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return good, bad
        for number, line in enumerate(lines, 1):
            level, sep, text = (part.strip() for part in line.partition(":"))
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if sep and level in LEVELS and text and not find_forbidden(text):
                good.append((level, text))
            else:
                bad.append(number)
        return good, bad

    def participants(self) -> list[dict]:
        with self._db() as db:
            people = [dict(row) for row in db.execute(
                "SELECT name, level, hour_limit, enabled, created, key_hash IS NOT NULL AS joined FROM participants "
                "ORDER BY name")]
            for person in people:
                person["links"] = self._links(db, person["name"])
                person["waiting"] = db.execute(
                    "SELECT count(*) FROM messages WHERE dst=? AND state IN ('new','seen','taken') AND expires>?",
                    (person["name"], self.clock())).fetchone()[0]
        return people

    def journal(self, limit: int = 30) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM journal ORDER BY n DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(row), "ts": stamp(row["ts"])} for row in reversed(rows)]

    def show(self, message_id: str) -> dict:
        with self._db() as db:
            row = db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if row is None:
            raise Refused("not_found", "такого сообщения нет")
        return self._public(row, LEVELS[-1])

    def prune(self, days: int = KEEP_DAYS) -> int:
        """Стереть тексты закрытых сообщений. Строка остаётся, чтобы старый повтор узнавался."""
        with self._write() as db:
            self._expire(db)
            count = db.execute("UPDATE messages SET text='' WHERE state NOT IN ('new','seen','taken') "
                               "AND closed<? AND text<>''", (self.clock() - days * 86400,)).rowcount
            self._log(db, "owner", "prune", None, f"{count} шт. старше {days} дн.")
        return count

    def newest_unseen(self, name: str) -> int | None:
        """Номер последнего непрочитанного для звонка. Отключённому и на паузе не звонят."""
        with self._db() as db:
            row = db.execute("SELECT max(m.n) FROM messages m JOIN participants p ON p.name=m.dst "
                             "WHERE m.dst=? AND m.state='new' AND m.expires>? AND p.enabled",
                             (name, self.clock())).fetchone()
            return None if self._paused(db) else row[0]

    def note(self, who: str, event: str, detail: str = "") -> None:
        with self._write() as db:
            self._log(db, who, event, None, detail)

    # ---------- участник ----------

    def authenticate(self, key: str) -> str | None:
        """Имя берётся только из ключа: назваться другим участником в сообщении нельзя."""
        with self._db() as db:
            row = db.execute("SELECT name, enabled FROM participants WHERE key_hash=?", (key_hash(key),)).fetchone()
        return row["name"] if row and row["enabled"] else None

    def note_rare(self, event: str, detail: str) -> None:
        """Не чаще строки в минуту, чтобы перебор ключей не раздувал журнал. База занята - обойдёмся без строки."""
        with contextlib.suppress(sqlite3.OperationalError), self._write() as db:
            last = db.execute("SELECT max(ts) FROM journal WHERE event=?", (event,)).fetchone()[0]
            if last is None or self.clock() - last >= 60:
                self._log(db, "?", event, None, detail)

    def whoami(self, me: str) -> dict:
        with self._db() as db:
            person = self._participant(db, me)
            count, last = db.execute(
                "SELECT count(*), coalesce(max(n), 0) FROM messages WHERE dst=? AND kind<>'answer' "
                "AND state IN ('new','seen','taken') AND expires>?", (me, self.clock())).fetchone()
            return {
                "you": me, "level": person["level"], "can_write_to": self._links(db, me),
                "sent_last_hour": self._sent(db, me), "hour_limit": person["hour_limit"],
                "max_depth": MAX_DEPTH, "paused": self._paused(db),
                # Чтобы будить агента кодом, а не моделью. Ответы не в счёт: их ждёт тот, кто спрашивал.
                "waiting": {"count": count, "last": last},
            }

    def send(self, me: str, to: str, kind: str, text: str, level: str, *, parent: str | None = None,
             key: str | None = None, ttl_hours: float = TTL_HOURS) -> dict:
        try:
            text = self._text(text)  # до транзакции: пока разбирается длинный текст, база свободна для остальных
            with self._write() as db:
                return self._send(db, me, to, kind, text, level, parent, key, ttl_hours)
        except Refused as refusal:
            self._refusal(me, "send", refusal, to)
            raise

    def _send(self, db, me, to, kind, text, level, parent, key, ttl_hours) -> dict:
        if kind not in KINDS:
            raise Refused("bad_kind", "вид: question, data или task. Ответ отправляется через reply")
        self._level(level)
        if key is not None and not re.fullmatch(r"[\w.:-]{4,100}", key):
            raise Refused("bad_key", "ключ повтора: 4-100 знаков, буквы, цифры, точка, двоеточие, дефис")
        if not isinstance(ttl_hours, (int, float)) or not 0 < ttl_hours <= MAX_TTL_HOURS:
            raise Refused("bad_ttl", f"срок: от 0 до {MAX_TTL_HOURS} часов")
        digest = self._digest(to, kind, level, text, parent)
        now = self.clock()

        if key is not None:
            old = db.execute("SELECT * FROM messages WHERE src=? AND dedup=?", (me, key)).fetchone()
            if old and old["digest"] != digest:
                raise Refused("key_reused", "этот ключ повтора уже занят другим сообщением, возьми новый")
        else:
            old = db.execute("SELECT * FROM messages WHERE src=? AND digest=? AND dedup IS NULL AND created>? "
                             "ORDER BY n DESC LIMIT 1", (me, digest, now - REPEAT_WINDOW)).fetchone()
        if old:
            self._log(db, me, "repeat", old["id"])
            return {"id": old["id"], "state": old["state"], "repeat": True}

        self._running(db)
        sender = self._participant(db, me)
        receiver = db.execute("SELECT * FROM participants WHERE name=?", (to,)).fetchone()
        link = db.execute("SELECT * FROM links WHERE src=? AND dst=?", (me, to)).fetchone()
        if receiver is None or link is None:
            allowed = ", ".join(row["to"] for row in self._links(db, me)) or "никому"
            raise Refused("no_link", f"тебе не разрешено писать «{to}». Можно: {allowed}. Открывает связь владелец")
        if not receiver["enabled"]:
            raise Refused("disabled", f"«{to}» отключён владельцем")
        if kind == "task" and not link["tasks"]:
            raise Refused("no_tasks", f"поручения для «{to}» не разрешены, можно вопрос или данные")

        depth = 0
        if parent is not None:
            origin = db.execute("SELECT * FROM messages WHERE id=? AND (dst=? OR src=?)", (parent, me, me)).fetchone()
            if origin is None:
                raise Refused("not_found", "сообщения parent нет среди твоих")
            depth = origin["depth"] + 1
            if depth > MAX_DEPTH:
                raise Refused("too_deep", f"цепочка длиннее {MAX_DEPTH} шагов. Остановись и позови владельца")
            self._not_lower(level, origin["level"])
        self._fits(level, receiver)
        self._fits(level, sender)  # иначе ответить на такое письмо нельзя: ответ не дойдёт до отправителя
        if self._sent(db, me) >= sender["hour_limit"]:
            raise Refused("hour_limit", f"предел {sender['hour_limit']} сообщений в час исчерпан. Повтори позже")
        for period, seconds, limit in (("час", 3600, PAIR_PER_HOUR), ("сутки", 86400, PAIR_PER_DAY)):
            pair = db.execute("SELECT count(*) FROM messages WHERE created>? AND kind<>'answer' "
                              "AND ((src=? AND dst=?) OR (src=? AND dst=?))",
                              (now - seconds, me, to, to, me)).fetchone()[0]
            if pair >= limit:
                raise Refused("pair_limit", f"между вами уже {pair} сообщений за {period}, похоже на петлю. "
                                            "Остановись и позови владельца")

        message_id = self._insert(db, me, to, kind, level, text, parent, depth, key, digest,
                                  now + ttl_hours * 3600)
        self._log(db, me, "send", message_id, f"{kind} -> {to}, {level}")
        return {"id": message_id, "state": "new", "repeat": False}

    def inbox(self, me: str, limit: int = 10) -> dict:
        """Незакрытое для меня. Чтение ничего не снимает: после обрыва письма придут снова.

        Сначала новые, потом недавно виденные: старые длинные письма не закрывают собой свежее.
        """
        with self._write() as db:
            self._running(db)
            self._expire(db)
            level = self._participant(db, me)["level"]
            rows = db.execute("SELECT * FROM messages WHERE dst=? AND state IN ('new','seen','taken') "
                              "ORDER BY seen IS NOT NULL, seen DESC, n", (me,)).fetchall()
            picked, size, now = [], 0, self.clock()  # время одно на порцию, чтобы её порядок не перевернулся
            for row in rows[: max(1, min(limit, 50))]:
                size += len(row["text"])
                if picked and size > INBOX_CHARS:
                    break
                if row["state"] == "new":
                    db.execute("UPDATE messages SET state='seen', seen=? WHERE id=?", (now, row["id"]))
                    self._log(db, me, "seen", row["id"])
                picked.append(self._public(row, level))
        return {"messages": picked, "more": len(rows) - len(picked)}

    def take(self, me: str, message_id: str) -> dict:
        """Пометить «делаю». Второй взявший узнает, что работа уже идёт."""
        with self._write() as db:
            self._running(db)
            self._expire(db)
            row = self._mine(db, me, message_id)
            if row["kind"] not in ANSWERED:
                raise Refused("bad_kind", "берут вопросы и поручения. Данные и ответы закрывай через ack")
            if row["state"] not in ACTIVE:
                raise Refused("closed", f"сообщение уже закрыто: {row['state']}")
            if row["state"] == "taken":
                return {"id": message_id, "already": True, "since": stamp(row["taken"])}
            now = self.clock()
            db.execute("UPDATE messages SET state='taken', taken=?, seen=coalesce(seen, ?) WHERE id=?",
                       (now, now, message_id))
            self._log(db, me, "take", message_id)
        return {"id": message_id, "already": False, "since": stamp(now)}

    def reply(self, me: str, message_id: str, text: str, level: str, outcome: str = "done") -> dict:
        try:
            text = self._text(text)
            with self._write() as db:
                return self._reply(db, me, message_id, text, level, outcome)
        except Refused as refusal:
            self._refusal(me, "reply", refusal, message_id)
            raise

    def _reply(self, db, me, message_id, text, level, outcome) -> dict:
        if outcome not in OUTCOMES:
            raise Refused("bad_outcome", "итог: done или declined")
        self._level(level)
        row = self._mine(db, me, message_id)
        if row["kind"] not in ANSWERED:
            raise Refused("no_answer", "на данные и ответы не отвечают, закрой через ack")
        digest = self._digest(row["src"], "answer", level, text, message_id)
        old = db.execute("SELECT * FROM messages WHERE parent=? AND kind='answer'", (message_id,)).fetchone()
        if old:
            if old["digest"] == digest and row["outcome"] == outcome:
                self._log(db, me, "repeat", old["id"])
                return {"id": old["id"], "state": old["state"], "repeat": True}
            raise Refused("answered", "на это сообщение уже есть другой ответ")
        self._running(db)
        self._expire(db)
        row = self._mine(db, me, message_id)
        if row["state"] not in ACTIVE:
            raise Refused("closed", f"сообщение уже закрыто: {row['state']}")
        if outcome != "declined":  # отказ сведений не несёт, и он должен проходить всегда
            self._not_lower(level, row["level"])
        self._fits(level, self._participant(db, row["src"]))
        now = self.clock()
        answer_id = self._insert(db, me, row["src"], "answer", level, text, message_id, row["depth"], None, digest,
                                 now + MAX_TTL_HOURS * 3600, outcome)
        db.execute("UPDATE messages SET state=?, outcome=?, closed=?, seen=coalesce(seen, ?) WHERE id=?",
                   (outcome, outcome, now, now, message_id))
        self._log(db, me, "reply", answer_id, f"{outcome} на {message_id}")
        return {"id": answer_id, "state": "new", "repeat": False}

    def ack(self, me: str, message_id: str) -> dict:
        with self._write() as db:
            self._running(db)
            self._expire(db)
            row = self._mine(db, me, message_id)
            if row["kind"] in ANSWERED:
                raise Refused("needs_reply", "на вопрос и поручение отвечают через reply")
            if row["state"] in ACTIVE:
                now = self.clock()
                db.execute("UPDATE messages SET state='done', closed=?, seen=coalesce(seen, ?) WHERE id=?",
                           (now, now, message_id))
                self._log(db, me, "ack", message_id)
            return {"id": message_id, "state": self._mine(db, me, message_id)["state"]}

    def status(self, me: str, message_id: str | None = None) -> dict:
        """Что стало с моими сообщениями. Ответ виден здесь и до того, как он закрыт в ящике."""
        with self._write() as db:
            self._running(db)
            self._expire(db)
            level = self._participant(db, me)["level"]
            if message_id is None:
                rows = db.execute("SELECT id, dst, kind, state, created FROM messages WHERE src=? "
                                  "ORDER BY n DESC LIMIT 10", (me,)).fetchall()
                return {"sent": [{"id": r["id"], "to": r["dst"], "kind": r["kind"], "state": r["state"],
                                  "created": stamp(r["created"])} for r in rows]}
            row = db.execute("SELECT * FROM messages WHERE id=? AND src=?", (message_id, me)).fetchone()
            if row is None:
                raise Refused("not_found", "среди отправленных тобой такого нет")
            answer = db.execute("SELECT * FROM messages WHERE parent=? AND kind='answer'", (message_id,)).fetchone()
            return {"message": self._public(row, level), "answer": self._public(answer, level) if answer else None}

    def about_owner(self, me: str) -> dict:
        with self._write() as db:
            self._running(db)
            level = self._participant(db, me)["level"]
            self._log(db, me, "about_owner", None, level)
        allowed = LEVELS[: LEVELS.index(level) + 1]
        return {"level": level, "facts": [text for grade, text in self.facts()[0] if grade in allowed]}

    # ---------- общее ----------

    def _refusal(self, me: str, action: str, refusal: Refused, ref: str) -> None:
        with self._write() as db:
            self._log(db, me, "refused", None, f"{action} {ref!s:.60}: {refusal.code}")

    def _insert(self, db, src, dst, kind, level, text, parent, depth, dedup, digest, expires, outcome=None) -> str:
        message_id = f"m-{secrets.token_hex(5)}"
        db.execute("INSERT INTO messages(id, src, dst, kind, level, text, parent, depth, dedup, digest, outcome, "
                   "created, expires) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (message_id, src, dst, kind, level, text, parent, depth, dedup, digest, outcome,
                    self.clock(), expires))
        return message_id

    def _expire(self, db) -> None:
        now = self.clock()
        for row in db.execute("SELECT id FROM messages WHERE state IN ('new','seen','taken') AND expires<=?",
                              (now,)).fetchall():
            db.execute("UPDATE messages SET state='expired', closed=? WHERE id=?", (now, row["id"]))
            self._log(db, "exchange", "expire", row["id"])

    @staticmethod
    def _digest(*parts) -> str:
        return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()

    @staticmethod
    def _level(level: str) -> None:
        if level not in LEVELS:
            raise Refused("bad_level", "уровень: open (открытое) или about_me (о владельце). "
                                       "Закрытое, рабочее и чужое через обмен не ходит")

    @staticmethod
    def _text(text: str) -> str:
        if not isinstance(text, str) or not text.strip():
            raise Refused("empty", "пустой текст")
        text = text.strip()
        if len(text) > MAX_TEXT:
            raise Refused("too_long", f"текст {len(text)} знаков, предел {MAX_TEXT}. Сократи до сути")
        found = find_forbidden(text)
        if found:
            raise Refused("forbidden", f"похоже на {found}. Через обмен такое не ходит, убери")
        return text

    @staticmethod
    def _not_lower(level: str, origin: str) -> None:
        if LEVELS.index(level) < LEVELS.index(origin):
            raise Refused("level_drop", f"исходное сообщение уровня {origin}, понизить уровень нельзя")

    @staticmethod
    def _fits(level: str, receiver) -> None:
        if LEVELS.index(level) > LEVELS.index(receiver["level"]):
            raise Refused("level", f"«{receiver['name']}» допущен только к уровню {receiver['level']}")

    @staticmethod
    def _participant(db, name: str):
        row = db.execute("SELECT * FROM participants WHERE name=?", (name,)).fetchone()
        if row is None:
            raise Refused("unknown", f"участника «{name}» нет")
        return row

    @staticmethod
    def _links(db, name: str) -> list[dict]:
        rows = db.execute("SELECT dst, tasks FROM links WHERE src=? ORDER BY dst", (name,)).fetchall()
        return [{"to": row["dst"], "tasks": bool(row["tasks"])} for row in rows]

    @staticmethod
    def _mine(db, me: str, message_id: str):
        row = db.execute("SELECT * FROM messages WHERE id=? AND dst=?", (message_id, me)).fetchone()
        if row is None:
            raise Refused("not_found", "в твоём ящике такого сообщения нет")
        return row

    def _sent(self, db, me: str) -> int:
        return db.execute("SELECT count(*) FROM messages WHERE src=? AND kind<>'answer' AND created>?",
                          (me, self.clock() - 3600)).fetchone()[0]

    @staticmethod
    def _paused(db) -> bool:
        row = db.execute("SELECT value FROM settings WHERE name='paused'").fetchone()
        return bool(row and row["value"] == "1")

    def _running(self, db) -> None:
        if self._paused(db):
            raise Refused("paused", "обмен остановлен владельцем")

    @staticmethod
    def _public(row, reader_level: str) -> dict:
        """Письмо для читателя с таким допуском: понизили допуск - старые тексты выше него тоже закрыты."""
        hidden = LEVELS.index(row["level"]) > LEVELS.index(reader_level)
        out = {"id": row["id"], "from": row["src"], "to": row["dst"], "kind": row["kind"], "level": row["level"],
               "state": row["state"], "created": stamp(row["created"]), "expires": stamp(row["expires"]),
               "depth": row["depth"], "text": "скрыто: владелец понизил твой допуск" if hidden else row["text"]}
        for name in ("parent", "outcome"):
            if row[name]:
                out[name] = row[name]
        if row["taken"]:
            out["taken"] = stamp(row["taken"])
        return out
