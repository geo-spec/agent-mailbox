"""Где лежат сами ключи участников на этой машине. В базе обмена хранятся только их отпечатки."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SERVICE = "agent-mailbox"


def in_keychain() -> bool:
    return sys.platform == "darwin" and "AGENT_MAILBOX_HOME" not in os.environ


def save(home: Path, name: str, key: str) -> str:
    if in_keychain():
        # Через stdin, а не аргументом: аргументы видны другим программам.
        done = subprocess.run(["/usr/bin/security", "-i"], text=True, capture_output=True,
                              input=f'add-generic-password -U -s {SERVICE} -a {name} -w "{key}"\n')
        if done.returncode == 0 and load(home, name) == key:
            return f"Связка ключей, {SERVICE} / {name}"
        raise OSError("Связка ключей не приняла ключ")
    folder = home / "keys"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / name
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as stream:
        stream.write(key)
    return str(path)


def load(home: Path, name: str) -> str | None:
    if in_keychain():
        found = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", SERVICE, "-a", name, "-w"],
                               text=True, capture_output=True)
        return found.stdout.strip() or None if found.returncode == 0 else None
    try:
        return (home / "keys" / name).read_text().strip() or None
    except OSError:
        return None


def drop(home: Path, name: str) -> None:
    """Стереть ключ снятого участника. Нет его - значит, уже стёрт."""
    if in_keychain():
        subprocess.run(["/usr/bin/security", "delete-generic-password", "-s", SERVICE, "-a", name], capture_output=True)
    else:
        (home / "keys" / name).unlink(missing_ok=True)
