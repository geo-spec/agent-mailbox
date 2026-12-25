"""Фильтр того, что не ходит через обмен никогда: ключи, пароли, контакты, карты, закрытые папки.

Это страховка, а не допуск: рабочие сведения и рассказ о другом человеке обычными словами он не узнает.
"""

from __future__ import annotations

import re

# Имя секрета ловится и слитно (accessToken, DB_PASSWORD), и в JSON. Повторения ограничены: иначе длинный нарочный текст
# разбирается секундами.
_AFTER = r"(?:_[a-z0-9_]{1,40})?[\"'»]?\s*(?:[:=]|\s-\s)\s*[\"'«]?(?=[^\s\"']{0,80}\d)"
_VALUE = r"(?!\$[\w{(]|\*\*|<)[^\s\"'<>{}]{4,}"
_WORDS = r"(?:password|passwd|pwd|[_-]pass|пароль|secret|секрет|(?:api|access|secret)[_ -]?key|пин-?код|код из смс)"

_AT = r"\s{1,3}@\s{0,3}|@\s{1,3}|\s{0,3}[(\[]\s?(?:at|собака)\s?[)\]]\s{0,3}|\s{1,3}(?:собака|собачка)\s{1,3}"
_DOT = r"\s{0,3}[(\[]\s?(?:dot|точка)\s?[)\]]\s{0,3}|\s{1,3}(?:dot|точка)\s{1,3}|\.|\s{1,3}\.\s{1,3}"

RULES = (
    ("ключ или токен", re.compile(
        r"\bax_[A-Za-z0-9_-]{20,}|\b(?:sk|xai)-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|"
        r"glpat-[A-Za-z0-9_-]{15,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|xox[abprs]-[A-Za-z0-9-]{10,}|"
        r"(?<![\w-])eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}|BEGIN [A-Z ]{0,30}PRIVATE KEY|"
        r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}|\b(?:hf|ntn|secret)_[A-Za-z0-9]{20,}|\b[sr]k_(?:live|test)_\w{16,}")),
    ("пароль или код", re.compile(
        rf"(?i){_WORDS}{_AFTER}{_VALUE}|"
        rf"(?:token|токен){_AFTER}(?=[^\s\"']{{0,80}}[a-zа-я]){_VALUE}|"  # «token: 4096» - это число, а не секрет
        r"://[^\s/:@]{0,80}:[^\s/@]{3,80}@|\bbearer\s+[\w.~+/-]{16,}")),
    ("почтовый адрес", re.compile(r"(?<![\w.+-])(?!git@)[\w.+-]+@[\w-]+\.[A-Za-zА-Яа-я]{2,}")),
    ("почтовый адрес", re.compile(  # записанный словами, чтобы обойти правило выше
        rf"(?i)[\w.+-]{{1,64}}(?:{_AT})[\w-]{{1,64}}(?:{_DOT})[a-zа-я]{{2,}}")),
    ("телефон", re.compile(
        r"(?<![\w.-])(?:\+\d{1,3}[\s.(-]*|[78][\s(-]+(?=\d{3}[\s)-]+\d{3})|8(?=\d{10}(?!\d)))"
        r"(?:(?<=\+\d{3})[\s.(-]*\d{2}|\d{3})[\s.)-]*\d{2,3}[\s.-]*\d{2}[\s.-]*\d{2}(?![\w-])")),
    ("закрытую папку", re.compile(r"(?<![\w-])private/(?!(?:tmp|var|etc|public)\b)")),
)
CARD = re.compile(r"(?<!\d)(?:2[2-7]|[3-6]\d)(?:[\s-]?\d){11,17}(?!\d)")


def luhn(number: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(number)):
        digit = int(char)
        if index % 2:
            digit = digit * 2 - 9 if digit > 4 else digit * 2
        total += digit
    return total % 10 == 0


def find_forbidden(text: str) -> str | None:
    for name, rule in RULES:
        if rule.search(text):
            return name
    for match in CARD.finditer(text):
        if luhn(re.sub(r"\D", "", match.group())):
            return "номер карты"
    return None
