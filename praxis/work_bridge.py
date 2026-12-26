"""Host-bound linked starts and opt-in tool definitions."""
from __future__ import annotations

import json
from pathlib import Path

import run_manager
import work_lifecycle as work
import work_receipts as receipts


def _json(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def start(base, execution, ctx, channel, choice, goal, options):
    # A name seen in a group, an inner Python call or an internal battery is not assent.
    proof = work.accept(execution, ctx, channel, goal=goal,
                        criteria=options["success_criteria"], choice=choice)
    origin = proof["origin"]
    # A start is owned by a verified (run, call), never by the whole installation.
    # Leave the old single-slot receipts intact, including refusals and unknowns.
    legacy = work.work_store._root(base=base) / "linked" / ".pilot-start"
    key = origin["call_key"]
    folder = legacy / "calls" / key
    with work.work_store._Lock(folder):
        declined = legacy / ("declined-" + work.digest(key) + ".json")
        if declined.exists():
            saved = json.loads(declined.read_bytes())
            work._check(saved["origin"] == origin, "changed start arguments")
            return saved["response"]
        first = legacy / "intent.json"
        if first.exists() and json.loads(first.read_bytes())["call_key"] == key:
            folder = legacy
        intent = folder / "intent.json"
        refusal = folder / "refused.json"
        if intent.exists():
            work._check(json.loads(intent.read_bytes()) == origin, "changed start arguments")
            if refusal.exists():
                return json.loads(refusal.read_bytes())["response"]
            root = work.locate(base, origin)
            work._check(root, "start outcome unknown, inspect original call")
            result = "[work] " + root + " · повтор квитанции"
        else:
            import forge
            work._check(Path(forge.TASKS_DIR).resolve() ==
                        (Path(base) / "memory/.forge/tasks").resolve(), "wrong Forge store")
            work._check(not refusal.exists(), "start refusal missing its intent")
            # Recover a stamped root even if the intent alone is missing.
            root = work.locate(base, origin)
            # Replaying a stamped legacy root is not a new acceptance. Do not
            # upgrade its missing choice into either assent or a refusal.
            if not root:
                import work_cases
                if work_cases.report_dm(ctx):
                    work._check(type(choice.get('report_required')) is bool, work_cases.REPORT_CHOICE)
            run_manager._atomic_json(intent, origin)
            if root:
                result = "[work] " + root + " · повтор квитанции"
            else:
                issued = {}
                result = forge.start(goal, **options, _linked=(proof, issued))
                root = issued.get("root")
                if not root:
                    run_manager._atomic_json(refusal, {"response": result})
                    return result
        try:
            row = work.materialize(base, root)
            # The start receipt is immutable. Never echo a later private decision on group retry.
            return result + "\n" + _json({"work": {"id": row["id"], "root_id": root,
                                         "revision": 1, "phase": "active",
                                         "report_required": bool(row.get('report')),
                                         "reporting_choice": row.get('reporting_choice', True if row.get('report') else None)}, "timer_created": False})
        except Exception:
            # Forge succeeded. Never present an attempt to repair the projection as a new start.
            return result + "\n" + _json({"root_id": root, "work": "reconcile_from_task",
                                          "repeat_start": False})


def _row(base, root, ctx):
    if not work.enabled() or not isinstance(root, str) or not work.ROOT.fullmatch(root):
        return None
    row = work.read(base, root)
    if row is None:
        try:
            record = work.task(base, root)
        except FileNotFoundError:
            return None
        if not record.get("linked_work"):
            return None
        row = work.materialize(base, root)
    return row if work.admit(row, ctx) else None


def verify(base, fact):
    if fact["kind"] == "verify" and fact["status"] == "passed_unbound":
        return receipts.verify_exit(base, fact["task_id"], fact["unit_id"])
    if fact["kind"] == "loss":
        import work_return
        return work_return.confirmed_loss(base, fact["loss_event"]) or {}
    return receipts.recover(base, fact["review_task_id"] if fact["kind"] == "review"
                            else fact["task_id"], fact["unit_id"])


def status(base, root, ctx, manager=None):
    row = _row(base, root, ctx)
    if not row:
        return ""
    from core import events
    if row["address"]["scope"] != "owner" and ctx.run_id == row["source_run"]:
        return "\n" + _json({"work": {"id": row["id"], "revision": row["revision"]}})
    if manager is not None:
        import work_return
        work_return.sync_polls(base, root, manager)
        if (row["claim"] or {}).get("run_id") == ctx.run_id:
            work_return.capture(base, root, manager, ctx.run_id)
        row = work.read(base, root)
    return "\n" + _json({"work": work.view(row, base=base), "events_enabled": events.enabled(),
                         "results": [dict(key=k, status=r["fact"]["status"],
                                          shown=bool(r["shown"]), decided=bool(r["decision"]))
                                     for k, r in row["results"].items()]})


def agenda(base, ctx):
    if not work.enabled() or ctx is None or ctx.scope != "owner" or ctx.principal_id != "praxis:self":
        return ""
    from core import events
    from datetime import datetime, timezone
    import work_overview
    cards = work.list_cards(base)
    report = work_overview.collect(base, now=datetime.now(timezone.utc), limit=6, lifecycle=cards)
    selected = {row["id"] for row in report["items"] if row["kind"] == "forge"}
    detail = [c for c in cards if c["root_id"] in selected]
    decisions = {c["root_id"]: c["last_decision"] for c in detail}
    return ("\n" + work_overview.render(report, decisions=decisions) + "\n"
            + _json({"linked": detail, "events_enabled": events.enabled()}))


def wait_all(base, execution, ctx, kind, goal, members, manager):
    """Never fall through to the timer path, including on an invalid member."""
    import work_barrier
    work._check(isinstance(members, list) and 2 <= len(members) <= 4
                and all(isinstance(m, dict) and set(m) == {"task_id", "agent_id"}
                        and all(isinstance(v, str) and v for v in m.values()) for m in members),
                "supply 2–4 exact Forge task_id / agent_id pairs")
    args = dict(kind=kind, goal=goal, after_forge_members=members)
    return _json(work_barrier.register(base, execution, ctx, args, manager))


def wait(base, execution, ctx, tid, uid, goal):
    from core import events
    if not work.enabled():
        return None
    fact = receipts.lookup(base, tid, uid)
    if not fact["verified"]:
        try:
            record = work.task(base, tid)
        except (FileNotFoundError, work.Conflict):
            return None
        if record.get("linked_work"):
            raise work.Conflict("target cannot be verified, no timer created")
        return None
    if not _row(base, fact["root"], ctx):
        if work.task(base, fact["root"]).get("linked_work"):
            raise work.Conflict("no authority in this conversation")
        return None
    import agent
    return _json(work.wait(base, fact, execution, ctx, goal=goal, available=events.enabled(),
                           manager=agent._runs()))


def decide(base, root, execution, ctx, choice, manager):
    if not work.enabled():
        raise work.Conflict("linked work is off")
    row = _row(base, root, ctx)
    work._check(row, "no linked work in this run")
    import work_return
    if isinstance(choice, dict) and choice.get("action") == "report":
        import work_reporting
        try:
            return _json(work_reporting.execute(base, root, execution, ctx, choice, manager))
        except work.Conflict:
            raise
        except Exception:
            raise work.Conflict("report held for reconciliation") from None
    work_return.sync_polls(base, root, manager, deciding=True)
    claim = row.get("claim") or {}
    if claim.get("run_id") == ctx.run_id:
        work_return.capture(base, root, manager, ctx.run_id)
    if isinstance(choice, dict) and choice.get("action") == "observe":
        import work_observations
        return work_observations.observe(base, root, execution, ctx, choice, manager)

    def verify_shown(proof):
        try:
            if not work_return._shown_valid(manager, proof):
                return False
            # A result that joined the active run as a supplement is proved by
            # the call of its supplement, not by the first bundle's response.
            current = work.read(base, root)
            return all(work_return.presentation_valid(manager, current, key)
                       for key in ((choice.get("results") or []) if isinstance(choice, dict) else [])
                       if (current["results"].get(key) or {}).get("shown") == proof)
        except (OSError, ValueError, KeyError, TypeError, run_manager.RunError):
            return False

    return _json(work.decide(base, root, execution, ctx, choice,
                             resolve_result=lambda fact: verify(base, fact),
                             verify_shown=verify_shown, manager=manager,
                             reconcile=lambda row, keys: work_return.reconcile(base, row, manager, keys)))



def direct_block(output, call_id, name, args):
    """A durable resume must prove the same direct model call as the first dispatch."""
    blocks = [b for b in (output or {}).get("blocks", ()) if isinstance(b, dict)
              and b.get("type") == "tool_use" and b.get("id") == call_id]
    if (len(blocks) == 1 and blocks[0].get("name") == name
            and work.matches_dispatch(name, blocks[0].get("input"), args)):
        return blocks[0]
    return None


def owns(base, tid, uid):
    if not work.enabled():
        return False
    fact = receipts.lookup(base, tid, uid)
    if not fact["verified"]:
        return False
    return bool(work.task(base, fact["root"]).get("linked_work"))


def poll_response(origin, fact, out):
    """One canonical representation for both rendering and verifying a direct poll."""
    marker = "linked-result:" + work.digest([origin, fact["key"], work.digest(out)])
    summary = dict(key=fact["key"], source=fact["kind"], status=fact["status"],
                   verdict=fact.get("verdict"), sha256=fact["result_sha"])
    return marker, out + "\n" + marker + "\n" + _json(summary)


def poll(base, execution, ctx, tid, uid, render, *, tool="coding_agent"):
    """Render once, within a verified version. Never certify a pre-rendered string."""
    if not callable(render):
        return render
    if not work.enabled() or not execution:
        return render()
    args = execution.get("args") or {}
    action, field = {"coding_agent": ("poll", "agent_id"),
                     "coding_review": ("status", "review_id"),
                     "coding_verify": ("poll", "verification_id")}[tool]
    default = "status" if tool == "coding_review" else ""
    if not uid or (args.get("action", default), args.get("task_id"), args.get(field)) != (
            action, tid, uid):
        return render()
    try:
        origin = work._identity(execution, ctx, tool, args)
    except work.Conflict:
        return render()
    fact, matches = receipts.prepare_poll(base, tid, uid, tool)
    out = render()
    if not work.enabled():
        return out
    import work_return
    linked = work_return._LINKED_GOAL.fullmatch(getattr(ctx, "goal", "") or "")
    if not receipts.Outcome.read(fact).can_finish_wait:
        if not (linked and tool == "coding_agent" and receipts.worker_result_rendered(out)
                and work.task(base, tid).get("linked_work")):
            return out
        # The worker may have finished inside render(). Bind these exact bytes
        # or refuse them locally. Never render a second time or rebind a prior result.
        completed = receipts.completed_worker_poll(base, tid, uid, fact)
        work._check(completed, "unconfirmed worker result during linked poll")
        fact, matches = completed
    preview = not matches(out)
    if preview and not (linked and matches(out, preview=True)):
        if linked and work.task(base, fact["root"]).get("linked_work") and (
                tool != "coding_agent" or fact["kind"] == "worker"):
            raise work.Conflict("linked poll changed during rendering")
        return out
    try:
        if not _row(base, fact["root"], ctx):
            return out
        marker, text = ("", out) if preview else poll_response(origin, fact, out)
        inline = dict(origin=origin, marker=marker, response_sha256=work.digest(text))
        if linked:
            inline["return_root"] = linked[1]
            if preview:
                inline["preview_only"] = True
        item = work.observe(base, fact, inline=inline)
        if item is None:
            return "[work] Предыдущий возврат ещё закрывается. Дождись его завершения и проверь результат снова."
        if inline not in item.get("polls", ()) and item.get("barrier_id"):
            return ("[work] Этот результат входит в общий комплект. "
                    "Первый показ сохранён за комплектом. Состояние доступно в my_agenda.")
        if linked:
            work._check(inline in item["polls"], "linked poll not recorded")
            execution["_linked_poll"] = dict(root=fact["root"], key=fact["key"])
        return text
    except work.Conflict:
        if linked:
            raise
        return out


PILOT_GUIDE = (
    "Личный обзор и возврат к делу Forge. В личном ходе my_agenda показывает дела без запуска. "
    "Для каждого нового дела нужен отдельный явный старт из исходного разговора. Не открывай заново уже принятое дело. "
    "Вызови coding_session напрямую с action=start, goal, success_criteria и work.action=accept. "
    'Если берёшься сообщить итог в Telegram, зафиксируй это до обещания, например '
    'work={"report_required":true,"action":"accept","bounds":"только чтение","next_move":"сверить вывод"}. '
    'Проверь, что отчёт учтён: remind_self регистрирует ожидание, но не оформляет обещание ответить. '
    'В исходной личке Telegram выбери явно: true, если человек ждёт итог или препятствие, иначе false. Не оставляй null. '
    "Если можешь сама исследовать сбой, продолжай: для нового исполнителя свяжи ожидание и defer с resume_on. "
    "Для собственного шага без исполнителя или позднего отчёта вызови напрямую "
    "remind_self(kind=linked_window, target=точный code-…, when, goal) в личном ходе. "
    "Это разовое окно со связью. Простой wake не даёт права отчёта, обычный window отключает Telegram. "
    "Сначала возобнови приостановленное дело. При ready до отправки сверь статус и сообщи на связи; "
    "при unknown только сверяй, не повторяй. "
    "Проверь wake_armed и состояние паузы. При block укажи в blocked_by, от кого или чего зависит продолжение. "
    "На личном возврате после итогового решения отдельно вызови work.action=report с revision решения. "
    "Не ставь новое ожидание вместо отчёта. После defer и явного resume можно решить дело "
    "по уже показанному результату в личном окне. Решение и отчёт вызывай по одному, напрямую. "
    "После старта coding_agent вызови напрямую remind_self(kind=wake, goal, after_forge_task, "
    "after_forge_agent) с обоими ID, без when и work_id. Если для шага нужны все 2–4 результата "
    "одного дела, в личном ходе вместо пары укажи after_forge_members. Для паузы до всех результатов "
    "задай при defer поле resume_barrier с выданным barrier_id. Сверь wake_armed и wake_note в квитанции. "
    "На паузе новая подписка сама не разбудит. Если препятствие снято, явно выбери resume, не повторяй подписку. "
    "Для решения передай напрямую в coding_session только action=work, task_id и work с текущей revision. "
    "При отказе не повторяй тот же вызов. Обёртки call и h.hand не подтверждают личный выбор. "
    "Для нового исследования при accept можно закрепить work.requirements в порядке success_criteria. "
    "Для research перечисли исходные файлы с полным SHA-256. В личном ходе сначала обнови revision через status. Прочти все закреплённые диапазоны напрямую: "
    "coding_session(action=work,task_id=…,work={action:observe,revision:…,observation:"
    "{criterion:1,path:…,offset:0,limit:500}}). Это чтение не меняет решение и ревизию. "
    "При finish в results внеси показанные неразобранные ключи Forge, даже stalled. "
    "В checks по порядку критериев укажи key из results с достаточным доказательством либо точный "
    "personal:… из observe этого хода и ревизии; дополнительные страницы — в also. "
    "detail объясняет вывод, но не заменяет чтение. Номер критерия не является ключом. Для finish явно верни в results и те ключи из промежуточного block, на которые опираются checks. "
    "Личная вычитка не заменяет независимую проверку или привязанный отчёт.\n"
)


def strict_work_variants(schema):
    """Strict providers pad every key. Keep legacy calls independent of report fields."""
    fields = schema["properties"]
    # A resumed call must use the offer frozen before the upgrade, including
    # its field order and action enums. Older offers had no dependency field.
    extra = ("report_required", "report_text", "cancel_reason", "resume_barrier")
    if "blocked_by" in fields:
        extra += ("blocked_by",)
    legacy = {k: v for k, v in fields.items() if k not in extra}
    if "blocked_by" in fields:
        legacy['action'] = dict(fields['action'], enum=[a for a in fields['action']['enum']
                                                       if a not in ('accept', 'block')])
    # Different first keys let a constrained decoder distinguish the two objects.
    report = {k: fields[k] for k in extra + ("action", "bounds", "next_move", "revision", "reason",
                                             "requirements", "results", "checks")}
    report["action"] = dict(fields["action"], enum=["accept", "resume", "finish", "block", "drop", "report", "defer"])
    return [dict(schema, properties=props, required=list(props)) for props in (legacy, report)]


def describe_pilot(tools, reminder, agenda_tool):
    """Advertise the explicit choices only at pilot process startup."""
    session = next(x for x in tools if x["name"] == "coding_session")
    props = session["input_schema"]["properties"]
    props["action"]["enum"].append("work")
    props["work"] = {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "description": ("Прямой вызов coding_session. При action=start передай work.action=accept, укажи goal, "
                        "success_criteria, work.bounds и work.next_move из исходного разговора. "
                        "Для старта оставь revision, resume_on, checks и results пустыми (null). "
                        "Чтение не означает согласия. Для решения укажи action=work, task_id, "
                        "текущую revision, причину и следующий шаг. Пауза без условия бессрочна. "
                        "После retryable выбери continue для новой попытки. При needs_reconciliation "
                        "сначала проверь источник и ход. reconcile с revision и reason повторно сверит "
                        "их без смены решения. При конфликте укажи в results действующий ключ каждого "
                        "спорного исхода. Снять паузу можно только через resume или её условие."),
        "properties": {
            "action": {"type": "string", "enum": ["accept", "continue", "defer", "block",
                                                  "resume", "drop", "finish", "reconcile", "observe", "report"]},
            "blocked_by": {"type": "string", "description":
                "Only block: name the outside dependency and what must change. If you can act, continue instead."},
            "report_required": {"type": "boolean", "description":
                "При accept в исходной личке Telegram выбери true для обещанного итога или false без обещания, не null. "
                "Уведомление о препятствии не заменяет итог нового дела. Для нового обещания при resume укажи true."},
            "report_text": {"type": "string", "description":
                "Твой итог для исходного адресата. При finish, block, drop или отдельным прямым report "
                "с revision решения. После решения вызови report отдельно для отправки, затем закрой ход."},
            "cancel_reason": {"type": "string", "description":
                "Только report. Явная причина отзыва до постановки в очередь. Не совмещай с report_text."},
            "bounds": {"type": "string", "description": "Согласованные границы. Изменения обсуди с Егором."},
            "next_move": {"type": "string"}, "revision": {"type": "integer", "minimum": 1},
            "reason": {"type": "string"},
            "resume_barrier": {"type": "string", "description":
                               "Только defer. Точный barrier_id из after_forge_members. Не совмещай с resume_on."},
            "resume_on": {"type": "string", "description":
                          "Только defer. Точный target зарегистрированного ожидания из remind_self. "
                          "Другие события не снимут паузу. Без target — только твоё явное resume."},
            "requirements": {
                "type": "array",
                "description": "Только accept. По одному правилу на критерий в исходном порядке. "
                               "research разрешает полное успешное поручение или личное чтение всех "
                               "перечисленных исходников. worker, review и verify требуют именно "
                               "своего вида доказательств. Без правил действует старый контракт Forge.",
                "items": {"type": "object", "additionalProperties": False, "required": ["kind"],
                          "properties": {
                              "kind": {"type": "string", "enum": ["research", "worker", "review", "verify"]},
                              "sources": {"type": "array", "description": "Для research непустой список "
                                          "локальных исходников задачи с их SHA-256. Для других типов null.",
                                          "items": {"type": "object", "additionalProperties": False,
                                                    "required": ["path", "sha256"], "properties": {
                                                        "path": {"type": "string"},
                                                        "sha256": {"type": "string"},
                                                        "start": {"type": "integer", "minimum": 0,
                                                                  "description": "Начало обязательного диапазона Unicode, включительно. Оба поля null = весь файл."},
                                                        "end": {"type": "integer", "minimum": 1,
                                                                "description": "Конец обязательного диапазона, не включительно."}}}}}}},
            "observation": {
                "type": "object", "additionalProperties": False,
                "required": ["criterion", "path", "offset", "limit"],
                "description": "Только observe. Личный ход, текущая revision, прямые coding_session "
                               "и fs_read с path и task_id в предложенных инструментах. Номер критерия с 1. "
                               "Путь из requirements. Смещение и длина в символах Unicode, с 0. "
                               "Повторно открой короткую страницу, если модель получила только указатель.",
                "properties": {"criterion": {"type": "integer", "minimum": 1},
                               "path": {"type": "string"},
                               "offset": {"type": "integer", "minimum": 0},
                               "limit": {"type": "integer", "minimum": 1, "maximum": 1000}}},
            "results": {"type": "array", "items": {"type": "string"},
                        "description": "Точные ключи показанных исходов Forge. Не номера критериев и не "
                                       "personal:… . При finish включи все ожидаемые ещё не разобранные "
                                       "исходы, даже неуспешные. Для reconcile выбор при конфликте."},
            "checks": {"type": "array", "items": {"type": "object", "required": ["key", "detail"],
                       "additionalProperties": False,
                       "properties": {"key": {"type": "string", "description": "Точный подходящий ключ "
                                              "из results или personal:… из observe этого критерия."},
                                      "also": {"type": "array", "items": {"type": "string"},
                                               "description": "Только для personal: дополнительные ключи "
                                                              "страниц того же критерия. Иначе null."},
                                      "detail": {"type": "string", "description": "Как прочитанное "
                                                 "подтверждает именно этот критерий; укажи ограничения."}}},
                       "description": "Только finish. По одному объекту на каждый критерий, в порядке "
                                      "success_criteria. Один полный результат Forge применим к нескольким "
                                      "критериям. Личные наблюдения привязаны к одному критерию."},
        }}
    previous = reminder["input_schema"]["properties"]
    kinds = previous["kind"]
    reminder["input_schema"] = dict(reminder["input_schema"], properties={
        **previous,
        "kind": dict(kinds, enum=[*kinds["enum"], "linked_window"]),
        "after_forge_members": {"type": "array", "minItems": 2, "maxItems": 4,
            "description": "В личном ходе для одного принятого дела дождаться всех результатов. "
                           "Укажи kind=wake или window и goal, без прочих полей. Для ревью укажи "
                           "задачу ревью и одного критика, для стенда его задачу и verify-ID.",
            "items": {"type": "object", "additionalProperties": False, "required": ["task_id", "agent_id"],
                      "properties": {"task_id": {"type": "string"}, "agent_id": {"type": "string"}}}}})
    reminder["description"] += (" Для принятого дела Forge укажи kind=wake, цель, after_forge_task "
                                "и after_forge_agent без when и work_id. Сверь wake_armed и wake_note. "
                                "Ожидание не снимает паузу и не меняет next_move. "
                                "Для своего шага без исполнителя: linked_window, target=code-…, when и goal. "
                                "passed_unbound означает только выход команд. Для подтверждения критерия вызови "
                                "bind_verification и coding_verify.poll. Укажи оба показанных результата, "
                                "для checks используй ключ отчёта.")
    if "сводку дел" not in agenda_tool["description"]:
        agenda_tool["description"] += " В личном ходе доступен обзор дел без запуска и изменения решений."
