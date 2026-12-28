"""Offline Linux/WSL regression at the ordinary voice input. Run as separate processes:

    python3 -Bu bench_increment.py seed /var/tmp/fixture1 10000
    python3 -Bu bench_increment.py run /var/tmp/fixture1 --search
    python3 -Bu bench_increment.py verify /var/tmp/fixture1

Repeat with a fresh path and 1000000. Defaults: 100/10000 leaf compacts, plus
2 parents; 400 open; 30651 foreign archive receipts. --mirror adds a Telegram
copy for *every* covered event instead of the 3 probes. Tiny smoke: seed PATH
8 --leaf 2 --neighbors 3. `run --edits-only` omits the fill/publication probe.
A failed run mutates its own copy: reseed elsewhere.

JSON stdout; diagnostics stderr. Never clears OS caches. Reports startup from
Store construction through activation, not interpreter launch/imports. Timing
includes probes; end-to-end ingress starts before archive admission and stops
at llm.chat entry (no generation, network, or scheduling); /proc/self/io includes
all threads, cached reads and probes. RSS is process high-water, not a delta.
The test fixture supplies the group policy, dummy Telegram and tool responses.
No changes to other services, keys, or auto-recall policy outside the fixture.
"""
from __future__ import annotations

import argparse
from collections import Counter
import contextlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from unittest.mock import patch

from bench_forks import (BASE_TS, HOT, OTHERS, PARENTS, SQL_STEP, Meter, delta,
                         fixture, write_sources)

FOLD_COUNT = 250
FRESH = 'OrchidCorrection'
REPLY = 'AcceptedReply'
NEW_RECAP = 'RevisedAgreement'


def require(ok, *reason):
    if not ok:
        raise AssertionError(reason)


def full_check(rt, store, info, *, retired=0, folded=0):
    """Explicit offline scans, never part of a measured turn."""
    db = store.db
    n = info['n']
    covered, hot = db.execute('''SELECT sum(covered),sum(current=1 AND covered=0)
                                  FROM ev WHERE place=?''', (rt.ROOM,)).fetchone()
    require(covered == n + folded, 'coverage changed', covered, n, folded)
    if not retired:
        require(hot == HOT, 'wrong initial hot count', hot)
    inactive, count = db.execute('''SELECT sum(presentable=0),count(*)
                                    FROM fold WHERE place=?''', (rt.ROOM,)).fetchone()
    require(inactive == retired and count == n // info['leaf'] + 2 + bool(folded),
            'wrong fold graph', inactive, count)
    foreign = db.execute('SELECT count(*) FROM archive_receipt WHERE peer=? AND topic=7',
                         (rt.ROOM,)).fetchone()[0]
    require(foreign == info['neighbors'], 'archive receipts lost', foreign)
    for room in OTHERS:
        require(db.execute('SELECT count(*) FROM ev WHERE place=? AND current=1',
                           (room,)).fetchone()[0] == 3, 'other room changed', room)
    return dict(covered=covered, hot=hot, retired=inactive, folds=count, foreign=foreign)


def seed(rt, runtime, meter, info):
    a = meter.sample()
    generated = write_sources(rt, **info)
    b = meter.sample()
    print('generated', generated, file=sys.stderr, flush=True)
    budget = rt.agent._summary_context_budget(rt.ROOM)
    store = runtime.Store()
    with meter.instrument(store), store:
        store.import_room(rt.ROOM, budget=budget)
        store.check(rt.ROOM)
        c = meter.sample()
        checked = full_check(rt, store, info)
        d = meter.sample()
        journal = store.db.execute('PRAGMA journal_mode').fetchone()[0]
    require(meter.ticks, 'VM monitor was not installed')
    return dict(generated=generated, checked=checked, budget=budget, journal=journal,
                write=delta(a, b), full_import=delta(b, c), offline_checks=delta(c, d),
                closed_db_bytes=store.path.stat().st_size)


def record(rt, mid, token, ts, *, edit=False, own=False, replay=False):
    """Exercise BOTH actual writers, including the archive edit source signature."""
    name = 'Praxis' if own else 'Alice'
    stamp = rt.gc._iso(ts)
    changed = rt.gc.observe_message(peer_id=rt.ROOM, topic_id=None, message_id=mid,
                                    sender_id=3 if own else 2, sender_name=name,
                                    reply_to_message_id=None, timestamp=BASE_TS + mid,
                                    text=token, outgoing=own, edited_at=stamp if edit else None,
                                    revision_order=1 if edit else None, origin='live')
    require(changed == (not replay), 'archive replay result', changed, mid, replay)
    sid, direction, line = rt.gc.epoch_life_signature(dict(
        kind='message', message_id=mid, sender_name=name, text=token,
        outgoing=own, edited_at=stamp if edit else None))
    event = rt.ml.record_message(rt.ROOM, line, actor=name, direction=direction, source_id=sid,
                                 is_dm=False, ts=ts, revision_order=1 if edit else None,
                                 dedupe_key=f'telegram:{rt.ROOM}:{sid}:{direction}')
    if edit:
        rt.ml.note_message_revision(rt.ROOM, mid, line, actor=name, ts=ts)
    return event


def check_frame(tape, messages, prompt, info, edits, published):
    n, leaf = info['n'], info['leaf']
    require(tape['complete'] and not tape['scope']['whole_room'] and not tape['held'],
            'incomplete tape or wrong scope')
    require(not re.search(r'archive_\d{8}|FOREIGN_\d|OTHER_\d', prompt), 'raw or foreign marker')
    # Each original must be available in the actual request as well as the tape.
    # The addressed trigger can also be quoted in the work notice.
    start = FOLD_COUNT + 1 if published else 1
    originals = {f'hot_{i:04d}' for i in range(start, HOT + 1) if n + i not in edits}
    observed = Counter(re.findall(r'hot_\d{4}', '\n'.join(row['line'] for row in tape['rows'])))
    require(observed == Counter(originals), 'missing/duplicate hot rows', len(observed), len(originals))
    shown = set(re.findall(r'hot_\d{4}', messages))
    require(shown == originals, 'wrong model input', sorted(shown ^ originals)[:8])
    left, shared, right = (f'recap_{i:08d}' for i in (n-2*leaf, n-leaf, n))
    wanted, absent = list(edits.values()), [shared]
    if 1 in edits:
        absent.append(f'recap_{leaf:08d}')
    if n - leaf in edits:
        wanted.append(left)
        absent.extend(PARENTS)
        if published:
            wanted.extend((NEW_RECAP, REPLY))
            absent.append(right)
        else:
            wanted.append(right)
    else:
        wanted.extend(PARENTS)
        absent.extend((left, right))
    if n + 399 in edits:
        absent.append('hot_0399')
    for marker in wanted:
        require(marker in messages, 'missing from model messages', marker)
    for marker in absent:
        require(marker not in prompt, 'stale marker at model', marker)
    pressure = len(tape['compact_ids'])
    require(('ПАМЯТЬ КОМНАТЫ' in messages) == (pressure >= 400), 'wrong 400 notice', pressure)
    require(('КРИТИЧЕСКИЙ ПОРОГ' in messages) == (pressure >= 500), 'wrong 500 notice', pressure)
    if pressure >= 400:
        require('· начало свёртки ·' in messages and '· конец свёртки ·' in messages,
                'missing visual fold boundaries')
    return dict(rows=len(tape['rows']), eligible=pressure, epoch=tape['n'],
                input_chars=len(prompt), required=wanted, excluded=absent)


def tool_result(messages, cid):
    block, = [b for m in messages if isinstance(m['content'], list) for b in m['content']
              if b.get('type') == 'tool_result' and b.get('tool_use_id') == cid]
    result = json.JSONDecoder().raw_decode(block['content'].lstrip())[0]
    require(result.get('ok'), 'tool failed', cid, result.get('reason'))
    return result


def turn(rt, meter, info, edits, label, mid, query, *, edit=None, publish=False,
         published=False, search=None):
    """Real trigger, frozen tape, voice_turn_envelope and tool dispatch."""
    agent, room, n = rt.agent, rt.ROOM, info['n']
    calls, sent, clocks = [], [], {}
    stamps = {}

    def call(cid, name, **args):
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[dict(
            type='tool_use', id=cid, name=name, input=args)])

    def bridge(chat, text, reply_to=''):
        require((str(chat), text) == (room, REPLY), 'wrong reply')
        sent.append(text)
        record(rt, mid+1, text, BASE_TS + mid + 1, own=True)
        return f'Отправила → группа (chat_id={room}, message_id={mid+1})'

    def provider(role, *, messages, tools, **kwargs):
        arrival = meter.sample()
        require(role == 'voice' and {'end_turn', 'reply', 'compact_prepare', 'compact_write'} <=
                {t['name'] for t in tools if t.get('input_schema')}, 'wrong role/tools')
        text = json.dumps(messages, ensure_ascii=False)
        prompt = text + json.dumps(kwargs['system'], ensure_ascii=False)
        calls.append((arrival, text, prompt))
        if not publish:
            return call('close', 'end_turn', outcome='done')
        if len(calls) == 1:
            return call('say', 'reply', text=REPLY, reply_to=f'{room}/{mid}')
        if len(calls) == 2:
            require(sent == [REPLY], 'reply not before prepare')
            stamps['prepare'] = meter.sample()
            return call('inspect', 'compact_prepare', from_id=n+1, to_id=n+FOLD_COUNT)
        if len(calls) == 3:
            clocks['prepare_to_chat'] = delta(stamps['prepare'], arrival)
            prepared = tool_result(messages, 'inspect')
            require([r['id'] for r in prepared['messages']] == list(range(n+1, n+FOLD_COUNT+1)),
                    'incomplete selected interval')
            for i, row in enumerate(prepared['messages'], 1):
                require(row['line'].endswith(f'hot_{i:04d}'), 'wrong source', i)
            require(prepared['previous']['id'] == info['predecessor'], 'wrong predecessor')
            stamps['write'] = meter.sample()
            return call('write', 'compact_write', snapshot=prepared['snapshot'], text=NEW_RECAP)
        require(len(calls) == 4, 'extra provider call')
        clocks['write_to_chat'] = delta(stamps['write'], arrival)
        written = tool_result(messages, 'write')
        require(written['folded'] == FOLD_COUNT and written['merged_compact_id'] == info['predecessor'],
                'wrong publication')
        return call('end', 'end_turn', outcome='done')

    begin = meter.sample()
    if edit:
        target, marker = edit
        event = record(rt, target, marker, BASE_TS + mid - 0.5, edit=True)
        edited = meter.sample()
        edits[target] = marker
        clocks['edit'] = delta(begin, edited)
        if search:
            search(event, marker)
            clocks['search'] = delta(edited, meter.sample())
    ingress = meter.sample()
    if label != 'first':
        record(rt, mid, query, BASE_TS + mid)
    recorded = meter.sample()
    wake = rt.runner._group_trigger_snapshot(
        room, mid=mid, message_ts=BASE_TS + mid, kind='reply', addressed=True, query=query,
        name='Alice', sender_id=2, is_owner=False, known=True, family=False)
    tape = wake.epoch_snapshot
    frozen = meter.sample()
    history, current = rt.runner._group_dialogue(wake.turns_snapshot, exact=True)
    require(tape and history and current, 'missing tape or dialogue roles')
    ctx = agent.ChannelContext(chat_id=room, room_id=room, principal_id=2, is_dm=False,
                               known=True, addressed=True, address_kind='reply',
                               address_message_id=mid, origin_message_id=mid,
                               origin_text=query, telegram_root_group=True)
    with patch.dict(agent._TELETHON, {'reply': bridge}), patch.object(agent.llm, 'chat', provider), \
            rt.fe.bind(room, tape['anchor'], tape=tape):
        result = agent.voice_turn_envelope(room, wake.context_snapshot, 'Alice', ctx=ctx,
                                           history=history, current_text=current)
    returned = meter.sample()
    try:
        require(len(calls) == (4 if publish else 1) and result.run_id and not result.failed
                and not result.deferred and not result.text and sent == ([REPLY] if publish else []),
                'unexpected voice result', label, len(calls), result.failed, result.deferred)
        arrived, messages, prompt = calls[0]
        require(query in messages, 'missing trigger', query)
        checked = check_frame(tape, messages, prompt, info, edits, published)
        manager = agent._runs()
        # Match _run_pass: a tool reply leaves an empty final envelope;
        # acknowledge it before asking to re-promote the terminal recap.
        require(not result.outbound, 'unexpected media')
        agent.run_delivery_completed(result.run_id, silent=True)
        manager.promote_recap(result.run_id)
        import forks_runtime
        receipts = forks_runtime.active().db.execute(
            "SELECT id FROM promotion WHERE kind='run_episode' AND source=?", (result.run_id,)).fetchall()
        require(len(receipts) == 1, 'missing or duplicated run promotion', label)
        checked['promotion'] = len(receipts)
    finally:
        if result.run_id:
            rt.work_loop.release(result.run_id)
    if edit:
        replay = meter.sample()
        repeated = record(rt, target, marker, BASE_TS + mid - 0.5, edit=True, replay=True)
        require(repeated['id'] == event['id'], 'duplicate Life edit')
        clocks['edit_replay'] = delta(replay, meter.sample())
    report = dict(case=label, **clocks, ingress=delta(ingress, recorded),
                  freeze=delta(recorded, frozen), voice_to_chat=delta(frozen, arrived),
                  start_to_chat=delta(begin, arrived), chat_to_return=delta(arrived, returned),
                  checked=checked)
    print(json.dumps(report, ensure_ascii=True), file=sys.stderr, flush=True)
    return report


def watch_search(store, rt, mid):
    """Follow one explicitly reviewed Telegram lineage through a hot edit."""
    import forks_selection as fs
    old, = store.db.execute('SELECT id FROM ev WHERE place=? AND mid=? AND current=1',
                            (rt.ROOM, mid)).fetchone()
    store.select(rt.ROOM, [(old, [])], follow_current=True)

    def search(token):
        return fs.navigate(store, rt.ROOM, action='search', mode='fts', query=token)

    require(any(x['address'] == 'life:' + old for x in search('0399')), 'missing old search hit')

    def updated(event, marker):
        require(any(r['address'] == 'life:' + event['id'] and marker in r['text']
                    for r in search(marker)) and not search('0399'), 'stale search result')
    return updated


@contextlib.contextmanager
def scan_watch(store, ml, meter):
    """Observe rather than block: even a swallowed error must fail the benchmark."""
    import memory_provenance as proof
    with contextlib.ExitStack() as stack:
        probes = {name: stack.enter_context(patch.object(obj, name, wraps=getattr(obj, name)))
                  for obj, name in ((store, 'import_room'), (store, '_scan'), (ml, 'epoch_snapshot'),
                                    (ml, '_both_graphs'), (ml, '_event_paths'),
                                    (proof, 'claim_evidence_index'))}
        yield
        counts = {name: probe.call_count for name, probe in probes.items() if probe.called}
        require(not counts, 'legacy scans/re-import in measured section', counts, sorted(meter.scans))


def run(rt, runtime, meter, info, verify=False, search=False):
    n, leaf = info['n'], info['leaf']
    changes = [(1, 'OldestCorrection'), (n-leaf, 'SharedCorrection'), (n+399, FRESH)]
    samples = []
    edits = dict(changes) if verify else {}
    begin = meter.sample()
    store = runtime.Store(hint_budget=0)
    with meter.instrument(store), store, runtime.activate(store):
        rt.agent._runs().promotion_hook = rt.agent._promote_run
        opened = meter.sample()
        journal = store.db.execute('PRAGMA journal_mode').fetchone()[0]
        meter.probe = store.db
        start = meter.sample()
        with scan_watch(store, rt.ml, meter):
            if verify:
                samples.append(turn(rt, meter, info, edits, 'reopened', n+600, 'checkRestart',
                                    published=not info['edits_only']))
            else:
                samples.append(turn(rt, meter, info, edits, 'first', n+HOT, 'hot_0400'))
                for i in range(1, 4):
                    samples.append(turn(rt, meter, info, edits, f'warm{i}', n+HOT+i, f'ask{i}'))
                for i, (label, edit) in enumerate(zip(('oldest', 'shared', 'fresh'), changes), 4):
                    hook = watch_search(store, rt, n+399) if search and label == 'fresh' else None
                    samples.append(turn(rt, meter, info, edits, label, n+HOT+i, f'ask{i}',
                                        edit=edit, search=hook))
            if not verify and not info['edits_only']:
                backfill = meter.sample()
                for i in range(HOT+7, 500):
                    record(rt, n+i, f'fill_{i:04d}', BASE_TS + n+i)
                samples.append(dict(case='fill', records=93, elapsed=delta(backfill, meter.sample())))
                samples.append(turn(rt, meter, info, edits, 'publish', n+500, 'pleaseRecall', publish=True))
                samples.append(turn(rt, meter, info, edits, 'after', n+502, 'afterPublish', published=True))
        end = meter.sample()
        active = delta(start, end)
        plans = meter.plans(store.db)
        require(active['sql_ticks'] > 0 and plans, 'missing SQL instrumentation')
        require(not active.get('events_list') and not active.get('compacts_list'),
                'Life directory traversed', active, sorted(meter.scans))
        checked = full_check(rt, store, info, retired=4, folded=0 if info['edits_only'] else FOLD_COUNT)
        checked_at = meter.sample()
    return dict(open=delta(begin, opened), journal=journal, measured=active, samples=samples,
                checked=checked, offline_checks=delta(end, checked_at), plans=plans,
                closed_db_bytes=store.path.stat().st_size)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='action', required=True)
    for cmd in ('seed', 'run', 'verify'):
        sub = commands.add_parser(cmd)
        sub.add_argument('path', type=Path)
        if cmd == 'seed':
            sub.add_argument('n', type=int)
            sub.add_argument('--neighbors', type=int, default=30651)
            sub.add_argument('--leaf', type=int, default=100)
            sub.add_argument('--mirror', action='store_true')
        if cmd == 'run':
            sub.add_argument('--search', action='store_true')
            sub.add_argument('--edits-only', action='store_true')
    args = parser.parse_args()
    root = args.path.resolve()
    if sys.platform != 'linux' or root.is_relative_to(Path(__file__).resolve().parent):
        parser.error('use a dedicated directory outside this checkout on Linux/WSL')
    os.umask(0o077)
    manifest = root / 'forks-increment-v1.json'
    if args.action == 'seed':
        if args.leaf < 1 or args.n % args.leaf or args.n < 4*args.leaf or args.neighbors < 1:
            parser.error('use at least four whole leaves and positive neighbor count')
        root.mkdir(parents=True, mode=0o700)
        info = dict(n=args.n, leaf=args.leaf, neighbors=args.neighbors, mirror=args.mirror)
    else:
        info = json.loads(manifest.read_bytes())
        require(info['next'] == args.action and info['root'] == str(root), 'wrong fixture phase/root')
        if args.action == 'run':
            info['edits_only'] = args.edits_only
        manifest.write_text(json.dumps(dict(info, next='incomplete')), encoding='utf8')
    with contextlib.redirect_stdout(sys.stderr), fixture(root) as rt:
        import forks_runtime as runtime
        meter = Meter(root)
        if args.action == 'seed':
            report = seed(rt, runtime, meter, info)
            info.update(predecessor=report['generated']['predecessor'], root=str(root), next='run')
        else:
            report = run(rt, runtime, meter, info, verify=args.action == 'verify',
                         search=getattr(args, 'search', False))
            info['next'] = 'verify' if args.action == 'run' else 'done'
    manifest.write_text(json.dumps(info), encoding='utf8')
    print(json.dumps(dict(action=args.action, fixture=info, sqlite=sqlite3.sqlite_version,
                          python=sys.version, vm_tick_steps=SQL_STEP, search=getattr(args, 'search', False),
                          **report), ensure_ascii=False))


if __name__ == '__main__':
    main()
