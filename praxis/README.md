# Praxis

**Экспериментальный серверный режим «Развилки» (по умолчанию выключен).**
Только на изолированной копии с локальной POSIX ФС, SQLite с FTS5 и JSON.
Нужны `PRAXIS_FRAME_EPOCH=1` и `PRAXIS_FRAME_EPOCH_ROOMS=*`. Не использовать со
старым runner/mailbot или общим сетевым томом. Это не инструкция к выкладке.
См. начало `ARCHITECTURE.md` для границ поиска, резервирования и согласованности.

Симуляция без работы на живом потоке: `python -B praxis_test.py -v test_forks_simulation
test_forks_historical test_forks_delayed` (одна команда на Linux). Проверяемые реплики,
их авторство и порядок сравниваются на входе `llm.chat` в двух независимых опытах.
Нет обращения к модели или Telegram. Это не побайтовое равенство всех запросов:
служебная цитата последнего хода и дополнительные инструменты проверяются отдельно.

Проверка до перехода: `python -B -m forks_rehearse --offline --synthetic`, затем
`python -B -m forks_rehearse --offline --copy /absolute/path/to/frozen-base` только
на отдельном закрытом снимке, содержащем memory/. Не указывать рабочую установку.
Проверка сравнивает с файловым читателем этой версии; это не запуск прежнего бинарника.
Счётчики legacy_revision_places и input_cursor_drift отдельно от ошибок переноса.
`IncompatibleCut` и счётчики `preflight_*`: старый и новый читатели выбирают разные
ревизии или у архивных правок нет точной пары. Переход остановлен до смены режима.
Сохранить оба источника для сверки; не повторять правки вслепую и не менять маркер.
При LegacyRevisionConflict или PendingArchiveRevisions не возвращать старый бинарник.

До любых дополнений к Life на разрешённом, полном, остановленном снимке можно запустить
`python -B -m forks_survey --offline --copy /private/frozen --out /private/review.json`.
Вход — отдельная копия с `memory/`; выход — новый приватный файл вне копии. В консоли
только число записей, в файле адреса и даты архивных правок без пары. Не пересылать
манифест. Это не согласие на перенос. При таких записях `migrate-dated` остановится
до первой дописи. Не очищать pending и не удалять архив ради успешной проверки.

Для перехода без дописи спорных правок на **новой одноразовой копии**:
`python -m forks_service migrate-preserving --offline` (схема 10). Каждая неподтверждённая
входящая live-правка останется архивным свидетельством. Счётчик `unconfirmed` включает
даже редакции с уже известным номером. Подтверждённые удаления и выбор старого читателя
при ничьей по-прежнему могут потребовать дополнений. Для возврата к файлам использовать
`rollback --offline` этой версии. Чистая прежняя 4.5 умеет читать результат, но не
знает о метках спора: не запускать её приём Telegram. При сохранённых спорах нужен
читатель с `forks_file_view.py`, а не просто совпадающий номер схемы SQL. Проверить
после возврата `test_forks_return_view` и `test_bootguard_forks_return` на стенде:
в поиске, карточке и ленте удалённое остаётся скрытым, спор отмечен. При отказе
`rollback` не подменять метку или историю вручную. Не запускать писателей в режиме
`rollback`. До запуска после смены режима подтвердить `active` или `legacy`.

Отдельный старый режим `python -m forks_service migrate-dated --offline` имеет другую политику.
Это запись исторических дополнений в JSONL, не диагностика! Перед ней проверить
резерв всех файлов, закрыть писателей и дождаться пустой очереди групп. При любой
ошибке отбросить всю пробную копию, не продолжать с частично изменённой. Не переносить
SQLite в другой абсолютный путь: путь `PRAXIS_BASE` внутри контейнера должен совпадать.
Сверить счётчики, `verify`, перезапуск, новое событие, `rollback` и чтение прежней
программой. Откат сохраняет дополнения и последующую историю. Каталоги `.state/forks-*`
не заменяют независимый резерв. Проверки `test_forks_dated` и `test_forks_delayed`.

1. Остановить всех читателей и писателей, в том числе supervisor, mailbot, служебные
   задания, редакторы и старый код. Проверить копию всего дерева памяти с `.state`
   и независимый резерв оригиналов. Завершить прежнюю миграцию буферов.
2. На копии `python -m forks_service enable --offline`, затем `verify --offline`
   с тем же префиксом. Проверка читает оригиналы и может согласовать проекции;
   не применять её к единственному экземпляру. Отказ не обходить сменой флага.
3. При потере проекции или смене её формата после проверки оригиналов использовать
   `python -m forks_service rebuild --offline`. Старая БД с боковыми файлами
   остаётся в `.state/forks-retired-*`. Для пробной работы оба сервиса должны быть
   одной версии, на одном каталоге. Не включать старую подачу `PRAXIS_FRAME_INDEX_BODY`
   при переносе. Если она уже включена, отдельно согласовать этот выбор: обновление
   старого каталога при активном SQL недоступно, INDEX.md может устареть. Не менять
   существующую политику показа без решения автора.
4. Перед возвратом к старым читателям завершить ожидающие групповые обращения и
   сверить архивные правки. При остановленных процессах **новым** кодом выполнить
   `python -m forks_service rollback --offline`. Не возвращать старый код при отказе.
   Проверить актуальные версии, доступность источников, зеркала и заявки на смену эпохи.
   Если в старом режиме появились новые оригиналы, для возврата нужен новый импорт.

Поиск текущих реплик, включая свёрнутые: `memory_navigate` с `corpus=history`.
В личном пробуждении или диалоге с владельцем без знания номера чата:
`memory_navigate(corpus='places', action='search', query='воскресенье', mode='fts')`.
Из результата взять `address` и `version` для `open` и `replies` в том же корпусе.
Для своей записки `corpus='notes', action='search', query='поздняя квитанция'`, затем
`open`. При отказе из-за смены версии повторно искать, не подставлять прежний текст.
История не требует ручной разметки. Для локальной семантики см. ARCHITECTURE и
`python -B bench_semantic.py /absolute/path/to/model`. Для инвентаризации и отзыва
закрытых источников `python -m forks_run_review --help`; предварительно прочесть
ограничения в модуле. Не выдавать инвентаризацию за разрешение использовать данные.

Отдельный добровольный индекс действий для личного окна: `memory_navigate(corpus='activity',
action='filter', query='after:model_completed outcome:failed')`, затем `trace` с адресом и
версией из выдачи. Это порядок записанных событий, не доказательство причинности.
Сначала прочесть «История действий» в ARCHITECTURE: доступ к метаданным и выбор
оригиналов независимы. Установка кода сама по себе не запускает сбор метаданных.

Проверки механизма: `python -B praxis_test.py -q test_forks_faults test_forks_admission
test_forks_service test_forks_epoch_move`. Для проверки масштаба и прямой правки профиля
см. `bench_increment.py` и `bench_documents.py` (синтетика, Linux, без живых доставок).

Praxis — один серверный агент с долговечной файловой памятью и несколькими исполнительными
органами. Модель, личность, память, решения, Telegram-контур и единственный Forge живут на
сервере. `praxis-serverd` и Windows Body исполняют команды рядом с нужной машиной, но не содержат
LLM, собственного task store или второго «я».

Этот README описывает вход в **текущее дерево репозитория**. Что именно развёрнуто сейчас, какой
commit прошёл gate и как откатываться, фиксирует только [`STATUS.md`](STATUS.md).

## Где что искать

- [`ARCHITECTURE.md`](ARCHITECTURE.md) — устойчивые контракты, владение состоянием и поведение при
  сбоях;
  Там же — раздел «Форма кадра»: чем гарантируется, что чужой текст в её контексте
  остаётся данными, а не структурой;
- [`CODEMAP.md`](CODEMAP.md) — файлы и их фактические роли;
- [`STATUS.md`](STATUS.md) — единственная оперативная правда о live/candidate, проверках и rollback;
- [`VISION.md`](VISION.md) — направление продукта, без журнала релизов;
- [`AGENTS.md`](AGENTS.md) — опасные операции и правила работы с этим репозиторием;
- [`body/README.md`](body/README.md) — сборка, установка и диагностика Windows Body.

## Главные границы

- `agent.py` принимает решения и исполняет модельный tool loop; `mtproto_runner.py` держит живой
  Telethon client, маршрутизацию чатов и серверные часы.
- Каждый существенный ход получает неизменяемый `RunContext` и каталог
  `memory/runs/YYYY-MM/<run_id>/` с контекстом, WAL-событиями, полными результатами, артефактами и
  итоговым `RECAP.md`.
- Каноническая память — Markdown, append-only JSONL и проверяемые snapshots. SQLite FTS и карты —
  перестраиваемые индексы, а не память и не task store.
- Persona читает только полностью provenance-valid `soul/self/CURRENT.md`; missing/corrupt CURRENT
  fail-closed и никогда не подменяется legacy `soul/self.md` или history.
- Форумная группа имеет один root-профиль доступа, но отдельную историю и reply route для каждого
  topic. Сырые сообщения архивируются с exact peer/topic/message provenance.
- Прямые Telegram-отправки и расписание сначала записывают durable intent, затем касаются сети;
  повтор использует тот же MTProto `random_id`.
- Входящие для владельца имеют append-only ledger `owner_delivery.py`; действующая проекция —
  Telegram. Непрочитанное и прочитанное, но ещё не обработанное не исчезает из-за мягкого history
  budget интерфейса.
- Один Forge хранит инженерные задачи в `memory/.forge/`. Серверный root-broker и Windows Body
  получают только typed execution envelope и возвращают evidence.
- Praxis herself is the sovereign actor `praxis:self`: ей доступны документы, код, server/root,
  Windows interactive/SYSTEM и noncritical/raw/join/leave Telegram-операции. Проверки, receipts,
  provenance и rollback помогают ей действовать точнее, но не являются скрытым veto. Основной
  модельный tool loop не имеет потолка; bounded limit существует только у явно вспомогательных
  проходов.
- Только human owner через публичный tool/API выдаёт и отзывает доступ другим людям. Trusted human
  не может передоверить права, вызвать raw Telegram account API или SYSTEM. При наличии у Praxis
  полного shell/root это governance-инвариант системы, а не обещание криптографической sandbox-
  изоляции от неё самой.
- Account-critical Telegram-вызов может инициировать Praxis или owner, но исполняется лишь после
  exact-подтверждения новым сообщением owner DM. `requested_by` и `confirmed_by` остаются разными
  полями; параметры живут до TTL в зашифрованном spool, а JSONL и durable run evidence хранят только
  redacted schema marker, digest и opaque reference.
- Windows side effects требуют стабильный idempotency key. Детерминированные `request_id` и
  `operation_id` сохраняются при ручном retry того же намерения.

## Первый запуск для разработки

Нужны Docker Compose и Telegram MTProto credentials. Секреты остаются в `.env` и runtime-файлах,
они не коммитятся.

```bash
cp .env.example .env
# заполнить TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE и PRAXIS_OWNER_ID
docker compose run --rm praxis python mtproto_login.py send
# после получения кода:
docker compose run --rm praxis python mtproto_login.py code 12345
docker compose up -d --build
docker compose logs -f praxis
```

Модельные роли и лимиты живут в runtime-файле `memory/llm.json`; `.env.example` документирует
остальные настройки. Production compose, дополнительные процессы и host mounts находятся в
`docker-compose.deploy.yml`. `praxis-serverd` и `praxis-body-bridge` устанавливаются как отдельные
systemd units, а не как второй агент внутри Compose.

Образ Python использует Debian trixie. При сборке явно устанавливаются
`ca-certificates` и `libbrotli1`, затем `dpkg --compare-versions` проверяет минимумы
`20250419+deb13u1` и `1.1.0-2+deb13u1`; более новые версии разрешены. Python-зависимости
требуют `brotli>=1.2.1` и `certifi>=2026.10.19`. Если репозиторий не предлагает эти
версии, сборка должна завершиться ошибкой, а не принять старые пакеты.

Для получения обновлений безопасности нужен свежий build без старого apt/pip-слоя:
`docker compose build --pull --no-cache praxis` (или `docker build --pull --no-cache .`).
Обычный `up --build` может использовать кэш; изменение manifest не обновляет уже
запущенный контейнер. Офлайн-регрессии: `python -m unittest -v test_container_security`.
Они проверяют manifests и исполняют version guard с подставными пакетами, но не
заменяют реальную сборку образа и проверку доступности пакетов в apt/PyPI.

### Конфигурация Codex relay

Codex здесь не отдельный «авторизационный файл Praxis», а OpenAI-compatible relay для
`frameworks.openai` в приватном runtime-конфиге `memory/llm.json`. Нормальный путь обновления
`base_url` и ключа — owner-панель: она показывает ключ только маской, требует подтверждение при
применении и затем делает атомарную запись с правами `0600`. Пустое поле ключа означает
«оставить текущий», а не стереть его; проверка роли после правки доступна тем же пультом. Все
процессы подхватывают изменение по mtime, поэтому для обычной смены relay/token рестарт не нужен.

На самом первом старте, пока `memory/llm.json` отсутствует, код один раз переносит
`OPENAI_BASE_URL` и `OPENAI_API_KEY` из окружения в этот файл. Это bootstrap-миграция, не
постоянный источник конфигурации. В production-контуре контейнеры ходят к локальному relay через
host Caddy; ожидаемый URL — `http://host.docker.internal:5012`. Compose описывает только этот
маршрут: он не создаёт relay/Caddy и в данном репозитории нет скрипта логина/refresh для внешней
Codex-авторизации. Их следует документировать рядом с тем host-сервисом, который реально владеет
учётной записью и refresh-token, а не выдумывать в репозитории Praxis.

### Markdown и SQL при первом развёртывании

Человекочитаемый Markdown и append-only JSONL — канонические данные Praxis: корневые living docs
описывают систему, `soul/` хранит конституцию/голос/навыки, а `memory/` — наблюдения, отношения,
run-evidence и навигацию. `memory/INDEX.md`, `memory/maps/*.md` и отдельные `CURRENT.md` —
генерируемые представления, а не второй источник истины; роли каталогизированы в
`ARCHITECTURE.md`, `CODEMAP.md` и `memory/README.md`.

Отдельной SQL-схемы, миграции или create-DB скрипта для развёртывания нет — и это намеренно.
SQLite используется как локальный, пересобираемый ускоритель (`memory/.state/recall.sqlite3` для
FTS и индекс наблюдений Windows): таблицы создаются приложением при первом доступе, а FTS умеет
собрать временную БД, проверить её и атомарно заменить рабочую. Docker Compose и Dockerfile не
создают внешнюю БД. Не удаляйте всю `memory/.state/` как «кэш»: рядом с производными SQLite там
живут outbox и durable ledgers, которые должны попадать в backup.

`mailroom_bot.py` читает секрет `PRAXIS_MAIL_BOT_TOKEN` из private `.deploy.env` и работает
headless: поллит IMAP, обновляет `memory/mailbox.json`, присылает новые письма и карточки изменений.
Он не открывает HTTP-порт и не публикует Mini App/PWA.

Полезные обслуживающие команды:

```bash
docker compose exec praxis python -m memory_index build
docker compose exec praxis python consolidate.py --force
docker compose exec praxis python praxis_test.py discover -q
```

Полный Python gate, Forge/process tests и проверки с дочерними процессами запускаются только внутри
Linux Docker/WSL или на Linux-сервере. Нативный Windows inline runner для них запрещён; точные
ограничения — в [`AGENTS.md`](AGENTS.md). Rust-команды для Windows Body приведены отдельно в
[`body/README.md`](body/README.md).

## Данные и восстановление

Private live Git может версионировать soul/self provenance и выбранную человеческую память, но
публичный GitHub получает только sanitized source snapshot: без live self/rails, диалогов, людей,
комнат, целей, receipts и runtime state. Runtime-ledgers, Telegram session, outbox, run evidence,
Forge state и device spool должны сохраняться операционно, но не публиковаться.
Приватные `memory/dialogues/*`, `memory/access/TRUST.md` и `memory/goals.md` сохранены как runtime-
данные, но больше не отслеживаются source Git. Удалённые backup/probe/roomgate и старые
freeze/архивные personality файлы доступны через историю Git и не должны возвращаться в рабочее
дерево.
Нельзя считать весь `memory/.state/` кэшем: удаляемы только явно производные SQLite/карты; журналы
intent/acceptance и control state несут доказательства незавершённых эффектов.
В backup вместе должны попадать `memory/.state/owner_delivery/`,
`memory/access/devices/events.jsonl` и соответствующий ему
`memory/.state/praxis_device_auth.key`: ledger без своего HMAC-ключа считается повреждённым, а не
поводом молча выпустить новую authority.

При расследовании сначала смотрят live-код, `memory/runs/*`, outbox/ledger и реальные логи, а уже
потом производные карты. Неизвестный результат side effect не объявляется ни успехом, ни безопасным
повтором: run переходит в `in_doubt` до сверки evidence.

## Провенанс документации

В корне поддерживаются только шесть living-документов: `README.md`, `ARCHITECTURE.md`, `CODEMAP.md`,
`STATUS.md`, `VISION.md` и `AGENTS.md`. Subsystem-документы вроде `body/README.md` не меняют это
правило. Living docs описывают текущие контракты и не хранят дневник проходов разработки;
исторические спецификации и причины решений остаются адресуемыми через Git:

```bash
git log --all -- '*.md'
git show <commit>:<path>
```

Новая реализация сначала получает код, тесты и evidence, затем обновляет `ARCHITECTURE.md`,
`CODEMAP.md` и `STATUS.md` в соответствии с их ролями.

## Голос Праксис и MiniApp — XTTS

XTTS — единственный активный TTS backend (`PRAXIS_TTS_BACKEND=xtts`), без скрытого перехода на Piper, Silero или Edge. Распознавание Whisper остаётся отдельной функцией. Модель и PyTorch живут в отдельном серверном runtime `/opt/praxis-xtts`; основной агент обращается к нему через приватный UDS.

В существующем MiniApp → Система группа «Голос» идёт после контейнеров и мозга: состояние модели, пауза/включение озвучки, каталог с поиском, «Послушать» и отдельное «Выбрать и включить». Проба не меняет выбранный голос. «Свой голос» принимает файл или запись микрофона: чистая речь одного человека 3–60 секунд, до 8 МБ. Добавление создаёт профиль через conditioning XTTS, без отдельного обучения модели. Имя, профиль и исходный нормализованный WAV приватны; удаление убирает образец. Загрузка файла доступна и без разрешения на микрофон.

`voice_message(text, caption="")` сохраняет точные слова в каноническом media intent. Праксис сама решает, какую реплику озвучить. После допуска синтез идёт в фоне вне ONE_MIND, а готовый OGG/Opus отправляется штатным sender как голосовое. Постановка в работу, готовность файла и Telegram acceptance — разные состояния. Историческое имя `speak` доступно только для восстановления прежних checkpoint.

Модель остаётся резидентной при паузе озвучки. Пауза останавливает текущий синтез и откладывает ещё не отправленные намерения; пробы остаются доступны. Изменение выбранного голоса не переписывает профиль уже допущенной реплики. Ревизия настроек не даёт запоздавшему запросу выбора снова включить озвучку после паузы.

```bash
sudo python3 /opt/praxis/xtts_install.py
sudo systemctl enable --now praxis-xtts.service
sudo python3 /opt/praxis/xtts_control.py status
```

Постоянный тембр выбирает владелец через MiniApp. Начальный профиль пуст; тестовый голос не назначается автоматически. CLI `catalog`, `configure --speaker "<имя>"` / `configure --reference /absolute/reference.wav` и `enable` сохраняют возможность явного серверного выбора. CLI `disable` дополнительно останавливает service; кнопка паузы в MiniApp оставляет модель горячей.

`miniapp_voice.ts` и scoped CSS — отдельный компонент. Для установленного старого MiniApp `xtts_miniapp_patch.py` готовит проверяемый узкий backend patch и новые assets, сохраняя байты прежних JS/CSS. Его таблица HTTP/WS-маршрутов и owner/device auth остаются общими. Профили меняет host service; UI хранит только временные запросы и приватные пробы. Перед заменой установленного UI обязательны фактические hash guards, backup и отдельная проверка браузером.

Runtime закреплён в `requirements-xtts.lock`, веса — revision и SHA-256 manifest; notice модели сохраняется рядом. Секреты не передают через argv или audio URL. Изменения конфигурации имеют JSONL receipts. При смене tools binding действует явная несовместимая граница; точное дописывание следующих совместимых ходов остаётся `legacy`.
# Forge team candidate

This candidate adds durable team coordination to the existing Praxis Forge. `coding_agent` supports exact-result disposition and complete paged records; `coding_swarm` carries accepted dependencies, linked rework and coordinator checkpoints. `coding_control` exposes Pause/Stop/Resume with actual receipts. `coding_review` prepares independent frozen review or an isolated A/L/B/M merge candidate, retains findings and records the author's separate decision. These tools do not apply live updates.

The Runs screen contains an owner-only team panel with actual agents, stages, outputs/files, limits and control history. Read-oriented scouts/reviewers cannot execute shell/edit tools or elevate through a child worker. Editing workers serialize on a shared physical root; independent roots can run concurrently. Existing uncapped tasks retain that policy; new task defaults are explicit. Provider-context append and privacy boundaries remain unchanged.
