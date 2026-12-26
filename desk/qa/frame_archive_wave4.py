"""Offline first model input, not the latency of a single cache. See desk/docs/frame-archive-wave4.md."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter, process_time
from types import SimpleNamespace
from unittest.mock import patch

DESK = Path(__file__).resolve().parents[1]
PEER = -1001777
ROOM = f'{PEER}__topic__37'
OLD = 'Paris-OLD-été-水'
NEW = 'Lyon-NEW-été-水'
FOREIGN = 'Foreign-marker-甲'
ANCHOR = 'Проверяем маршрут #anchor.'


def seed(base, count):
    """Bulk-load paired Life days and BotAPI mirrors, outside the timed live path."""
    days = base / 'memory/life/events'
    mirrors = base / 'memory/groups'
    ids = set()
    size = 0
    day_count = min(count, 30)
    for d in range(day_count):
        day = datetime(2021, 1, 1, tzinfo=timezone.utc) + timedelta(days=d)
        peer = str(-1008000 - d)
        events = days / f'{day.date()}.jsonl'
        archive = mirrors / f'{peer}.jsonl'
        with events.open('xb') as log, archive.open('xb') as flat:
            for offset, i in enumerate(range(d, count, day_count)):
                at = day + timedelta(seconds=offset)
                ts = at.strftime('%Y-%m-%dT%H:%M:%S.000Z')
                eid = f'evt-{at:%Y%m%dT%H%M%S}000000Z-{i:08x}'
                ids.add(eid)
                mid = str(i + 10000)
                text = f'{FOREIGN}-{i}: ' + ('другая беседа. ' * 8).rstrip()
                event = dict(schema='praxis.life.event.v1', id=eid, ts=ts, kind='conversation_message',
                             stream=peer, chat_id=peer, actor='Lou', direction='in', text='Lou: ' + text,
                             source='botapi', source_id=mid, salience=2, refs=[],
                             dedupe_key=f'botapi:{peer}:{mid}:in:99',
                             meta=dict(is_dm=False, time_quality='observed', telegram_account='99', observed_at=ts))
                row = dict(timestamp=at.isoformat(), outgoing=False, text=text, sender_name='Lou',
                           source_audience=dict(chat=peer, is_dm=False, owner=False, owner_id='11'),
                           sender_id='23', source_message_id=mid, source='botapi', telegram_account='99')
                for file, value in ((log, event), (flat, row)):
                    size += file.write((json.dumps(value, ensure_ascii=False) + '\n').encode())
    return ids, size


def observe(stack, module, name, calls, elapsed):
    original = getattr(module, name)

    def wrapped(*args, **kwargs):
        calls[name] += 1
        before = perf_counter()
        try:
            return original(*args, **kwargs)
        finally:
            elapsed[name] += (perf_counter() - before) * 1000
    stack.enter_context(patch.object(module, name, wrapped))


def sample(base, count, repeats):
    sys.path[:0] = [str(DESK / sub) for sub in ('tests', 'localharness', '.')]
    from t_two_errands_2612 import call, start
    import boot
    cfg = dict(lang='en', agent=dict(frame_language='fr'), owner=dict(name='Alex'),
               telegram=dict(bot_token='fixture', owner_id='11', allow_from='listed', allowed_ids=['22']))
    (base / 'helene.json').write_text(json.dumps(cfg), encoding='utf-8')
    os.environ.update(boot.env_knobs(cfg, base))
    observed, unexpected = [], []
    calls, elapsed = Counter(), Counter()

    def provider(role, *, system, messages, tools, **kwargs):
        now = perf_counter()
        cpu_ms = (process_time() - cpu_start) * 1000
        current = agent.run_context.current_run(required=True)
        if cache is not None:
            info = cache.cache_info()
            calls.update(mirror_batch_hits=info.hits - baseline.hits, mirror_batch_misses=info.misses - baseline.misses)
        observed.append((now, current, role, system, json.dumps(messages, ensure_ascii=False),
                         [t['name'] for t in tools], dict(calls), dict(elapsed), cpu_ms))
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[call('end_turn', 'end', outcome='done')])

    def client(method, **params):
        if method == 'getMe':
            return {'id': 99, 'username': 'fixture_bot'}
        if method != 'sendChatAction':
            unexpected.append(method)
        return True

    runner = start(base, provider)
    import agent, botapi, edition_archive, memory_life as life, memory_provenance as provenance
    from localharness import group_tape
    runner._continuity.telegram = lambda: runner._bot
    with patch.object(botapi.BotClient, 'from_config', return_value=SimpleNamespace(call=client)):
        runner._bot = bot = botapi.BotTransport(agent, base, life, cfg)
    bot.refresh_identity()
    botapi.install(agent, runner._desks, bot)

    def feed(mid, text, *, edit=False):
        msg = dict(message_id=mid, date=1798100000 + mid, text=text,
                   chat=dict(id=PEER, type='supergroup', title='Voyage'),
                   is_topic_message=True, message_thread_id=37)
        msg['from'] = dict(id=22, first_name='Alice')
        if edit:
            msg['edit_date'] = 1798100200
        bot._ingest({'edited_message' if edit else 'message': msg})

    feed(101, ANCHOR)
    feed(102, OLD)
    ids, size = seed(base, count)
    cache = getattr(edition_archive, '_batch', None)  # also runs against the uncached predecessor
    rows = []
    with ExitStack() as stack:
        for module, name in [(group_tape, 'prepare'), (life, 'iter_events'), (life, '_botapi_ids'),
                             (provenance, 'claim_evidence_index'), (provenance, '_event_file_index'),
                             (provenance, '_current_event_ids_incremental'),
                             (edition_archive, 'verified_ids')]:
            observe(stack, module, name, calls, elapsed)
        for index, phase in enumerate(['first'] + ['repeat'] * repeats + ['edit'] + ['repeat_edited'] * repeats):
            edit_ms = None
            if phase == 'edit':
                start_edit = perf_counter()
                feed(102, NEW, edit=True)
                edit_ms = round((perf_counter() - start_edit) * 1000, 3)
            edited = phase in ('edit', 'repeat_edited')
            mid = 110 + index
            prompt = f'@fixture_bot Question-{mid}?'
            observed.clear()
            queued = perf_counter()
            feed(mid, prompt)
            assert bot.pop_pending() == ROOM
            calls.clear()
            elapsed.clear()
            baseline = cache.cache_info() if cache is not None else None
            cpu_start = process_time()
            started = perf_counter()
            runner.handle_bot(ROOM)
            assert not unexpected and not bot.inputs.items, (phase, unexpected)
            (now, current, role, system, messages, tools, hits, spans, cpu_ms), = observed
            assert role == 'voice' and current.kind == 'chat_turn'
            assert {'end_turn', 'compact_prepare', 'compact_write'} <= set(tools)
            expected, stale = (NEW, OLD) if edited else (OLD, NEW)
            assert all(text in messages for text in (ANCHOR, prompt, f'#102 Alice: {expected}')), phase
            assert all(text not in messages and text not in str(system) for text in (stale, FOREIGN)), phase
            manager = agent._runs()
            assert manager.manifest(current.run_id)['status'] == 'done'
            timing, = [event for event in manager.events(current.run_id, strict=True)
                       if event['kind'] == 'model_preparation_timing']
            assert timing['preparation_observed'] and 'model_input_artifact' in timing['stages_ms']
            rows.append(dict(phase=phase, edit_ms=edit_ms, ingress_ms=round((started - queued) * 1000, 3),
                             to_chat_ms=round((now - started) * 1000, 3), calls=hits,
                             to_chat_process_cpu_ms=round(cpu_ms, 3),
                             inclusive_ms={k: round(v, 3) for k, v in spans.items()},
                             stages_ms=timing['stages_ms'], message_chars=len(messages)))
    # Reject a fast empty trial (e.g. the wire format changed, or background IDs collided).
    assert ids <= provenance.claim_evidence_index(life.MEM_DIR)['current_event_ids']
    return dict(background_rows=count, paired_bytes=size, turns=rows,
                median_ms={p: median(r['to_chat_ms'] for r in rows if r['phase'] == p)
                           for p in ('repeat', 'repeat_edited')})


def run(count, repeats):
    with tempfile.TemporaryDirectory(prefix='frame-wave4-') as tmp:
        env = {k: v for k, v in os.environ.items() if k.upper() in (
            'WINDIR', 'SYSTEMROOT', 'PATH', 'COMSPEC', 'PATHEXT', 'SYSTEMDRIVE',
            'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE')}
        env.update(HOME=tmp, USERPROFILE=tmp, APPDATA=tmp, LOCALAPPDATA=tmp, TEMP=tmp, TMP=tmp,
                   PRAXIS_BASE=tmp, HELENE_CONFIG=str(Path(tmp) / 'helene.json'), PYTHON_DOTENV_DISABLED='1')
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                                 '--sample', str(count), '--repeats', str(repeats)],
                                cwd=tmp, env=env, capture_output=True, encoding='utf-8', timeout=600)
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        return json.loads((Path(tmp) / 'result.json').read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--small', type=int, default=30)
    parser.add_argument('--large', type=int, default=30000)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--sample', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 1 <= args.repeats <= 20 or not 1 <= args.small < args.large <= 200000:
        parser.error('require 1 <= small < large <= 200000; 1 <= repeats <= 20')
    if args.sample is not None:
        base = Path.cwd().resolve()
        if not __debug__ or not base.name.startswith('frame-wave4-') or any(base.iterdir()) or not 1 <= args.sample <= 200000:
            parser.error('worker requires assertions and an empty temporary directory')
        with patch('socket.socket.connect', side_effect=AssertionError('offline only')) as connect:
            result = sample(base, args.sample, args.repeats)
            connect.assert_not_called()
        (base / 'result.json').write_text(json.dumps(result), encoding='utf-8')
        return
    print(json.dumps(dict(python=platform.python_version(), platform=sys.platform,
                          small=run(args.small, args.repeats), large=run(args.large, args.repeats)), indent=2))


if __name__ == '__main__':
    main()
