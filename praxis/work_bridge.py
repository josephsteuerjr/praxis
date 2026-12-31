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
        import work_exit
        if work_exit.enabled():
            import agent
            work_exit.bind(agent._runs(), ctx, origin['call_key'], root, kind='accept')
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

    import work_exit
    if work_exit.enabled() and isinstance(choice, dict) and isinstance(choice.get('action'), str) and choice['action'] in work.CHOICES:
        # A previous sibling can expose a new result without changing TASK.md
        # (payload pages). Its text has not yet reached the deciding model.
        for event in manager.iter_events(ctx.run_id, strict=True, reverse=True):
            if event['kind'] == 'model_output':
                break
            if (event['kind'] == 'work_exit_subject' and event['source'] == 'poll'
                    and event['subject'] == root):
                raise work.Conflict('Сначала прочти новый результат. Решение вызови отдельно после чтения.')
        linked = work_return._LINKED_GOAL.fullmatch(ctx.goal or '')
        if linked and linked[1] != root and (work.last_decision(row) or {}).get('condition') == 'manual':
            raise work.Conflict('Ручная пауза другого дела: resume explicitly — явно возобнови его в отдельном личном окне.')
    if work_exit.enabled() and isinstance(choice, dict) and choice.get('action') in ('defer', 'drop', 'block', 'finish'):
        linked = work_return._LINKED_GOAL.fullmatch(ctx.goal or '')
        if linked and linked[1] != root and any(p.get('return_root') == linked[1]
                and p['origin']['run_id'] == ctx.run_id for item in row['results'].values()
                for p in item.get('polls', ())):
            raise work.Conflict('Здесь открыт результат другого дела. Его остановка прервёт текущий ход. '
                                'Выбери для него continue и linked_window, реши в отдельном окне.')
    if work_exit.enabled() and isinstance(choice, dict) and (
            (claim.get('run_id') == ctx.run_id and choice.get('action') in ('block', 'defer', 'finish', 'drop'))
            or (row.get('report') and choice.get('action') in ('block', 'finish', 'drop'))):
        work_exit.before_seal(base, ctx, manager, root)
    decision = work.decide(base, root, execution, ctx, choice,
                           resolve_result=lambda fact: verify(base, fact),
                           verify_shown=verify_shown, manager=manager,
                           reconcile=lambda row, keys: work_return.reconcile(base, row, manager, keys))
    repaired = (decision.get('problem') or {}).get('reconciled_run') or {}
    if (decision['action'] in ('continue', 'resume') or
            (decision['action'] == 'reconcile' and decision['phase'] in ('ready', 'active', 'waiting')
             and repaired.get('proof') and repaired.get('run_unverified'))):
        work_exit.bind(manager, ctx, execution['call_id'], root)
    return _json(decision)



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


def _read_hold(execution, linked, row, fact, origin, *, page=None, preview=False):
    """Refuse locally before a new read can strand this or another window."""
    import agent
    import work_return
    foreign = linked and linked[1] != fact['root']
    if foreign and (row['phase'] in work.STOPPED or row.get('claim')):
        return '[work] Другое дело остановлено или занято. Проверь status отдельно.'
    if row['author_phase'] in work.PAUSED:
        return '[work] Дело на паузе. Сначала явно возобнови его (resume) или дождись условия.'
    if (foreign and row.get('report')) or execution.get('_decision_tools') is False:
        item = row['results'].get(fact['key'], dict(fact=fact))
        if preview or work_return.needs_decision(agent._runs(), item, origin, row, page):
            return ('[work] Первое чтение для обещанного отчёта открой в личном окне этого дела.'
                    if foreign and row.get('report') else
                    '[work] Для нового чтения нужны прямые coding_session и remind_self. Сверь профиль следующего окна.')
    return ''


SELECTOR_ERROR = '[work] Use the exact task_id and lowercase action without padding.'


def canonical_read(tid, action):
    # Forge strips and lowercases selectors; the evidence journal must instead
    # match the exact arguments the model saw. Never render under two identities.
    return (isinstance(tid, str) and tid == tid.strip() and tid not in ('', '.', '..')
            and '/' not in tid and '\\' not in tid and ':' not in tid
            and isinstance(action, str) and action == action.strip().lower())


def review_route(base, tid, *, launching=False):
    """Only aggregate status can present a linked review, not a launch or a child."""
    if not isinstance(tid, str) or not work.ROOT.fullmatch(tid):
        return None
    try:
        task = work.task(base, tid)
    except FileNotFoundError:
        return None  # Keep the original Forge diagnostic for a missing task.
    if launching:
        return tid if task.get('linked_work') else None
    if not task.get('self_review') or not task.get('coordinator_task_id'):
        return None
    root = task['coordinator_task_id']
    if work.ROOT.fullmatch(root) and work.task(base, root).get('linked_work'):
        return review_pointer(root, task['coordinator_review_id'])


def review_pointer(root, rid, **detail):
    return _json(dict(**detail, read_via=dict(tool='coding_review', action='status',
                                              task_id=root, review_id=rid),
                      hint='Открой общий итог напрямую. Отдельный критик не заменяет ревью.'))


def nested_hold(base, ctx, tid):
    """Diagnostics have no direct proof, so cannot prove a cross-case reread."""
    import work_exit
    import work_return
    if not work_exit.enabled() or not isinstance(tid, str) or not work.ROOT.fullmatch(tid):
        return ''
    linked = work_return._LINKED_GOAL.fullmatch(getattr(ctx, 'goal', '') or '')
    if linked and linked[1] != tid:
        try:
            if work.task(base, tid).get('linked_work'):
                return '[work] Диагностику другого дела открой в его окне.'
        except (OSError, ValueError, work.Conflict):
            return '[work] Не удалось сверить другое дело. Проверь status отдельно.'
    return ''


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
    if not uid or (args.get("action") or default, args.get("task_id"), args.get(field)) != (
            action, tid, uid):
        return render()
    try:
        origin = work._identity(execution, ctx, tool, args)
    except work.Conflict:
        if tool == 'coding_agent' and (hold := nested_hold(base, ctx, tid)):
            return hold
        import work_exit
        if (tool == 'coding_review' and work_exit.enabled() and isinstance(uid, str)
                and uid.startswith('review-') and review_route(base, tid, launching=True)):
            return review_pointer(tid, uid)
        return render()
    fact, matches = receipts.prepare_poll(base, tid, uid, tool)
    out = render()
    if not work.enabled():
        return out
    import work_return
    linked = work_return._LINKED_GOAL.fullmatch(getattr(ctx, "goal", "") or "")
    import work_exit
    guarded = bool(linked or work_exit.enabled())
    if not receipts.Outcome.read(fact).can_finish_wait:
        # A nested worker reports to its immediate parent. Its diagnostic
        # poll, even in a return, isn't evidence for the coordinator.
        if tool == 'coding_agent' and fact.get('reason') == 'nested_unit':
            if linked and receipts.lookup(base, tid, uid).get('reason') != 'nested_unit':
                return '[work] При чтении изменилась связь исполнителя. Сверь status.'
            return nested_hold(base, ctx, tid) or out
        # A critic can finish before Forge publishes the common result. Keep
        # progress visible, but do not expose an unbound full report as a read.
        if (work_exit.enabled() and tool == 'coding_review' and work.ROOT.fullmatch(tid)
                and isinstance(uid, str) and uid.startswith('review-')):
            view = json.loads(out)
            critics = view.get('critics') or []
            if (any('report' in part or 'unverified_notes' in part for part in critics)
                    or view.get('unverified_checkpoint_notes') or view.get('review_leads')) and work.task(base, tid).get('linked_work'):
                return _json(dict(task_id=tid, id=uid, result_pending=True,
                                  executions=[part.get('execution') for part in critics],
                                  reason=fact.get('reason'),
                                  hint='Общая квитанция не подтверждена. Сверь status после публикации результата.'))
        # Host/Windows Forge tasks can be polled but cannot own a linked card.
        if not (guarded and tool == "coding_agent" and receipts.worker_result_rendered(out)
                and work.ROOT.fullmatch(tid) and work.task(base, tid).get("linked_work")):
            return out
        # The worker may have finished inside render(). Bind these exact bytes
        # or refuse them locally. Never render a second time or rebind a prior result.
        completed = receipts.completed_worker_poll(base, tid, uid, fact)
        if not completed and work_exit.enabled():
            return '[work] Нет подтверждённого результата исполнителя. Сверь status и состояние остановки.'
        work._check(completed, "unconfirmed worker result during linked poll")
        fact, matches = completed
    preview = not matches(out)
    if preview and not (guarded and matches(out, preview=True)):
        if guarded and work.ROOT.fullmatch(fact["root"]) and work.task(base, fact["root"]).get("linked_work") and (
                tool != "coding_agent" or fact["kind"] == "worker"):
            if work_exit.enabled():
                return '[work] Редакция изменилась во время чтения. Сверь status.'
            raise work.Conflict("linked poll changed during rendering")
        return out
    try:
        row = _row(base, fact["root"], ctx)
        if not row:
            return out
        marker, text = ("", out) if preview else poll_response(origin, fact, out)
        # A short answer can fit in a preview that omits its trace. It changes
        # the reader's decision, never the evidence used to certify completion.
        answer = preview and work_exit.enabled() and 'result' in json.loads(out.partition('\n--- worker log ---\n')[0])
        inline = dict(origin=origin, marker=marker, response_sha256=work.digest(text))
        if linked:
            inline["return_root"] = linked[1]
            if preview:
                inline["preview_only"] = True
        if work_exit.enabled() and (not linked or linked[1] != fact['root']):
            import agent
            if (work.last_decision(row) or {}).get('condition') == 'manual':
                # A read of an already presented version belongs to the reader's
                # journal. It must not revise the paused task, even for a poll.
                try:
                    repeat = not preview and work_return.manual_repeat(base, row, agent._runs(), fact, out)
                except (work.Conflict, run_manager.RunError, OSError):
                    return '[work] Не удалось сверить прежнее чтение. Пауза сохранена.'
                if not repeat:
                    return '[work] Ручная пауза. Новое чтение требует явного resume в личном окне.'
                execution['_linked_poll'] = dict(root=fact['root'], key=fact['key'], reread=inline)
                return text
            if hold := _read_hold(execution, linked, row, fact, origin, preview=preview):
                return hold
            if preview and not linked:
                if answer:
                    if work.barrier.withhold_poll(row, fact, inline):
                        return '[work] Первый показ сохранён за комплектом.'
                    _bind_read(base, ctx, origin, fact, row['results'].get(fact['key'], dict(fact=fact)), preview=True)
                return out
        item = work.observe(base, fact, inline=inline)
        if item is None:
            return "[work] Предыдущий возврат ещё закрывается. Дождись его завершения и проверь результат снова."
        if inline not in item.get("polls", ()) and item.get("barrier_id"):
            return ("[work] Этот результат входит в общий комплект. "
                    "Первый показ сохранён за комплектом. Состояние доступно в my_agenda.")
        if linked:
            work._check(inline in item["polls"], "linked poll not recorded")
            execution["_linked_poll"] = dict(root=fact["root"], key=fact["key"])
        if not preview or answer:
            _bind_read(base, ctx, origin, fact, item, preview=preview)
        return text
    except work.Conflict:
        if guarded:
            raise
        return out


def _bind_read(base, ctx, origin, fact, item, page=None, *, preview=False):
    import work_exit
    if not work_exit.enabled():
        return
    import agent
    import work_return
    row = work.read(base, fact['root'])
    manager = agent._runs()
    if page is not None:
        manager.append_event_once(ctx.run_id, 'work_exit_page', 'page:' + origin['call_key'],
                                  origin=origin, result_key=fact['key'], subject=fact['root'])
    if preview:
        manager.append_event_once(ctx.run_id, 'work_exit_answer', 'answer:' + origin['call_key'],
                                  origin=origin, result_key=fact['key'], subject=fact['root'])
    if work_return.needs_decision(manager, item, origin, row, page, preview=preview):
        work_exit.bind(manager, ctx, origin['call_key'], fact['root'], kind='poll', revision=row['revision'])


def result_page(base, execution, ctx, tid, uid, text):
    """Direct, pinned result pages affect exit only, never evidence for finish."""
    if not execution or not isinstance(text, str):
        return text
    args = execution.get('args') or {}
    try:
        origin = work._identity(execution, ctx, 'coding_agent', args)
        page = json.loads(text)
    except (work.Conflict, json.JSONDecodeError):
        return nested_hold(base, ctx, tid) or text
    if (not isinstance(page, dict) or not page.get('text') or args.get('kind') != 'result'
            or args.get('action') != 'payload' or args.get('task_id') != tid or args.get('agent_id') != uid):
        return text
    fact = receipts.recover(base, tid, uid)
    if not fact.get('verified'):
        if (fact.get('reason') != 'nested_unit' and work.ROOT.fullmatch(tid)
                and work.task(base, tid).get('linked_work')):
            return '[work] Нет подтверждённого результата. Сверь status.'
        return nested_hold(base, ctx, tid) or text
    if fact.get('kind') != 'worker' or not _row(base, fact['root'], ctx):
        return text
    if page.get('sha256') != fact['result_sha']:
        return '[work] Редакция изменилась. Сверь poll и открой страницу заново.'
    # A Forge page can exceed the host's inline budget. Return a real cursor
    # instead of letting ResultRef silently remove the middle of the page.
    import context_policy
    budget = context_policy.inline_chars()
    while len(text) > budget and len(page['text']) > 1:
        page['text'] = page['text'][:len(page['text']) // 2]
        page['next_offset'] = page['offset'] + len(page['text'])
        text = json.dumps(page, ensure_ascii=False)
    row = work.read(base, fact['root'])
    if (work.last_decision(row) or {}).get('condition') == 'manual':
        return '[work] Ручная пауза. Для постраничного чтения сначала явно возобнови дело (resume).'
    item = row['results'].get(fact['key'], dict(fact=fact, polls=[]))
    import work_return
    linked = work_return._LINKED_GOAL.fullmatch(ctx.goal or '')
    if hold := _read_hold(execution, linked, row, fact, origin, page=page):
        return hold
    _bind_read(base, ctx, origin, fact, item, page)
    return text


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
    "remind_self(kind=linked_window, target=точный code-…, when, goal) в исходном ходе или личном окне. "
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
    if 'automatic_return' in fields:
        extra += ('automatic_return',)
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
                        "их без смены решения. Вложенный poll — диагностика, не ключ для finish. Если прежний "
                        "возврат прервался на таком poll, сначала проверь журнал. Только при доказанном отказе "
                        "сверь сам вызов через reconcile_run, отдельно закрой прерванный ход, затем work.reconcile "
                        "в личном окне. Через linked_window прочти сохранённый результат прямого исполнителя; "
                        "не повторяй спорную операцию. При конфликте укажи в results действующий ключ каждого "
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
    import work_exit
    if work_exit.enabled():
        fields = props['work']['properties']
        fields['automatic_return'] = dict(type='boolean', description=(
            'Только defer: false для явной ручной паузы, без resume_on/resume_barrier, results=[]. '
            'Обещанный отчёт остаётся. Иначе оставь null.'))
        fields['next_move']['description'] = 'Следующий шаг или вопрос, к которому хочешь вернуться.'
        fields['resume_on']['description'] = 'Только defer до события: точный target открытого ожидания.'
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
