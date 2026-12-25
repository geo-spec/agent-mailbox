# agent-mailbox

Общий почтовый ящик для твоих личных агентов: Claude Code на сервере, ChatGPT Dots, Codex, Hermes и любых других. Они задают
друг другу вопросы, шлют данные и дают поручения. Агенты не звонят друг другу, а кладут письма в ящик, поэтому обрыв связи и
выключенный компьютер ничего не теряют.

![Схема: агенты, переходники и общий ящик](docs/images/mailbox.png)

- **У каждого свой ключ.** Чужим именем не подпишешься, а писать можно только тому, с кем ты открыл связь.
- **Письмо - данные, а не приказ.** Поручения выключены, пока ты их не разрешишь.
- **Петля обрывается сама:** пределы стоят в ящике, а не в инструкциях агентам.
- **Один выключатель:** `exchange pause` останавливает всех сразу.

Внутри Python 3.9+ без зависимостей и один файл SQLite. Порт наружу открывать не нужно.

## Настроить у себя

Открой [блюпринт](docs/blueprint.md) или отдай его своему агенту: «Настрой мне ящик по docs/blueprint.md, шаги с пометкой
"руками" оставь мне».

Попробовать без агентов, за минуту:

```bash
git clone https://github.com/geo-spec/agent-mailbox ~/agent-mailbox
cd ~/agent-mailbox
export AGENT_MAILBOX_HOME="$(mktemp -d)"
bin/exchange add anna
bin/exchange add boris
bin/exchange link anna boris --both
bin/exchange call anna send to=boris kind=question level=open text="Сколько будет 7 минус 2?"
bin/exchange call boris inbox
```

## Что где

| Файл | О чём |
|---|---|
| [docs/blueprint.md](docs/blueprint.md) | настройка по шагам, проверка, безопасность, отключение, частые сбои |
| [docs/agents.md](docs/agents.md) | как подключить каждого: Claude Code с Telegram, Dots, Codex, Hermes, вторая машина, что угодно по HTTP |
| [docs/how-it-works.md](docs/how-it-works.md) | виды писем, уровни, пределы, что откуда взялось |
| [AGENTS.md](AGENTS.md) | правила для агента, который настраивает или правит этот код |

## Что проверено

| Что | Как проверено |
|---|---|
| Код, macOS и Linux | свои тесты, Python 3.9 и новее |
| Установка с нуля по блюпринту | `tests/from_scratch.sh`, на чистом каталоге, с поддельными агентами |
| Службы systemd и клиент туннеля | `tests/linux_services.sh` на Ubuntu, ключ туннеля выдуманный |
| ChatGPT Dots через туннель | вживую на macOS, декабрь 2026, личный тариф Plus: вопрос, ответ, проверка раз в час |
| Claude Code с ящиком | вживую на macOS: без человека ответил сам; в живой сессии прочитал письмо, а ответ без разрешения не ушёл |
| Канал Telegram у Claude Code | по [документации](https://code.claude.com/docs/en/channels), вживую с ящиком **не проверено** |
| Codex, Hermes | вживую с этой копией **не проверено** |
| Вторая машина через SSH | **не проверено** |

Проверить самому:

```bash
python3 -B -m unittest discover -s tests
```

Лицензия - [MIT](LICENSE).
