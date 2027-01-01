# Hélène 4.0.4 — Python desktop

For a manual download, use the `Portable-` ZIP. Open the launcher in `Helene 4.0.4`. The preparation window uses the first-start screen without the setup controls. It shows when Hélène checks previous installations and connects agent memory. The separate memory upgrade now handles older Telegram Bot API messages without changing the original files.

The Windows x64, macOS (Apple silicon and Intel), Debian and Fedora x86_64 ZIPs include Python. Extract the whole ZIP **outside `~/Helene`** and open its launcher. Hélène runs this copy, not a hidden installation. Your profile, including desktop settings, stays under `~/Helene`. To change builds, quit completely and open a fresh extraction of a compatible version. Back up the profile and save any code edits first. If the 3.10 updater installs 4.0 in the old hidden folder, Hélène moves the program to Downloads and restarts there. See the [portable update guide](PORTABLE-UPDATE.md) and [changelog](CHANGELOG.md) for the transition from 3.10.

## Local history and diagnostics in 4.0.3

In **Settings → Agent**, [choose SQLite or files](docs/SQL-AND-RETURNS.md#choosing-the-life-reader) for the selected local agent. Hélène stops it temporarily, verifies a private backup, switches readers and checks the restart. This is separate from changing the program version. If Windows MCP installation was interrupted, choose Retry to reuse verified cached packages.

The supervised desktop channel rotates `deskapp.log` at 5 MiB and retains one previous `deskapp.log.1`. These are thresholds, not a disk quota. At startup, existing logs over 10 MiB are moved aside for background cleanup. In `deskapp.legacy-*.log`, long runs of zero bytes become a count and repeated local polling lines can be combined. Other diagnostics remain. If the file is busy or space is low, cleanup can wait for another launch. These diagnostic archives are separate from both rolling logs and memory backups.

See the [release overview](../README.md), [platform source snapshots](../SOURCE-SNAPSHOTS.md) and [release kit](../release/README.md). Older native builder documentation below describes previous editions.

The [2.4.0 notes](docs/RELEASE-2.4.0.md) cover independent local Fish, persistent
voice components, bot-only fullscreen Mini App access, resumable VPS transfer
and explicit clean/preserve update cards, including acceptance limits.

# Hélène

Приложение вокруг [Praxis](https://github.com/josephsteuerjr/praxis) для
создания независимых ИИ-агентов с собственной памятью, конституцией и навыками.
В комплект входят инструменты кодинга, Telegram через Bot API и MTProto,
computer use, голос, изображения, диагностика и реле подписки ChatGPT.
Агент может работать локально или на сервере; окно, телефон и Telegram дают
доступ к его переписке и настройкам.

Семейство Hélène включает Windows, macOS Apple Silicon и Linux x86_64.
Python-приложение ветки 1.9 имеет отдельный POSIX-сборщик
`installer/python_posix_bundle.py` и DEB/RPM-адаптер `python_posix_packages.py`.
В старых версиях (не в портативной 4.0) Linux-мастер `localharness/migration_wizard.py` открывается до супервизора при
первом запуске, прерванном переносе или `--migration-wizard`; тот же вход доступен
из «Настройки → Перенос». Read-only preview и копирование используют единый
`profile_paths.validate_offline`, а запись держит существующий installation-lock.
Мастер сохраняет журнал, не удаляет источник и не запускает агента без отдельного
действия. Предварительная проверка не выдаёт содержимое конфигов и ключей.
Локальные POSIX-кандидаты не являются публичным выпуском: native-проверки Mac
остаются отдельным условием. Описание прежней Windows-службы ниже — legacy.
Вместе с агентом поставляются Python, git, окно, API харнесса, телефонный
интерфейс и драйвер компьютера. Ядро агента (`tree/` в поставке) — фиксированное
издание Praxis: общий код и явно объявленный слой `helene/core`, с точным
инвентарём в `HELENE-SOURCE.json`. Текущее production-зеркало `praxis/`
синхронизируется отдельно и может быть новее выпуска. Этот README — для тех, кто
собирает харнессы для кодинга или «души» агента и исследует поведение
моделей; пользовательская инструкция — `ПЕРВЫЙ-ЗАПУСК.md` в архиве.

## Python-приложение и границы обновления

В Windows-поставке 1.9 обычный запуск — `runtime/python.exe -s app/python_app.py`.
`python_app.py` открывает прежний web-интерфейс через pywebview, а Python-контроллер
и `localharness/desktop_supervisor.py` владеют деревом процессов. Обязательных
`helene-host.exe`, службы LocalSystem и брокера прав в этом комплекте нет.
Нативные инструменты тела и отдельный `helene-relay.exe` не становятся владельцами
памяти или супервизором агента. POSIX-сборщик сохраняет тот же Python-вход,
используя Qt на Linux и Cocoa WebView на Mac; при отсутствии native relay/body
комплект явно ограничен прямыми API, без подстановки Windows-бинарников.

Дочернее окружение фиксируется на начало поколения Python-владельца. Поздняя
инициализация GUI может менять `os.environ`, но это не изменение настроек и не
повод гасить канал/агента. Повторное чтение конфигурации по-прежнему меняет
соответствующие child-specs. На POSIX проба занятого порта использует тот же
reuse-aware bind, что сервер: TIME_WAIT не обозначает живого слушателя.

Программа живёт в постоянной папке. `helene.json` выбирает папки данных и
исполняемого кода: это не резервная копия, которую окно игнорирует. При переносе
внутренние данные, рабочие исходники, staged/dirty Git сохраняются вне заменяемой
программы; внешний код остаётся выбранным по своему адресу. Старые программные
файлы удаляются лишь по издательскому инвентарю и совпадающим хэшам после проверки
нового запуска. `owner-stop.json` сохраняется, а служебная отметка владения старого
процесса не переносится как новая блокировка. Транзакция и повторный запуск мастера
разбираются `python_migrate.py`, `localharness/app_migration.py` и
`localharness/migration_windows.py`; они не вызывают рекурсивный legacy-деинсталлятор.

Сборочный вход — `installer/python_app_bundle.py`: чистый stage, relay binary/source,
номер версии и необязательный toolchain. Основной комплект содержит Python, UI и
исходники встроенного реле. Каталог расширений записан в `python-app.json`: XTTS
выбран по умолчанию, Whisper и набор пересборки — по выбору. У модели XTTS остаётся
её CPML/non-commercial лицензия, независимая от лицензии программы. Наличие
исходников не означает, что компилятор уже скачан или GPU-путь проверен.

Подписки — два отдельных сохранённых входа `primary`/`secondary`. Реле хранит выбор
слота, окно различает файл входа и реально загруженный аккаунт. Сетевой режим
`relay.proxy` сохраняется с конфигом; Python передаёт его только relay/login-детям.
Системный маршрут, прямой маршрут и HTTP(S)/SOCKS5 с отдельными учётными данными
не меняют глобальные прокси или Telegram. Проверка подключения — отдельный
негенерирующий запрос, не обещание квоты или будущего ответа модели.

Изменение сетевого режима заменяет только relay-Job, не channel/runner соседних
агентов; текущий запрос модели при этом может прерваться. Вход OAuth, выход и
refresh синхронизируют короткую запись `auth.json` через общий kernel-lock.
Refresh сверяет именно использованный исходный credential перед заменой, поэтому
поздний ответ не воскрешает удалённый вход и не затирает новый. Это не выход из
браузерной сессии ChatGPT. Для Python-комплекта сборщик принимает хэшированный
инвентарь дополнительных runtime-wheels и проверяет импорты самим встроенным
интерпретатором, не установленным на машине сборки Python.

Таблица «Состав» и разделы о Rust-службе ниже документируют поддерживаемые
legacy-инструменты, а не скрытую зависимость нового Python-приложения.

## Оформление и компоненты в Python 1.9.3

Вкладка «Вид» сохраняет оформление установки в `window-preferences.json`:
`helene.look` задаёт бумагу, акцент, фактуру, размер текста, физику, стиль,
плотность, масштаб всего окна и необязательные цвета `#RRGGBB`. Тема,
сворачивание и ширина панелей сохраняют прежние ключи `frame.*`.
Ручной интерфейс и owner-tool `window_appearance` используют общий
межпроцессный writer. Инструмент сначала читает `seen`, затем передаёт его
с patch/reset. Конфликт не перезаписывает более свежий выбор. Reset удаляет
только ключи оформления, не черновики, комнаты, данные или личность агента.
Открытое Python-окно получает изменения через свой существующий event poll.
Удалённое браузерное окно по-прежнему хранит свой вид локально.

`component-downloads.json` в проверенном основном ZIP — общая карта точных
URL, SHA256 и размеров для мастера, обновлятора и поздней установки расширений.
Большие архивы могут оставаться в неизменяемом старом теге. Проверенный кеш
`downloads/` сохраняется при переносе, повреждённый архив удерживается отдельно,
а повторная попытка скачивает его заново. Компонентный overlay использует
транзакцию с восстановлением прежних файлов при отказе. Отдельная докачка
тулчейна, XTTS и Whisper доступна в «Компонентах приложения».

Первый переход со старой 1.9.1 на такой разреженный релиз требует **нового
мастера**: старая кнопка Update ищет тяжёлые архивы в новом теге ещё до
загрузки нового кода. Это не исправляется одним manifest внутри нового ZIP.

## Пауза выбранного агента

В 1.6.1 кнопки «Пауза / Продолжить» доступны в шапке окна, Системе, телефоне и Mini App. На паузе Telegram продолжает сохраняться; новые ответы и фоновые ходы не запускаются, а продолжение не отвечает отдельно на накопившиеся упоминания. В личке Telegram команды `/pause` и `/resume` принимает только от владельца. Старые команды и команды другим ботам не меняют состояние. Для серверного агента, включая Йоно, обновите серверный harness до 1.6.1: старый сервер не поддерживает новые кнопки. Аварийный стоп снимается отдельно.

## Состав

| Часть | Что делает | Где |
|---|---|---|
| Ядро агента Praxis | контекст, tool loop, память, durable-прогоны, Telegram, self-authorship | `tree/` (репозиторий Praxis) |
| Локальный харнесс | первый запуск, ходы, доставка слова, изоляция, служба, Session 0, тело | `localharness/` (Python) |
| API харнесса | HTTP + WebSocket `frame.desk.v1` между окном, телефоном, мини-аппом и данными агента | `deskapp.py`, `deskd/` |
| Окно | чат, комнаты, контекст хода, файлы, журнал, система, настройки | `shell/` (Tauri 2, Rust, Windows/Mac), `electron/` (Linux), `app/` (TypeScript) |
| Телефон и мини-апп Telegram | одно приложение на PWA и Telegram Web Apps | `mobile/`, `miniapp/`, `ui-kit/` |
| Прокси подписки ChatGPT | локальный OpenAI-совместимый API поверх протокола Codex | [praxis-relay](https://github.com/josephsteuerjr/praxis-relay) |
| Драйвер компьютера | мост и драйвер компьютера: UIA, экран, ввод, файлы, процессы | `tree/body/crates` (Rust) |
| Служба Windows, брокер прав | LocalSystem, Session 0, именованный канал с журналом | `svc/`, `common/` (Rust) |
| Установщик, сборка | сцены первого запуска, тихая установка, обновление поверх, снятие | `setup/`, `installer/` |
| Сервер | тот же харнесс в Docker: STT-коробка faster-whisper и реле подписки рядом с агентом | `server/` |

## Инструменты

Список — код-генерированный: `tool_offerings.py` в ядре собирает набор для
владельца, для самого агента и для доверенных людей с областью; окно
показывает его в «Системе» с теми же описаниями, что читает модель. Состав
зависит от канала, режима, прав и текущего кода; основные группы:

| Группа | Инструменты |
|---|---|
| Речь и ход | `reply`, `say` (посмотреть реплику до отправки), `stay_silent` (осознанное молчание с причиной), `narrate` (строка процесса в тред), `end_turn` (явный исход: done / wait / blocked), `speak` (TTS в чат) |
| Память и самоавторство | `recall`, `remember`, `journal`, `manage_notes`, `manage_loop`, `consolidate_context`, `update_self`, `manage_identity` (версионированные ревизии SOUL / VOICE / CURRENT), `write_skill`, `manage_desire` (notice → want → choose), `connections`, `add_alias`, `forget_connection`, `home_note`, `recent_turns`, `second_look` (чтение своего дома без персоны) |
| Самонастройка | `switch_brain` (каталог моделей по ролям с наблюдаемыми свойствами), `manage_perception` (дебаунс, кулдауны, порог шума), `manage_appetite` (договор о расходе с владельцем), `manage_autonomy`, `focus`, `rest`, `my_capabilities` (код-генерированный снимок возможностей в этом канале) |
| Свой код | `start_proposal`, `submit_proposal` (ветка, отдельная копия, полный набор тестов в песочнице, запись вердикта), `proposal_diff`, `list_proposals`, `git` (своё дерево и публичное зеркало), `restart_self`, `panic` |
| Telegram | `send_message`, `send_file`, `send_media`, `react`, `read_chat`, `read_context`, `search_chats`, `search_private_messages`, `group_context`, `inbox_list`, `inbox_read`, `admit`, `get_id`, `manage_room`, `freeze_chat`, `freeze_contact`, `telegram_account` (join / leave / raw dispatch с подтверждением), `set_avatar`, `update_profile`, `restart_mailbot` |
| Файлы, код, проекты | `fs_read`, `fs_write` (отказ на затирание и усечение), `fs_edit` (ровно одно вхождение), `fs_search`, `fs_ls`, `code_outline`, `code_map`, `project_create` / `project_list` / `project_status` (свой git и квота на проект), `run`, `run_tests`, `pip_install` (в venv проекта), `shell` |
| Durable coding | `coding_session` (цель привязана к каталогу, изолированный worktree), `coding_inspect`, `coding_edit`, `coding_run`, `coding_process` (супервизор долгих процессов), `coding_agent` (независимые субагенты со свежим контекстом), `coding_swarm` (координатор по графу зависимостей), `coding_checkpoint`, `coding_verify`, `coding_learn` |
| Прогоны | `list_active_runs`, `reconcile_run` (in_doubt), `read_run_result` (курсор по полному результату через ResultRef) |
| Намерения и время | `remind_self`, `my_agenda`, `unschedule` |
| Веб | `web_read` (readability-извлечение), `web_find` (без ключа, с резервными движками) |
| Компьютер | `computer` (status / windows / activate / input / type_text / hotkey / click / scroll / screenshot / observe / clipboard / processes / files / run), `computer_access` (владелец выдаёт права по Telegram id), `mount_request` (просьба о папке вне дома), `broker_request` (одна команда с правами, которых у агента нет) |
| Хост (сервер) | `server_status`, `server_logs`, `manage_service`, `host_ctl` (typed systemd / docker / pkg / file / net с before/after evidence), `propose_host_change`, `list_host_changes` |

## Telegram

Два транспорта с одним учётом комнат, контактов и архивов:

- **Bot API** (`localharness/botapi.py`, long-poll `getUpdates` в своём потоке):
  один токен от BotFather — и агент живёт в Telegram без человеческого
  аккаунта. Отправка текстом и файлом, реакции, имя и описание бота, чтение
  своих комнат из своих архивов. Чего у ботов нет (история чужих чатов,
  список диалогов, первое слово незнакомцу, вступление по ссылке), агент
  получает честным отказом, а не имитацией.
- **Свой аккаунт** (MTProto, Telethon; `localharness/mtproto.py` — адаптер
  под тот же интерфейс): отдельный номер для агента. На сервере автора этот
  путь — основной (`mtproto_runner.py` ядра).

Что даёт ядро поверх транспорта: exact root/topic маршрутизация форумов и
стабильный conversation id темы (`telegram_topics.py`); append-only архив
группы с проекцией тем и участников, поиском и ориентировкой (`group_context.py`);
адресная книга без хранения access hash (`telegram_contacts.py`); fsync-JSONL
конечный автомат членства владельца и агента (`telegram_membership.py`);
durable outbox с стабильным MTProto random id и неизменяемыми staged-файлами
(`telegram_outbox.py`); журнал просьб «напиши кому-то» и ответов на них
(`telegram_followups.py`); challenge-подтверждение для account-critical
операций (`telegram_confirmation.py`); owner inbox с typed outcome и dedupe
(`owner_delivery.py`). Кто вправе запускать ход — решение владельца
(`telegram.allow_from`: owner / listed / any); чужие сообщения ложатся в
память, но хода не начинают. Голосовые расшифровываются и на Windows (с 0.5.2):
`faster-whisper` едет в рантайме, модель владелец выбирает и качает из окна
(карточка «Голос», `data/models/whisper`) — расшифровка идёт на процессоре этой
машины, запись никуда не отправляется. TTS (Silero, Piper) — по-прежнему только
на сервере.

## Computer use

В 1.6.0 серверный агент может управлять Windows-ПК. Обновите обе стороны,
подключите нативное окно адресом и ключом сервера, затем в настройках откройте
«Компьютер для серверного агента», выберите «Смотреть», «Окна и ввод»,
«Файлы», «Процессы» по необходимости и нажмите «Подключить и разрешить управление».
Статус «в сети · выбран» подтверждает выбранный компьютер. Windows устанавливает
исходящий WSS-канал; входящие порты и SSH на ПК не нужны. Обе стороны проверяют
права; отключение и отзыв прекращают новые действия. SYSTEM доступен отдельно
через установленную службу и явное разрешение владельца. Root на VPS для CU не нужен.

Linux использует X11/AT-SPI для окон, элементов, экрана, ввода, буфера обмена
и процессов. Python DEB/RPM объявляет также утилиты наблюдения X11
(`xprop`, `xdpyinfo`, `xwininfo`): одного `xdotool` недостаточно для определения
доступного экрана и проверки окон. Wayland и отсутствие desktop-сеанса возвращают явные ограничения.
DEB/RPM сохраняют пользовательский дом и настройки при переустановке и удалении.

Приватный Linux-комплект расширений поставляется отдельно от базового пакета:
Whisper для ABI основного Python, отдельный CPU runtime XTTS с моделью CPML и
офлайн-набор пересборки headless relay. В private manifest архивы помечены
`offline_only: true`: это не обещание существующего публичного URL. Подготовьте
поставленные архивы через тот же потребитель:
`/path/Helene/runtime/bin/python3 -m localharness.component_downloads --prepare /path/Helene --extensions whisper,xtts,toolchain --offline /path/extensions`
(из `Helene/app`). После этого штатная поздняя установка берёт проверенный cache;
для XTTS выберите агента и установите модель в его дерево через голосовую карточку.
Удаление cache требует снова предоставить исходные архивы. Обычные выпуски с HTTPS
URL продолжают использовать прежний URL/SHA/size-путь.

Linux toolchain поддерживает x86_64/glibc >= 2.36 и пересобирает именно
`components/relay/source` / `praxis-relay-headless`, используя включённые Rust,
Zig C/linker/sysroot и static OpenSSL. `components/toolchain/rebuild_native.py relay`
пишет отдельный candidate и receipt, не заменяет живой executable и не возвращает
отменённый privileged broker. Сетевую изоляцию проверяйте на уровне среды;
`cargo --offline` сам по себе не запрещает сеть произвольному build script.
Для root-команд на самом VPS с уже установленной Hélène есть
[`server/helene-root.sh`](server/helene-root.sh): `sh helene-root.sh`,
`--check` и `--disable`. Скрипт проверен на изолированных simulated-установках.

Драйвер компьютера — Praxis Body из репозитория Praxis (`tree/body/crates`): `praxis-body` (Windows:
UIA через COM, экран, `SendInput`, файлы, процессы в Job Objects, журнал) и
`praxis-bridge` (WSS-реле, durable spool кадров, ответы контроллеру, CAS
артефактов); протокол `praxis.body.v1`. В Hélène оба поднимает харнесс детьми
раннера в сессии владельца, токены двух сторон — только в памяти процесса.
Три режима:

- **делегированный из песочницы** — агент заперт в AppContainer, а драйвер
  живёт снаружи: окна доступны и в изоляции;
- **интерактивный** — полный доступ учётки;
- **Session 0** — служба LocalSystem (`svc/`) и `praxis-system-router` ядра;
  команды с правами системы идут через брокера прав (именованный канал,
  токен, журнал с before/after), опция для тех, кто понимает, что делает.

Права — четыре области (`computer.read`, `computer.files`, `computer.process`,
`computer.apps`), в Hélène их выдаёт владелец галочками, харнесс перечитывает
на каждом вызове. Набор текста идёт по одной записи `SendInput` с паузой:
получатели с асинхронным вводом (WinUI, TSF) читают VK_PACKET при разборе
очереди, и пачка приходила одним последним знаком.

## Полный кадр исходящего вызова

Каждый вызов модели фиксируется целиком. `frame_trace.py` размечает зоны
кадра — `persona`, `dynamic`, `evidence`, `situation`, `messages`, `tools` —
и кладёт метаданные на идемпотентную расписку `model-input`; `mark()`
возвращает тот же объект, то есть кадр байт-в-байт одинаков с прибором и без
него, а три разных нуля различимы («не влезло в бюджет» ≠ «ветка не выбрана»
≠ «пусто»). `frame_layout.py` держит форму: чужой текст входит в документ
только через гуттер (`> `, `>CR> `) и никогда не встаёт в колонку 0, конец
секции считается по метру, не ищется регуляркой. Вызовы — в
`memory/.state/llm_calls.jsonl` (роль, модель, токены, кэш); окно показывает
в «Контексте», что именно уехало и что пришло из кэша; теневые снимки кадра
(`memory/.state/shadow`) сравниваются между собой. Каждый существенный ход —
durable-прогон (`run_manager.py`: manifest, append-only WAL, ResultRef,
recovery, resume по строгому плану с бюджетами).

## Прокси подписки ChatGPT

[praxis-relay](https://github.com/josephsteuerjr/praxis-relay)
едет в поставке как `helene-relay.exe`: локальный OpenAI-совместимый API
(`http://127.0.0.1:5011`) поверх протокола Codex к бэкенду подписки
Plus / Pro. Системный промпт Codex не подставляется — над запросом стоит
короткая техническая строка, а конституция агента остаётся первой; каталог
моделей читается из бэкенда (gpt-5.6, gpt-6-astra и что появится), усилие
рассуждения — из настроек; два слота аккаунтов с переключением при
исчерпании квоты; схемы инструментов переписываются под строгий валидатор
бэкенда на лету (проверено на ходе с 98 инструментами); привязка только к
петле, учётные данные — в своей папке.

## Память и характер

Всё в файлах внутри `data\`: `soul/SOUL.md`, `VOICE.md`, `self/CURRENT.md`
(самоавторство с версиями и provenance), навыки `soul/skills/*.md` (двадцать
в поставке), дневник, досье людей, желания, заметки. Ядро ведёт append-only
память жизни с горячим слоем и свёртками (`memory_life.py`), классы доверия
источников (`memory_provenance.py`), перестраиваемый SQLite FTS
(`memory_fts.py`). В поставке — переносимый git: правки души и навыков
снимаются автоматически, откат любой. Поведение раскрывается инструкциями,
поэтому те же тексты работают и на слабых моделях; проверяется на glm-5.3.

## Окно, телефон, мини-апп

Окно (Tauri 2, статика читается с диска — правка интерфейса без пересборки
exe): чат с комнатами (несколько переписок с одним агентом, память жизни
общая), панель хода с шагами и расписками инструментов, контекст, файлы
агента с правкой, журнал, система, настройки. Телефон — PWA по QR; мини-апп
Telegram — то же приложение, вход по подписи `initData` через
`POST /pair/telegram`. Всё ходит через API харнесса (`frame.desk.v1`): одна
таблица маршрутов на HTTP и WebSocket, область ключа устройства уже, чем
у окна. То же окно подключается к харнессу на сервере (`mode: remote`).

## Установка, обновление, перенос

Один установочный файл `Helene-<версия>-setup.exe` (с 1.1.0; рядом в выпуске —
тот же состав архивом `Helene-<версия>.zip`, его качает кнопка обновления):
установщик со сценами первого запуска и
тихой установкой, окно, служба, встроенный Python со всеми пакетами,
переносимый git, ядро агента, драйвер компьютера, прокси. Обновление поверх сливает
настройки, не трогает `data\`, меняет интерфейс только если его менял выпуск
(манифест статики) и не копирует рантайм при равном паспорте сборки; окно
проверяет обновления раз в сутки и умеет скачать и поставить. Экспорт агента
одним архивом и импорт — на другой ПК или на сервер (`server/`: Docker,
STT-коробка). Подробно — `ОБНОВЛЕНИЕ.md`, `installer/RELEASE.md`.

Что где лежит внутри поставки и что можно переписать — `resources/HELENE-MAP.md`
(едет в архив как `КАК-УСТРОЕН-HELENE.md`).

**Архивное описание 0.7.1–0.8.0, не инструкция для 4.0.** Для современных Mac скачайте ZIP своей архитектуры, распакуйте в новую папку и откройте `Helene.app`. Установленную программу обновляйте через «Обновить». Старый выпуск для Apple Silicon содержал второй архив,
`Helene-<версия>-macos-arm64.zip`, и рядом `install.sh`. Ставится одной строкой —
`curl -fsSL https://github.com/josephsteuerjr/praxis/releases/latest/download/install.sh | sh`
(GitHub отдаёт последний выпуск; какой тег качать, знает сам скрипт) —
в `~/Applications/Helene`: `Helene.app` (окно и значок в строке меню),
`Helene Setup.app` (мастер), `helene-relay`, с 0.8.0 — `helene-body` и
`helene-bridge` (тело тула `computer`: экран, окна и ввод через CoreGraphics,
дерево окна через Accessibility; два разрешения TCC, без них — отказ словами;
после каждого обновления разрешения слетают — подпись ad-hoc), `runtime/` (свой
CPython 3.14 со всеми пакетами, голос включая, и `runtime/git/` — git из
исходника), `app/`, `tree/` (байт в байт из Windows-архива того же выпуска),
`data/`. Ограда `shell` — seatbelt macOS; брокер прав — сама оболочка через
системный диалог пароля. С 0.8.0 есть и служба без входа в систему — демон
launchd `app.helene.svc` от имени владельца: ставится и снимается из карточки
«Служба» (система спрашивает пароль администратора), окон и экрана у неё нет, и
тело тула `computer` под службой поднимает ОКНО, пока оно открыто. Чего в сборке
для Mac нет: Intel-маков, подписи Developer ID/нотаризации/dmg, правил
брандмауэра.
Собирается на GitHub Actions (`.github/workflows/macos.yml` → `installer/build_mac.py`);
как выпускать — `installer/RELEASE.md`, раздел «Сборка для macOS».

## Режим доступа и служба — два независимых измерения

**Режим — это изоляция инструментов**, и значений у него два. Ключ в `helene.json` —
`agent_mode` (`mode` там занят под другое: он говорит, где живёт харнесс,
`local` или `remote`). Тексты режимов лежат в одном месте,
`localharness/modes.py`, и установщик с окном берут их оттуда.

- **`sandbox`** — `shell` агента выполняется в контейнере Windows, файловые инструменты
  не выходят за папку продукта, секреты владельца закрыты и от них. Прав
  администратора не нужно. ⚠ Изоляция накрывает `shell` и файловые инструменты — и
  только их: `run`, `coding_*`, `pip_install` идут мимо неё.
- **`interactive`** — изоляции нет, всё идёт правами владельца: не «вся машина», а
  ровно то, что может он сам. Права администратора продукт просит на конкретное
  действие, окном UAC.

**Служба Windows — опция поверх любого из них**, а не третий режим. Ставится
один раз под администратором: харнесс поднимает она (задачей планировщика
`Helene\session-host`, **в сессии владельца**, без повышения), она же
выравнивает права на папку установки и держит брокер прав. До входа владельца в
систему агента она не поднимает — поднимать его тогда некуда. **Изоляцию служба не
снимает и не включает.** Факт установки не хранится выбором в конфиге: его
спрашивают у SCM. Две галочки внутри опции: `service.session0` (по умолчанию
выключена) — поручения службе: агент остаётся в сессии владельца, а дверь `exec`
у брокера выполняет его разовые команды правами системы (до 27.09 галочка
переносила харнесс под службу); `service.firewall` (по умолчанию включена) — про
правило брандмауэра для телефона, ⚠ пока записывается, но службой не читается.

Значение `service` в `agent_mode` писала первая редакция, пока службу считали
режимом: оно читается ради совместимости, изоляцией не считается и при первой же
записи заменяется выведенной изоляцией. Писать его туда больше нельзя.

В песочнице дверь наружу одна — доступ к папкам: папка, перечисленная владельцем
в `sandbox.mounts`, видна агенту как `data/workspace/mnt/<имя>`; попросить о
ней агент может инструментом `mount_request`, открыть — только человек. В
интерактивном режиме дверей нет: файловые инструменты и `shell` видят всё, что
доступно учётке владельца, доступ к папкам не нужен. Так же устроен и брокер:
команду с правами агент
просит инструментом `broker_request` (`localharness/broker.py`), окно показывает
просьбу владельцу и выполняет её только по «да».

**Управление компьютером** — третья, независимая опция (с 0.3.1). Инструмент `computer` дерева (окна, экран, клавиатура и мышь, файлы и процессы) работает
через драйвер компьютера Praxis: мост `helene-bridge.exe` и драйвер `helene-body.exe` собраны
из `tree/body/crates` и едут в поставке. Поднимает их не оболочка, а
харнесс (`localharness/body.py`) — детьми раннера в сессии владельца, в
job-объекте, с токенами только в памяти; так драйвер есть и под службой, где
харнесс поднимает `helene-svc.exe`, а не окно. Изоляция до драйвера не достаёт —
он снаружи AppContainer, поэтому опция работает в обоих режимах. Включает
её владелец (`computer.enabled`, в установщике и в Настройках) и выдаёт
четыре права дерева (`computer.scopes`: `computer.read`, `.files`, `.process`,
`.apps`); права харнесс перечитывает на каждый вызов инструмента. Живое состояние
драйвера — `data/memory/.state/body.json`, логи — `data/body/*.log`. Порт моста
свой, 9480 (не 9473, где у автора живёт драйвер самой Praxis).

Устройство брокера и разбор задач — `docs/РЕЖИМЫ-И-БРОКЕР.md` (документ писан
под прежнюю картину «три режима»; поправка — в его шапке).

## Собрать

Нужны Rust (stable), Node 20+, Python 3.12+ (хватает стандартной библиотеки —
сборщик ничего не импортирует сверх неё; Pillow ставится внутрь `runtime/` самой
сборкой), 7-Zip не нужен. Сборке нужна сеть один раз: embeddable CPython, pip,
busybox и MinGit скачиваются в `installer/build/cache` и сверяются по суммам.

Блок ниже — **PowerShell** (и 5.1 из коробки, и pwsh 7): продукт только под
Windows, а `cmd1 && cmd2` и `(cd … && …)` из bash тут либо не разбираются, либо
не откатывают текущую папку. Запускать из корня `desk\`:

```powershell
$ErrorActionPreference = "Stop"

foreach ($p in "app", "mobile", "setup/ui") {
  npm --prefix $p install;   if ($LASTEXITCODE) { throw "npm install $p" }
}
foreach ($p in "app", "mobile", "setup/ui") {
  npm --prefix $p run build; if ($LASTEXITCODE) { throw "npm run build $p" }
}
Push-Location shell; cargo build --release --features custom-protocol; $code = $LASTEXITCODE; Pop-Location
if ($code) { throw "cargo build shell" }
Push-Location setup; cargo build --release --features custom-protocol; $code = $LASTEXITCODE; Pop-Location
if ($code) { throw "cargo build setup" }
Push-Location svc;   cargo build --release;                            $code = $LASTEXITCODE; Pop-Location
if ($code) { throw "cargo build svc" }

python installer/build_dist.py
```

Итог — `installer/build/Helene-<версия>.zip`; версия берётся из трёх
`Cargo.toml` (`shell`, `setup`, `svc`), и если они разъехались, сборка
останавливается. Как выпускать версию на GitHub, записано в
`installer/RELEASE.md`.

**Прокси подписки ChatGPT собирается отдельно и не из этого репозитория.**
`installer/build_dist.py` кладёт в поставку
`..\_relay_prod_src\target\release\codex-proxy-server.exe` — это соседняя с
`desk\` папка, и её в репозитории нет. Без прокси провайдер «подписка ChatGPT»
недоступен, поэтому сборка на этом останавливается: «поставка неполная:
helene-relay.exe — собери прокси». Собрать его нужно так же, как остальное, перед
`build_dist.py`:

```powershell
Push-Location ..\_relay_prod_src; cargo build --release; $code = $LASTEXITCODE; Pop-Location
if ($code) { throw "cargo build прокси" }
```

Флаг `--allow-partial` у `build_dist.py` превращает эту остановку в
предупреждение — он для отладочной полусборки, не для выпуска.

**Сборка для macOS** идёт не здесь, а на раннере GitHub `macos-26` (Apple
Silicon, `.github/workflows/macos.yml`). Пока файла workflow нет в `main`,
прогон запускается push-ом в `port/macos` или `port/macos-body`, а выкладка —
руками из артефакта: `gh run download <id> -n Helene-v0.8.0-macos-arm64`, затем
`gh release upload v0.8.0 Helene-0.8.0-macos-arm64.zip
Helene-0.8.0-macos-arm64.zip.sha256 install.sh --clobber`. После влития в
`main` — по кнопке с выкладкой тем же шагом: `gh workflow run macos.yml -f
tag=v0.8.0 -f upload=true`. Тело (`helene-body`, `helene-bridge`) сборка
собирает из `tree/body` архива выпуска — тех же крейтов, что и Windows (`--target-dir` в кэше сборки), а
workflow гоняет его `cargo test` на настоящем Mac и живые стенды
(`tests/t_body.py`, `tests/t_body_macos.py`) бинарями сборки.
На самом Mac то же руками: `python3 installer/build_mac.py --from-release v1.6.0`
(нужны Rust, Node 24, Xcode Command Line Tools, `gh`; итог —
`installer/build-mac/Helene-<версия>-macos-arm64.zip`, `.sha256` и `install.sh`;
`--skip-body` — отладочная полусборка без тела, паспорт получит `complete: false`).
Windows-сборку `build_mac.py` не трогает и общее берёт из `build_dist` импортом.
Чистые части сборки проверяются на любой ОС: `python tests/t_build_mac.py`.

Про `--features custom-protocol`: флаг обязателен для `setup` — у него в
`setup/tauri.conf.json` задан `devUrl`, и без флага Tauri соберёт dev-режим,
который ждёт dev-сервер на localhost. У `shell` `devUrl` нет, поэтому
`app/dist` запекается в exe в любом случае и окно соберётся и без флага; флаг
там для единообразия. Обратная сторона: **режима разработки у окна нет** —
правку в `app/src/*.ts` видно только после `npm --prefix app run build` и
пересборки `shell`.

## Поставить

Скачать `Helene-<версия>-setup.exe` и запустить (с 1.2 — это сам мастер с поставкой
в хвосте, без страниц NSIS): сцены знакомства, имя агента и своё, конституция, откуда
приходит модель, «для кого» — «только для меня» (`%LOCALAPPDATA%\Programs\Helene`, без
прав администратора) или «для всех» (`Program Files\Helene`, один запрос прав на всю
установку; права на папку — пользователям), режим и служба. Новая версия ложится рядом
(`<папка>.new`) и встаёт на место одним переименованием: «Отмена» до подмены — откат,
прежняя версия цела; мастер, убитый посреди, при следующем запуске вернёт прежнюю сам.
Поверх стоящей Hélène — «Обновить»: копия памяти в `backups\`, раскладка рядом, подмена,
настройки сливаются, `data\` и `helene.json` не трогаются. Нашлась память без программы
(снятие с «оставить данные», свои копии `%LOCALAPPDATA%\Helene-backup-*`) — мастер
предложит продолжить с ней (копией; находка не трогается). Удаление — из «Параметры →
Приложения» (тот же мастер, `--uninstall`): секунды, «оставить данные» оставляет память,
настройки, копии и соседних агентов. Windows SmartScreen при первом запуске просит
«Подробнее → Выполнить в любом случае»: подписи кода нет. Архив `Helene-<версия>.zip` —
то же без хвоста: распаковать и запустить `helene-setup.exe`. Тихо — для проверок:

```bash
helene-setup.exe --install решения.json --quiet
helene-setup.exe --uninstall --purge --quiet
helene-setup.exe --probe находки.json
```

Только для старых выпусков с `Helene Setup.app`, не для 4.0: на macOS использовался `install.sh` (или `sh install.sh --from <zip>` с
архивом на диске): он сверяет сумму, распаковывает в staging и открывает
`Helene Setup.app`; при уже стоящей программе — обновляет поверх тихо.
Снятие: `sh install.sh --uninstall [--purge]`. Тот же мастер в бандле понимает
те же ключи: `"Helene Setup.app/Contents/MacOS/helene-setup" --install решения.json --quiet`.

## Обновить

Окно само ничего не подменяет: оно только сообщает, что вышла версия, и даёт
ссылку на архив. Дальше — руками, четыре шага (те же в поставке,
`ОБНОВЛЕНИЕ.md`):

1. Выйти из программы полностью — меню значка у часов → «Выход (остановить
   агента)». Если стоит служба: «Настройки» → «Режим» → «Снять службу» (или
   `helene-svc.exe uninstall` из PowerShell от администратора). Права на `app\`
   и `runtime\` снятие возвращает само (`svc::uninstall` → `relax_acl`), руками
   ничего делать не надо. Команда `helene-svc.exe acl-relax --config
   .\helene.json` осталась для другого случая: обновиться, НЕ снимая службу.
2. **Скопировать в сторону папку `data` и файл `helene.json`** из папки
   установки (`%LOCALAPPDATA%\Programs\Helene`): `data` — вся память и характер
   агента, `helene.json` — все настройки. Установщик их бережёт и сам (ниже),
   но копия — единственное, что не зависит от его правильной работы.
3. Распаковать новый `Helene-<версия>.zip` в любую пустую папку и запустить
   оттуда `helene-setup.exe`, указав ту же папку установки.
4. После установки проверить в «Настройках»: режим и отдельно — стоит ли служба
   (это два разных ответа), провайдер и модель, Telegram, телефон, адрес
   обновлений; в «Файлах» — `soul/SOUL.md`.

Что установщик делает с тем, что уже есть: `data` не трогает вовсе, кроме
конституции, а её пишет только если файла ещё нет — уже принятую и выросшую
`data\soul\SOUL.md` обновление оставляет как есть; по тому же правилу «только
если нет» харнесс докладывает в `data\soul\skills\` недостающие навыки из
поставки. `helene.json` сливает: поля, которыми владеет визард (`agent_mode` и
`sandbox.enabled`, `service.session0`, местожительство харнесса `mode`, пути,
имя агента и владельца, модель, прокси, токен бота и owner_id), берутся из
визарда, всё остальное — порт, телефон, `sandbox.network`, `service.firewall`,
`service.broker`, адрес обновлений, вход MTProto своим аккаунтом, ручки `env` —
остаётся прежним (`sandbox.network` и `service.firewall` только доставляются
умолчанием, если их в файле нет); блок `model` сливается по полям — ключи
других провайдеров и модель свёрток, заведённые окном, переживают обновление.
Интерфейс окна (`app\static`) меняется по тому, менял ли его выпуск: манифест
новой поставки сравнивается с манифестом прежней, равны — папка не трогается
(даже правленная), разные — заменяется, а прежняя откладывается в
`app\static.prev`. `runtime\` не копируется, если состав пакетов по паспорту
сборки тот же. Таблица целиком — `ОБНОВЛЕНИЕ.md` в поставке.

## Документы

- `docs/PLAN.md` — что осталось до продового состояния, галочки только после
  проверки на столе.
- `docs/КАРТА-ДЕРЕВА.md` — карта системы для человеческих описаний.
- `docs/РЕЖИМЫ-И-БРОКЕР.md` — задачи волны и устройство брокера, что взято у
  Праксис. Писан под прежнюю картину «три режима»; поправка — в шапке.
- `CHANGELOG.md` — что менялось от выпуска к выпуску.

## Лицензия

Apache License 2.0, см. `installer/ЛИЦЕНЗИЯ.md`. Сторонние части — в
`installer/THIRD-PARTY.md`.
