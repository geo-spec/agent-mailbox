#!/bin/bash
# Службы из блюпринта на настоящем Linux: письмо будит команду, клиент туннеля скачан, сверен и запущен.
# Меняет домашний каталог и службы пользователя, поэтому только для одноразовой машины, например CI.
set -euo pipefail
[ "${CI:-}" = true ] || { echo "только в CI: скрипт меняет домашний каталог"; exit 2; }
sudo loginctl enable-linger "$USER"
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
for _ in $(seq 20); do systemctl --user is-system-running >/dev/null 2>&1 && break; sleep 0.5; done
cp -R "$(cd "$(dirname "$0")/.." && pwd)" ~/agent-mailbox
mkdir -p ~/.local/bin && ln -sf ~/agent-mailbox/bin/exchange ~/.local/bin/exchange
export PATH="$HOME/.local/bin:$PATH"

exchange join dots --as other
printf '#!/bin/sh\ntouch "$HOME/woken"\n' > ~/ring && chmod +x ~/ring
exchange join claude --as claude --with dots --wake "$HOME/ring"
systemctl --user is-active exchange-wake-claude
exchange call dots send to=claude kind=question level=open text="Проснись" >/dev/null
for _ in $(seq 60); do [ -e ~/woken ] && break; sleep 0.5; done
[ -e ~/woken ] || { journalctl --user -u exchange-wake-claude --no-pager | tail; exit 1; }
echo "письмо разбудило команду"

# Блок установки клиента берётся из самого блюпринта, чтобы текст и проверка не разошлись.
awk '/^   v=v[0-9]/{on=1} on&&/```/{exit} on{print}' ~/agent-mailbox/docs/blueprint.md > ~/install.sh
grep -q sha256sum ~/install.sh
bash -euo pipefail ~/install.sh
printf 'tunnel_%s\nsk-fake\n' 0123456789abcdef0123456789abcdef | ~/agent-mailbox/bin/dots-tunnel setup
mkdir -p ~/.config/systemd/user && cp ~/agent-mailbox/deploy/dots-tunnel.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now dots-tunnel
sleep 8
said="$(~/agent-mailbox/bin/dots-tunnel check 2>&1 || true)"
echo "$said"
grep -q ready <<<"$said" && grep -q 'OpenAI не пускает: status 401' <<<"$said"

cp ~/agent-mailbox/deploy/mailbox-serve.service ~/.config/systemd/user/
echo 'MAILBOX_HOST=mailbox.example.org' > ~/.config/agent-mailbox.env
systemctl --user daemon-reload && systemctl --user enable --now mailbox-serve
sleep 2
code() { curl -s -o /dev/null -w '%{http_code}' -H "Host: $1" "${@:2}"; }
[ "$(code mailbox.example.org http://127.0.0.1:8797/health)" = 200 ]
[ "$(code mailbox.example.org -X POST -d '{}' http://127.0.0.1:8797/mcp)" = 401 ]
[ "$(code evil.example.org http://127.0.0.1:8797/health)" = 403 ]
key="$(cat ~/.local/share/agent-mailbox/keys/dots)"
[ "$(code mailbox.example.org -H "Authorization: Bearer $key" -d '{}' http://127.0.0.1:8797/v1/inbox)" = 200 ]
echo "вход по HTTP отвечает только своему имени и ключу"

exchange leave claude
[ ! -e ~/.config/systemd/user/exchange-wake-claude.service ]
systemctl --user disable --now dots-tunnel mailbox-serve
echo "службы работают и снимаются"
