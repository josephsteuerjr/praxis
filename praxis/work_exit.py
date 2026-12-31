"""Voluntary exit from an addressed turn. No timer, delivery or automatic choice.

A run owns the question, TASK.md owns the answer. Never infer either from the
model's prose, the contents of a note, or cards merely listed in the agenda.
"""
from __future__ import annotations

import os
import re

import work_cases as cases
import work_lifecycle as work
import work_store as store

WARNING = 'Без автоматического возврата ты можешь больше никогда об этом не вспомнить.'
CASE = ('work(action=show, work_id) — прочитать. Через work с этим work_id и текущей revision: '
        'action=revise, wait_for=ready, next_move — продолжить; action=defer, wait_for=time, when с зоной '
        'или wait_for=message/document/forge/all — отложить; action=finish, evidence и обещанный report_text '
        '— закончить. Для ручной паузы: defer, wait_for=manual, reason. cancel требует reason. '
        'Отзыв неотправленного промежуточного уведомления через cancel сохраняет ожидание и долг итога. '
        'Для возобновления: revise, wait_for=ready, next_move.')
FORGE = ('Напрямую coding_session(action=status, task_id), затем action=work, work={action, revision, reason, …}. '
         'Для continue укажи next_move и назначь remind_self(kind=linked_window, target=task_id, when, goal) '
         'или свяжи нового исполнителя через after_forge_task и after_forge_agent. Для defer укажи next_move '
         'и resume_on или resume_barrier. Для паузы до явного resume: defer, automatic_return=false, '
         'reason, next_move, results=[]. Обещанный отчёт остаётся. Не расходуй в results ключи для будущего finish. '
         'Если нужен внешний шаг — block с blocked_by и next_move. '
         'finish требует results и checks; drop — отказ. При обещании после finish/block/drop отдельно report.')
EVENT = ('Для отдельной задачи Forge без связанного дела: work(action=accept, slot=указанный ID, '
         'goal, next_move, wait_for=ready или time с when). В личном окне personal=true; для поручения '
         'в личке выбери report_required. Для осознанной паузы без возврата — manual с reason. '
         'Для завершения затем finish с evidence по полученному work_id. Если окно уже закреплено '
         'за другим work_id, выбери при accept условие возврата и заверши новое дело в его окне.')


class MissingDecision(ValueError):
    """End only the attempt, without replaying its last model answer."""


def enabled():
    return cases.enabled() and os.getenv('PRAXIS_WORK_EXIT') == 'decision-v1'


def _conversation(ctx):
    return (getattr(ctx, 'kind', '') == 'chat_turn' and ctx.origin_chat_id
            and ctx.origin_message_ids and ctx.principal_id != 'praxis:self')


def after_reply(ctx):
    """A second chance before end_turn, never a claim about what the reply meant."""
    if not enabled() or not _conversation(ctx):
        return ''
    return ('[ПРОВЕРКА ПЕРЕД ВЫХОДОМ] Обещала продолжить после хода? Проверь ID и условие '
            'возврата каждого дела. Если упустила новое обычное дело — work(action=accept) '
            'сейчас, проверь квитанцию. Для связанного Forge проверь его собственный возврат. '
            'Если не берёшь продолжение — прямо поправь обещание. '
            'Не дублируй дело или ответ. note не разбудит.\n')


def guide(ctx=None):
    if not enabled():
        return ''
    intro = ''
    if _conversation(ctx):
        report = ('Здесь явно выбери report_required=true, если обещаешь итог в эту личку, иначе false.'
                  if cases.report_dm(ctx) else
                  'Для обычного work здесь report_required=false: возврат без автоотчёта. Если нужен ответ, '
                  'запиши кому и куда в next_move и отдельно проверь доставку.')
        intro = ('\n\n## ДО ОБЕЩАНИЯ — ЗАРЕГИСТРИРУЙ ДЕЛО\n'
                 'Если берёшься продолжить после хода (даже «сверю и организую проверку»), '
                 'для нового дела можно сразу reply(text, commitment={goal, next_move, report_required}). '
                 'Сначала запишется дело с возвратом после хода, затем уйдёт ответ. Если отправка не удалась, '
                 'дело остаётся: проверь квитанцию, не создавай второе. Или сначала вызови отдельно '
                 'work(action=accept, goal, next_move, wait_for=ready), потом обычный reply. '
                 'Для срока — wait_for=time и when с зоной. ' + report + ' '
                 'Для отдельного work дождись ok=true, проверь id, статус и условие возврата. '
                 'Уже есть дело? Сверь его, не создавай второе. '
                 + ('Для нового связанного Forge вместо work вызови напрямую coding_session(action=start, '
                    'work.action=accept), проверь work.root_id. Для обещанного отчёта назначь возврат '
                    'уже здесь (например linked_window на work.root_id), затем reply(text, linked_task_id=work.root_id) '
                    'проверит долг и возврат без второго дела. '
                    if work.enabled() else '') +
                 'Вызывай reply и end_turn разными шагами, дождись квитанции. '
                 'Обычный reply и end_turn(note=…) не назначают возврат. '
                 'Если work недоступен, не обещай возврат без механизма. '
                 'Просто разговор, запрос статуса или всё сделанное сейчас не требуют карточки.')
    return (intro + '\n\n## Решение по делу\nДля обычного поручения work(action=accept, goal, next_move); '
            'slot различает несколько поручений. ' + CASE + '\n'
            + (FORGE + '\n' if work.enabled() else '')
            + 'В next_move достаточно вопроса на потом, план исправления не нужен. Обычный wake не открывает карточку. '
            + 'Заметка, обычный ответ и завершение хода не меняют судьбу дела. Не закрывай ход до принятой квитанции. '
            'При завершении или ручной паузе: ' + WARNING)


def bind(manager, ctx, key, root, *, kind='linked', revision=0):
    """Bind machine IDs only. A replay of this operation has the same subject."""
    pattern = re.compile(r'[hw]?code-[a-f0-9]{8}') if kind == 'event' else work.ROOT
    if enabled() and isinstance(root, str) and pattern.fullmatch(root):
        manager.append_event_once(ctx.run_id, 'work_exit_subject', 'exit:' + work.digest([kind, key, root]),
                                  subject=root, source=kind, observed_revision=revision)


def _manual(notes, key, owed):
    if notes is not None:
        debt = ' Обещанный отчёт остаётся.' if owed else ''
        notes.append(f'{key}: ручная пауза до явного возобновления.{debt}')


def _case(base, ctx, wid, *, slot=None, notes=None):
    row = store.card(wid, base=base, include_body=False)
    if not cases._valid(row, wid):
        if slot and not row:
            return f'{slot}: нет решения. ' + EVENT
        return f'{wid}: не могу подтвердить карточку.'
    c = row['continuity']
    if slot:
        if c['slot'] != slot or c['source']['run_id'] != ctx.run_id or (not ctx.origin_message_ids and not c['personal']):
            return f'{slot}: нет привязанного решения.'
    elif c.get('decided_by') != ctx.run_id or c.get('claim'):
        return f'{wid} revision={row["revision"]}, отчёт={c["report_required"]}. ' + CASE
    if row['status'] in ('done', 'cancelled', 'verifying'):
        return ''
    if row['status'] in ('ready', 'waiting') and (c['wait_for'] != 'manual' or c['reason'].strip()):
        if c['wait_for'] == 'manual':
            _manual(notes, wid, c['report_required'])
        return ''
    return f'{wid} revision={row["revision"]}: проверь условие возврата.'


def viable_wait(base, wait, *, pause=True):
    # A worker can already be stopped before the event pump sees its result.
    # A verified assignment alone cannot wake us on a silent publication.
    import work_receipts
    target = work_receipts.lookup(base, wait['task_id'], wait['agent_id'])
    if not target['verified'] or not work_receipts.matches_target(wait, target):
        return False
    result = work_receipts.recover(base, wait['task_id'], wait['agent_id'])
    if target['kind'] == 'verify' and result.get('reason') == 'missing_report':
        result = work_receipts.verify_exit(base, wait['task_id'], wait['agent_id'], before_binding=True)
    if not result.get('verified'):
        # A stopped critic can invalidate the route before the aggregate is ready.
        return ((target['kind'] == 'review' or result.get('reason') == 'missing_result')
                and work_receipts.pending_can_wake(base, target, pause=pause))
    outcome = work_receipts.Outcome.read(result)
    return (work_receipts.matches_target(wait, result) and not result.get('quiet')
            and (outcome.can_release_pause if pause else outcome.can_finish_wait))


def _route(base, row, *, strict_schedule=False, recheck=False):
    import agent
    import tasks
    import work_return
    control = base / 'memory/.forge/tasks' / row['root_id'] / 'control.json'
    if (not work_return._switches_open(base, control) or row.get('reconciliation')
            or work._verified(work.task(base, row['root_id']))['seal'] != row['start_seal']
            or row['author_phase'] != 'active' or not agent.linked_report_available()):
        return False
    reserved = set(work.claim_keys(row.get('claim')))
    if any(w.get('verified') and w.get('root') == row['root_id'] and not w.get('barrier_id')
           and viable_wait(base, w, pause=False) for w in row['waits'].values()):
        return True
    group = work.barrier.view(row, base)
    if (group and group['missing'] and group['state'] in ('pending', 'cancelled')
            and not group['held_quiet'] and not group['ready_revision']
            and all(viable_wait(base, row['waits'][t], pause=False) for t in group['missing'])):
        return True
    if work.barrier.page(row, [k for k, item in row['results'].items() if k not in reserved
                              and work.eligible(item) and not item.get('polls')]):
        return True
    return any(t.get('kind') == 'linked_window' and t.get('target') == row['root_id']
               and not t.get('claim') and t.get('author') == 'praxis' and not t.get('recur')
               and t.get('linked', {}).get('seal') == row['start_seal']
               and t['goal'].startswith('linked-window:' + row['root_id'] + ' ')
               for t in tasks.list_open(strict=strict_schedule, missing_ok=not recheck))


def _linked(base, ctx, root, *, source=False, follow=False, poll=0, notes=None):
    import work_reporting
    row = work.read(base, root)
    if not row or not work.admit(row, ctx):
        return f'{root}: проверь доступность связанного дела.'
    last = work.last_decision(row) or {}
    report = row.get('report') or {}
    state = work_reporting.state(row)
    prefix = f'{root} revision={row["revision"]}, отчёт={state or "—"}. '
    if last.get('unverified') or row.get('reconciliation'):
        return prefix + 'Нужна сверка, не повторяй действия вслепую.'
    if report.get('decision_revision') and work_reporting.pending(row):
        if state in ('unknown', 'queued'):
            if (follow and not poll and state == 'unknown' and last.get('revision') == report['decision_revision']
                    and ctx.run_id not in (report['delivery']['run_id'], row['history'][last['revision'] - 1]['origin']['run_id'])):
                if notes is not None:
                    notes.append(prefix + 'Доставка не подтверждена. Не отправляй повторно. '
                                 'Можно закрыть окно проверки: долг останется до квитанции.')
                return ''
            cause = ('Конфликт записи отправки.' if report['delivery'].get('error') == 'outbox_conflict'
                     else 'Доставка не подтверждена.')
            return (prefix + f"Решение {last['action']} принято. {cause} Не повторяй решение или отправку. "
                    f"Для сверки — report с revision={report['decision_revision']}: только чтение квитанции.")
        return prefix + f'Сначала report с revision={report["decision_revision"]}.'
    if last:
        entry = row['history'][last['revision'] - 1]
        mine = entry['origin']['run_id'] == ctx.run_id
        if mine and last['action'] in ('defer', 'block') and poll >= last['revision']:
            return prefix + 'После решения открыты новые данные. Сверь status и возобнови дело при необходимости.'
        if mine and last.get('condition') == 'manual':
            _manual(notes, root, work_reporting.pending(row))
            if notes is not None:
                import tasks
                for alarm in tasks.list_open():
                    if (alarm.get('kind') == 'linked_window' and alarm.get('target') == root
                            and not alarm.get('claim') and alarm.get('linked', {}).get('seal') == row['start_seal']):
                        notes.append(f"{root}: окно #{alarm['id']} не отменено. Оно может открыться после resume.")
            return ''
        if mine and last['action'] == 'defer' and last.get('condition') not in ('pending', 'met'):
            return prefix + 'Пауза без действующего условия. Сверь status и возобнови явно.'
        if mine and last['action'] in ('finish', 'drop', 'block', 'defer'):
            return ''
        if follow and row['author_phase'] in work.CLOSED | work.PAUSED and state in ('accepted', 'refused'):
            # The sender can finish, as can a later alarm whose sole obligation
            # was resolved by a late receipt. Never confer the right to send.
            if work_reporting.report_intent(row, last['revision'])['origin']['run_id'] == ctx.run_id:
                return ''
            if state == 'accepted' and report['decision_revision'] == last['revision'] and not poll:
                import agent
                saved = agent._TELETHON['linked_report'](row, None, False)
                receipt = work_reporting.check_entry(row, saved)
                if receipt and receipt == report['delivery']['receipt']:
                    return ''
        if mine and last['action'] == 'continue':
            claim = row.get('claim') or {}
            if poll >= last['revision'] or any(s['revision'] > last['revision'] for s in claim.get('supplements', ())):
                return prefix + 'После решения пришли новые результаты или открыты новые части отчёта. Сверь status и реши заново.'
            if _route(base, row):
                return ''
            return prefix + 'Шаг записан, но возврат не назначен. ' + FORGE
    elif source and not poll and row['source_run'] == ctx.run_id and _route(base, row):
        return ''  # explicit accept + next_move + a separately armed return
    return prefix + FORGE


def legacy(ctx):
    return (enabled() and getattr(ctx, 'kind', None) == 'task_window'
            and bool(ctx.work_id and ctx.work_alarm_id))


def pending(base, ctx, manager, *, deciding=False, except_id=None, notes=None):
    """Re-read just this run and its exact cards, including after a restart."""
    if not enabled() or getattr(ctx, 'kind', '') not in ('chat_turn', 'task_window', 'wake', 'coding_window'):
        return ''
    from work_return import _LINKED_GOAL
    problems = []
    wid = ctx.work_id
    if wid and wid != except_id and wid.startswith('case-') and not ctx.work_alarm_id:
        problems.append(_case(base, ctx, wid, notes=notes))
    if legacy(ctx) and not deciding:
        row = store.card(wid, base=base, include_body=False) or {}
        import work_loop
        status = row.get('status')
        if (row.get('decision_run') != ctx.run_id or status not in ('waiting', 'blocked', 'done')
                or (status == 'waiting' and (work_loop.taken(ctx.run_id) or {}).get('action') != 'wait')):
            problems.append(f'{wid}: task_control(action=done, evidence=…), wait с wake_on '
                            'или blocked с blocker. Без решения это дело останется открытым.')
    subjects = {}
    polls = {}
    reports = set()
    if ctx.kind == 'task_window' and ctx.principal_id == 'praxis:self':
        match = _LINKED_GOAL.fullmatch(ctx.goal or '')
        if match:
            subjects[match[1]] = 'linked'
    for e in manager.iter_events(ctx.run_id, strict=True):
        if e['kind'] == 'work_exit_subject':
            subjects.setdefault(e['subject'], e['source'])
            if e['source'] == 'poll':
                polls[e['subject']] = e['observed_revision']
        elif e['kind'] == 'tool_started' and e.get('tool') == 'coding_session':
            import work_reporting
            req = work_reporting.request(e['tool'], e.get('args') or {}, e['call_id'])
            if req and isinstance(root := req['args'].get('task_id'), str) and work.ROOT.fullmatch(root):
                reports.add(root)
    # A later private window can be the first sender, without owning finish.
    # Use the durable intent, not a report call alone: a reader is not the sender.
    for root in reports - subjects.keys():
        row = work.read(base, root)
        delivery = ((row or {}).get('report') or {}).get('delivery') or {}
        if delivery.get('run_id') == ctx.run_id and delivery['state'] in ('queued', 'unknown'):
            subjects[root] = 'sender'
    for root, kind in subjects.items():
        if root == except_id:
            continue
        if kind == 'event':
            wid = cases.case_id(ctx, root)
            problems.append(_case(base, ctx, wid, slot=root, notes=notes))
        else:
            problems.append(_linked(base, ctx, root, source=kind == 'accept', follow=kind in ('alarm', 'sender'),
                                    poll=polls.get(root, 0), notes=notes))
    if any(problems):
        import tasks
        for t in tasks.list_open():
            if (t.get('creator_run') == ctx.run_id and t.get('kind') in ('wake', 'window')
                    and not any(t.get(k) for k in ('work_id', 'linked', 'after_forge', 'claim'))):
                problems.append(f"Обычный будильник #{t['id']} [{t['kind']}] поставлен в этом ходе. "
                                'Он не открывает связанное окно дела. Для возврата к Forge нужен linked_window.')
    return '\n'.join(filter(None, problems))


def before_seal(base, ctx, manager, key):
    """Don't strand another subject behind close-only/report-only permissions."""
    if enabled() and (other := pending(base, ctx, manager, except_id=key)):
        raise work.Conflict('Сначала реши другие дела этого хода. Для другого Forge можно записать '
                            'continue с linked_window, не закрывая доступ к действиям. ' + other)


def footer(base, ctx, manager, tools):
    if not enabled() or not tools or ctx is None:
        return ''
    from tool_offerings import local_function_names
    names = local_function_names(tools)
    if not names.intersection({'work', 'end_turn', 'task_control', 'coding_session', 'call'}):
        return ''
    notes = []
    issue = pending(base, ctx, manager, notes=notes)
    if not issue and not notes and ctx.kind not in ('task_window', 'coding_window'):
        return ''
    if issue:
        text = issue + '\n' + WARNING
        if 'coding_session' not in names and work.enabled():
            text += ' В этом запросе нет прямой coding_session; обёртка не подтвердит решение.'
        if 'remind_self' not in names and work.enabled():
            text += ' В этом запросе нет прямой remind_self для связанного возврата. Сверь профиль.'
        if 'work' not in names and 'call' in names:
            text += ' Для work доступен describe и вызов через call.'
    else:
        text = 'Если берёшь дело дальше, свяжи возврат. При завершении или ручной паузе: ' + WARNING
    if notes:
        text = '\n'.join(notes + [text])
    if legacy(ctx):
        return '[Перед выходом] ' + text + ' Здесь task_control сам закрывает ход.'
    if 'end_turn' in names:
        text += ' Для выхода — отдельный end_turn(outcome=done).'
    elif (ctx.goal or '').startswith('forge-event: code-'):
        text += ' После принятия решения закрой этот ход отдельным текстом.'
    elif 'task_control' in names:
        text += ' Для выхода — task_control(action=done, evidence=…).'
    return '[Перед выходом] ' + text


def refused(base, ctx, manager, *, deciding=False):
    if not (issue := pending(base, ctx, manager, deciding=deciding)):
        return ''
    return 'Ход не закрыт. ' + issue + '\n' + WARNING


def feedback(base, ctx, manager, response, *, pointers=False):
    """Only failed exit attempts spend this allowance. Never requeue a wake."""
    import work_loop
    calls = [b for b in response.blocks if b['type'] in ('tool_use', 'tool_use_fragment')]
    deciding = False
    if calls:
        if len(calls) != 1 or calls[0]['type'] != 'tool_use' or not calls[0].get('id'):
            return None
        name, args = calls[0].get('name'), calls[0].get('input')
        if pointers and name == 'call' and isinstance(args, dict):
            import tool_offerings
            name = tool_offerings.pointer_target(args)
            if name == 'task_control':
                try:
                    args = tool_offerings.parse_call_args(args.get('args_json'))
                except (ValueError, RecursionError):
                    args = {}
        if name not in ('end_turn', 'task_control'):
            return None
        deciding = name == 'task_control'
        if deciding and legacy(ctx):
            args = args if isinstance(args, dict) else {}
            field = {'done': 'evidence', 'wait': 'wake_on', 'blocked': 'blocker'}.get(
                str(args.get('action') or '').strip().lower())
            deciding = bool(field and str(args.get(field) or '').strip())
    if not (note := refused(base, ctx, manager, deciding=deciding)):
        return None
    journal = list(manager.iter_events(ctx.run_id, strict=True))
    count = sum(e['kind'] == 'work_exit_refused' for e in journal)
    output = next(e for e in reversed(journal) if e['kind'] == 'model_output')
    manager.append_event(ctx.run_id, 'work_exit_refused', attempt=count + 1, missing=note,
                         refused_model=output['call_id'], exhausted=count >= work_loop.budget())
    if count >= work_loop.budget():
        raise MissingDecision('work decision missing after closing corrections; inspect work_exit_refused')
    if calls:
        return [dict(type='tool_result', tool_use_id=calls[0]['id'], is_error=True, content=note)]
    return [dict(type='text', text=note)]


def exhausted(journal):
    """A later private decision may use the proven presentation, not an arbitrary failure."""
    final = next((e for e in reversed(journal) if e['kind'] == 'status_changed'), {})
    if final.get('to_status') != 'failed' or not (final.get('details') or {}).get('decision_exhausted'):
        return False
    before = journal[:final['seq'] - 1]
    if not before or before[-1]['kind'] != 'work_exit_refused' or not before[-1].get('exhausted'):
        return False
    output = next((e for e in reversed(before) if e['kind'] == 'model_output'), {})
    return (bool(output) and output['call_id'] == before[-1]['refused_model'] and
            all(e['kind'] == 'model_completed' and e.get('call_id') == output['call_id']
                for e in before[output['seq']:-1]))
