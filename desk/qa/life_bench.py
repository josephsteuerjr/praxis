"""Synthetic Life benchmark. From the checkout, with Desk's Python dependencies:

    python -I -B desk/qa/life_bench.py --events 100000 --turns 5
    python -I -B desk/qa/life_bench.py --events 1000 --block 10 --turns 2

One JSON result, seconds. A session is custody + start + first group wake's
memory + one warm reread + N (write, wake) pairs + real atexit cleanup.
The first write edits a folded message. The other writes are new messages.
One-off upgrade and verification reopens are separate processes, not part of
session_s. Reopens time Desk's hot window + summary first, then a group
wake, and check fold debt off the clock. process_s includes interpreter,
imports and benchmark assertions.
No Activity, model, UI or transport. OS cache is not flushed. No profile input.
"""
import argparse
import atexit
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from time import perf_counter as clock


ROOMS = [str(-1000001 - i) for i in range(10)]
START = 1735689600  # 2025-01-01 UTC


def fixture(ml, n, block):
    """The 3.9 Life timing corpus, plus ordinary legacy cursors before cloning."""
    import forks_events

    ml.EVENTS_DIR.mkdir(parents=True)
    bank = {r: [] for r in ROOMS}
    parents = {r: [] for r in ROOMS}
    leaves = groups = edits = 0
    digest = hashlib.sha256()
    day = stream = None
    target = None

    def emit(i, j):
        nonlocal stream, day
        ts = START + i * 60
        t = ml._utc_iso(ts)
        room = ROOMS[j % len(ROOMS)]
        mid = str(j + 1)
        prefix = 'Поправка' if i != j else 'Запись'
        row = dict(schema='praxis.life.event.v1',
                   id=f'evt-{datetime.fromtimestamp(ts, timezone.utc):%Y%m%dT%H%M%S%fZ}-{i:08x}',
                   ts=t, kind='conversation_message', stream=ml._safe(room), chat_id=room,
                   actor='Мария', direction='in', source='telegram', salience=2, refs=[],
                   text=f'{prefix} {mid}: в субботу у причала будем встречать корабль. '
                        f'Время уточнить у дежурного, ветер переменный, рейс {j % 137}.',
                   source_id=mid + (':edit:1' if i != j else ''),
                   meta=dict(is_dm=False, time_quality='observed', observed_at=t),
                   dedupe_key=f'telegram:{room}:{mid}' + (':edit' if i != j else '') + ':in')
        if day != t[:10]:
            if stream:
                stream.close()
            day = t[:10]
            stream = (ml.EVENTS_DIR / (day + '.jsonl')).open('xb')
        line = (forks_events.encode(row) + '\n').encode()
        digest.update(line)
        stream.write(line)
        return row

    try:
        for i in range(n):
            row = emit(i, i)
            if i >= n * 96 // 100:
                continue
            room = row['chat_id']
            batch = bank[room]
            batch.append(row)
            if len(batch) != block:
                continue
            leaf = ml._write_compact(room, {'summary': f'Порт. Обсуждение рейсов, часть {leaves}.'},
                                     tier=1, depth=1, source_events=[r['id'] for r in batch],
                                     source_compacts=[], event_count=block, continued=False,
                                     first_ts=batch[0]['ts'], last_ts=batch[-1]['ts'])
            if room == ROOMS[0] and all((int(r['source_id']) - 1) % 503 for r in batch):
                target = row['source_id']  # A leaf untouched by the historic edits.
            leaves += 1
            batch.clear()
            group = parents[room]
            group.append(leaf)
            if len(group) == 8:
                ml._write_compact(room, {'summary': f'Общая сводка рейсов {groups}.'}, tier=2, depth=2,
                                  source_events=[], source_compacts=[r['id'] for r in group],
                                  event_count=block * 8, continued=False,
                                  first_ts=group[0]['first_ts'], last_ts=group[-1]['last_ts'])
                groups += 1
                group.clear()
        for j in range(0, n, 503):
            emit(n + edits, j)
            edits += 1
    finally:
        if stream:
            stream.close()
    assert groups and target
    for room in ROOMS:
        ml.rebuild_state(room)
    return dict(events=n, block=block, edits=edits, target=target, leaves=leaves,
                parents=groups, event_sha256=digest.hexdigest())


def context():
    # The memory path of mtproto_runner._group_context_frozen, not a SQL microquery.
    import dialogue_projection
    import frame_epoch
    room = ROOMS[0]
    selection = frame_epoch.prepare_tape(room, peer_id=room, whole_room=True, for_wake=True)
    frame_epoch.require_servable(selection)
    return selection, dialogue_projection.epoch_snapshot(selection)


def proof(view, fx, turns):
    """Check this room against the generator, then compare actual ordered projections."""
    tape, (text, roles) = view
    n = fx['events']
    msgs = range(0, n, len(ROOMS))
    folded = len(range(0, n * 96 // 100, len(ROOMS))) // fx['block'] * fx['block']
    expected = {str(j + 1) for j in msgs[folded:] if j % 503}
    expected.update(f'{j + 1}:edit:1' for j in msgs if not j % 503)
    if turns:
        expected.add(f"{fx['target']}:edit:2")
        expected.update(str(n + i) for i in range(1, turns))
    ids = [r['source']['source_id'] for r in tape['rows']]
    assert set(ids) == expected and len(ids) == len(expected) == len(roles), (len(ids), len(expected))
    assert 'Поправка 1:' in text and 'Запись 1:' not in text
    assert 'часть 0.' not in tape['summary'] and 'сводка рейсов 0.' not in tape['summary']
    assert tape['summary'] and ('Новая редакция:' in text) == bool(turns)
    # Newly appended event UUIDs differ; the source addresses and rendered bytes do not.
    encoded = json.dumps([tape['summary'], ids, text, roles], ensure_ascii=False).encode()
    return dict(rows=len(ids), summary_chars=len(tape['summary']), sha256=hashlib.sha256(encoded).hexdigest())


def worker(action, options):
    home = Path.cwd()
    base = home.parent
    core, app, tree = base / 'composed', base / 'app', home / 'data'
    assert (base / 'synthetic-only').exists() and home.name in ('files', 'sqlite')
    cfg = json.loads((home / 'offline.json').read_bytes())
    assert Path(cfg['tree']) == tree and Path(cfg['code']) == core
    sys.path[:0] = [str(app), str(app / 'localharness'), str(core), str(core / 'pyhands')]
    import sitecustomize  # noqa: F401
    import memory_life as ml
    import forks_runtime
    from localharness import boot, life_storage
    assert ml.MEM_DIR.resolve() == tree / 'memory' and Path(ml.__file__).parent == core
    if action == 'make':
        print(json.dumps(fixture(ml, options['events'], options['block'])))
        return

    sql = home.name == 'sqlite'
    fx, turns = options['fixture'], options['turns']
    result = {}

    def finish():
        if 'startup_s' in result and 'closing' in result:
            result['shutdown_s'] = clock() - result.pop('closing')
            result['session_s'] = sum(result[k] for k in ('startup_s', 'shutdown_s')) + sum(
                result.get('read_s', []) + result.get('write_s', []))
            print(json.dumps(result), flush=True)

    # LIFO: the runner closes Life first, then gives up custody, then reports.
    atexit.register(finish)
    stack = ExitStack()
    atexit.register(stack.close)
    t = clock()
    stack.enter_context(boot.birth_custody(tree, maintenance=True))
    store = life_storage.start(core, tree, cfg, upgrade=sql)
    result['startup_s'] = clock() - t
    assert (store is not None) == sql and forks_runtime.active() is store
    if action != 'upgrade':
        reads, writes, checks = [], [], []

        def read(count):
            t = clock()
            view = context()
            reads.append(clock() - t)
            checks.append(proof(view, fx, count))

        if action == 'reopen':
            from localharness import owner_context
            t = clock()
            room = ROOMS[0]
            rows = ml.hot_records(room, ml.hot_bounds(room)[2])
            window = owner_context.window(ml, room, rows)
            summary = ml.context_summary(room)
            reads.append(clock() - t)
            assert window and summary
            rendered = [(r['source_id'], r['line'], r['actor'], r['direction']) for r in window]
            result['desk_sha256'] = hashlib.sha256(json.dumps([rendered, summary]).encode()).hexdigest()
            read(turns)
            debt = ml.refresh_debt(room)
            result['folds'] = {k: debt[k] for k in ('covered', 'presentable', 'needs_refresh')}
            assert debt['covered'] - debt['presentable'] == debt['needs_refresh'] >= 3
        else:
            read(0)
        result['through_first_s'] = result['startup_s'] + reads[0]
        if action == 'session':
            read(0)
            for i in range(turns):
                sid = f"{fx['target']}:edit:2" if not i else str(fx['events'] + i)
                line = 'Новая редакция: встречаем завтра.' if not i else f'Уточнение рейса {i}.'
                t = clock()
                ml.record_message(ROOMS[0], line, actor='Мария', source='telegram', source_id=sid,
                                  is_dm=False, dedupe_key=f'telegram:{ROOMS[0]}:{sid}:in',
                                  ts=START + (fx['events'] + fx['edits'] + i) * 60)
                writes.append(clock() - t)
                read(i + 1)
        result.update(read_s=reads, write_s=writes, views=checks)
    result['closing'] = clock()


def validate_database(tree, fx, turns):
    path = tree / 'memory/.state/forks2.sqlite3'
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('pragma quick_check').fetchall() == [('ok',)]
        counts = {table: db.execute('select count(*) from ' + table).fetchone()[0]
                  for table in ('ev', 'locator', 'history_item', 'fold', 'fold_edge')}
        assert counts['ev'] == counts['locator'] == fx['events'] + fx['edits'] + turns
        assert counts['history_item'] == fx['events'] + turns - 1
        assert counts['fold'] == fx['leaves'] + fx['parents']
        assert counts['fold_edge'] == fx['leaves'] * fx['block'] + 8 * fx['parents']
        counts['stale_parents'] = db.execute('select count(*) from fold where tier=2 and presentable=0').fetchone()[0]
        assert counts['stale_parents'] > 0
        return dict(counts, bytes=path.stat().st_size, journal=db.execute('pragma journal_mode').fetchone()[0])


def run(base, args):
    src = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(src / 'desk/installer'))
    import portable_sources as ps
    (base / 'synthetic-only').touch()
    core = base / 'composed'
    source_hash = hashlib.sha256()
    for folder, files in ((core, ps.compose_core(src)[0]), (base, ps.application_sources(src)[0])):
        for relative, entry in sorted(files.items()):
            target = folder / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(entry.data)
            source_hash.update(target.relative_to(base).as_posix().encode() + b'\0' + hashlib.sha256(entry.data).digest())

    def child(profile, action):
        print(profile, action, file=sys.stderr, flush=True)
        home = base / profile
        tree = home / 'data'
        cfg = home / 'offline.json'
        cfg.write_text(json.dumps(dict(code=str(core), tree=str(tree), owner={'name': 'Test'})), encoding='utf8')
        env = {k:v for k, v in os.environ.items() if k.upper() in {
            'PATH', 'WINDIR', 'SYSTEMROOT', 'LANG', 'COMSPEC', 'SYSTEMDRIVE', 'PATHEXT', 'PROCESSOR_ARCHITECTURE'}}
        env.update({k: str(home) for k in ('TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA')})
        env.update(PRAXIS_BASE=str(tree), HELENE_CONFIG=str(cfg), PRAXIS_ACTIVITY_RAM='0',
                   PYTHON_DOTENV_DISABLED='1', TELEGRAM_SESSION=str(tree / 'offline'))
        cmd = [sys.executable, '-I', '-B', '-X', 'utf8', str(Path(__file__).resolve()),
               '--worker', action, json.dumps(options)]
        t = clock()
        output = subprocess.check_output(cmd, env=env, cwd=home)
        return dict(json.loads(output), process_s=clock() - t)

    options = vars(args)
    (base / 'files/data/memory').mkdir(parents=True)
    fx = options['fixture'] = child('files', 'make')
    tree = base / 'sqlite/data'
    shutil.copytree(base / 'files/data', tree)
    upgrade = child('sqlite', 'upgrade')
    files = child('files', 'session')
    sql = child('sqlite', 'session')
    assert files['views'] == sql['views'], (files['views'], sql['views'])
    for profile, data in [('files', files), ('sqlite', sql)]:
        data['reopen'] = child(profile, 'reopen')
        assert data['reopen']['views'] == data['views'][-1:]
    for key in ('desk_sha256', 'folds'):
        assert files['reopen'][key] == sql['reopen'][key], key
    return dict(os=platform.platform(), python=platform.python_version(), sqlite=sqlite3.sqlite_version,
                source_sha256=source_hash.hexdigest(), fixture=fx, turns=args.turns, upgrade=upgrade,
                files=files, active=sql, database=validate_database(tree, fx, args.turns),
                speedup={k: files[k] / sql[k] for k in ('through_first_s', 'session_s', 'process_s')})


if __name__ == '__main__':
    if sys.argv[1:2] == ['--worker']:
        worker(sys.argv[2], json.loads(sys.argv[3]))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--events', type=int, default=10000)
        parser.add_argument('--block', type=int, default=40)
        parser.add_argument('--turns', type=int, default=5)
        args = parser.parse_args()
        if not 1 <= args.block <= 200 or args.events * 96 // 100 < 80 * args.block or args.turns < 1:
            parser.error('need block 1..200, 96% of events >= 80 blocks, turns >= 1')
        with tempfile.TemporaryDirectory(prefix='Life-bench-') as name:
            print(json.dumps(run(Path(name).resolve(), args)), flush=True)
