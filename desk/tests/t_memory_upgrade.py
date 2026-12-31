"""Exercise the runner admission and a hard exit on both sides of cutover."""
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import memory_life
import pytest
from localharness import life_storage, memory_upgrade


@pytest.fixture
def profile(tmp_path):
    core = Path(memory_life.__file__).resolve().parent
    app = Path(life_storage.__file__).resolve().parents[1]
    tree = tmp_path / 'profile'
    (tree / 'memory').mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        'PATH', 'WINDIR', 'SYSTEMROOT', 'LANG', 'COMSPEC', 'SYSTEMDRIVE', 'PATHEXT', 'PROCESSOR_ARCHITECTURE'}}
    env.update({k: str(tmp_path) for k in ('TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA')})
    env.update(PRAXIS_BASE=str(tree), HELENE_CONFIG=str(tmp_path/'offline.json'), PRAXIS_ACTIVITY_RAM='0',
               PYTHON_DOTENV_DISABLED='1', TELEGRAM_SESSION=str(tree/'offline'))
    prefix = f'''import sys, os, json
from pathlib import Path
core,app,tree=map(Path, {list(map(str, (core, app, tree)))!r})
sys.path[:0]=[str(app),str(app/'localharness'),str(core),str(core/'pyhands')]
import sitecustomize
import memory_life as ml, forks_service as svc, forks_runtime as fr
from localharness import boot, memory_upgrade, life_storage
assert ml.MEM_DIR.resolve() == tree / 'memory'
def record(text):
    ml.record_message('window',text,actor='Local',direction='in',source='window',source_id='note:'+text,
                      is_dm=True,dedupe_key='window:note:'+text+':in')
def start():
    assert not boot.claim_tree(tree)
    return life_storage.start(core,tree,{{}},upgrade=True)
'''
    def run(body, code=0, home=tree):
        script = prefix.replace(repr(str(tree)), repr(str(home))) + body
        proc = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', '-c', script],
                              cwd=tmp_path, env=dict(env, PRAXIS_BASE=str(home)), capture_output=True, timeout=120)
        assert proc.returncode == code, proc.stderr.decode('utf8', 'replace')
    return tree, run


def test_real_runner_moves_and_rejects_foreign_epoch(profile):
    from deskd import control
    tree, run = profile
    run('''record('first')
from localharness import runner
assert not runner.boot.claim_tree(tree)
runner._load_tree(core,tree,{},upgrade=True)
assert fr.active() is not None
''')
    other = tree.with_name('another')
    run("assert start() is not None; record('different')", home=other)
    moved = tree.rename(tree.with_name('Переезд агента'))
    run("assert start() is not None; record('next')", home=moved)
    assert control.fold_state(moved, 'window')['hot'] == 2
    run("assert start() is not None; assert [r['line'] for r in ml.hot_records('window')]==['first','next']", home=moved)
    db = 'memory/.state/forks2.sqlite3'
    import shutil
    shutil.copyfile(other/db, moved/db)
    with pytest.raises(RuntimeError):
        life_storage.check_portable(moved, Path(memory_life.__file__).parent)
    assert control.fold_state(moved,'window')['hot'] is None
    run('start()', 3, home=moved)


def test_first_start_and_manual_rollback(profile):
    tree, run = profile
    run('''record('before')
from localharness import runner
assert runner.boot is boot
steps=[]
original=memory_upgrade.write
def observe(path, value):
    original(path,value)
    steps.append(memory_upgrade.status(tree,os.getpid())['percent'])
    assert memory_upgrade.status(tree,os.getpid()+1) is None
memory_upgrade.write=observe
assert start() is fr.active() is not None
assert steps == sorted(set(steps)) and steps[0]==0 and 80 in steps and steps[-1]==100
assert memory_upgrade.status(tree,os.getpid()) is None
record('after')
''')
    state = tree/'memory/.state'
    with zipfile.ZipFile(state/'life-before-sql.zip') as archive:
        raw = b''.join(archive.read(k) for k in archive.namelist() if k.endswith('.jsonl'))
        assert b'before' in raw and b'after' not in raw
    run('''assert start() is not None
assert [r['line'] for r in ml.hot_records('window')] == ['before','after']
''')
    run("assert svc.maintain('rollback')['mode']=='legacy'")
    run("assert start() is None; assert not memory_upgrade.retry(tree)")
    assert (state/'forks.mode').read_bytes() == b'legacy\n'


@pytest.mark.parametrize('point', ['import', 'legacy', 'epoch', 'active'])
def test_hard_exit_then_reopen(profile, point):
    tree, run = profile
    run(f'''record('before')
point={point!r}
original=svc.replace_text
def crash(path, text, *a, **kw):
    original(path,text,*a,**kw)
    if (path.name=='forks.mode' and text.strip()==point) or (path.name=='forks.epoch' and point=='epoch'):
        os._exit(22)
svc.replace_text=crash
if point=='import':
    fr.Store.verify_projection=lambda self:os._exit(22)
start()
''', 22)
    if point != 'active':
        run('''assert start() is None
assert memory_upgrade.status(tree,os.getpid())['state']=='failed'
record('during')
''')
        assert memory_upgrade.retry(tree) and not memory_upgrade.retry(tree)
    expected = ['before'] if point == 'active' else ['before','during']
    run(f'''assert start() is not None
assert [r['line'] for r in ml.hot_records('window')]=={expected!r}
''')
    run("assert svc.maintain('verify')['mode']=='active'")
    if point == 'active':
        run("assert svc.maintain('rollback')['mode']=='legacy'")
        run('assert start() is None; assert not memory_upgrade.retry(tree)')
    else:
        assert len(list((tree/'memory/.state').glob('life-before-sql*.zip'))) == 2


def test_staged_copy_recovers_sqlite_rollback_journal(profile):
    tree, run = profile
    run("assert start() is not None; record('one')")
    run('''import sqlite3
db = sqlite3.connect(tree/'memory/.state/forks2.sqlite3')
assert db.execute('pragma journal_mode=delete').fetchone()[0] == 'delete'
db.execute('pragma cache_size=3')
db.execute('begin immediate')
db.execute("UPDATE control SET status='stale'")
db.execute('CREATE TABLE never_committed(data)')
db.execute('INSERT INTO never_committed VALUES(zeroblob(524288))')
os._exit(22)
''', 22)
    core = Path(memory_life.__file__).resolve().parent
    assert (tree/'memory/.state/forks2.sqlite3-journal').is_file()
    with pytest.raises(RuntimeError):
        life_storage.check_portable(tree, core)
    assert life_storage.check_portable(tree, core, recover=True) == 'active'
    run("assert start() is not None; assert [r['line'] for r in ml.hot_records('window')] == ['one']")


def test_empty_birth_and_missing_database(profile):
    tree, run = profile
    run("assert start() is not None; record('one')")
    state = tree/'memory/.state'
    (state/'forks2.sqlite3').unlink()
    run('start()', 3)
    assert (state/'forks.mode').read_bytes() == b'active\n'


def test_missing_reply_mirror_stays_visible_on_files(profile):
    tree, run = profile
    run('''from localharness import runner, transport
from unittest.mock import patch
desk = transport.Desk(tree, 'window', 'Owner', 'Window', ml)
with patch.object(ml, 'record_message', side_effect=OSError('mirror')):
    assert desk.deliver_once('sent first', key='reply:first')
assert start() is None
assert memory_upgrade.status(tree,os.getpid())['state']=='failed'
runner._tree, runner._life = tree, ml
record('new')
history, current = runner._dialogue('window', continuation={})
assert any('sent first' in r['content'] for r in history), history
assert 'new' in current
''')


@pytest.mark.parametrize('missing', [False, True])
def test_window_delivery_after_a_fold(profile, missing):
    tree, run = profile
    run('missing='+repr(missing)+'''\nfrom localharness import runner, transport
from unittest.mock import patch
desk = transport.Desk(tree, 'window', 'Owner', 'Window', ml)
desk.deliver_once('first', key='reply:first')
event, = ml.hot_records('window')
row = json.loads(next(ml.EVENTS_DIR.glob('*.jsonl')).read_bytes())
ml._write_compact('window', {'summary':'past'}, tier=1, depth=1, source_events=[event['id']],
                  source_compacts=[], event_count=1, continued=False, first_ts=row['ts'], last_ts=row['ts'])
assert ml.rebuild_state('window')['frontier']
if missing:
    with patch.object(ml, 'record_message', side_effect=OSError('mirror')):
        desk.deliver_once('second', key='reply:second')
store = start()
assert (store is None) == missing
runner._tree, runner._life = tree, ml
record('new')
history, current = runner._dialogue('window')
assert ('second' in str(history)) == missing
assert 'new' in current
''')


@pytest.mark.parametrize('hook', [False, True])
def test_covered_media_delivery_is_not_a_lost_reply(profile, hook):
    tree, run = profile
    run('hook='+repr(hook)+'''\nfrom localharness import transport
desk = transport.Desk(tree, 'window', 'Owner', 'Window', ml)
(tree/'media').mkdir()
(tree/'media/test.txt').write_bytes(b'test')
if hook:
    from types import SimpleNamespace
    agent = SimpleNamespace(_TELETHON={})
    transport.install(agent, SimpleNamespace(tree=tree, speaker='Owner', current=lambda _: desk))
    agent._TELETHON['send_file'](tree/'media/test.txt', caption='caption')
else:
    desk.deliver('caption', media_path='media/test.txt', media_kind='file')
row = json.loads(next(ml.EVENTS_DIR.glob('*.jsonl')).read_bytes())
assert row['source_id'] and desk.rows()[0]['source_id'] == row['source_id']
ml._write_compact('window', {'summary':'past'}, tier=1, depth=1, source_events=[row['id']],
                  source_compacts=[], event_count=1, continued=False, first_ts=row['ts'], last_ts=row['ts'])
assert ml.rebuild_state('window')['frontier']
assert start() is not None
assert not ml.hot_records('window')
''')


def test_legacy_caption_without_archive_id_keeps_file_reader(profile):
    tree, run = profile
    run('''from localharness import transport
desk = transport.Desk(tree, 'window', 'Owner', 'Window', ml)
(tree/'media').mkdir()
(tree/'media/test.txt').write_bytes(b'test')
desk.archive('caption', outgoing=True, media_path='media/test.txt', media_kind='file')
desk.life('caption', direction='out', actor=desk.agent_name, source_id='file-123')
row = json.loads(next(ml.EVENTS_DIR.glob('*.jsonl')).read_bytes())
assert row['source_id'] and not desk.rows()[0].get('source_id')
ml._write_compact('window', {'summary':'past'}, tier=1, depth=1, source_events=[row['id']],
                  source_compacts=[], event_count=1, continued=False, first_ts=row['ts'], last_ts=row['ts'])
assert ml.rebuild_state('window')['frontier']
assert start() is None
assert memory_upgrade.status(tree,os.getpid())['state']=='failed'
assert desk.rows()[0]['text'] == 'caption'
assert (tree/'media/test.txt').read_bytes() == b'test'
''')


@pytest.mark.parametrize('bad', ['epoch/window.json', 'group_wakes.json'])
def test_invalid_legacy_object_never_publishes_sql(profile, bad):
    tree, run = profile
    invalid = tree/'memory/.state'/bad
    invalid.parent.mkdir(parents=True, exist_ok=True)
    invalid.write_bytes(b'[]')
    run('''record('before')
assert start() is None
assert memory_upgrade.status(tree,os.getpid())['state']=='failed'
assert [r['line'] for r in ml.hot_records('window')] == ['before']
''')
    assert invalid.read_bytes() == b'[]'


def test_pending_revision_and_no_custody(profile):
    tree, run = profile
    run('''record('revision')
memory_upgrade.prepare(tree,svc)
assert memory_upgrade.retry(tree)
from deskd import telegram_revisions
telegram_revisions.before(tree,'100','101',2,1)
assert start() is None
assert not (tree/'memory/.state/forks2.sqlite3').exists()
telegram_revisions.complete(tree,'100','101',2,1)
''')
    run('assert start() is None')
    assert memory_upgrade.retry(tree)
    run('assert start() is not None')


def _failed_desktop_import(profile, stage='deferred'):
    tree, run = profile
    run('''record('before')
from unittest.mock import patch
with patch.object(svc, '_check_accounts', side_effect=RuntimeError('unidentified Bot API DM; reconcile the profile offline')):
    assert start() is None
assert svc._mode(tree/'memory') == 'off'
record('during')
''')
    state = tree/'memory/.state'
    path = state/'life-upgrade.json'
    note = json.loads(path.read_bytes())
    assert note['state'] == 'failed' and note['stage'] == 'deferred'
    # 4.0.0 stored only these four fields; the next boot rewrote the stage.
    path.write_text(json.dumps(dict(pid=note['pid'], state='failed', percent=0, stage=stage)))
    return state


@pytest.mark.parametrize('stage', ['deferred', 'interrupted'])
def test_upgrade_retries_old_checked_desktop_failure(profile, stage):
    tree, run = profile
    state = _failed_desktop_import(profile, stage)
    db = (state/'forks2.sqlite3').read_bytes()
    run('''assert start() is not None
assert [r['line'] for r in ml.hot_records('window')] == ['before', 'during']
assert memory_upgrade.status(tree,os.getpid()) is None
''')
    retired, = state.glob('forks-retired-*/forks2.sqlite3')
    assert retired.read_bytes() == db
    assert len(list(state.glob('life-before-sql*.zip'))) == 2
    run("assert svc.maintain('rollback')['mode']=='legacy'")
    (state/'life-upgrade.json').write_text(json.dumps(dict(pid=42, state='failed', percent=0, stage=stage)))
    run('assert start() is None')
    assert (state/'forks.mode').read_bytes() == b'legacy\n'


@pytest.mark.parametrize('crash', [False, True])
def test_old_desktop_retry_is_consumed_before_work(profile, crash):
    tree, run = profile
    state = _failed_desktop_import(profile)
    if crash:
        run('svc.maintain=lambda *a, **k: os._exit(22)\nstart()', 22)
    else:
        run('''from unittest.mock import patch
with patch.object(svc, '_check_accounts', side_effect=RuntimeError('still incompatible')):
    assert start() is None
''')
    for _ in range(2):
        run('''from unittest.mock import patch
with patch.object(svc, 'maintain', side_effect=AssertionError('unexpected retry')):
    assert start() is None
assert memory_upgrade.status(tree,os.getpid())['state'] == 'failed'
''')
    assert len(list(state.glob('life-before-sql*.zip'))) == (1 if crash else 2)
    assert memory_upgrade.retry(tree)
    run('assert start() is not None')


@pytest.mark.parametrize('manual', ['db', 'sidecar', 'no-backup', 'no-note'])
def test_never_auto_retry_independent_projection(profile, manual):
    tree, run = profile
    state = _failed_desktop_import(profile)
    db = state/'forks2.sqlite3'
    if manual == 'db':
        db.write_bytes(b'manually staged')
        os.utime(db, (1, 1))
    elif manual == 'sidecar':
        (state/'forks2.sqlite3-wal').write_bytes(b'manually staged')
    elif manual == 'no-backup':
        (state/'life-before-sql.zip').unlink()
    else:
        (state/'life-upgrade.json').unlink()
    snapshot = {p.name: p.read_bytes() for p in state.glob('forks2.sqlite3*')}
    run('''from unittest.mock import patch
with patch.object(svc, 'maintain', side_effect=AssertionError('not ours')):
    assert start() is None
''')
    assert {p.name: p.read_bytes() for p in state.glob('forks2.sqlite3*')} == snapshot


def test_upgrade_diagnostics_do_not_log_private_detail(profile):
    tree, run = profile
    run('''from unittest.mock import patch
from unittest import TestCase
record('private text')
assert not boot.claim_tree(tree)
with TestCase().assertLogs(memory_upgrade.log, level='WARNING') as logs:
    with patch.object(memory_upgrade, '_check_window', side_effect=RuntimeError('Window reply missing from Life: private room')):
        memory_upgrade.prepare(tree,svc)
    assert memory_upgrade.retry(tree)
    with patch.object(svc, '_check_accounts', side_effect=RuntimeError('mixed Telegram DM identities; reconcile the profile offline')):
        memory_upgrade.prepare(tree,svc)
assert 'stage=window reason=missing-window-reply' in logs.output[0]
assert 'stage=verify reason=mixed-dm-identities' in logs.output[1]
assert 'private' not in str(logs.output) and str(tree) not in str(logs.output)
''')
