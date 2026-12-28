"""WSL/Linux: python3 -B bench_documents.py. One temporary fixture per invocation.

Wall time starts after a completed same-size, same-mtime Markdown edit. The
first case includes the synchronous manual tool call and ordinary Telegram
trigger through llm.chat entry. Next, send another turn BEFORE any search.
No model generation, delivery, live data, background sync or service restart.
"""
from __future__ import annotations

import contextlib
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from unittest.mock import patch

from bench_forks import BASE_TS, HOT, Meter, SQL_STEP, delta, fixture, write_sources
from bench_increment import record, require, scan_watch


TERMS = ('Суббота', 'Вторник', 'Четверг')


def profile(term):
    return f'# Профиль комнаты\n\nmode: normal\n\nСрок договора: {term}.\n'.encode()


def digest(term):
    return sha256(profile(term)).hexdigest()


def search(agent, peer, term):
    token = agent._TURN_CHANNEL.set(agent.ChannelContext(
        chat_id=peer, room_id=peer, principal_id=2, is_dm=False, known=True, telegram_root_group=True))
    try:
        payload = agent.tool_memory_navigate(action='search', corpus='profile', mode='fts', query=term)
        received = time.perf_counter_ns()
    finally:
        agent._TURN_CHANNEL.reset(token)
    response = json.loads(payload)
    require(response.get('ok') and response['mode'] == 'fts', 'search failed', response.get('reason'))
    return received, response['results']


def frame(rt, mid, query, current):
    """Keep only timings and sizes; inspect the exact system + messages at entry."""
    agent = rt.agent
    calls = []

    def provider(role, *, system, messages, tools, **kwargs):
        arrival = time.perf_counter_ns()
        require(role == 'voice' and 'memory_navigate' in {t['name'] for t in tools}, 'wrong surface')
        request = json.dumps([system, messages], ensure_ascii=False)
        require(query in request, 'missing trigger')
        if current:
            require(f'Срок договора: {current}.' in str(messages[-1]['content']) and
                    request.count(current) == 1 and digest(current) in request, 'missing/duplicate profile')
        for stale in set(TERMS) - {current}:
            require(stale not in request and digest(stale) not in request, 'stale profile in request')
        calls.append((arrival, len(request.encode())))
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[dict(
            type='tool_use', id='finish', name='end_turn', input={'outcome': 'done'})])

    # fixture() already installed the round-trip case's transport and policy.
    case = rt.OrdinaryGroupCompact()
    try:
        with patch.object(agent.llm, 'chat', provider):
            _turn, tape = case.turn(mid, query)
    finally:
        case.doCleanups()
    require(len(calls) == 1 and tape['complete'], 'unexpected calls or incomplete tape')
    return *calls[0], tape['n'], tape['boundary']


def run(rt, meter, *, n=8):
    import forks_runtime as runtime
    room, ml = rt.ROOM, rt.ml
    path = ml.MEM_DIR / 'rooms' / f'{room}.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(profile(TERMS[0]))
    stamp = path.stat()
    write_sources(rt, n=n, leaf=2, neighbors=3, mirror=False)
    store = runtime.Store()
    with meter.instrument(store), store:
        store.import_room(room, budget=rt.agent._summary_context_budget(room))
        with runtime.activate(store), scan_watch(store, ml, meter):
            meter.probe = store.db
            mid = n + HOT
            _, hits = search(rt.agent, room, TERMS[0])
            require(len(hits) == 1 and hits[0]['version'] == digest(TERMS[0]), 'missing original')
            _, _, epoch, boundary = frame(rt, mid, 'hot_0400', TERMS[0])
            samples = []
            for index, term in enumerate((*TERMS[1:], None), 1):
                mid += 1
                query = f'Проверка{index}'
                before = meter.sample()
                if term:
                    path.write_bytes(profile(term))
                    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                else:
                    path.unlink()
                start = time.perf_counter_ns()
                if index == 1:
                    found, hits = search(rt.agent, room, term)
                record(rt, mid, query, BASE_TS + mid)
                arrived, size, current_epoch, current_boundary = frame(rt, mid, query, term)
                if index != 1:
                    found, hits = search(rt.agent, room, term or TERMS[-1])
                after = meter.sample()
                require((current_epoch, current_boundary) == (epoch, boundary), 'epoch rebuilt')
                if term:
                    observed = path.stat()
                    require((observed.st_mtime_ns, observed.st_size, observed.st_ino) ==
                            (stamp.st_mtime_ns, stamp.st_size, stamp.st_ino), 'different metadata')
                    require(len(hits) == 1 and hits[0]['version'] == digest(term) and
                            hits[0]['text'] == f'Срок договора: {term}.' and
                            hits[0]['address'] == f'memory/rooms/{room}.md', 'wrong search result')
                for old in TERMS[:index]:
                    require(not search(rt.agent, room, old)[1], 'stale search result')
                work = delta(before, after)
                require(not work.get('events_list') and not work.get('compacts_list'), 'history scan')
                samples.append(dict(case=('search-first', 'frame-first', 'delete')[index-1],
                                    edit_to_search_ms=round((found-start)/1e6, 3),
                                    edit_to_chat_ms=round((arrived-start)/1e6, 3),
                                    system_messages_json_bytes=size, including_write_and_return=work))
            plans = [p for p in meter.plans(store.db) if 'profile_fts' in p['sql']]
            require(any(' MATCH ' in p['sql'] for p in plans), 'no FTS probe')
            return dict(sqlite=sqlite3.sqlite_version, epoch=epoch, vm_tick_steps=SQL_STEP,
                        samples=samples, profile_plans=plans)


def main():
    if sys.platform != 'linux':
        raise SystemExit('run on Linux/WSL')
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='forks-profile-', dir='/tmp') as temp:
        root = Path(temp)
        with contextlib.redirect_stdout(sys.stderr), fixture(root) as rt:
            result = run(rt, Meter(root))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
