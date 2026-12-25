"""Команда exchange: управление обменом для владельца и вход для участников на этой машине."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

from . import __version__, agents, client, keys, session, stdio
from .bell import Bells
from .core import FACTS, HOUR_LIMIT, KEEP_DAYS, LEVELS, Exchange, Refused, check_name, key_hash, new_key
from .server import Server

TAKEN = 4  # код выхода «имя за другим ключом»: его надо отличать от обрыва связи через ssh и docker
ON_SERVER = "docker exec -it <контейнер> python -B bin/exchange"


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="exchange", description="Точка обмена между личными агентами")
    top.add_argument("--version", action="version", version=__version__)
    sub = top.add_subparsers(dest="command", required=True, metavar="команда")

    def command(name: str, text: str, *arguments: str):
        one = sub.add_parser(name, help=text, description=text)
        for argument in arguments:
            one.add_argument(argument)
        return one

    join = command("join", "подключить агента этой машины: ключ, связи, вход, пробуждение, проверка", "name")
    join.add_argument("--as", dest="kind", choices=agents.KINDS, required=True, help="чем он запускается")
    join.add_argument("--with", dest="peers", default="", metavar="ИМЕНА", help="с кем переписывается, через запятую")
    join.add_argument("--wake", metavar="КОМАНДА", help="своя команда вместо изолированного хода, просьба идёт последней")
    command("leave", "снять агента этой машины: погасить ключ, связи и службу", "name")
    window = command("open", "терминал агента с обменом; лишнее уходит самому агенту", "name")
    window.add_argument("rest", nargs=argparse.REMAINDER, metavar="...")
    rouse = command("wake", "ждать писем и будить агента; обычно это делает служба", "name")
    rouse.add_argument("--once", action="store_true", help="один раз, с выводом агента")
    enroll = command("enroll", "участник и его связи одной операцией, для join с другой машины", "name")
    enroll.add_argument("--hash", required=True)
    enroll.add_argument("--with", dest="peers", default="")
    command("retire", "погасить ключ и связи участника, для leave с другой машины", "name").add_argument(
        "--hash", required=True)

    add = command("add", "завести участника; ключ ляжет в Связку ключей", "name")
    add.add_argument("--level", choices=LEVELS, default="open")
    add.add_argument("--limit", type=int, default=HOUR_LIMIT, help="сообщений в час")
    add.add_argument("--hash", help="отпечаток ключа, созданного на другой машине")
    renew = command("newkey", "сменить ключ участника, старый перестаёт работать", "name")
    renew.add_argument("--hash", help="отпечаток ключа, созданного на другой машине")
    command("copy", "скопировать ключ в буфер, чтобы вставить в настройки агента", "name")
    command("hash", "показать отпечаток ключа для другой машины", "name")
    link = command("link", "разрешить A писать B", "src", "dst")
    link.add_argument("--tasks", action="store_true", help="и давать поручения")
    link.add_argument("--both", action="store_true", help="в обе стороны")
    command("unlink", "закрыть связь A -> B", "src", "dst")
    command("level", "сменить допуск участника", "name").add_argument("level", choices=LEVELS)
    command("limit", "сменить предел сообщений в час", "name").add_argument("limit", type=int)
    command("off", "отключить участника", "name")
    command("on", "включить участника", "name")
    command("pause", "остановить весь обмен")
    command("resume", "снова запустить обмен")
    command("list", "участники, допуски, связи, сколько ждёт")
    command("log", "журнал").add_argument("-n", type=int, default=30)
    command("show", "показать сообщение", "id")

    command("facts", "что участникам видно о владельце; сами сведения - в файле about-me.txt рядом с базой")
    command("prune", "стереть тексты старых закрытых сообщений").add_argument("--days", type=int, default=KEEP_DAYS)
    bell = command("bell", "вебхук, которым будить участника; ключ спросит отдельно", "name")
    bell.add_argument("--url")
    bell.add_argument("--off", action="store_true")

    serve = command("serve", "HTTP-вход для облачных участников")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8797)
    serve.add_argument("--public-host", action="append", default=[], help="имя, под которым сервер виден с другой машины")
    serve.add_argument("--allow-origin", action="append", default=[], metavar="САЙТ",
                       help="сайт, чей Origin принимать, если облачный клиент его шлёт")
    command("stdio", "MCP через stdin/stdout от имени участника", "name")
    command("headers", "заголовок с ключом для headersHelper Claude Code", "name")
    run = command("call", "вызвать инструмент от имени участника: поле=значение", "name", "tool")
    run.add_argument("pairs", nargs="*", metavar="поле=значение")
    window = command("session", "открыть сессию Claude Code участника, видимую в Claude Duet и Remote Control", "name")
    window.add_argument("--ask", metavar="ТЕКСТ", help="вместо окна один вопрос живой модели, для проверки")
    moved = command("moved", "обмен переехал на сервер: запомнить адрес, дальше работать с ним")
    moved.add_argument("url", nargs="?")
    moved.add_argument("--admin", default="", metavar="КОМАНДА", help="чем выполнять там команды владельца")
    moved.add_argument("--at", default="", metavar="IP", help="адрес машины, если имя отсюда ведёт не к ней")
    moved.add_argument("--back", action="store_true", help="обмен снова на этой машине")
    return top


def need_key(exchange: Exchange, name: str) -> str:
    key = keys.load(exchange.home, name)
    if key is None:
        raise Refused("no_key", f"ключа «{name}» на этой машине нет: exchange add {name} или exchange newkey {name}")
    return key


def make_key(exchange: Exchange, name: str) -> str:
    """Сначала ключ в хранилище, потом отпечаток в базу: сорвалось хранилище - база не тронута, можно повторить."""
    check_name(name)
    key = new_key()
    print(f"{name}: ключ сохранён ({keys.save(exchange.home, name, key)})")
    return key_hash(key)


def invoke(exchange: Exchange, name: str, tool: str, values: dict) -> dict:
    key, url = need_key(exchange, name), client.server_url(exchange.home)
    if url:
        return client.over_http(url, key, tool, values, at=client.server_at(exchange.home))
    return client.direct(exchange, key, tool, values)


def dump(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def peers(args) -> tuple[str, ...]:
    return tuple(name.strip() for name in args.peers.split(",") if name.strip())


def join(exchange: Exchange, args) -> None:
    def enroll() -> None:
        old = keys.load(exchange.home, args.name)
        digest = key_hash(old) if old else make_key(exchange, args.name)
        try:
            if client.server_url(exchange.home):
                over_there(exchange, ["enroll", args.name, "--hash", digest, "--with", args.peers])
            else:
                exchange.enroll(args.name, digest, peers(args))
        except Refused as refusal:
            # Стираем, только когда точно не пригодится. Оборвалась связь - сервер мог успеть его записать.
            if old is None and refusal.code == "taken":
                keys.drop(exchange.home, args.name)
            raise

    agents.join(exchange, args.name, args.kind, args.wake, enroll)


def leave(exchange: Exchange, args) -> None:
    def retire() -> None:
        digest = key_hash(need_key(exchange, args.name))
        if client.server_url(exchange.home):
            over_there(exchange, ["retire", args.name, "--hash", digest])
        else:
            exchange.retire(args.name, digest)

    agents.leave(exchange, args.name, retire)


def rouse(exchange: Exchange, args) -> int:
    command = agents.one_turn(exchange.home, args.name, agents.known(exchange.home, args.name))
    return agents.wake(lambda: invoke(exchange, args.name, "whoami", {}),
                       lambda: agents.run_turn(command, exchange.home / "empty", show=args.once), once=args.once,
                       say=lambda text: print(text, flush=True))


def manage(exchange: Exchange, args) -> None:
    command = args.command
    if command == "init":
        init(exchange)
    elif command == "enroll":
        fresh = exchange.enroll(args.name, args.hash, peers(args))
        print(f"{args.name}: {'заведён, допуск open' if fresh else 'уже заведён'}, связи: {args.peers or 'без новых'}")
    elif command == "retire":
        exchange.retire(args.name, args.hash)
        print(f"{args.name}: ключ погашен, связи закрыты")
    elif command in ("add", "newkey"):
        known = args.name in {person["name"] for person in exchange.participants()}
        if known == (command == "add"):
            raise Refused("exists" if known else "unknown",
                          f"участник «{args.name}» {'уже есть, сменить ключ: exchange newkey' if known else 'не заведён'}")
        settings = {"level": args.level, "hour_limit": args.limit} if command == "add" else {}
        exchange.add(args.name, digest=args.hash or make_key(exchange, args.name), **settings)
        print(f"{args.name}: {'заведён' if command == 'add' else 'ключ сменён, старый больше не принимается'}")
    elif command == "copy":
        subprocess.run(["/usr/bin/pbcopy"], input=need_key(exchange, args.name), text=True, check=True)
        print("Ключ в буфере обмена. Вставь его в настройки агента и сразу скопируй что-нибудь другое.")
    elif command == "hash":
        print(key_hash(need_key(exchange, args.name)))
    elif command == "link":
        exchange.link(args.src, args.dst, args.tasks)
        if args.both:
            exchange.link(args.dst, args.src, args.tasks)
        print(f"{args.src} {'<->' if args.both else '->'} {args.dst}: вопросы и данные{', поручения' if args.tasks else ''}")
    elif command == "unlink":
        exchange.unlink(args.src, args.dst)
        print(f"{args.src} -> {args.dst}: закрыто")
    elif command in ("level", "limit"):
        exchange.configure(args.name, **{"level": args.level} if command == "level" else {"hour_limit": args.limit})
        print(f"{args.name}: {getattr(args, command)}")
        if command == "level":
            print(f"Открытое окно «Обмен · {args.name}» закрой и открой заново: оно помнит прежний допуск")
    elif command in ("off", "on"):
        exchange.configure(args.name, enabled=command == "on")
        print(f"{args.name}: {'включён' if command == 'on' else 'отключён, ключ больше не принимается'}")
    elif command in ("pause", "resume"):
        exchange.pause(command == "pause")
        print("обмен остановлен" if command == "pause" else "обмен работает")
    elif command == "list":
        print("ОБМЕН ОСТАНОВЛЕН (exchange resume)" if exchange.paused() else "обмен работает")
        for person in exchange.participants():
            links = ", ".join(link["to"] + (" (поручения)" if link["tasks"] else "") for link in person["links"])
            state = "ОТКЛЮЧЁН" if not person["enabled"] else "включён" if person["joined"] else "снят"
            print(f"{person['name']:<12} {state:<9} {person['level']:<9} "
                  f"до {person['hour_limit']}/час, ждёт {person['waiting']}, пишет: {links or 'никому'}")
    elif command == "log":
        for row in exchange.journal(args.n):
            print(row["ts"], row["who"], row["event"], row["ref"] or "", row["detail"] or "")
    elif command == "show":
        dump(exchange.show(args.id))
    elif command == "facts":
        good, bad = exchange.facts()
        print(f"файл {exchange.home / FACTS}, строки вида «open: ...» и «about_me: ...»")
        for level, text in good:
            print(f"{level:<9} {text}")
        if bad:
            print(f"не показываются строки {bad}: нет уровня или есть запретное (ключ, контакт, private/)")
    elif command == "prune":
        print(f"стёрто текстов: {exchange.prune(args.days)}")
    elif command == "bell":
        if bool(args.url) == args.off:
            raise Refused("bad_arguments", "нужно одно из двух: --url https://... или --off")
        if args.name not in {person["name"] for person in exchange.participants()}:
            raise Refused("unknown", f"участника «{args.name}» нет")
        Bells(exchange).set(args.name, args.url, getpass.getpass("Ключ вебхука: ") if args.url else "")
        print(f"{args.name}: {'звонок настроен' if args.url else 'звонок снят'}")


def serve(exchange: Exchange, args) -> None:
    threading.stack_size(16 << 20)  # в образе на musl стек потока мал, глубокий JSON ронял бы весь процесс
    server = Server(exchange, args.host, args.port, tuple(args.public_host), tuple(args.allow_origin))
    stop = threading.Event()
    threading.Thread(target=Bells(exchange).run, args=(stop,), daemon=True).start()

    def finish(*_):
        stop.set()
        threading.Thread(target=server.shutdown).start()

    signal.signal(signal.SIGTERM, finish)
    signal.signal(signal.SIGINT, finish)
    print(f"обмен слушает http://{args.host}:{server.server_port}/mcp", flush=True)
    server.serve_forever()
    server.server_close()


def over_there(exchange: Exchange, command: list[str]) -> None:
    """Команда владельца там, где лежит база. Здесь осталась бы старая, и правка в ней только обманула бы его."""
    admin = client.admin(exchange.home)
    if not admin:
        raise Refused("moved", "обмен работает на сервере, здесь ничего не изменено. Выполни там:\n"
                               f"{ON_SERVER} {shlex.join(command)}")
    # ssh склеивает аргументы пробелом и отдаёт оболочке, поэтому ему - одна готовая строка.
    over_ssh = any(Path(word).name == "ssh" for word in admin)
    done = subprocess.run([*admin, *([shlex.join(command)] if over_ssh else command)])
    if done.returncode == TAKEN:
        raise Refused("taken", "сервер обмена отказал, причина строкой выше")
    if done.returncode:
        raise Refused("server_failed", f"команда на сервере обмена не прошла, код {done.returncode}. Повторить безопасно")


def at_server(exchange: Exchange, args) -> None:
    command = list(args.argv)
    if args.command in ("add", "newkey") and not args.hash:
        # Ключ уже есть - берём его же отпечаток: повторный add не должен отрезать работающего участника.
        old = keys.load(exchange.home, args.name) if args.command == "add" else None
        digest = key_hash(old) if old else make_key(exchange, args.name)
        settings = ["--level", args.level, "--limit", str(args.limit)] if args.command == "add" else []
        command = [args.command, args.name, *settings, "--hash", digest]
        if not client.admin(exchange.home):
            print(f"На сервере ещё ничего не изменилось. Выполни там:\n{ON_SERVER} {shlex.join(command)}")
            return
    over_there(exchange, command)


def run(exchange: Exchange, args) -> int:
    command, name = args.command, getattr(args, "name", None)
    if command == "stdio":
        stdio.run(exchange, need_key(exchange, name))
    elif command == "join":
        join(exchange, args)
    elif command == "leave":
        leave(exchange, args)
    elif command == "wake":
        return rouse(exchange, args)
    elif command == "open":
        start = agents.terminal(name, agents.known(exchange.home, name)["kind"])
        os.execvp(start[0], [*start, *args.rest])
    elif command == "headers":
        print(json.dumps({"Authorization": f"Bearer {need_key(exchange, name)}"}))
    elif command == "call":
        dump(invoke(exchange, name, args.tool, client.parse_args(args.tool, args.pairs)))
    elif command == "session":
        level = invoke(exchange, name, "whoami", {})["level"]
        print(session.ask(exchange, name, level, args.ask) if args.ask else session.start(exchange, name, level))
    elif command == "moved":
        if bool(args.url) == args.back:
            raise Refused("bad_arguments", "нужно одно из двух: адрес https://... или --back")
        client.set_server(exchange.home, args.url, args.admin, args.at)
        print(f"обмен работает {'на ' + args.url if args.url else 'на этой машине'}")
    elif command not in ("copy", "hash") and client.server_url(exchange.home):
        at_server(exchange, args)
    elif command == "serve":
        serve(exchange, args)
    else:
        manage(exchange, args)
    if command == "newkey" and not args.hash:
        agents.renewed(exchange.home, name)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = parser().parse_args(argv)
    args.argv = argv
    os.umask(0o077)
    try:
        return run(Exchange(), args)
    except Refused as refusal:
        print(f"отказ ({refusal.code}): {refusal.text}", file=sys.stderr)
        return TAKEN if refusal.code == "taken" else 1
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"не вышло: {error}. Повторить тот же вызов безопасно", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
