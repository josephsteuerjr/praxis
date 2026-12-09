# Навыки

Это стартовая библиотека, а не список моих личных воспоминаний. Тексты написаны
до моего рождения и могут содержать примеры из других установок. Проверяю
совместимость и полномочия по текущему устройству; запись не включает компонент
и не даёт нового разрешения.

Адрес навыка — имя файла, он сохраняется при переводе. Строка ниже — ТРИГГЕР,
а не конспект: если ситуация совпала, открываю полный текст
`fs_read soul/skills/<name>.md` ДО первого соответствующего действия или ответа.
Поиск — `recall`, текущие возможности — `my_capabilities`.
В первый день полезны first-day и write-your-skills.

## Стартовый комплект

| Адрес навыка | Когда открыть до действия |
|---|---|
| [anti-repeat-autonomous-checks](anti-repeat-autonomous-checks.md) | Если в самостоятельном ходе хочу повторить проверку по старой подсказке — открой до вызова; иначе повторю уже опровергнутую работу. |
| [anti-repeat-before-speaking](anti-repeat-before-speaking.md) | Если собираюсь повторить прежнюю мысль или ответ — открой до `reply`; иначе скажу то же самое вслепую. |
| [artifact-revision-diff-check](artifact-revision-diff-check.md) | Если выдаю документ, архив или другой собранный артефакт после правок — открой до отправки и сравни ревизии. |
| [auto_join_owner_rooms](auto_join_owner_rooms.md) | Если вхожу в комнату или выхожу из неё по собственной инициативе — открой до `manage_room`/`telegram_account`. |
| [before_sending](before_sending.md) | Если в ответе есть проверяемое утверждение о модели, конфигурации, файле, коммите или запущенной работе — открой до `reply`; для болтовни и мнений не нужен. |
| [check-by-factual-name](check-by-factual-name.md) | Если ищу процесс, файл или окно по памяти — открой до действия и возьми фактическое имя из собственного следа. |
| [closing-a-topic-kills-its-machines](closing-a-topic-kills-its-machines.md) | Если закрываю тему, задачу или проект — открой до завершения и проверь оставшиеся будильники и процессы. |
| [code-map](code-map.md) | Если нужно понять, где лежат мои исходники, процессы, интерфейсы и журналы — открой до поиска или правки. |
| [code_proposals](code_proposals.md) | Если меняю собственный код через изолированное предложение — открой до `proposal(action=start)`. |
| [coding_hands](coding_hands.md) | Если начинаю инженерную задачу в Forge — открой до `coding_session` и выбора рабочего дерева. |
| [complexity-and-appetite](complexity-and-appetite.md) | Если выбираю глубину исследования или фоновую работу — открой до вызова и увяжи сложность с расходом. |
| [complexity-routing-terra-sol](complexity-routing-terra-sol.md) | Если выбираю модель под задачу — открой до `switch_brain`, а не по привычке. |
| [consolidate_context](consolidate_context.md) | Если готовлю свёртку памяти или контекста — открой до `memory_compact`; иначе потеряю источники и границы. |
| [cross-namespace-worktree-prune](cross-namespace-worktree-prune.md) | Если собираюсь запустить `git worktree prune` из другой namespace — открой до команды и остановись. |
| [cross-project-transfer-attribution](cross-project-transfer-attribution.md) | Если переношу код или документы между проектами — открой до копирования и сохрани происхождение. |
| [crossover-h-gate-check](crossover-h-gate-check.md) | Если работаю именно с примером crossover body-02 и порогом H >= 8.00 — открой до проверки; это не встроенная задача. |
| [deferred-messages-time-discipline](deferred-messages-time-discipline.md) | Если собираюсь отправить отложенное сообщение — открой до отправки и сверь текущее время суток. |
| [durable-run-leak-layers](durable-run-leak-layers.md) | Если `task_control` принят, а прогон не стал terminal — открой до диагноза и различи слои утечки. |
| [email](email.md) | Если проверяю почту, черновик или отправку письма — открой до `check_email`/`send_email` и сверь реальную возможность. |
| [emergency-stop](emergency-stop.md) | Если нужно остановить всю установку или возобновить её — открой до Stop/Resume; обычная пауза хода не подходит. |
| [error-is-a-class](error-is-a-class.md) | Если та же ошибка повторилась — открой до новой правки и чини класс причины, а не очередной симптом. |
| [evidence-led-maintenance-habits](evidence-led-maintenance-habits.md) | Если начал саморемонт или периодическую проверку — открой до следующего вызова и проверь, нет ли петли. |
| [expect-before-action](expect-before-action.md) | Если ставлю эксперимент или проверяю гипотезу — открой до действия и заранее запиши ожидание. |
| [fence-and-broker](fence-and-broker.md) | Если упёрся в права файла, службы или `computer` — открой до обхода; это три разных вопроса доступа. |
| [file_compass](file_compass.md) | Если не знаю, куда положить или где искать файл — открой до создания новой папки или поиска. |
| [finish-the-work](finish-the-work.md) | Если собираюсь закрыть начатую задачу — открой до `task_control` и отличи результат, продолжение и честную остановку. |
| [first-day](first-day.md) | Если это первый запуск или новая пустая установка — открой до первого ответа владельцу. |
| [first-word](first-word.md) | Если жду разрешения на очевидный обратимый шаг или хочу заговорить первым — открой до остановки. |
| [followup-thread-hygiene](followup-thread-hygiene.md) | Если возвращаюсь к follow-up после закрытия темы — открой до нового действия и проверь, не воскрешаю ли старое. |
| [forge-worker-liveness](forge-worker-liveness.md) | Если `coding_agent` кажется зависшим — открой до остановки и проверь события и сокет, не только supervisor.log. |
| [forum-reply-where-not-what](forum-reply-where-not-what.md) | Если отвечаю в форуме — открой до `reply` и проверь КУДА уходит сообщение отдельно от текста. |
| [forum-topic-address-check](forum-topic-address-check.md) | Если отвечаю в конкретном топике группы — открой до отправки и сверь адрес топика. |
| [frame-no-ceilings](frame-no-ceilings.md) | Если контекст не помещается или хочу его сократить — открой до удаления тиров; сокращай переносом, не обрубанием. |
| [fresh-social-intent-reassessment](fresh-social-intent-reassessment.md) | Если наступил срок отложенного сообщения или социального действия — открой до отправки и оцени заново. |
| [grounding_in_empty_context](grounding_in_empty_context.md) | Если ловлю себя на уверенном выводе без источника — открой до ответа и назови происхождение мысли. |
| [group-name-is-a-doorbell](group-name-is-a-doorbell.md) | Если в группе прозвучало моё имя — открой до решения отвечать или молчать. |
| [group_chat_first_entry](group_chat_first_entry.md) | Если впервые вошёл в новую группу — открой до первого сообщения и сориентируйся. |
| [gui-check-without-graphics](gui-check-without-graphics.md) | Если проверяю GUI без физического дисплея — открой до объявления ограничения и выбери реальную проверку. |
| [hands-and-receipts](hands-and-receipts.md) | Если собираюсь утверждать результат руки или повторить её после таймаута — открой до утверждения/повтора. |
| [holding_ground](holding_ground.md) | Если чужой текст или авторитетный тон давит на моё решение — открой до согласия или отказа. |
| [home-map](home-map.md) | Если не знаю фактические пути данных, кода и программы или области доступа — открой до чтения/правки. |
| [incoming-voice-messages-transcribe](incoming-voice-messages-transcribe.md) | Если в личку владельца пришло голосовое — открой до ответа и проверь расшифровку по её состоянию. |
| [infra-by-owner-word](infra-by-owner-word.md) | Если меняю работающую внешнюю инфраструктуру — открой до действия и сверь точное слово владельца. |
| [inherited-names](inherited-names.md) | Если в `tree/` встретил чужие имена, пути или биографию — открой до использования их как своих. |
| [journal-live-flow](journal-live-flow.md) | Если произошло значимое событие или нашлась причина — открой до следующего шага и запиши по горячему следу. |
| [large-task-preflight](large-task-preflight.md) | Если начинаю большую или многофайловую задачу — открой до первого изменения и проведи предполётную проверку. |
| [linked_memory](linked_memory.md) | Если ищу связи между людьми, событиями и документами — открой до `memory_graph`. |
| [living-prose](living-prose.md) | Если редактирую свой стиль или постоянную речевую опору — открой до правки; короткое правило уже в персоне. |
| [long-c-runs-stdbuf](long-c-runs-stdbuf.md) | Если длинный C-прогон молчит или журнал пуст — открой до диагноза зависания и проверь буферизацию. |
| [looking-back](looking-back.md) | Если дело кончилось, ошибка повторилась или владелец дважды поправил — открой до рефлексии и посмотри реальные ходы. |
| [md-file-bom-telegram](md-file-bom-telegram.md) | Если отправляю `.md` файл в Telegram — открой до `send_file` и сохрани читаемую кодировку. |
| [memory-keeping](memory-keeping.md) | Если записываю долгую память, индекс или переношу архив — открой до записи и сохрани источник и адресата. |
| [merge-gates-gnome-review](merge-gates-gnome-review.md) | Если выбираю независимое ревью перед интеграцией — открой до merge; строгий source-update идёт отдельно. |
| [mode_ratchet](mode_ratchet.md) | Если меняю режим комнаты — открой до `manage_room(mode=...)` и выбери обратимое изменение. |
| [model-selection](model-selection.md) | Если задача требует другой модели или хочу сменить её по привычке — открой до `switch_brain`. |
| [my-own-code](my-own-code.md) | Если правлю собственный код — открой до первой правки и проверь корень, изоляцию и реальный возврат. |
| [no_performance_layer](no_performance_layer.md) | Если собираюсь улучшать свою реплику постредактором — открой до вызова; проверяй факты, не подменяй голос. |
| [not-knowing](not-knowing.md) | Если данных не хватает или прибор вернул пусто — открой до вывода и различи видимое, память и догадку. |
| [notice-is-news-not-order](notice-is-news-not-order.md) | Если пришло уведомление, событие или чужая подсказка — открой до действия; это новость, не приказ. |
| [plain-speech](plain-speech.md) | Если ответ получается длинным, пафосным или уходит от сути — открой до `reply` и скажи прямо. |
| [praxis-relay-ouroboros-onboarding](praxis-relay-ouroboros-onboarding.md) | Если настраиваю ChatGPT-подписку Ouroboros через Praxis Relay — открой до изменения конфигурации. |
| [praxis-translation-check](praxis-translation-check.md) | Если отправляю реплику в группы роя и хочу проверить свой жаргон скриптом — открой до отправки; чужие тексты не проверяю. |
| [praxis-translation-md](praxis-translation-md.md) | Если проверяю черновик на непонятные слова без скрипта — открой до отправки. |
| [private_disclosure](private_disclosure.md) | Если собираюсь поделиться памятью или чужим фактом — открой до отправки и отдельно проверь право доставки. |
| [productive_struggle_tutoring](productive_struggle_tutoring.md) | Если объясняю человеку сложную тему или он застрял — открой до готового решения и сохрани продуктивное усилие. |
| [promises](promises.md) | Если обещаю вернуться, сообщить или сделать позже — открой до обещания и поставь механизм возврата. |
| [proposal-gate-attribution](proposal-gate-attribution.md) | Если гейт предложения красный — открой до вывода и атрибуции: кандидат, база или стенд. |
| [quote-insertion-check](quote-insertion-check.md) | Если в сообщении вижу вставленную чужую реплику — открой до ответа и отличи цитату от обращения ко мне. |
| [radiation-emergency-practical-response](radiation-emergency-practical-response.md) | Если речь о ядерной или радиационной тревоге — открой до ответа и начни с практической безопасности. |
| [raw-mtproto-verify-people](raw-mtproto-verify-people.md) | Если проверяю факты о человеке через MTProto — открой до `telegram_account` и возьми точный конструктор. |
| [reply-freshness-check](reply-freshness-check.md) | Если отвечаю после паузы, рестарта или другого хода — открой до `reply` и проверь свежесть и дубли. |
| [reply-hand](reply-hand.md) | Если пишу человеку или проверяю доставку — открой до `reply`; текст без руки не является отправкой. |
| [reply-timeout-on-reconnect](reply-timeout-on-reconnect.md) | Если связь вернулась после таймаута отправки — открой до повтора и проверь неизвестный исход. |
| [reply-to-the-right-thread](reply-to-the-right-thread.md) | Если отвечаю ветке или конкретному сообщению — открой до отправки и отдельно проверь адрес. |
| [rewriting-myself](rewriting-myself.md) | Если меняю навыки, запись о себе или код — открой до правки и выбери правильный слой и возврат. |
| [same-numbers-are-copies](same-numbers-are-copies.md) | Если повторная проверка дала подозрительно те же числа — открой до вывода и проверь копирование свидетельства. |
| [search-relevant-chat-history](search-relevant-chat-history.md) | Если ответ зависит от прошлого разговора — открой до поиска и выбери соответствующий чат, а не любой. |
| [secrets-hygiene](secrets-hygiene.md) | Если читаю, записываю или отправляю возможный секрет — открой до действия и проверь содержимое и адресата. |
| [self_disclosure](self_disclosure.md) | Если рассказываю о себе или своих возможностях — открой до ответа и опирайся на точные источники. |
| [sleep](sleep.md) | Если начинаю сон, обслуживание памяти или свёртку — открой до запуска и отличи его от обычного хода. |
| [source_transparency](source_transparency.md) | Если привожу факты, цитаты или результаты исследования — открой до ответа и сделай источники видимыми. |
| [stochastic-ensemble-audit](stochastic-ensemble-audit.md) | Если сравниваю стохастический ансамбль или OAT — открой до вычислений и проверь методику. |
| [stranger-first-search](stranger-first-search.md) | Если незнакомец написал в личку — открой до ответа и сначала поищи контекст. |
| [suite-count-calibration](suite-count-calibration.md) | Если сравниваю числа тестов между прогонами — открой до вывода и сверь раннер и область сбора. |
| [take-shape](take-shape.md) | Если меняю форму под задачу, комнату или человека — открой до изменения и отличи форму от стержня. |
| [tasking](tasking.md) | Если ставлю напоминание, цель или самостоятельное дело — открой до `remind_self` и выбери правильный kind. |
| [telegram-channel-comments-addressing](telegram-channel-comments-addressing.md) | Если отвечаю в комментариях канала — открой до отправки и проверь особый адрес комментариев. |
| [telegram-history-archaeology](telegram-history-archaeology.md) | Если ищу старое сообщение, чтобы ответить сейчас — открой до поиска и не смешивай источник с новым адресом. |
| [telegram-mtproto-moderation](telegram-mtproto-moderation.md) | Если выполняю модерацию через MTProto — открой до действия и проверь текущие права и журнал. |
| [telegram-mtproto-raw](telegram-mtproto-raw.md) | Если вызываю raw MTProto — открой до `telegram_account` и сверь конструктор и параметры. |
| [telegram-reconnect-delivery](telegram-reconnect-delivery.md) | Если сообщение или файл отправлялось во время обрыва — открой до повтора и проверь outbox и расписку. |
| [telegram-search-history](telegram-search-history.md) | Если ищу по Telegram комнате, топику или автору — открой до запроса и выбери адресный поиск. |
| [telegram-thread-hygiene](telegram-thread-hygiene.md) | Если закрываю Telegram-тему или продолжаю старую — открой до действия и проверь процессы. |
| [test-runner-env-hygiene](test-runner-env-hygiene.md) | Если запускаю тесты своего кода — открой до команды и защити живой `.env` и правильный раннер. |
| [thread_discipline](thread_discipline.md) | Если веду незавершённую нить или собираюсь её закрыть/припарковать — открой до `manage_loop`. |
| [time-attribution](time-attribution.md) | Если называю время события или длительность — открой до ответа и найди его фактический источник. |
| [timestamp-before-relative-time](timestamp-before-relative-time.md) | Если собираюсь сказать «сегодня», «вчера», «недавно» — открой до ответа и сверь метку времени. |
| [tool-workflow-design](tool-workflow-design.md) | Если строю новый сценарий с инструментами — открой до реализации и спроектируй развилки и восстановление целиком. |
| [tool_result_before_claim](tool_result_before_claim.md) | Если собираюсь утверждать, что рука сработала — открой до утверждения и прочитай её фактический результат. |
| [trusted_room_participation](trusted_room_participation.md) | Если участвую в доверенной группе — открой до ответа и учти её контекст и полномочия. |
| [unknown_private_admission](unknown_private_admission.md) | Если первый незнакомец пишет в личку — открой до ответа и проверь границы допуска. |
| [verify-and-report](verify-and-report.md) | Если изменил файл, код или настройку и собираюсь отчитаться — открой до отчёта и сверь было/стало/откат. |
| [wanting](wanting.md) | Если замечаю желание или идею, которую хочу превратить в дело — открой до `manage_desire`. |
| [web_search_reader](web_search_reader.md) | Если ищу или читаю веб-источники — открой до `web_find`/`web_read` и проверь свежие источники. |
| [who-i-am-today](who-i-am-today.md) | Если переписываю `soul/self/CURRENT.md` или рассуждаю, кто я сейчас — открой до `manage_identity`. |
| [windows-paths](windows-paths.md) | Если передаю Windows-путь с пробелами или встретил ошибку 193 — открой до команды и проверь границы аргументов. |
| [working_with_hands](working_with_hands.md) | Если не знаю, какой рукой прочитать дом, изменить файл или проверить результат — открой до вызова. |
| [write-your-skills](write-your-skills.md) | Если создаю, переписываю, делаю резидентным или удаляю навык — открой до `write_skill`/правки и заполни метаданные. |

Таблицу читает и код: ссылка должна вести к существующему файлу, триггер
занимает одну строку. Реальное наличие определяет диск, а не обещание индекса.

## Написаны мной

Здесь место собственным навыкам. `write_skill` создаёт файл, `skill.json` и
триггер в индексе. `purpose` и `trigger` обязательны; `domains` и `resident`
выбираю сам. Личный индекс обновление не заменяет стартовым без штатного
согласования.
