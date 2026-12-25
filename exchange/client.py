"""Вызов обмена с этой машины: прямо в базу или на сервер, если обмен туда переехал."""

from __future__ import annotations

import http.client
import json
import shlex
import socket
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from .core import Exchange, Refused
from .tools import SCHEMAS, call

MOVED = "server.txt"


def _moved(home: Path) -> list[str]:
    """Файл, а не переменная: его видят и новое окно терминала, и сессии. Строки: сайт, команда владельца, адрес в сети."""
    try:
        return [line.strip() for line in (home / MOVED).read_text().splitlines()]
    except FileNotFoundError:
        return []


def server_url(home: Path) -> str | None:
    """Адрес сервера, если обмен работает не на этой машине."""
    return next(iter(_moved(home)), "") or None


def admin(home: Path) -> list[str]:
    """Чем выполнить команду владельца там, где лежит база. Пусто - только напечатать её."""
    return shlex.split("".join(_moved(home)[1:2]))


def server_at(home: Path) -> str | None:
    """Адрес машины, если имя сайта отсюда ведёт не к ней. Имя при этом сверяет сертификат."""
    return next(iter(_moved(home)[2:]), "") or None


def set_server(home: Path, url: str | None, command: str = "", at: str = "") -> None:
    if url is None:
        (home / MOVED).unlink(missing_ok=True)
        return
    parts = urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost") or not parts.hostname:
        raise Refused("bad_url", "адрес сервера вида https://сайт")
    (home / MOVED).write_text(f"{parts.scheme}://{parts.netloc}\n{shlex.join(shlex.split(command))}\n{at}\n")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Перенаправление унесло бы ключ на другой адрес."""

    def redirect_request(self, *_):
        return None


class Direct(urllib.request.HTTPSHandler):
    """Идти на заданный адрес мимо DNS и прокси. Сертификат проверяется как обычно, на имя сайта."""

    def __init__(self, at: str):
        super().__init__()
        self.at = at

    def https_open(self, request):
        def connection(host, **options):
            link = http.client.HTTPSConnection(host, context=ssl.create_default_context(), **options)
            link._create_connection = lambda address, *rest: socket.create_connection((self.at, address[1]), *rest)
            return link
        return self.do_open(connection, request)


def post(url: str, key: str, body: dict, headers: dict | None = None, timeout: float = 20, at: str | None = None) -> dict:
    """Обрыв связи отдаётся наверх как OSError: повторить тот же вызов безопасно."""
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream", **(headers or {})})
    route = (urllib.request.ProxyHandler({}), Direct(at)) if at else ()
    try:
        with urllib.request.build_opener(NoRedirect, *route).open(request, timeout=timeout) as response:
            raw = response.read()
    except http.client.IncompleteRead as error:
        raise ConnectionError("ответ оборвался") from error
    return json.loads(raw) if raw else {}


def talk(url: str, key: str, body: dict, **options) -> dict:
    """Разговор с обменом. Не JSON и кривой HTTP - это не он ответил, а прокси или обрыв: повторить безопасно."""
    try:
        return post(url, key, body, **options)
    except (ValueError, http.client.HTTPException) as error:
        raise ConnectionError(f"вместо обмена ответил кто-то другой: {type(error).__name__}") from error


def error_body(error: urllib.error.HTTPError) -> dict:
    try:
        with error:
            body = json.load(error)
    except ValueError:
        body = None
    return body if isinstance(body, dict) else {}


def over_http(url: str, key: str, tool: str, args: dict, timeout: float = 20, at: str | None = None) -> dict:
    try:
        return talk(f"{url}/v1/{tool}", key, args, timeout=timeout, at=at)
    except urllib.error.HTTPError as error:
        body = error_body(error)
        raise Refused(body.get("error", f"http_{error.code}"), body.get("message", f"сервер ответил {error.code}"))


def direct(exchange: Exchange, key: str, tool: str, args: dict) -> dict:
    me = exchange.authenticate(key)
    if me is None:
        exchange.note_rare("auth_fail", "local")
        raise Refused("unauthorized", "ключ не принят или участник отключён")
    return call(exchange, me, tool, args)


def parse_args(tool: str, pairs: list[str]) -> dict:
    """k=v из командной строки в аргументы инструмента с нужными типами."""
    if tool not in SCHEMAS:
        raise Refused("no_tool", f"инструменты: {', '.join(SCHEMAS)}")
    rules, out = SCHEMAS[tool]["properties"], {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or name not in rules:
            raise Refused("bad_arguments", f"«{pair}»: нужно поле=значение, поля: {', '.join(rules) or 'нет'}")
        kind = rules[name]["type"]
        try:
            out[name] = int(value) if kind == "integer" else float(value) if kind == "number" else value
        except ValueError:
            raise Refused("bad_arguments", f"{name}: нужно число") from None
    return out
