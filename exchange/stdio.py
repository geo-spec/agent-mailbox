"""MCP через stdin/stdout для участников на этой же машине. Порт и служба не нужны.

Если обмен переехал на сервер, те же строки уходят туда по HTTP: окна, Codex и туннель Dots этого не замечают.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import urllib.error

from . import client
from .core import Exchange
from .server import META, RpcError, internal, rpc


class FromBody:
    """В stdio заголовков нет, поэтому сверять их с телом не с чем: берём те же значения из тела."""

    def __init__(self, message: dict):
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        self.values = {"MCP-Protocol-Version": meta.get(META + "protocolVersion"),
                       "Mcp-Method": message.get("method"), "Mcp-Name": params.get("name")}

    def get(self, name: str):
        return self.values.get(name)

    def headers(self) -> dict:
        return {name: value for name, value in self.values.items() if isinstance(value, str) and value.isascii()}


def forward(url: str, key: str, message: dict, at: str | None = None) -> dict:
    try:
        return client.talk(f"{url}/mcp", key, message, headers=FromBody(message).headers(), at=at)
    except urllib.error.HTTPError as error:
        body = client.error_body(error)
        if isinstance(body.get("error"), dict):
            return body
        return {"error": {"code": -32001, "message": body.get("message") or f"сервер ответил {error.code}"}}
    except OSError as error:
        return {"error": {"code": -32603, "message": f"сервер обмена не ответил: {error}. Повтори тот же вызов"}}


def local(exchange: Exchange, key: str, message: dict) -> dict:
    me = exchange.authenticate(key)  # на каждый вызов: отключение и смена ключа действуют сразу
    if me is None:
        return {"error": {"code": -32001, "message": "ключ не принят или участник отключён"}}
    try:
        return {"result": rpc(exchange, me, message, FromBody(message))}
    except RpcError as error:
        return {"error": error.body}


def answer(exchange: Exchange, key: str, line: str) -> dict | None:
    try:
        message = json.loads(line)
    except (ValueError, RecursionError):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    if not isinstance(message, dict) or not isinstance(message.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in message:
        return None
    url = client.server_url(exchange.home)
    try:
        out = forward(url, key, message, client.server_at(exchange.home)) if url else local(exchange, key, message)
    except sqlite3.OperationalError:
        out = {"error": {"code": -32603, "message": "база занята, повтори тот же вызов"}}
    except Exception as error:  # noqa: BLE001 - один плохой вызов не должен отнимать у агента инструменты
        out = {"error": internal(error)}
    return {"jsonrpc": "2.0", "id": message["id"], **{name: out[name] for name in ("result", "error") if name in out}}


def run(exchange: Exchange, key: str) -> None:
    sys.stdin.reconfigure(errors="replace")
    for line in sys.stdin:
        if line.strip():
            reply = answer(exchange, key, line)
            if reply is not None:
                print(json.dumps(reply), flush=True)
