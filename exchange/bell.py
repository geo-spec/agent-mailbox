"""Звонок участнику, которого надо будить снаружи: POST на вебхук его рутины.

В звонке нет ни текста, ни имени отправителя, только просьба открыть ящик: письмо участник забирает сам своим ключом.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading

from . import client
from .core import Exchange, Refused

FAILED = (60, 120, 300, 600, 1800)  # вебхуки рутин отклоняют вызовы при общей нагрузке, поэтому повторы
UNREAD = (3 * 3600, 9 * 3600, 27 * 3600)  # принятый звонок ещё не прочитанное письмо: напомнить ещё трижды
TEXT = "В обмене агентов есть новое. Открой inbox и разбери сообщения по своим правилам."


def post(url: str, secret: str) -> None:
    with contextlib.suppress(json.JSONDecodeError, UnicodeDecodeError):  # ответ может быть и не JSON
        client.post(url, secret, {"text": TEXT}, timeout=15)


class Bells:
    def __init__(self, exchange: Exchange, send=post):
        self.exchange = exchange
        self.path = exchange.home / "bells.json"
        self.send = send
        self.plan: dict[str, tuple[int, list[float], list[float], float]] = {}  # письмо, паузы после сбоя и звонка, когда

    def load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}

    def set(self, name: str, url: str | None, secret: str = "") -> None:
        if url is not None and not url.startswith("https://"):
            raise Refused("bad_url", "звонок только на https://")
        bells = self.load()
        if url is None:
            bells.pop(name, None)
        else:
            bells[name] = {"url": url, "secret": secret}
        temporary = self.path.with_suffix(".tmp")
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as stream:
            json.dump(bells, stream)
        os.replace(temporary, self.path)

    def ring(self) -> list[str]:
        """Один обход: кому есть непрочитанное и подошло время звонить."""
        rung = []
        for name, bell in self.load().items():
            newest = self.exchange.newest_unseen(name)
            if newest is None:
                continue
            last, failed, unread, again = self.plan.get(name, (0, [], [], 0.0))
            if newest > last:
                failed, unread, again = list(FAILED), list(UNREAD), 0.0
            if self.exchange.clock() < again:
                continue
            try:
                self.send(bell["url"], bell["secret"])
            except Exception as error:  # noqa: BLE001 - кривой адрес одного не должен лишать звонка остальных
                pauses = failed
                self.exchange.note(name, "bell_failed", type(error).__name__)
            else:
                pauses = unread
                self.exchange.note(name, "bell")
                rung.append(name)
            pause = pauses.pop(0) if pauses else float("inf")
            self.plan[name] = (newest, failed, unread, self.exchange.clock() + pause)
        return rung

    def run(self, stop: threading.Event, every: float = 20) -> None:
        while not stop.wait(every):
            try:
                self.ring()
            except Exception as error:  # noqa: BLE001 - поток звонков должен пережить и занятую базу
                with contextlib.suppress(Exception):
                    self.exchange.note("exchange", "bell_failed", type(error).__name__)
