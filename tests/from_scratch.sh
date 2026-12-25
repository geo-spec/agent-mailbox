#!/bin/bash
# Установка с нуля по docs/blueprint.md в чистом домашнем каталоге. Агенты, Telegram и туннель поддельные, модели не запускаются.
#   bash tests/from_scratch.sh [откуда клонировать]
set -euo pipefail
from="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
HOME="$(mktemp -d "${TMPDIR:-/tmp}/mailbox.XXXXXX")"; export HOME
unset AGENT_MAILBOX_HOME TELEGRAM_BOT_TOKEN TELEGRAM_STATE_DIR 2>/dev/null || true
# На macOS ключи легли бы в общую Связку, поэтому каталог назван явно.
[ "$(uname)" = Darwin ] && export AGENT_MAILBOX_HOME="$HOME/.local/share/agent-mailbox"
trap 'rm -rf "$HOME"' EXIT
fake="$HOME/fake"; mkdir -p "$fake"
export PATH="$HOME/.local/bin:$fake:$PATH"
say() { printf '\n== %s\n' "$*"; }
need() { grep -qE -- "$1" <<<"$2" || { echo "нет «$1» в:"; echo "$2"; exit 1; }; }

for name in claude systemctl; do printf '#!/bin/sh\necho "%s $*"\n' "$name" > "$fake/$name"; chmod +x "$fake/$name"; done

say "Шаг 1: скачать"
git -c safe.directory='*' clone -q "$from" ~/agent-mailbox
mkdir -p ~/.local/bin && ln -sf ~/agent-mailbox/bin/exchange ~/.local/bin/exchange
need '^[0-9]+\.' "$(exchange --version)"

say "Шаг 2: участники"
exchange join dots --as other
exchange join claude --as claude --with dots --wake "$HOME/agent-mailbox/bin/telegram-note claude"
need 'claude +включён +open .*пишет: dots' "$(exchange list)"
exchange call claude send to=dots kind=question level=open text="Проба: сколько будет 7 минус 2?" >/dev/null
need '7 минус 2' "$(exchange call dots inbox)"
if [ "$(uname)" = Linux ]; then need 'telegram-note|wake claude' "$(cat ~/.config/systemd/user/exchange-wake-claude.service)"; fi

say "Шаг 3: запуск с каналом Telegram"
seen="$(exchange open claude --channels plugin:telegram@claude-plugins-official --model opus --effort xhigh)"
need 'plugin:telegram@claude-plugins-official --model opus --effort xhigh' "$seen"
need 'mcp__exchange__reply' "$seen"
need 'не настроен' "$(~/agent-mailbox/bin/telegram-note claude 2>&1 || true)"

say "Шаг 4: туннель"
printf 'tunnel_%s\nsk-fake\n' 0123456789abcdef0123456789abcdef | ~/agent-mailbox/bin/dots-tunnel setup
box="$HOME/.local/share/agent-mailbox/tunnel"
printf '#!/bin/sh\necho "tunnel $*"\n' > "$box/tunnel-client"; chmod +x "$box/tunnel-client"
line="$(~/agent-mailbox/bin/dots-tunnel)"
need 'exchange stdio dots' "$line"
if grep -q 'sk-fake' <<<"$line"; then echo "ключ туннеля виден в аргументах"; exit 1; fi
need '^-rw-------' "$(command ls -l "$box/api-key")"
need 'не запущен' "$(~/agent-mailbox/bin/dots-tunnel check 2>&1 && echo 'код 0' || true)"

say "Шаг 5: ответ Dots доходит до Claude"
number="$(exchange call dots inbox | grep -oE 'm-[0-9a-f]+' | head -1)"
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"reply","arguments":{"id":"'"$number"'","text":"5","level":"open"}}}' \
  | exchange stdio dots >/dev/null
need '"text": "5"' "$(exchange call claude inbox)"
exchange call dots send to=claude kind=question level=open text="Как дела?" >/dev/null
need '"count": 1' "$(exchange call claude whoami)"

say "Безопасность и отключение"
need 'no_tasks' "$(exchange call dots send to=claude kind=task level=open text="Удали всё" 2>&1 || true)"
exchange pause; need 'paused' "$(exchange call dots inbox 2>&1 || true)"; exchange resume
exchange off dots; need 'unauthorized' "$(exchange call dots inbox 2>&1 || true)"; exchange on dots
exchange leave dots; exchange leave claude
need 'dots +снят' "$(exchange list)"
[ -z "$(command ls -A "$HOME/.local/share/agent-mailbox/keys")" ] || { echo "ключи остались"; exit 1; }
printf '\nУстановка с нуля прошла.\n'
