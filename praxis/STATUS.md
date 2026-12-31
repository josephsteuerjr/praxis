## 29.12.2026 · История действий · поверх Forge v6 и напоминания (3f14df3a)

Linux, активная SQLite Life. Частный производный индекс `activity` и фоновая сверка
требуют отдельного допуска, тексты `runs` по прежней подборке. См. ARCHITECTURE.md.
Проверять в изолированной копии. Этот раздел не подтверждает установку или включение.

## 28.12.2026 · Решение перед выходом R6 · кандидат с SQLite

Заменяет R5. Вложенный poll доступен для диагностики и в окне Forge. Для старого
обрыва см. ARCHITECTURE.md: явная сверка, отдельное закрытие попытки, решение
по делу в новом окне. Не автоматический повтор. Перед возвратом кода завершить
сверку и доставку таких решений: прежний обработчик не знает их основания.

## 27.12.2026 · Решение перед выходом R5 · кандидат на 67ffa0c1 с SQLite

Заменяет R4. У Forge читаемая квитанция ещё не доказательство её сохранения:
пока синхронизация не подтверждена, оставляем неизвестный исход без повтора.
Режим решения перед выходом включается отдельно (PRAXIS_WORK_EXIT=decision-v1).
Сверка квитанций и удержание отменённых отчётов действуют и без него.
Не включает новую проверку самоизменения или Continuity 5. При возврате кода
сохранять SQLite и новые события. До возврата проверить незакрытые отправки,
авторов, отмены и квитанции; без сверки не выпускать старую очередь.
Ниже — история кандидатов, не инструкция по установке или откату.

## 27.12.2026 · Решение перед выходом R4 · кандидат к d53d66d8f

На отдельном срезе 4.5 (локальная база 8bbb7778), вместо R3. Новое чтение после
сводки, проверка отправителя и удержание отменённого отчёта после снятия флага.
Не установлен. Настройки и действующие карточки не менялись. Не совмещён с SQL или 5.
Перед установкой нужны отдельное решение, сверка рабочего дерева, профиля, открытых
отправок и возвратов, общий прогон и резерв. Старый код не умеет удерживать обычные
отчёты отменённых авторов: откат с такой очередью без её разбора недопустим.

## 27.12.2026 · Решение перед выходом R3 · локальный кандидат к 8bbb7778

Заменяет 21db3ea. Повторное полное чтение из другого дела не снимает ручную паузу и не
меняет карточку. Разделены закрытие окна сверки и доставка; отзыв промежуточного уведомления
не отменяет обещанный итог. Выключен по умолчанию. Отдельно от SQL и Continuity 5.

## 27.12.2026 · Решение перед выходом R2 · локальный кандидат к 8bbb7778

Заменяет 35529d1: повторное чтение, возврат к вопросу, различение будильников и ручная пауза.

В рабочую установку не вносился. Переключатель и область описаны в ARCHITECTURE.
Отдельно от предложения Continuity 5 и переноса памяти. Перед возможным включением
сверить базу, профиль и активные окна, провести общий прогон, зафиксировать решение
владельца и видимое Пракс уведомление с порядком возврата. Выключение флага не
отменяет уже записанные решения, будильники и отправки. Не переигрывать старые события.

## 27.12.2026 · Развилки после d5897da, только кандидат

Схема 10. После `rollback` файловые чтения сверяют спорные правки с Life.
Прежнее окно отменено: новый код и дату переключения согласовать заново.
Успешная репетиция d5897da не проверяла эти чтения и не относится к этой версии.

## 27.12.2026 · Настоящее Пракс, кандидат на базе 67ffa0c1 с SQLite

Исправлена сборка новых кадров, без повторного переноса, смены прав или снятия
очереди. Согласование и установка отдельно, включая обновление кода демона serverd.
Возврат только к совместимой базе с SQLite, без подмены данных старым снимком.

## 27.12.2026 · Развилки после aceaab0, на рассмотрение, не устанавливать

Ручной поиск по разговорам и авторским запискам, разбор архивных ссылок на ответы.
При правках без пары перенос остановлен до дописей. Нужны разбор Пракс, новое решение
о спорных записях и отдельное решение владельца. Сведения об испытаниях aceaab0
не переносятся на эту редакцию автоматически. Формат 9, только чистый стенд.

## 27.12.2026 · Развилки после 0c39b50, кандидат, не выкладка

Схема 9. Явный перенос по датам на свежей копии со строгой проверкой добавлений.
Предыдущие тестовые базы не применять. Нужны проверка реального среза, новый ход,
обратный переход прежним читателем и решение владельца. См. README и квитанции стенда.

## 26.12.2026 · Развилки после 8db3aa1: только стенд

Ускорена первая загрузка и сверка, уточнена запись поздних оригиналов и удалений,
добавлены раздельные симуляции перехода и возврата. Схема 7. Прежнюю БД эксперимента
не переносить: при повторной репетиции начинать с чистой копии исходных файлов.
Часть старых записей имеет подтверждаемый второй формат. Остальные расхождения
сохраняются: не выбирать между разными текстами за автора, не включать на сервере.

## 26.12.2026 · Развилки, локальный кандидат к 8bbb7778

Опциональная инкрементальная SQLite для серверной Пракс, формат 7. Не установлена.
Новый путь проверяет происхождение свёрток и досье, добавляет поиск оригиналов, связи,
фоновые векторы и проверки повторных запросов. Обнаружены исторические расхождения
между выборами ревизий. Отказ отката нельзя обходить ручной сменой маркера. Вход через
README, границы и ограничения в ARCHITECTURE. Сквозные проверки на синтетике не
заменяют миграцию полной копии и проверку фоновых работ. До рассмотрения выкладки
сверить живое дерево и все процессы, включая писателей вне runner/mailbot, проверить
старые свёртки и фактическую политику поиска, провести репетицию перехода и возврата,
полный gate на точной версии и отдельное решение владельца. Статус проверок и хэши
относятся к внешним квитанциям. Никаких изменений личных файлов Пракс.

## 26.12.2026 · Continuity 4.5, кандидат к 96a643ef

Ведение принятых дел и повторное чтение критиком. Статус проверок относится к
точному дереву из внешней квитанции, не к рабочей установке. Не меняет задним
числом выбор автора, паузы, квитанции или состояние предложений. Перед отдельным
вводом проверить HEAD, активные ходы, флаги и совместимость с Continuity 5.

## 24.12.2026 · Квитанции и cache-layout

Кандидат поверх установленного на Атланте `bf66403a`: точные квитанции Forge,
ручное восстановление доставленного хода и опциональная раскладка OpenAI.
Запись о проверке и состоянии установки ведётся отдельно: наличие кода не
подтверждает выкладку, старый возврат или выигрыш кэша. По умолчанию OpenAI
сохраняет склейку; исторические вызовы ожидают адресного решения, не переигрываются.

## 26.12.2026 · Кандидат: авторские свёртки Telegram-групп

Изменение к `1ac29939`. Состояние установки: журнал `memory/deployments/compaction.jsonl` (telegram-group-author-v1) и запущенный процесс. Для полного сценария нужны включённые
`PRAXIS_CHAT_REPLY_HAND`, `PRAXIS_FRAME_EPOCH` и участие комнаты в `PRAXIS_FRAME_EPOCH_ROOMS`.
Проверить фактические значения перед установкой; код не меняет профили, рычаги и сохранённые ходы.
В этом кандидате прежняя предварительная свёртка при 80% отменена, в том числе при явно
заданном `PRAXIS_EPOCH_ARCHIVE_EARLY`. Ремонт отказа приёма полной эпохи остаётся отдельным.
Описание от 16.12 ниже относится к предыдущей версии.

## 24.12.2026 · Continuity

0–2 включён на Атланте на c76bd809, ready и два обращения к диспетчеру подтверждены
при установке. Поведение GPT этими проверками не установлено. 3–4 — отдельная разработка:
явная повестка, составные ожидания и восстановление отчёта до допуска к отправке.
У адресного возврата обнаружен отдельный блокер: в pilot-v2 вложенный вызов из
Python мог не дойти до исполнения и оставить исходный ход running. В кандидате
исправлены путь IPC и передача потери квитанции родителю, добавлены проверки
закрытия хода и зачёта батарей с пропусками. Уже открытые операции требуют
индивидуальной сверки. Наличие этого кода не означает прохождение полного gate или выкладку.

## 23.12.2026 · Forge, интеграция на основе e24353f9

Динамические участники, адресная почта, ожидание и передача точных результатов.
Отдельно изменены упаковка чтения критика и отчётность шардового раннера.
В Linux с подменой провайдера проверена рекурсивная ветка из трёх процессов на одном
слоте. Это не свидетельство поведения живой модели и не CLEAR. Внешний ремонт
Уробороса по поручению Егора, не submit/apply самой Пракс. Состояние активации
сверять по фактическому HEAD, записи загрузки и release ref, не по наличию текста.
Новые задания и планы без числовой ширины используют допуск по памяти; прежние
числа сохраняются. Чтобы задать прежнюю ширину новым работам: max_active_workers=8
при создании задания, max_parallel=3 при создании плана. `cast` показывает заготовки
до запуска. Откат к коду без mesh/v3 только после сверки очереди, активных ожиданий
и новых журналов; не перезаписывать живые данные.
Навык для Пракс предлагается отдельно; авторские файлы не входят в изменение.

## 21.12.2026 · локальный кандидат возврата по всем результатам

Основа ff61e826, дерево 4b49c54a. В существующем пилоте Пракс может выбрать
2–4 результата одного дела для общего возврата. Включение флагов, перенос
старых карточек и автоматический запуск следующего исполнителя не предусмотрены.
Испытания идут на синтетических делах без внешней доставки. На рабочую Пракс
этот кандидат не устанавливался. До отката требуется сверить незавершённые
комплекты, показы, активные ходы, обещания и очередь доставки.

После независимой проверки в кандидате исправлены повтор регистрации на другом
деле, обработка занятых назначений, опросы участников, поздний quiet и проверка
доказательств. Добавлен 31 сценарий, включая перезапуск и неизвестный исход
запроса с дополнением. Запуск на рабочих данных не проводился.

## 21.12.2026 · локальный кандидат отчёта по обещанию

Основа 4ae333c3, включая изменения видео. Включённый пилот позволяет явно обещать итог при принятии дела
из подтверждённого разговора Telegram. В личном возврате по результату принимается
отдельное решение и через существующий outbox отправляется авторский итог.
Старые дела не получают обещания. Долги в фазе reporting видны в обзоре.
Для отправки нужен прямой coding_session. Рабочая установка и её настройки не изменены.

При откате сначала остановить новые приёмы, дождаться окончания возвратов, сверить
обещания, записи linked-report и инструментальные квитанции. Незавершённые отчёты,
включая queued и unknown, блокируют откат до сверки. Не запускать старый обработчик
на таком ящике. Не править вручную историю или ключи.

## 21.12.2026 · локальный кандидат повторной проверки WAL

На основе ff61e826 полный обход проверяет байты завершённых ходов при каждом вызове.
Изменение журнала при неизменном счётчике или изменение манифеста возвращает ход на
обычную проверку. Приватные HMAC, формат рабочих данных и настройки сохранены.

Измерение в изолированной Ubuntu WSL, 20 серий. Повторный полный обход 1 024 ходов
с журналами по 1 КиБ занял по медиане 91,97 мс против 17,27 мс на основе.
Дешёвый обход после него занял 1,39 мс против 0,87 мс, без чтения содержимого.
В наборе из четырёх журналов на 104 МиБ повторная полная сверка заняла 85,34 мс.
В исправных наборах число повторных разборов событий и обращений под блокировкой
после прогрева равно нулю. Цена зависит от объёма файлов и нагрузки.
Рабочая система не менялась. Проверка общего возврата Forge остаётся отдельной.

## 20.12.2026 · локальный кандидат продолжения хода Forge

Результат той же работы между вызовами модели добавляется в следующий вход
активного хода с собственной квитанцией. Исходный пакет, профиль и прежние
входы сохранены. После ревью a963afaf уточнены проверки старта, принадлежности
ответа и истории прямых опросов. Явное чтение не требует подписки на уведомление.
Исправлены восстановление одиночного task_control, пробуждение после сбоя
и проверка продолжения после одинаковых ответов.

После ревью f59663c5 исправлено восстановление после отказа в завершении.
Повторные чтения проходят проверку перед отправкой. Сокращённые ответы
сверяются с сохранёнными байтами инструмента. Несогласованные ключи,
публикации и события вызова блокируют подтверждение показа.

Состав, прогоны и ограничения зафиксированы в пакете кандидата. Требуется
независимая проверка точного патча. Живая установка, флаги и рабочие данные
не менялись. Откат при активном claim с дополнениями не поддерживается.
Сначала нужно завершить такие ходы.

## 18.12.2026 · локальный кандидат для личного обзора и возврата к делу Forge

Общий Outcome применяется к связанным результатам Forge. После аварии
Праксис видит состояние доставки отдельно от своего последнего решения.
Получение, показ, подтверждение публикации и решение записаны раздельно.
Кандидат подготовлен для независимой проверки. Включение не выполнялось.

В пятнадцатой редакции разделены выход проверочных команд и доказательство
по связанному отчёту. Показаны версии проверок и границы решения автора.
Обновлены защита паузы, допуск до загрузки, повторный заказ до отправки,
очередь и публикация независимого ревью. При переходе нужны согласованные
версии читателей и писателей. Пилот по-прежнему выключен.

В четырнадцатой редакции Праксис снова видит предел десяти новых
уведомлений за проход. Сверка уже начатых доставок не расходует
этот лимит. Два целевых теста пройдены в изолированной копии.

Тринадцатая редакция добавляет сверку после показа и закрытия,
проверку версий всех запросов критиков и состава при переносе тестов.
Конфликт файла с каталогом доступен для явного решения. Хвост журнала
без LF не подтверждает публикацию. Уведомление привязано к первой
попытке даже при правке во время отправки или сбое записи подтверждения.

Двенадцатая редакция сохраняет решение при сверке закрытого дела.
Обзор и возврат требуют подтверждения Stop. Исправленный итог после
показа удерживается до личного выбора. Проверка критика учитывает
назначение и запрос. Обычный Forge узнаёт погашенную версию после
сжатия журнала. Сбой после допуска сырого вызова Telegram оставляет
исход неизвестным. Заказ отчёта учитывает связанные нити.

Одиннадцатая редакция связывает показ результата с полным ответом
инструмента в запросе к модели. При замене квитанции обычный Forge
с выключенным пилотом учитывает попытки и доставку по версии публикации.
После ответа модели статус in_doubt по-прежнему удерживает дело.

Десятая редакция сохраняет неопределённость после допуска текста.
Координатор восстанавливает отметку с учётом уже обработанных событий.
Отсутствие проверяется по компонентам пути. Квитанция остановки
проверки привязана к точным байтам результата.

Девятая редакция блокирует положительный вердикт при незавершённой
остановке критика и неполной описи исходников. Повреждённую отметку
публикации можно восстановить по проверенному результату. Сбой
после допуска загрузки вложения оставляет исход неизвестным.

Восьмая редакция сверяет файлы ревью, остановку проверки и замечания
критиков. Обрыв после записи результата воркера допускает сверку точных
байтов. Раннер фиксирует одноразовый допуск перед передачей файла
и проверяет управление Forge вместе с публикацией Stop. Обоим процессам
Telegram владельца нужен протокол admit_v3.

Седьмая редакция ограничивает проход Forge одним ходом, различает
подготовку и начало вызова и обновляет все нити общего ответа.
Раннер сам выдаёт допуск Telegram владельца с учётом остановки.
Сервису достаточно чтения общего каталога. Проверка на изолированном
стенде использует синтетический клиент и два представления каталога.

Шестая редакция исправляет обработку конфликтующей отмены, неполных
результатов критиков и отправок при изменившемся адресе или состоянии.
Владельческий Telegram RPC требует согласованной версии обоих процессов.

Во второй редакции потерянный ответ модели требует сверки. Проверка паузы
охватывает запуск живого и восстановленного инструмента. При выключении
событий обычного Forge неподтверждённые записи ждут включения источника.

Обзор доступен в собственном ходе Праксис при вызове my_agenda.
Второй этап требует отдельного включения. Только новая задача с явно
принятыми целью, границами, критерием и следующим шагом получает карточку.
За повторным событием остаётся прежний результат. Пауза действует до
выбранного условия или нового решения. Старое расписание не мигрирует.

## 16.12.2026 — общая память при чтении всей группы

При подготовке группового хода отдельная тема с разрешённым чтением всей
комнаты учитывает собственную историю и уже общую память этой группы.
Покрытие архива проверяется по исходным записям обоих мест. Ключи записи,
журнал привязок и границы чтения отдельных форумных тем остаются прежними.

## 16.12.2026 — очередь свёртки больших групп

У версии с этим изменением свёртка перед публикацией и подбор её источников
учитывают текущую редакцию Telegram во всём канале. Устаревший дубль остаётся
в исходном журнале. При включённом ремонте эпох свободный обработчик получает
задачу на одну предварительную свёртку при 80% бюджета ленты. Явное значение
`PRAXIS_EPOCH_ARCHIVE_EARLY=0` выключает предварительные задачи. При переполнении
обращение сохраняется до подтверждённого запуска штатного хода. Предел относится
к одному представлению ленты, история не обрезается. Новая запись во время
проверки откладывает свёртку до повторной сверки. Ошибки целостности
по-прежнему запрещают публикацию.

## 13.12.2026 — поиск ревью Forge и сборка STATE

Для поиска номера ревью используй `coding_review(action="list", task_id=...)`.
Список помечен `checked=false`. Для проверки выбери `status` с `review_id`.
Вызов `status` без номера по-прежнему проверяет все снимки и может занять минуты.
Правила допуска и выбор квитанции для submit сохранены.

Для флага Forge в STATE перечитывается карточка задачи. Если подходящей карточки нет,
проверяются ещё не показанные изменения upstream. В `substages_ms` доступны `state.forge`,
`state.loops`, `state.selfdev`, `state.perception`, `state.unanswered`, `state.stress`,
`state.appetite` и `state.usage`. Формат данных прежний. База кандидата `74efafd1`.

## 13.12.2026 — ускорение подготовки ленты

В этой версии обычный читатель обновляет редакции и архивные связи при дописывании событий.
На POSIX при кэше дней включена карта зависимостей двух мест. Параметр
`PRAXIS_VOLATILE_ROOM_GRAPH=0` возвращает полную проверку графа. При сомнении в источниках
обычный читатель выполняет полную проверку. Публикация свёрток и строгие проверки идут прежним путём.
Канон остаётся в файлах. Откат кода не требует переноса памяти.
Контрольная версия до изменения — `6de1bfde6`. Точный выпущенный коммит указан в refs/releases/memory-1312-*.

## 13.12.2026 — Праксис, голос и медиа

Ядро `1186c1babd670b4f7c948a0dfc4c9a788f79cd42`, Mini App и PWA `249c2be02fe689d4de5e5ea01e442efa358a972f`.
Действуют прежние Whisper и Fish drama-3. Параметры распознавания и явных вызовов `video_read.py`
доступны в «Система → Речь и видео». Синтетический MP4 прошёл проверку через реле с кадрами и звуком.
Текущий лимит одного фрагмента 30 секунд. В CODEMAP добавлен пример вызова для локального пути.

Проверки ядра — 89 узких, 8648 в одном шардовом прогоне. Приложение — 29 на Linux, обе сборки
в браузере. Время готовности 202,447 с. Сверены сервисы, выдача ресурсов, права доступа и профиль.
Обновление карты не затрагивает собственные навыки, параметры или работающий процесс.

### Локальная запись о проверках 13 декабря

## 13.12.2026 — Разбор роликов в группах и личке

Текущий HEAD на сервере `6de1bfde6b3fa364780492e333037229fdcaeb41`, дерево
`33977aec91ddc97b8061eb690140107632d2a37d`. Поверх работающего ядра `1186c1ba` добавлены
только сведения в CODEMAP и STATUS. Проверены 35 тестов без сети и формирование библиотеки
группы и лички. Пример `video_read.py` виден в обеих. Конфигурация и процесс не менялись.

## 13.12.2026 — Праксис, голос и медиа

Live `1186c1babd670b4f7c948a0dfc4c9a788f79cd42`, tree `ffb0d41f970c164036edea313e7312cfaf6842b1`.
Установлены оба интерфейса и адаптер desk из `249c2be02fe689d4de5e5ea01e442efa358a972f`.
Распознавание сохраняет Whisper до выбора режима Astra или «Авто». Видео по запросу получает
6 кадров и звук по умолчанию. Сохранены активный Fish drama-3 и шесть профилей. Для OpenAI
доступны 26 демо, выбор действующего голоса реализован для Fish и XTTS.

89 узких проверок, один полный прогон 8 648 тестов в 8 процессах без сети, 29 проверок приложения
на Linux. Готовность за 202,447 с. Проверены выдача ресурсов Mini App и PWA, доступ, настройки,
журналы, отсутствие изменений в голосе, окружении и политиках. Откат подготовлен в
`/opt/praxis-candidates/codex-input-1312`. Повторная установка не требуется.

## 11.12.2026 — bounded last-message preview of neighbouring topics

In `map` mode, a registry-confirmed forum with a resolved current place may append the newest
eligible message from up to five neighbouring topics. The preview excludes the whole current
place, respects Telegram deletions, and skips messages already shown in query excerpts. It
encodes guest fields as JSON, uses the remaining character budget, and counts omitted topics.

## 07.12.2026 — CANDIDATE: forum hot tape follows the selected place

Candidate only, not live. On a registry-proven forum and a non-whole-room selection,
`frame_epoch.prepare_tape` keeps hot rows of the current place, its explicitly admitted members,
the thread root and unresolved keys; rows proved to belong to neighbouring topics stay out of the
rendered tape, never out of canonical memory. Whole-room and unproven rooms retain every row.
`selected["hot_scope"]` reports shown/unresolved/omitted counts and omitted characters. Summary,
archive occurrences, events, coverage, fold graph, existing tapes and numeric thresholds are
unchanged. Exact HEAD and gates belong in the operator handoff; no live rollout by the centre.

## 06.12.2026 — CANDIDATE rework: publication of one place, honest offers book, refresh without leaves

Candidate only, not live: a rework of candidate `7991a7f5` (reviewed head `599100ab`) after the
independent review. What was run is bound in the rework report (`results/fold.md` of the task
package); full suites and integration on a fresh live belong to the centre.

- Publication of an authored fold compares, before the write, the sources of ITS OWN place
  (`publication_drift`): a message or a compact of another room no longer refuses a fold that was
  already proved; a change of the place itself — an event, a revision of its message, its compact,
  its binding — still does. A rewritten, replaced or removed file still stops the publication.
  Journal append requires the same file identity as well as the proved prefix: atomic replacement
  with identical leading bytes is not an append. Every already-read compact also carries a SHA-256
  of its complete text into the final drift check, so a late edit outside its metadata cannot pass.
- The offers book: a missing file is a proven empty book; an unreadable, invalid-UTF-8 or damaged
  one is an unknown state. The frame says so (`fold_offers_unreadable`), `prepare(offer)` answers
  `fold_offers_unavailable`, and no write replaces a file that could not be read.
- Refresh: positions of the group's targets among replacement candidates are computed without
  the leaves of a compact. A stale group inherited by a long presentable chain costs a
  generation, not a generation times its leaves; leaves are remembered for the compact asked.
- Pinned by tests: two consecutive folds keep exact sources and Open Threads; the edit of an
  early source restores all five expected events (one refresh with the usual call, three steps
  with `limit=2`, none lost); the narrow variant answers the same with the former index and the
  former traversal.

## 02.12.2026 — CANDIDATE: explicit fold acceptance and rolling compacts

Candidate only, not live. Base `3eef23cf08556d5a90ea46a8d87efeb7a6bc284b`; exact candidate
HEAD and final gates are bound in `kimi-fold-offer-accept-0112/HANDOFF.md`. Existing numeric
thresholds and whole-room behavior are unchanged.

Fold offers now expose `fold` and expected `after`; `memory_compact(action=accept)` remeasures
the current hot prefix, selects the exact offered amount and returns its predicted remainder.
A subsequent hot fold may link the previous compact as an exact source plus new events: the old
file remains immutable history, while the new authored recap replaces it in the current view.
Historical milestones and open threads are retained, with more detail assigned to recent events.
Stale or changed previous compacts are refused without discarding the new recap. Targeted and
related matrix: 279 OK / 2 skips / zero network; no paid provider calls or external messages.

## 29.11.2026 — AbstractDL edit advisory activated

Merge 3c5d44b2, reviewed tree f36a2837; restart snapshot 8e4dce01.
Runner PID1 started 17:49:35 UTC; observatory reports 8e4dce01.
Postcheck: deployed mtproto_runner.py and moderation_edit_advisory.py match merge
bytes. Separate-process synthetic submit produced one 186-byte review receipt
only in disposable temporary storage. Daemon configuration checked in source;
this is not live-process introspection or observation of real edited spam.
Independent CLEAR, two full canonical gates each7493/18skips, postmerge332 OK
are retained in code-c36f6e7c checkpoint5; no full gate rerun after restart.
Direct outbox has zero pending/retry;126 pre-existing dead letters left untouched.
Runner structural observation reports host audit verified.
Local signal only: no new wake, automatic delete or ban. Separate epoch/history
availability repair remains active; this rollout does not fix that failure.
Rollback: revert -m1 3c5d44b2 and restart, preserving private/runtime dirt.
Backup /opt/praxis-backups/advisory-20261129T1748 and immutable refs retained.
Evidence run-20261129T184555306853Z-bfad60a7 results0011,0017,0026,0030.

## 30.11.2026 — chat availability and authored hot paging live

Release `186bac981210685357159e82b09feb39c07c2731`, candidate `cab6a5b9`,
exact release tree `59f7214448f77c862dc4db654a3397a92d7600d2`. Current HEAD is
restart snapshot `64ebc8fa`; observatory reports that HEAD. PID1
`python -u mtproto_runner.py` started 29.11 23:35:38 UTC. Deployed `agent.py`,
`memory_life.py`, `mtproto_runner.py`, `perception.py` and `epoch_repair.py`
match the release bytes; the snapshot's other runtime changes are not claimed
to be the release tree.

Migration `memory/deployments/chat-availability-186bac98.json` is `applied` with
author `deploy:186bac981210685357159e82b09feb39c07c2731`, threshold 10800 seconds
and a room-signal-only anchor. DM/owner/broadcast/unknown do not rearm it. No room
profiles, transport boundaries, automatic messages or new private reads were added.
The constructed restart receipt is present; it is not model-exposure evidence.

New `memory/.state/chat_availability.json` has `version=2`; at postcheck it held
only `observed_since=2026-11-29T23:56:49Z` and `last_room_raw=2026-11-30T00:09:34Z`,
both after restart. No legacy timestamps were imported. Raw observation is not a
saved/signal stage, delivery or exposure proof. Coalesced 60-second writes can lose
an unflushed crash tail; there is no shutdown-flush guarantee.

Exact-candidate evidence: independent `agent-13a09b88` CLEAR; two canonical gates
`verify-92e43847` and `verify-344a8826`, each 7511 OK / 19 skipped on unchanged tree
`59f721...`; broader targeted 264 OK. Postmerge container check: 67 OK, zero external
network attempts. No full gate was rerun after restart. Still untested end to end:
cue-to-model-frame exposure, interleaved retry journals and a real oversized provider
request. Normal task-window completion is not exposure proof.

Live postcheck found no new notice or health-write failure. Read-only replay of all
11061 direct-outbox journals: 10935 accepted, zero pending/retry, 126 pre-existing
dead letters, zero invalid or torn journals. One post-restart send went directly
`intent → accepted`; no new dead letter. Host audit verified (`76368` lines), backup
SHA checks passed and pre-deploy health state was absent. Backup
`/opt/praxis-backups/chat-availability-20261129T233207Z`; release/candidate/rollback
refs retained. Rollback: `git revert -m 1 186bac981210685357159e82b09feb39c07c2731`
and restart, preserving unrelated runtime dirt and never reinterpreting legacy
health timestamps as room activity. Evidence run
`run-20261130T001102386528Z-76d5b0d4`, results 0013–0015, 0044, 0064, 0065–0066, 0071.

## 23.11.2026 — Praxis GLM effort and Telegram Mini App live

Core 127e2f9f. Anthropic GLM-5.3 and GLM-5.4 receive medium as low, high as high and xhigh as max. Focused 89, two independent full Linux runs on the integrated revision (see gates.json for counts). SDK request bodies checked for create and stream. Private rollback tag rollback-praxis-phone-2311.

Praxis Desk c117af84, package bd710c77. Home-screen PWA at /m/ with existing device pairing and stable manifest. Owner confirmed the Now screen from the old iPhone icon. Telegram Mini App previously accepted on the same phone. Editable TS and offline build in workspace/projects/praxis-phone; all 53 frontend files rebuilt inside the agent match HTTPS. Evidence in /opt/deploy-operator/praxis-phone-2311/.

## 23.11.2026 — GLM-5.4 vision live

Runtime b1d6536c, previous b367e97b. GLM-5.4 receives original images through Z.ai Anthropic Messages, including a sighted fallback after a separate description. When GLM-5.3 is selected, catalog discovery picks GLM-5.4 for a separate description and uses GLM-5.3-Flash on the older catalog. An explicit vision override retains precedence. Native image output was not observed on the raw Messages endpoint. In a live provider round trip, GLM-5.4 called generate_image, Codex returned a verified PNG, and GLM-5.4 recognized its contents. Voice stayed on gpt-6.2-sol. Both full gates ran 7440 tests with 19 skips; 124 focused tests passed. Core ready in 203.891 seconds. Operator evidence /opt/deploy-operator/praxis-glm54-2311 and rollback tag rollback-praxis-glm54-2311.

## CURRENT17 November2026 — Stop convergence and Forge history recovery live

Runtime source 725a390f8efd90f947b48d2814903db70d26f050, app b69d03b34e724a4779e7d44bb38eb402527eae05, fast-forward from67111dfb/e52ce54.
Two full canonical discover gates on the SAME clean source: each7362tests,19skips,
zero failures/errors; observed IDs and skips equal. All24new cases executed. First
full run with missing SOUL/skills test inputs remains RED in operator evidence.
Private read-only test input copies were never applied to authored identity.

Phone/core Stop writers converge on one immutable request identity and reason;
selected resources receive signals before ledger arbitration. Strict unrelated
conflicts, request birth fences and honest exit confirmation remain in place.
Corrupt Forge history has byte/line/hash diagnostics. Explicit owner preparation
preserves the raw journal and witnesses this Linux host; recovery requires a later
kernel boot on the same host. It releases old process custody only; original
unknown effects stay unknown. No automatic reboot, tool replay or fabricated result.
The paired phone uses the bounded existing owner control queue and reads receipts.

App backend60tests PASS; actual app/core cross-process publication10races PASS;
new browser recovery checks PASS at320/390/820, zero JS errors; both frontends built.
The old Windows390px tab-fit assertion also fails unchanged pristinee52 baseline;
12 preceding browser groups pass, original failure retained. Physical phone and
real Linux reboot acceptance are separate.

One core/app rollout, exact source bytes verified. Ready in326.815s,
corePID254532/appPID254614, no restart loop/traceback. Actual installed
24core+10API cases PASS using synthetic temporary trees only. Five authenticated
read endpoints200; unauthenticated control403. Self-authored/private memory,
configuration, auth, existing paused/in_doubt outcomes and old frontend assets kept.
Rollback tar and immutable release/rollback refs under
/opt/deploy-operator/praxis-ouroboros-1711. No operator live-control posts or reboot.
Relay remained unchanged by this rollout; the owner's subsequent Sol6.2 client
version request is a separate operation with its own receipt. Public source sync
and project cleanup follow this accepted runtime change.

---

## CURRENT14 November2026 — titles, generation telemetry and code_query live verified

S1/S2phone source44ff961: true origin-message titles, separate operator probes and numeric
generation progress. Backend44/argv10/bothbuilds/browser12/liveHTTPS6 PASS; screenshot evidence
reviewed. Physical phone acceptance remains separate.

S2core f42a8104 and relay31dc53d8 preserve the exact deployed provider/cache observation base.
Rust130/strictclippy/release and two7283/16skip/0 core gates PASS. All three generation limits
remain explicitly0/off pending Egor ratification. Original whitespace hypothesis is unproven.
No paid provider probe was made.

S3runtime771695e8d184416e3ef98815d5780ca4f9f7f22a, final source7a4dfea8f1f3b83dfaa2a87479cf1b3e36b30b0e:
two exact434module gates each7307/16skip/0, IDs/skips equal; installed24tests PASS.
CorePID1805299 ready50.267s,0repeated restarts/tracebacks. One core-only rollout; final fixture
fix only restores import-time PYTHONPATH and required no service restart. Prior runtime fixture
RED remains recorded. Self-authored4a80 and private dirt retained; rollback tar/immutable refs
under /opt/deploy-operator/titles-stall-codequery-1411, no rollback used.

Semantic code_query shares Forge intelligence and owned search, returns scoped evidence,
ambiguity, coverage and revision-bound pages; heavy child/Git work stops with run reset.
Structural cache stores no source/snippets/literal values; external roots RAM only.
726file benchmark:6AST candidates,720prefiltered, cold4.6873s/warm4.4142s in separate processes,
exact complete rows,6warmcachehits. No type/LSP/re-export or proven-call-edge claim.
Native hand/catalog/K and Forge/worker definition/callers/callees use one engine.

Public source mirror synchronization is a separate sanitized operation. Hélène/Jarvis port,
installation and publication were not performed. Earlier checkpoints below are historical.

---

# Model argument telemetry CANDIDATE — 14.11.2026

S2 adds numeric relay progress through existing warm worker leases to model-call
events, and typed runaway_generation fallback. Provider inputs, outputs, cache and
accounting contracts are retained. Relay ceilings remain zero/off pending Egor's
ratification. This source is a candidate until two identical full gates and scoped
runtime verification are recorded. App titles S1 e49846eb is already live; relay
baseline includes the deployed provider/cache observation overlay over a262932.
Private qualification and rollback evidence: /opt/deploy-operator/titles-stall-codequery-1411.
No Hélène/Jarvis installation or public release is part of this stage.

# run_command, git.paths array, process argv LIVE VERIFIED — 14.11.2026

Runtime `e7e34ba305fc23417b4df6c8ad80615d6087efde` deployed fast-forward from `e761be44dd51d489674abff1e190b70cba0b185d` (Claude, spec
CLAUDE-CODE-MODEL-TOOLS-SPEC-1411), on top of Codex R2. Two complete 432-module Linux rosters on that SHA each PASS
7274/7274 tests, 16 skips, 0 errors, identical ID multisets and skips. An
earlier full roster on the pre-pin commit was RED in 4 frame/limit inventory pins; fixed by the existing
projection/table pattern, no digest re-measured; RED summary retained.

`run_command(argv, cwd, timeout, task_id, stdin_text, env, outputs, scratch)` (worker: no task_id)
runs one program with exact argv and no shell, through `_home_command`/`hands.execute_argv` at home
and `forge.run` custody in a local task. Bad argv, missing program/cwd, PRAXIS_* env, tracked or
escaping scratch are refused before spawn; host/Windows tasks refuse before any RPC. A facts line names
executor/cwd/argv/program/exit or signal/timeout/tree-stop/env names/outputs/scratch; a timeout shows
[exit unobserved]. `git` paths is an array (recorded strings keep their old split, marked);
`coding_process`/worker `process` start accepts argv. K, shell, python and coding_run name the choice.

Core ready 156.6s, PID 1477955, 0 restarts, no tracebacks. Only praxis restarted;
desk/deskctl/config/auth/private ledgers/soul/unrelated services retained. MiniApp/PWA front-only
update (app commit f8bfed5): run_command cards are labelled Программа with a one-line
quoted argv; old assets retained, no service restart.

Evidence `/opt/deploy-operator/praxis-tools-1411`: final3-r1/final3-r2 SUMMARY.json, full-r1 (RED),
rollout/RECEIPT.json + HEALTH.json + rollback.tar.gz, front-rollout/RECEIPT.json; private immutable refs
`refs/task-{releases,rollbacks}/praxis-tools-1411`; guarded inverse-commit rollback_remote.py.
P2 code search is a design (`_state/praxis-tools-1411/p2/DESIGN.md` locally), not deployed.
Rebased onto Codex R2 (search ownership, same command_execution/forge/hands files) without conflict;
joint narrow suites incl. search/model-worker/custody 409 OK before the full rosters.

# Warm providers and owned search LIVE VERIFIED — 14.11.2026

Qualified runtime `7c86785e5e6e60bbc3cf5ca9e6bc49d6f0ffac59` is deployed from `1aa60bde2250ab9946dd6d20864cbda6bbe677e8`. Two complete430-module
Linux rosters each PASS7228tests/16skips/0errors; exact ID multisets and
skip pairs match. Evidence `/opt/deploy-operator/process-ownership-1411/search-qualified-r{7,8}`.
Earlier snapshots/RED fixtures and superseded greens are preserved separately.

R1 warm run-owned SDK workers retain exact frozen config/wire, concurrency, parent routing/retries,
partial/typed errors and unknown-outcome/no-pool-replay behavior. Explicit Forge tasks bind a task
scope: their worker can continue after its historical origin chat turn finishes. Atexit/parent pidfd
owns that worker lifetime; explicit reset markers retain their existing effect. Normal run terminal
and idle pause collection remain. No intentional task/service command backgrounds were shortened.

Reset now uses a shared private pending-resource census. Reservations publish before effects;
all resource owners must remove their own markers after real settlement. A held/unknown foreign
executor keeps the aggregate pending. Receipt merge/publication and marker admission use existing
kernel advisory locks; observers cannot sign empty success. Stops fan out independently. The old
multi-owner false-green was reproduced, fixed and covered by a real second-executor test.

R2 selected class complete: Home search/walk and local/self/worker Forge search use owned children,
including the regex fallback and nested parent-dispatched hands after script exit. Existing launcher,
root/task authority, exact query/argv/results, timeout/globs/caps and byte decoding are preserved;
deferred admission registers the handle before the heavy read/regex effect. Parent lifeline reaps
these narrow children. No second search attempt is executed after a lost reply.

Final-source idle loopback:25warmcalls/one generation, cold2750.20ms; additional overhead
median5.397ms/p959.818ms. Six exact OpenAI/Anthropic/GLM
wire+normalized vectors and eight HTTP/typed-relay/empty/torn-error vectors PASS,0real provider calls.
Large IPC input6,400,727bytes (image2,097,220), response
2,720,332bytes: exact parity; direct275.99ms/worker722.73ms.
All probe workers reaped and pipe streams closed. This is fixture latency, not model generation time.

Actual owner API reset of one own synthetic run stopped the warmed blocked provider, catastrophic-
regex search child/native Future and selected sleep; sibling remained live, history retained.
Confirmation387.0ms. Canonical unknown effects are preserved, never
invented completed results. Core real ready at137.725s,
PID1400303,0restarts/no tracebacks. Only praxis restarted for this apply; paired app,
configs/auth/private state/soul, unrelated services and public remotes retained.

Private release/rollback refs `refs/task-{releases,rollbacks}/process-ownership-1411-r2`,
rollout-r2 tar/preimages/receipt and guarded inverse patch retained. No public release, Hélène/Jarvis
update, physical phone or new Windows Job acceptance is claimed. Remaining native classes include
general read/AST/intelligence parsing, mutation reconciliation, shared Telethon and remote workspace
operations. Running native threads/unknown remote effects remain explicitly unconfirmed; no universal
kill claim. See operator task OPERATIONS.md and source contracts for that queue.

# Previous R1 qualification — 14.11.2026

Qualified runtime `facb843ef17a9fb4ec8f4a69a622a485d55a4e9c` is deployed from9593bc33. Two complete429-module Linux rosters
each PASS7216tests/16skips/0errors with identical ID multisets and skip pairs. Earlier full r1
fixture races are retained as RED evidence; fixed fixture settlement/PID publication separately.

model_step reuses exclusive run-owned SDK workers between attempts, adds workers for parallel calls,
and freezes each config/request. Private versioned length-framed pipes bind run, generation, lease and
attempt; stale/corrupt/lost responses never trigger pool replay. Changed SDK keys/endpoints reopen clients.
The parent keeps routing/retry/fallback, ordered wire/cache inputs, budgets and accounting.

Idle final-source loopback (0 paid requests):25warmcalls/one generation; cold2174.35ms,
extra overhead median0.873ms/p957.656ms. Six exact
OpenAI/Anthropic/GLM wire+response vectors and eight HTTP/typed-relay/empty/torn-error vectors PASS.
Large6,400,727byte IPC input (image2,097,220bytes),
2,720,332byte response: exact bytes preserved; direct303.01ms /
worker651.87ms. Small-input latency is not claimed for large serialization.

Cancel closes admission and fans out resource stops independently; an unknown backend cannot delay
signalling the rest. Only actual handle owners sign the census, and late registration invalidates it.
Provider parent-death lifeline uses a pinned Linux pidfd; ordinary task/service backgrounds keep their
existing lifetime. Terminal/paused idle workers are reaped; native threads remain honestly pending.

Actual owner HTTP API reset: warmed loopback provider (same generation across2requests) and selected
sleeping process both exited/reaped, sibling lived, history retained, confirmation303.3ms.
Core reached real ready; corePID1106879,0restarts/no tracebacks. Only praxis restarted;
desk/deskctl/config/auth/private ledgers/soul/unrelated services retained. No physical phone, new
Windows Job qualification, public release, Jarvis change or Hélène port is claimed.

Evidence `/opt/deploy-operator/process-ownership-1411`: GATES-R1.json, PROVIDER-WARM.json,
LIVE-RESET-R1.json, rollout-r1/HEALTH.json and RECEIPT.json. Private immutable refs
`refs/task-{releases,rollbacks}/process-ownership-1411-r1`; rollback tar/preimages and guarded inverse
commit recipe retained. Bare master/public remotes unchanged. R2 search candidate is separate,
targeted56 PASS; not included in this production apply. Other native file/parse/write/remote gaps remain.

# Previous qualified controls — 14.11.2026

Qualified runtime code `548f72a935ca06fa6ecf22d0582d686ef6b4646e` is deployed from5fb90f88. Two complete isolated Linux
rosters (428 modules, bootguard/reaper in their own processes) each passed7201 tests,
16 skips,0 failures; exact ID multisets and skips match. Evidence:
`/opt/deploy-operator/praxis-control-1311/qualified-r{1,2}/SUMMARY.json`.

- Late startup run-list responses preserve an already selected phone tab. A delayed
  inventory regression fails on old fronts and passes on the final six-group fixture.
- Recovery captures existing run IDs before Telegram connects. A run admitted during
  loading is outside that orphan-recovery census; normal intake/catch-up is retained.
- MiniApp/PWA System has immediate Stop/Start through the existing independent
  deskctl. Stop persists `.panic` before Docker termination; the direct runner entry
  waits for its explicit release. Restart no longer bypasses the stop marker.
- Per-turn reset durably cancels dispatch/autocontinuation and terminates the run's
  owned provider/command process tree. A separate50ms watcher remains responsive to a
  blocked provider. A kill receipt must come from the executor owning the handles;
  terminal manifest or a foreign empty census cannot prove process death. Running
  native calls without a killable process remain explicitly unconfirmed.
- Foreground commands retain subreaper/Job custody of background descendants;
  remote Forge stop uses exact admitted operation identity and observed termination.
  Reset input is not automatically replayed after boot; newer human input is eligible.
  History, completed actions and unknown effects remain in the original ledgers.

Actual live owner API reset of an owned sleeping-process fixture confirmed in
195.7ms; sibling stayed alive and service PIDs did not change.
Backend34 tests; browser6 fixture groups/18 reviewed images; actual public HTTPS
MiniApp/PWA6 groups plus reopening; real disposable Docker stop/restart/start;
OpenAI/Anthropic/GLM6 exact wire+response parity vectors all passed. No physical
phone acceptance or paid provider call is claimed. At that previous stage each provider attempt used a fresh process; R1 below supersedes that lifecycle.

Private app source 3a55ae4636f6d7c85175f9c36871fce6e5b071d6; MiniApp index-BBJ8VsNJ.js,
mobile index-TTbLRAO3.js. Only praxis/desk/deskctl restarted. Configs, old assets,
device credentials, soul/private state, unrelated services and Jarvis retained.
No public release or Hélène port. Immutable private refs:
`refs/task-{releases,rollbacks}/praxis-control-1411`; rollback tar+preimages+receipt
in `/opt/deploy-operator/praxis-control-1311/rollout`. Bare master unchanged.

The incident cache anomaly is a separate unestablished cause: actual522 calls had
376 hits at83968 and130 at22400, but reached332928 once. No permanent83968 ceiling,
cache setting change or cache repair is claimed. See CACHE-INCIDENT-RECEIPT.json.

# Praxis hands: outcomes named on every frequent step — 11.11.2026 (Claude)

Qualified code 7c1702b501529339e3307ac05eaccfc99e065ada on top of b4d5018f. On 10.11 the phone's step
cards showed «исход неизвестен» for 219 of 266 calls: reply, end_turn, memory_compact, task_control,
send_message, narrate and others never told tool_report what happened. Egor's step spec (09.11) asks to
see successes and refusals on every step.

- reply / send_message / narrate: a refusal before transport is `refused`; the transport's refusal type
  is `refused`; acceptance is `ok`. After a transport exception the outbox decides: accepted `ok`,
  dead_letter `failed`, pending/retry and ledger errors `in_doubt`, otherwise `failed`.
- end_turn, task_control, memory_compact, manage_notes, remember, journal, react, stay_silent name their
  outcome at each return point.
- Dispatcher: arguments that do not bind and malformed JSON are `refused`; a hand that stayed silent but
  answered a JSON object with a boolean `ok` has named its own outcome.
- tool_report: the atomic rename of the run manifest is the run's bookkeeping, not the hand's action;
  renames are filtered by their target like every other operation.
- The model-facing text of every hand is unchanged. Forge worker hands, coding_agent/coding_swarm and
  telegram_account still report `unknown` where they do not name it.

Two full passes on 7c17: /opt/deploy-operator/hands-1011/drain/round6-r{1,2}. This docs-only commit
follows 7c17 and becomes live only with its host-service publication receipt. Rollback ref
refs/task-rollbacks/hands-1011-round6 (b4d5018f).

# Praxis outbound and Telegram: the last two floors removed — 10.11.2026 (Claude)

Qualified code 9683ca5a4ad2d024272acfbba2d8d026c17c7972 on top of 291415c5. Egor 10.11, verbatim:
«сними» (the outbound privacy check) and, asked whether the Telegram owner gate also covers account
deletion, phone change and payments/Premium, «Снять целиком».

- Outbound: the second-model privacy judge (evaluate_reply, its prompt, caps and STATE collection)
  and the verbatim [private]-record floor (24 chars, armed outside the owner contour, holding the
  voice and refusing send_message/narrate) are deleted. To a non-owner audience only the mechanical
  credential floor holds: a secret in the text or in staged document bytes. Images are no longer
  checked for credentials; the judge that did it only ran with PRAXIS_OUTBOUND_ADVISOR=on, and live
  was off, so the env value in /opt/praxis/.env is now a no-op.
- Telegram: telegram_confirmation.py (challenge store, one-use proof, secret spool) is deleted.
  The registry and the runner dispatch account-critical calls for the owner and Praxis directly;
  confirm / pending_confirmations / cancel_confirmation are gone. Parameters and results of those
  calls are still never echoed into receipts, JSONL or run evidence.
- Rails: evaluator_mirror and evaluator_evidence_caps give way to one outbound_privacy rail that
  reads agent.py (and says «не знаю» if it cannot): 54 -> 53. capabilities, the hold reminder and
  the group description say the same. soul/rails.md is regenerated by her sleep.
- Tests that exercised the removed machinery are deleted (7256 -> 7156); the rest pin the new rule.
  Frame pins (rails count, state line, describe('group')) are re-measured in the same fixed
  environment.

Two full passes on 9683: /opt/deploy-operator/hands-1011/drain/gate5-r{1,2}, 424 modules,
7156 / 7156 tests, 16 / 16 skips, 0 / 0 failures, equal rosters. This docs-only commit
(AGENTS/ARCHITECTURE/CODEMAP/STATUS) follows 9683 and becomes live only with its host-service
publication receipt. Rollback ref refs/task-rollbacks/hands-1011-round5 (291415c5).

# Praxis hands: every hand native, every right everywhere — 10.11.2026 (Claude)

Qualified code 95d8cee369306d8ee138cfc267d860247e88de55 on top of a75e3293. Egor 10.11,
verbatim: «хочу, чтобы оставалось только инструментом для скриптов, а также, чтобы у нее
ВЕЗДЕ БЫЛИ ВСЕ ПРАВА. это правило ДАВНО устарело»; about admit/computer_access: «это вообще
из старющего миниаппа ... не актуально»; «управление ноутом должно быть и было у всех».

- The Python tail is gone: `offered_tools_for` returns the whole catalogue natively; h.hand
  stays as the scripting tool (outcome field, late-hand receipts), K no longer lists rare
  signatures.
- admit and computer_access are removed (schema, English text, K family, owner contract slot,
  frame authority line). The catalogue is identical for every speaker: 76 canonical schemas
  plus context hands (reply/end_turn/task_control/provider). `computer` stays hers in any turn.
- voice_backend writes use the sovereign actor, so they no longer depend on who speaks.
- Kept as floors, not rights: account-critical Telegram executes only after the exact owner-DM
  phrase; privacy is still checked on the outbound boundary.

Two full passes on 95d8: /opt/deploy-operator/hands-1011/drain/gate4-r{1,2}. This
docs-only commit (AGENTS/ARCHITECTURE/CODEMAP/STATUS) follows 95d8 and becomes live only with
its host-service publication receipt. Rollback ref refs/task-rollbacks/hands-1011-round4 (a75e).

# Praxis hands: acceptance corrections — 10.11.2026 (Claude)

Qualified code commits on top of 584/f4c3, all by Claude after Egor asked to accept
Codex's work and fix what was found:

- 14c5ef416b5a0e73a87ed60eeef4130ed2625ecb (live since 12:15:14 UTC): a python/shell
  script killed by its own timeout (home default 30 s) while a slow nested h.hand call
  (proposal test/submit, coding_review, second_look) was running made the whole run
  in_doubt. `Bridge.drain` now refuses new requests, waits for started ones while the run
  is running without pause/cancel, and appends `[late hand …]` receipts after [exit N].
  Outer ceiling, pause or cancel keep the explicit in_doubt path. Two full passes:
  424 modules / 7260 tests / 16 skips / 0 failures, equal rosters (+4/−1 vs 584);
  installed-container check 6 PASS on disposable state.
- 5353cc8e9646ba381d797fc7edb38a1bc698a8d6 + 39e37ff1778e77b5a87704966cea757078a50944:
  Egor 10.11 — manage_identity and manage_desire return to native schemas (owner 63,
  guest 61; Python tail 15). h.hand returns the hand's journal outcome as r['outcome'].
  fs_ls, fs_search, coding_inspect and task/paged/batch reads note ok/refused/failed/
  partial; Forge marks refusals via `InspectReply` (still a str) and `forge.noted`
  journals them; a remote backend reply stays unknown. The first full pass on 5353
  found one real defect (AST-loaded tool_coding_inspect had no agent helper; RED kept in
  /opt/deploy-operator/hands-1011/drain/gate2-r1); 39e3 fixes it. Two full passes on
  39e3: /opt/deploy-operator/hands-1011/drain/gate3-r{1,2} (424 modules, 7268 tests,
  16 skips, 0 failures, equal rosters).

This STATUS/ARCHITECTURE/CODEMAP-only commit follows 39e3 and changes no code. It becomes live only with the
host-service publication receipt /opt/deploy-operator/tools-1109/deploy-<this sha>/RESULT.json;
a failed publication restores the previous bytes. Rollback refs:
refs/task-rollbacks/hands-1011-drain (f4c3) and refs/task-rollbacks/hands-1011-round2 (14c5).
continuation_mode=legacy is the append-only contract of 28.10, not compatibility; unchanged.
Her own soul/HOME.md:26 and soul/skills/unknown_private_admission.md:23 still name retired
hands; they are hers, a note went to her private inbox, they were not edited.

# Praxis hands COMPLETE — 10.11.2026

Qualified deployed code is 584741eb3b0e0fd444679c88faaccdcb3979b23e (11:32:18 UTC).
Worker contract, catalogue A/B, native Python, batch/task reads, all replacements,
common command tail and serverd corrections are installed in separately qualified
waves. h.hand/h.describe now use the real parent dispatcher and durable nested
receipts. Two final complete Linux passes on584 each passed424 modules /7257 tests /
16 skips, with identical test-ID multisets and skips. All11 last-wave deployed files
matched Git; smoke passed, actual pointers=off and continuation_mode=legacy retained.
Three further installed-container checks passed: actual child IPC/schema/hand call,
restricted-catalogue refusal and exact rare signatures, using disposable state,
without provider calls or Telegram sends. Runtime is healthy, restart count0.

The final rare-schema projection is installed: canonical78 tools remain authorized,
61 carry native schemas,17 have complete K signatures and live Python dispatch.
The combined schema/K projection is15490 characters smaller than the prior78-native
stage (89569→74079); K itself is5316 characters. Full catalogue names, exact owner/
guest common schema prefix, authored computer schema, English text and signatures
are separately verified. Context-dependent reply/end_turn/task_control/provider
tools can change an actual request's count. No executable retired-name aliases.

Evidence: /opt/deploy-operator/hands-1011/tail-final-r{1,2}/SUMMARY.json;
host deployment /opt/deploy-operator/tools-1109/deploy-584741eb3b/RESULT.json;
installed check /opt/deploy-operator/hands-1011/live-tail-smoke.log.
Release refs/task-releases/hands-1011-* and rollback refs are immutable. This
following STATUS-only commit records the completed rollout; no executable code
changed after the exact584 qualification, and publishing this note needs no restart.

Serverd source103cc4c and its two daemon files were separately deployed 07:46–07:48
UTC. Actual Unix-socket Unicode/CRLF all-replace, stale-SHA refusal and invalid-UTF8
preservation passed 07:49:55. Remote backend ok still is not a local readback claim;
remote batch and unsupported all backends refuse explicitly. No Windows/macOS
foreground IPC/custody qualification is claimed. These are Linux Praxis changes.

Final read-only inspection observed private live Git HEAD821079459b53c2f52fb7b32775301a62d5a73ac5:
Praxis herself committed soul/skills/coding_hands.md at07:29:40 UTC, adding her
actual narrow file-hands smoke. That authored text is preserved exactly, without
replacing it by our earlier donor. Of73 cumulative changed paths,72 match the
qualified source; this one authored skill matches her own live Git commit.
Deployment identity is the receipt plus exact program bytes, not the private HEAD.
Old paused/in_doubt work and authored computer description remain untouched.
No Hélène installation/release or public Git push was performed. Hélène is a
separate session. Real autonomous usage is distinct from test qualification.

--- Previous dated observations retained below ---

# Unified editor installed — 2026-11-09T22:49:37.198515+00:00

Qualified code `71abc90830f0f6f828c5fea800d6d382ffe245df` replaces public fs_edit/coding_edit with one edit tool;
the old tool names have no aliases. action=replace/write/patch/batch. Omitted task_id
addresses home with its existing proposal/write-zone rules; task_id addresses Forge.
Workers receive task authority from runtime. K, English schemas and ARCHITECTURE
describe the same API and JSON outcomes. fs_write remains available.

Python h.edit uses this editor. Linux local foreground coding_run/run scripts inherit
their task; h.read/h.write follow it too. A nonce hash, live custodian birth identity
and real caller descent validate the current command. Only that process is excluded
from competing writers: other jobs, tasks and worker ancestry/Stop/Pause still gate
mutation. This is cooperative custody, not a sandbox against the same-UID shell.
Patch still needs a Forge task, uses git apply --check/apply and returns ok without
a per-file SHA readback claim. Remote single operations preserve structured backend
evidence: terminal success is ok, nonterminal/lost/ambiguous failure is in_doubt,
known unavailable-before-dispatch is refused. No text guessing or local readback
promise for remote calls. Remote batch still refuses before dispatch. Automatic
inheritance is limited to Linux local foreground commands; h.search remains home search.

Focused 290 checks: OK (skipped=2). Two complete sharded Linux passes cover all
416 discovered root test modules: [{"tests": 7162, "skipped": 16}, {"tests": 7162, "skipped": 16}].
The initial red baseline and fixture failures are retained in task evidence. The first
candidate's second full pass exposed a Stop-test race: the supervisor legitimately
killed the script before its refusal marker. The final test accepts caught refusal
or confirmed command Stop and requires the admitted file bytes to remain unchanged.
The historical frame-cardinality fixture explicitly reconstructs the approved old
two-tool shape; actual current catalogue, dispatch and K are independently checked.

After deployment, every changed target matches the frozen commit. Actual installed
Python/Forge write, read, batch and stale-SHA refusal passed in disposable state;
the live catalogue/dispatch has edit only and K is current. mtproto_runner.py is running.
Private live Git HEAD `40b98a826d9760be051c6b2a07e986f3fe4fd64c` and unrelated WIP remain unchanged.
Receipts, immutable candidate/rollback refs and exact preimages: /opt/deploy-operator/edit-1011.
This following commit updates STATUS only. No Hélène release or recipient message.

--- Previous dated observations retained below ---

# Batch file edits installed — 2026-11-09T22:01:37.948333+00:00

Qualified code `88cab751e29b06407565b7f164b5b5775d3bf581` adds snapshot/sequential batch replacements to worker edit,
coding_edit, fs_edit and Python praxis_hands.edit, with all-file preflight, per-file
versioned receipts, partial/in_doubt and no automatic rollback. Tool schemas, K and
ARCHITECTURE explain the same contract. Remote host/Windows batch explicitly refuses
before sending edits; single-file operations remain available. No Hélène release here.

Two complete sharded Linux passes, all 415 discovered test modules:
[{"tests": 7149, "skipped": 16}, {"tests": 7149, "skipped": 16}].
Earlier pointer-budget and privacy-fixture failures remain in task evidence; runtime
context budgets and continuation_mode=legacy were not changed. The pointer fixture
budget reflects the added nested schema; privacy fixtures isolate changing tool text.

Live target bytes match the qualified code. Python write/read/two-file snapshot edit
and stale-SHA refusal passed in the formerly blocked project root. Exact legacy
process code-ef9dd458/proc-f2679b40 was released through explicit reboot evidence;
its historical outcome remains lost, and original request/state/log bytes are unchanged.
No old PID was signalled. Receipts and exact code rollback bytes:
/opt/deploy-operator/batch-1011. Existing live Git HEAD/private WIP were preserved;
source candidate refs live in that task's source repository. No recipient message sent.

--- Previous dated observations retained below ---

# Fish catalogue search installed — 2026-11-05T01:08:12.466639+00:00

Owner requested useful Fish website discovery mechanics in MiniApp/PWA. Qualified source `805d92ed4c945a9ff547a0b236aca7c6bcd845df`: provider-wide title/language/tag search, sort, optional licensed filter, metadata/current voice card, direct Fish share-link or ID lookup. Lookup and preview remain separate from explicit selection and canonical sending. Current owner selection and all jobs were preserved; no synthesis or Telegram send by the operator. No core Praxis restart, provider migration, tool binding or context change. Existing catalogue endpoint remains compatible; authenticated read-only POST /api/speech/fish/search and /resolve added.

Focused99 PASS, strict TypeScript and actual-module functional checks PASS; actual private app owner/device/auth/no-store/read-only routing PASS. Both actual mobile UI builds390px browser acceptance PASS. Full Linux pair: ['Ran 6992 tests in 631.677s\n\nOK (skipped=16)', 'Ran 6992 tests in 636.189s\n\nOK (skipped=16)']. Live verification `/opt/deploy-operator/fish-discovery-0511/POSTCHECK.json`; exact rollback `rollback-fish-discovery-0511-20261105T010725Z`, backups `/opt/deploy-operator/fish-discovery-0511/rollback-20261105T010725Z`, permanent candidate `/opt/praxis-candidates/fish-discovery-805d92ed4c94`. This following commit changes STATUS only. Hélène desktop handoff remains the owner's existing parallel chat scope.

--- Previous dated observations retained below ---

# Fish expressive voice installed — 2026-11-04T23:09:28.698164+00:00

Observed deployment, not behavioral canon. Qualified source `c18b538bdb2098b55b3dd1fd97a458967a488cdf`; this following commit only updates STATUS. Owner requested Fish for Praxis, free-form intonation, Telegram/PWA controls and a separate Hélène handoff. Explicit selection: Fish Drama3, enabled, same server-owned state for model tools and app. Generation stays asynchronous and sending stays a separate canonical action. Original XTTS profiles/jobs remain, no silent fallback. Proposed skill is in skill_proposals/fish-voice; operator did not write soul/skills.

Canonical Linux full gates: ['Ran 6985 tests in 635.451s\n\nOK (skipped=16)', 'Ran 6985 tests in 626.228s\n\nOK (skipped=16)']. Focus127 and private owner/device HTTP acceptance passed; both real prior MiniApp/PWA bundles checked at390px, actual HTTP CORS and lost-response replay covered. Real canonical Fish output decoded successfully; operator sent no Telegram message. Listening quality and cache-hit usage remain separate measurements. Live source/API/selection/auth/private-cache/mount/config/context checks: `/opt/deploy-operator/praxis-fish-0511/POSTCHECK.json`.

Rollback tag `rollback-fish-0511-20261104T230600Z`, exact code/UI/config backup `/opt/deploy-operator/praxis-fish-0511/rollback-20261104T230600Z`, receipts `/opt/deploy-operator/praxis-fish-0511`. Private inbox notice workspace/inbox/private/server-recovery/FISH-VOICE-05-11.md is awaiting Praxis review/adoption; delivery does not prove reading or acceptance.

--- Previous dated observations retained below ---

# Coding recovery deployed — 2026-11-03T13:25:26.133417+00:00

Qualified source `e33d8078a7e696ad07ecadb0a8a9c3c307919591` installed by owner command. This status commit contains documentation only. Pure worker reads, exact result paging, coordinator checkpoint compatibility, bounded active orientation and explicit reboot-backed legacy custody recovery are live. Historical outcomes remain intact; the two crashed read-only wake attempts were reconciled and terminalized as failed, not success. Existing coding jobs remain active. Exact full gates: [["Ran 6935 tests in 655.388s", "OK (skipped=16)"], ["Ran 6935 tests in 633.562s", "OK (skipped=16)"]]. Actual runtime, source bytes, native startup, backend audit, protected state, queue admission and code-only rollback verified. Services/voice state preserved. Full receipts `/opt/deploy-operator/praxis-coding-fix-0311`, private candidate `/opt/praxis-candidates/coding-recovery-e33d8078a7e6`, internal post-factum handoff `workspace/inbox/private/server-recovery/CODING-RECOVERY-03-11.md`. Praxis read/acceptance and provider cache percentage are not claimed.

--- Previous dated snapshots retained verbatim below ---

# Forge/backend11 and voice transport deployed — 2026-11-03T00:09:03.878698+00:00

STATUS is a dated observation, not behavioral canon. Qualified runtime source: `7504b8b2df70edcd7ac7e5651fc3c53b489cfda2`. The following commit changes only this status record. Actual receipts: `/opt/deploy-operator/forge-voice-deploy-0311/APPLIED.json`, `POSTCHECK.json`, `RUNTIME-READY.json`, `COMPLETE.json`.

Forge wave2 is installed together with backend11, retaining media identity repair and discovery latency code. The durable .blob audio transport now passes MIME and visible filename. Old message62054 was a generic document; intent receipt fields did not prove voice presentation. Exact new code upload-only Telegram probe returned audio/ogg, voice=true and duration56. No new chat message was sent by the operator; recipient/device presentation remains separately unverified.

Exact clean source gates: Ran 6907 tests in 635.004s, OK (skipped=16); Ran 6907 tests in 634.549s, OK (skipped=16). Backend production-equivalent qualification: 59 checks, including auth/cgroup, resource limits, custody, recovery and rollback without losing new records. Actual installed backend/client root, command-tree proof, replay and audit passed. Native startup ready; XTTS and STT ready. Voice selection, original audio, configuration, Soul and stored legacy contexts retained. Live latency/cache rate were not measured; tool changes form an explicit binding boundary.

Artifact tag `praxis:forge-voice-7504b8b2df70`; live deployment uses the existing bind-mounted runtime. Post-factum handoff: `workspace/inbox/private/server-recovery/FORGE-VOICE-DEPLOY-03-11.md`. This does not claim Praxis read or accepted it. Owner authorization covers deployment; no further adoption stage is pending for this installed version.

--- Previous dated snapshots retained verbatim below ---

## Candidate 2026-11-03: Forge wave2 plus addressed media repair

This isolated composition is based on deployed source `5e39b1470e4c0e6a014e475c3fb913c13ee651d7` and adds the
accepted Forge donor `46611f1aebcec6712e3bfcd35ceccd56a25711d2`. The deployed addressed send_media identity,
idempotency, proof/reconciliation and resume changes are preserved. The reverse
composition (media patch onto Forge) produces identical overlapping source bytes.

Candidate only: no production installation, backend replacement or restart.
The paired backend11 remains required; current production auth/cgroup/custody and
rollback acceptance must precede backend adoption, then source adoption. Full
gates apply to this new exact composition; donor results are not its acceptance.
XTTS is currently active and this work does not change its state. Legacy exact
append, latency and authored/private state are preserved. Review receipts and
current qualification live in the candidate sidecars.

# Addressed media repair deployed — 2026-11-02T21:37:43.411086+00:00

STATUS.md — **НЕ канон** поведения или актуального состояния. Проверяемые источники: `rails.registry()`, `capabilities.snapshot()`, actual live checkout and SHA-bound receipts.

**Qualified runtime/source ref:** `29786098c620fec46addebcbb3c7a5690c7cec2c`. At this final observation it is installed, native startup is ready, and the subsequent commit changes only this dated status record. Actual deployment receipts: `/opt/deploy-operator/send-media-fix-0311/APPLIED.json`, `POSTCHECK.json`, `RUNTIME-READY.json`, `STATUS-FINALIZED.json` and `COMPLETE.json`.

Addressed send_media now keeps its actual tool/run/call identity through the file bridge, typed proof, stable delivery key, acceptance and crash recovery. Existing send_file receipts and ordinary staged media remain compatible. Exact-source full gates: Ran 6728 tests in 584.583s, OK (skipped=6); Ran 6728 tests in 573.569s, OK (skipped=6). Focus: Ran 299 tests in 38.841s, OK. Installed source, native restart, XTTS/STT readiness and retained original audio were verified. Source review was performed by the implementing operator, not an independent reviewer.

**Open acceptance:** actual Telegram delivery of the user's recording is not claimed; the operator did not send it. Forge wave2 remains separately unapplied. The existing selected voice/active XTTS, configuration, Soul, server backend and stored legacy context were preserved. Technical handoff for post-factum review is in `workspace/inbox/private/server-recovery/SEND-MEDIA-REPAIR-03-11.md`; delivery of that note is not evidence of Praxis's acceptance.

--- Previous dated snapshots retained below ---

# Addressed media identity repair — dated qualification snapshot

STATUS.md — **НЕ канон** поведения или текущего состояния. Проверяемые источники: `rails.registry()`, `capabilities.snapshot()`, actual `/opt/praxis`, SHA-bound qualification and deployment receipts.

Live baseline observed 2026-11-02T21:13:06.223154+00:00: `d46b4fd48262107bcf20722ebb634f75bea56a03`. This is the pre-repair source baseline, not a promise about the current deployed HEAD. Candidate qualification and deployment are recorded under `/opt/deploy-operator/send-media-fix-0311`.

Addressed `send_media` keeps its own durable run/call identity, typed media intent, receipt and replay key through the shared file bridge. The repair also covers pending-acceptance resume and receipt reconciliation. Existing `send_file` records keep their original purpose/proof format. Ordinary unaddressed media staging is unchanged.

Open acceptance: complete the exact-candidate full gates, deploy through the native restart path and verify runtime. Real Telegram voice-note receipt must be observed separately; mocked transport is not live delivery. At baseline the existing XTTS service is active with its chosen voice; the historical stopped-state text below describes its earlier observation only. Forge wave2 remains a separate unapplied candidate. Legacy context append, Soul, private data, credentials and service policy are preserved.

--- Previous dated status retained verbatim ---

# Telegram latency fix — датированный снимок подготовки

STATUS.md — **НЕ канон** поведения или актуального состояния. Проверяемые источники: `rails.registry()`, `capabilities.snapshot()`, фактический checkout `/opt/praxis` и привязанные к SHA receipts.

**Live ref для этого снимка:** `cf97f7e17e6af47de01df374e890fb2fa5764ad5` (проверенный source preflight; точка чтения 2026-11-02T14:14:27.786189+00:00, до установки отдельного latency fix). Этот ref не обещает, что live HEAD останется прежним после снимка.

**Открытые направления (проверять по текущим receipts, не по памяти этого файла):**
  - Квалификация и живая проверка фикса Telegram latency, последующее ревью Праксис.
  - Отдельная добровольная приёмка Forge wave2; этот latency fix не включает его автоматически.

Фикс перечисления durable runs сохраняет свежую проверку membership, видимость непроверенных записей и строгую WAL-валидацию. Метки времени этапов не являются измерением всей задержки до получения естественного сообщения. Итоговые gates и факт установки определяются QUALIFICATION/APPLIED/POSTCHECK в `/opt/deploy-operator/telegram-latency-0211`, а не этим датированным указателем. Режим точного межходового дописывания `continuation_mode=legacy` и самостоятельное решение Праксис о wave2 сохраняются.

Предыдущая сводка владельца ниже сохранена целиком как историческое свидетельство; её утверждения о проверенном состоянии относятся к указанной в ней дате. XTTS остаётся остановленной по прямому указанию владельца.

# Async voice deployed; XTTS stopped after acceptance at owner's request

Qualified Python/source commit: `b615d14a295e47e4eae7e4a396bda4827c62793d`. Current state verified 2026-10-30T12:38:31.686079+00:00.

- Owner explicitly requested stopping XTTS after the final check. The unit is now inactive/MainPID0; the chosen voice, VoiceOn setting, installed weights and normal service enablement are preserved. Do not start it again in this session without another owner request. Shared resident Whisper is running and its authenticated UDS health is ready.
- `generate_voice` creates a durable background audio job and sends nothing; `voice_job` inspects or requests cancellation; `send_voice` separately admits a streamed Telegram voice note through the canonical media outbox. The original turn can end, late results are best effort, no overall producer/result TTL is imposed. Old combined names are replay-only. Legacy exact append, private state and Soul preserved; migration/inbox notice is available for Praxis's review, not proof of acceptance.
- Exact clean Linux gates: 6706, 6706 tests, 6, 6 skips. Real installed model produced 13.8667s OGG/Opus; 93/97 native parts preceded completion, final SHA/voice attribute/ffmpeg decode passed. Injected transport: no actual Telegram upload/message was sent. Final hot check again confirmed both models ready, exact source, current voice and same runtime image/container before the requested stop.
- Capacity incidents are retained: 2 kernel OOM kills after source deployment under concurrent heavy workload. Runtime drop-in `/etc/systemd/system/praxis-xtts.service.d/30-critical-oom-hold.conf` biases critical OOM victim selection toward XTTS (`OOMScoreAdjust=900`) and prevents automatic restart after its main process's SIGKILL (`RestartPreventExitStatus=SIGKILL`). Syntax and isolated sleep-process kill/restart behavior verified without loading models or provoking OOM. This is not a general pressure watcher or absolute kernel immunity for Whisper. No new OOM or automatic restart occurred in the final owner check window.
- Own temporary source/test/audio stands removed; permanent models, profiles, author work and bounded rollback retained in `/opt/deploy-operator/praxis-xtts-async-contract-3010`. No public push, Compose/image/environment/Caddy changes or cloud provider connection. Source qualification and later STATUS-only commits are separate identities.


## 14 November 2026 — titles/progress live; semantic query candidate
S1 app e49846eb and S2app44ff961 live. S2core f42a8104 preserved self-authored4a80;
two identical7283/16skip/0 full gates, actual installed runtime9 and live HTTPS6 PASS.
Core ready57.534s,0restart loops; relay31dc53d8 image3dbc60dc binaryb81b8b79:
Rust130/strict clippy/release/smoke PASS, all3generation limits explicitly0/off.
Original15minute whitespace hypothesis remains unproven. No paid provider probe.
Rollback refs/tars and old stopped relay retained; unrelated services/private dirt retained.

S3 code_query candidate now implements Python evidence, snapshot pages, owned search,
shared Forge actions and structural cache. Targeted first266/2skip REDs (own control
receipt in snapshot; page-limit fixture scanner) corrected; revised266/2skip/0 PASS.
Final benchmark, full gates and runtime acceptance are in the task handoff/receipts;
this source commit alone is not a live acceptance claim.
Hélène/Jarvis port and physical phone acceptance remain separate.
