"""Offline operator control for a delivered turn stuck on a nested Forge list.

Stop *all* writers first (runner, controls and Forge); retain a private backup.
Run `python -m run_read_recovery --base PATH --run RID --call HAND --root ROOT
--result KEY` in the same environment as the runner. Inspect the dry-run receipt,
then repeat with `--apply SHA256 --actor operator:NAME --writers-stopped`.
The flag attests the operational precondition; file locks alone cannot prove it.
A changed cursor (including an idle tick) requires a fresh inspection. If the
process died after a complete append, replay the WAL normally before inspecting;
there is no intermediate pause. A torn last row remains in_doubt and strict inspection
refuses. Retain the tail and inspect it offline; do not retry an uncertain append.

No hook or automatic invocation. The ordinary pump still owns presentation. This
never runs a tool, signs off the work, calls a model or retries a delivery.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re

import run_manager as runs
import telegram_outbox
import telegram_topics
import work_lifecycle as work
import work_receipts
import work_return


class Refused(ValueError):
    """Fixed diagnostics only: never print a private run or message."""


def _check(ok, reason):
    if not ok:
        raise Refused(reason)


def _one(rows, kind, **fields):
    found = [e for e in rows if e['kind'] == kind and all(e.get(k) == v for k, v in fields.items())]
    _check(len(found) == 1, 'missing or ambiguous ' + kind)
    return found[0]


def _body(path, row, name):
    ref = row['result']
    _check(row.get('name') == name and ref['schema'] == runs.RESULT_SCHEMA and ref['run_id'] == path.name
           and (row['kind'] != 'tool_result' or ref.get('call_id') == row['call_id'])
           and re.fullmatch(r'result-[0-9]{4,12}', ref['result_id'])
           and ref['path'] == f"results/{ref['result_id'][7:]}-{name}.log", 'wrong result reference: ' + name)
    raw = runs.read_evidence_bytes(path / ref['path'])
    _check(type(ref['size']) is int and ref['size'] == len(raw)
           and hashlib.sha256(raw).hexdigest() == ref['sha256'], 'changed result: ' + name)
    return raw


def _completed(path, rows, start, name):
    call = start['call_id']
    results = [e for e in rows if e.get('call_id') == call and e['kind'] in runs.TOOL_OUTCOME_KINDS]
    _check(start['tool'] == name and len(results) == 1 and results[0]['kind'] == 'tool_result'
           and start['seq'] < results[0]['seq'], 'incomplete tool history: ' + name)
    _body(path, results[0], name)
    return results[0]['seq']


def _read(path, rows, call):
    # Absence of the display trace does NOT prove non-entry. Only this exact
    # dispatch maps to forge.list_tasks(), an enumeration of existing manifests.
    child = [e for e in rows if e.get('call_id') == call]
    _check(re.fullmatch(r'hand-[0-9a-f]{64}', call) and [e['kind'] for e in child]
           == ['hand_requested', 'tool_started'], 'not a lone unresolved nested hand')
    request, start = child
    _check(request['tool'] == start['tool'] == 'coding_session' and start['args'] == {'action': 'list'}
           and start['side_effect'] is True and start['idempotent'] is False and not start.get('idempotency_key')
           and request['receipt_key'] == 'hand-request:' + call
           and request['intent_sha256'] == hashlib.sha256(json.dumps(
               start['args'], sort_keys=True, ensure_ascii=False).encode()).hexdigest(), 'not an exact list intent')
    parent = _one(rows, 'tool_started', call_id=request['parent_call_id'])
    closed = _completed(path, rows, parent, 'python')
    _check(parent['seq'] < request['seq'] < start['seq'] < closed, 'invalid parent interval')
    return start, closed


def _authored(path, rows, origin, tool):
    call = origin['call_id']
    start = _one(rows, 'tool_started', call_id=call)
    dispatch = _one(rows, 'tool_dispatch', call_id=call)
    request = dispatch['model_request']
    end = _completed(path, rows, start, tool)
    _check(origin['run_id'] == path.name and origin['tool'] == dispatch['tool'] == request['tool'] == tool
           and origin['call_key'] == work.digest([path.name, call]) and start['seq'] < dispatch['seq'] < end
           and work.digest(request) == origin['request_sha256']
           and work.matches_dispatch(tool, request['args'], start['args']), 'unbound linked action: ' + tool)
    return start, end


def _linked(base, path, rows, ctx, root, key):
    task_path = base / 'memory/.forge/tasks' / root
    task = runs._read_json_strict(task_path / 'task.json')
    proof = work._verified(task)
    card_bytes = runs.read_evidence_bytes(work._location(base, root) / 'TASK.md')
    card = work.validate(work.work_store._parse(card_bytes.decode())[0], root)
    address = proof['address']
    _check(proof['root_id'] == root and proof['seal'] == card['start_seal']
           and proof['durable_source'] is card['durable_source'] is True and card['source_run'] == path.name
           and card['address'] == address and address['channel'] == 'telegram'
           and ctx['scope'] == address['scope'] == 'owner' and ctx['origin_chat_id'] == address['chat']
           and ctx['delivery_chat_id'] == address['delivery_chat'] == address['chat']
           and ctx['origin_message_ids'] == address['messages']
           and ctx['principal_id'] == task['run_context']['principal_id'], 'changed source or address')
    _check(card['phase'] == card['delivery_state'] == 'ready' and not card['claim']
           and not card.get('reconciliation') and not card.get('report') and not card['waits']
           and list(card['results']) == [key] and [e['action'] for e in card['history']] == ['accept', 'wait', 'result'],
           'not a single ready result')
    accept, wait, arrival = card['history']
    item = card['results'][key]
    fact = item['fact']
    _check(accept['origin'] == proof['origin'] and work._authored(card, wait, 'remind_self')
           and wait['target'] == fact['target'] and arrival['result'] == key == fact['key']
           and work.eligible(item) and not item['quiet'] and not item['paused'] and not item['polls']
           and fact['kind'] == 'worker' and fact['root'] == fact['task_id'] == root
           and fact['forge_status'] == 'done' and fact['verified'] is True, 'not the awaited worker')
    session, end = _authored(path, rows, accept['origin'], 'coding_session')
    reminder, wait_end = _authored(path, rows, wait['origin'], 'remind_self')
    _check(session['args']['action'] == 'start' and session['args']['work']['action'] == 'accept'
           and reminder['args']['after_forge_task'] == root and reminder['args']['after_forge_agent'] == fact['unit_id']
           and end < reminder['seq'], 'different wait')
    fresh = work_receipts.recover(base, root, fact['unit_id'])
    _check(fresh['verified'] and fresh['terminal'] and not fresh['quiet'] and work_receipts.matches_target(fact, fresh)
           and all(fresh.get(k) == fact.get(k) for k in ('root', 'kind', 'key', 'target', 'revision', 'generation',
                                                         'result_sha', 'status', 'forge_status', 'agent_id', 'unit_id'))
           and work_receipts._writer_free(task_path / 'agents' / fact['unit_id']), 'worker changed or active')
    return wait_end, dict(start_seal=proof['seal'], card_sha256=hashlib.sha256(card_bytes).hexdigest(),
                          task_sha256=work.digest(task), worker_sha256=fresh['result_sha'])


def _outbox(base, entry, mid):
    # Do not open a live TelegramOutbox: even get() can repair the journal.
    eid = telegram_outbox._entry_id(entry['key'])
    raw = runs.read_evidence_bytes(base / 'memory/.state/telegram_outbox/entries' / (eid + '.jsonl'))
    history = [runs._strict_json_loads(line) for line in raw.split(b'\n')[:-1]]
    _check(raw.endswith(b'\n') and [e['kind'] for e in history] == ['intent', 'attempt', 'accepted'],
           'not a single accepted outbox attempt')
    for row in history:
        telegram_outbox.TelegramOutbox._validate_event(row, eid)
    data = history[0]['data']
    text = data['payload']['text']
    _check(all(data[k] == entry[k] for k in ('key', 'kind', 'random_id'))
           and all(data['intent'][k] == entry[k] for k in ('purpose', 'call_id', 'run_id'))
           and data['delivery'] == {k: entry[k] for k in ('peer_id', 'topic_id', 'reply_to')}
           and text and entry['payload'] == dict(text=text, sha256=hashlib.sha256(text.encode()).hexdigest())
           and work.digest(history[1]['data']) == work.digest({'attempt': 1})
           and work.digest(history[2]['data']) == work.digest(dict(message_id=mid, random_id=entry['random_id'])),
           'outbox acceptance changed')
    return hashlib.sha256(raw).hexdigest()


def _delivery(base, path, rows, ctx, after):
    reply = _one(rows, 'tool_started', tool='reply')
    cid = reply['call_id']
    key = f'telegram-outbox:{path.name}:tool:{cid}'
    intent, projection = _one(rows, 'direct_outbox_intent'), _one(rows, 'direct_outbox_projection')
    prepared = runs._strict_json_loads(_body(path, intent, 'telegram-outbox-intent'))
    accepted = runs._strict_json_loads(_body(path, projection, 'telegram-outbox-projection'))
    entry = prepared['entry']
    mid = accepted['message_id']
    route = telegram_topics.route_from_conversation_id(ctx['delivery_chat_id'])
    _check(after < reply['seq'] < intent['seq'] < projection['seq'] < _completed(path, rows, reply, 'reply')
           and reply['idempotency_key'] == entry['key'] == accepted['key'] == key
           and cid == intent['call_id'] == projection['call_id'] == entry['call_id']
           and prepared['schema'] == 'praxis.direct-outbox-intent.v1'
           and accepted['schema'] == 'praxis.direct-outbox-projection.v1'
           and entry['run_id'] == path.name and entry['purpose'] == 'tool:reply' and entry['tool'] == 'reply'
           and entry['kind'] == 'text' and str(entry['peer_id']) == route.peer_id and entry['topic_id'] == route.topic_id
           and entry['random_id'] == telegram_outbox.stable_random_id(key) and type(mid) is int and mid > 0
           and prepared['origin'] == {k: ctx[k] for k in ('principal_id', 'scope', 'origin_chat_id',
                                                          'origin_message_ids', 'delivery_chat_id')}, 'unbound reply')
    end = _one(rows, 'tool_started', tool='end_turn')
    delivery = _one(rows, 'tool_started', tool='telegram.deliver')
    result = _one(rows, 'tool_result', call_id=delivery['call_id'])
    skip = _one(rows, 'delivery_skipped')
    receipt = runs._strict_json_loads(_body(path, result, 'telegram-delivery'))
    _check(projection['seq'] < end['seq'] < _completed(path, rows, end, 'end_turn') < delivery['seq']
           < result['seq'] < skip['seq'] and delivery['call_id'] == 'delivery:' + path.name
           and delivery['idempotency_key'] == 'telegram-delivery:' + path.name
           and delivery['args'] == dict(chat_id=ctx['delivery_chat_id'], text_chars=0, media_count=0)
           and work.digest(receipt) == work.digest(dict(silent=True, message_ids=[], media_count=0, text=''))
           and skip['receipt_key'] == 'delivery-skipped:' + path.name, 'not a closed reply-only delivery')
    return str(mid), skip['seq'], _outbox(base, entry, mid)


def _inspect(manager, path, run_id, call, root, key):
    base = manager.base
    manifest = runs._read_json_strict(path / 'manifest.json')
    ctx = manifest['context']
    _check(ctx['run_id'] == run_id and ctx['kind'] == 'chat_turn' and manifest['status'] == 'in_doubt'
           and not manifest['control'] and not manifest['terminal'] and not manifest.get('resume_stale_guard'),
           'not an uncontrolled in_doubt chat')
    rows = list(manager._iter_events(path, strict=True, strict_json=True))
    _check(rows and rows[0]['kind'] == 'run_created' and type(manifest['event_seq']) is int
           and len(rows) == manifest['event_seq'] and all(e['run_id'] == run_id and type(e['seq']) is int
           and e['seq'] == i and e['schema'] == runs.EVENT_SCHEMA for i, e in enumerate(rows, 1)), 'incomplete WAL')
    ledger = manager._tool_ledger_locked(path)
    _check(list(ledger['outstanding']) == [call] and not ledger['unknown_results'] and not ledger['conflicting_starts']
           and len(ledger['starts']) == sum(e['kind'] == 'tool_started' for e in rows), 'different terminal blockers')
    start, parent_end = _read(path, rows, call)
    wait_end, linked = _linked(base, path, rows, ctx, root, key)
    mid, skipped, outbox = _delivery(base, path, rows, ctx, max(parent_end, wait_end))
    transition = _one(rows, 'status_changed', to_status='in_doubt')
    _check(transition['from_status'] == 'running' and transition['details']['uncertain_call_ids'] == [call]
           and transition['details']['outstanding_call_ids'] == [call] and skipped < transition['seq']
           and all(e == transition or e['kind'] == 'resume_attempt_idle' for e in rows[skipped:]), 'different restart boundary')
    _check(work_return._switches_open(base, base / 'memory/.forge/tasks' / root / 'control.json'), 'external stop')
    try:
        (base / 'memory/.control/run-cancel' / (run_id + '.json')).lstat()
    except FileNotFoundError:
        pass
    else:
        raise Refused('run cancellation marker')
    evidence = dict(schema='praxis.linked-read.v1', run_id=run_id, call_id=call, root=root, key=key,
                    manifest_sha256=hashlib.sha256(runs.read_evidence_bytes(path / 'manifest.json')).hexdigest(),
                    events_sha256=hashlib.sha256(runs.read_evidence_bytes(path / 'events.jsonl')).hexdigest(),
                    outbox_sha256=outbox, **linked)
    return manifest, dict(from_status='in_doubt', to_status='done', control_action='resolve_linked_read',
                          call_id=call, tool='coding_session', outcome='unknown', replay=False,
                          read_start_sha256=work.digest(start), details=dict(message_ids=[mid], media_count=0),
                          reason='delivered by the reply hand; nested list outcome unknown, no replay',
                          evidence=evidence, fingerprint=work.digest(evidence))


def recover(base, run_id, call, root, key, *, apply=None, actor='', writers_stopped=False):
    manager = runs.RunManager(base)
    path = work_return._dir_state(manager, run_id)
    _check(path and path == manager._find(run_id), 'source missing')
    folder = work._location(manager.base, root)
    if apply is None:
        _, receipt = _inspect(manager, path, run_id, call, root, key)
        return {'applied': False, 'fingerprint': receipt['fingerprint']}
    _check(writers_stopped is True and re.fullmatch(r'operator:[A-Za-z0-9_.-]{1,64}', actor),
           'stop all writers and identify the operator first')
    # Check paths before allowing even lock-file creation. Follow the normal
    # order: card before source. Refuse an uncommitted tail, never repair it here.
    runs._read_json_strict(path / 'manifest.json')
    runs.read_evidence_bytes(folder / 'TASK.md')
    with work.work_store._Lock(folder), manager._locked(path):
        manifest, receipt = _inspect(manager, path, run_id, call, root, key)
        _check(receipt['fingerprint'] == apply, 'stale evidence; inspect again')
        # A separate tool_reconciled append could be mistaken at boot for a
        # clean failed run. Commit both facts together, project via normal WAL replay.
        manager._event_locked(path, manifest, 'status_changed', dict(receipt, requested_by=actor))
        final = manager._manifest_locked(path)
        _check(final['status'] == 'done' and final['event_seq'] == manifest['event_seq'], 'check WAL after append')
        manager._assert_terminalizable_locked(path)
        return {'applied': True, 'fingerprint': apply, 'status': 'done', 'read_outcome': 'unknown'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('base', 'run', 'call', 'root', 'result'):
        parser.add_argument('--' + flag, required=True)
    parser.add_argument('--apply')
    parser.add_argument('--actor', default='')
    parser.add_argument('--writers-stopped', action='store_true')
    args = parser.parse_args()
    try:
        print(json.dumps(recover(Path(args.base), args.run, args.call, args.root, args.result,
                                 apply=args.apply, actor=args.actor, writers_stopped=args.writers_stopped)))
    except Refused as exc:
        parser.error(str(exc))
    except (OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError) as exc:
        parser.error(f'{type(exc).__name__}: inspect private evidence and WAL before retrying')


if __name__ == '__main__':
    main()
