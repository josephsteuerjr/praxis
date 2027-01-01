"""Local-only Life maintenance: a composed reader, the real CLI and stopped profiles."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import patch
import zipfile

import pytest

DESK = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(DESK), *sys.path]):
    from localharness import life_switch, desktop_supervisor, private_files


@pytest.fixture(scope='module')
def core(tmp_path_factory):
    with patch.object(sys, 'path', [str(DESK / 'installer'), *sys.path]):
        from portable_sources import compose_core
        files, _ = compose_core(DESK.parent)
    code = tmp_path_factory.mktemp('switch-core')
    for name, entry in files.items():
        path = code / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(entry.data)
    assert life_switch.supported(code)
    return code


class Profile:
    def __init__(self, base, core, *, legacy_home=False):
        self.base = base
        home = self.base / 'Helene'
        self.tree = home if legacy_home else home / 'data #α'
        self.config = home / 'desktop/helene.json'
        self.backups = self.config.parent / 'life-backups'
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({'tree': str(self.tree), 'code': str(core)}), encoding='utf8')
        self.state = self.tree / 'memory/.state'
        self.state.mkdir(parents=True)
        self.db = self.state / 'forks2.sqlite3'
        self.marker = self.state / 'forks.mode'
        self.env = {k:v for k,v in os.environ.items() if k.upper() in {
            'PATH', 'WINDIR', 'SYSTEMROOT', 'LANG', 'COMSPEC', 'SYSTEMDRIVE', 'PATHEXT', 'PROCESSOR_ARCHITECTURE'}}
        self.env.update({k:str(base) for k in ('TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA')})
        self.env.update(PYTHON_DOTENV_DISABLED='1', PRAXIS_ACTIVITY_RAM='0', HELENE_CONFIG=str(self.config),
                        TELEGRAM_SESSION=str(self.tree / 'offline'), PRAXIS_BASE=str(self.tree))
        paths = [DESK, DESK / 'localharness', core, core / 'pyhands']
        self.setup = f'''import sys, os, json
from pathlib import Path
sys.path[:0] = {list(map(str, paths))!r}
import sitecustomize
import memory_life as life, forks_service as svc
from localharness import life_switch
assert life.MEM_DIR.resolve() == Path(os.environ['PRAXIS_BASE']) / 'memory'
'''

    def run(self, *args):
        done = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', *args], env=self.env,
                              cwd=self.base, capture_output=True, timeout=90)
        assert done.returncode == 0, done.stderr.decode('utf8', 'replace')
        return done.stdout.decode('utf8')

    def record(self, expected, message=None, *, sql=False):
        self.run('-c', self.setup + f'''with svc.service() as store:
    assert (store is not None) == {sql!r}
    actual = [r['line'] for r in life.hot_records('window')]
    assert actual == {expected!r}, actual
    value = {message!r}
    if value:
        life.record_message('window', value, actor='Local', direction='in', source='window',
                            source_id='note:'+value, is_dm=True, dedupe_key='window:note:'+value+':in')
''')

    def switch(self, target, *, ok=True, inject=''):
        args = ['--config', str(self.config), '--expect-tree', str(self.tree), '--backup-dir',
                str(self.backups), '--target', target]
        if inject:
            raw = self.run('-c', self.setup + inject + f'\nlife_switch.main({args!r})')
        else:
            raw = self.run(str(DESK / 'localharness/life_switch.py'), *args)
        result = json.loads(raw.splitlines()[-1])
        assert result['ok'] is ok, result
        assert result['mode'] == life_switch.status(self.tree)
        if ok:
            assert result['mode'] == target and not result['error']
            assert Path(result['backup']).is_file()
        return result


def test_writes_on_each_side_and_verified_private_backups(tmp_path, core):
    p = Profile(tmp_path, core, legacy_home=True)
    (p.tree / 'agents/another').mkdir(parents=True)
    (p.tree / 'agents/another/secret').write_bytes(b'other agent')
    (p.tree / '.hidden').write_bytes(b'private fixture')
    (p.tree / 'empty').mkdir()
    (p.tree / 'memory/runs').mkdir()
    (p.tree / 'memory/runs/test.log').write_bytes(b'run log')
    p.record([], 'before')
    p.switch('sqlite')
    p.record(['before'], 'during', sql=True)
    old_epoch = (p.state / 'forks.epoch').read_bytes()
    result = p.switch('files')
    backup = Path(result['backup'])
    assert backup.parent == p.backups
    if os.name == 'nt':
        windows = private_files._Windows()
        handle = windows.open(backup)
        try:
            windows.verify(handle)
        finally:
            windows.k.CloseHandle(handle)
    else:
        assert backup.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(backup) as z:
        assert z.testzip() is None
        assert z.read('helene.json') == p.config.read_bytes()
        assert z.read('data/memory/.state/forks.mode') == b'active\n'
        assert z.read('data/.hidden') == b'private fixture'
        assert z.read('data/memory/runs/test.log') == b'run log'
        assert 'data/empty/' in z.namelist()
        assert not any(n.startswith(('data/desktop/', 'data/agents/')) for n in z.namelist())
        assert 'data/.desktop-owner.lock' not in z.namelist()
        assert 'data/memory/.state/harness.lock' not in z.namelist()
        z.extractall(tmp_path / 'restore')
    p.run('-c', p.setup + '''import memory_life as ml
from localharness import boot, memory_upgrade
with boot.birth_custody(ml.MEM_DIR.parent):
    memory_upgrade.prepare(ml.MEM_DIR.parent, svc, {})
    assert svc._mode(ml.MEM_DIR) == 'legacy'
''')
    p.record(['before', 'during'], 'after')
    p.switch('sqlite')
    assert (p.state / 'forks.epoch').read_bytes() != old_epoch
    assert list(p.state.glob('forks-retired-*/forks2.sqlite3'))
    p.record(['before', 'during', 'after'], sql=True)
    assert len(list(p.backups.iterdir())) == 3
    p.env['PRAXIS_BASE'] = str(tmp_path / 'restore/data')
    p.record(['before', 'during'], sql=True)


def test_real_desktop_and_core_leases(tmp_path, core):
    p = Profile(tmp_path, core)
    with desktop_supervisor._tree_hold(p.tree) as clean:
        assert p.switch('sqlite', ok=False)['error'] == 'busy'
        clean()
    p.switch('sqlite', inject='''
from localharness import desktop_supervisor, boot
snapshot = life_switch._snapshot
seen = []
def check():
    try:
        with svc._lease(life.MEM_DIR, offline=False):
            raise AssertionError('online admitted during switch')
    except RuntimeError as err:
        assert 'maintenance' in str(err)
    assert boot.tree_lock_path(life.MEM_DIR.parent).is_file()
    try:
        with desktop_supervisor._tree_hold(life.MEM_DIR.parent):
            raise AssertionError('second desktop admitted')
    except (RuntimeError, BlockingIOError):
        pass
    seen.append(True)
def spy(*args):
    check()
    return snapshot(*args)
life_switch._snapshot = spy
original = svc._maintain_locked
def maintain(*args, **kwargs):
    if args[2] == 'verify':
        assert seen
        check()
    return original(*args, **kwargs)
svc._maintain_locked = maintain
''')


def test_refuse_backup_mismatch_pending_edits_and_broken_active(tmp_path, core):
    p = Profile(tmp_path, core)
    result = p.switch('sqlite', ok=False, inject='''
original = life_switch._verify_zip
def damaged(archive, entries):
    archive.write_bytes(b'not a zip')
    original(archive, entries)
life_switch._verify_zip = damaged
''')
    assert result['error'] == 'backup' and not result['backup']
    assert not list(p.backups.iterdir()) and not p.marker.exists()
    p.switch('sqlite')
    p.run('-c', p.setup + '''from deskd import telegram_revisions as tr
tr.before(life.MEM_DIR.parent, '100', '101', 2, 1)
''')
    assert p.switch('files', ok=False)['error'] == 'pending'
    p.run('-c', p.setup + '''from deskd import telegram_revisions as tr
tr.complete(life.MEM_DIR.parent, '100', '101', 2, 1)
''')
    with closing(sqlite3.connect(p.db)) as db:
        db.execute("UPDATE control SET status='append',intent='broken'")
        db.commit()
    refused = p.switch('files', ok=False)
    assert refused['backup'] and p.marker.read_bytes() == b'active\n'
    p.db.unlink()
    assert p.switch('files', ok=False)['mode'] == 'unknown'
    assert not p.db.exists()
    for marker in (b'rollback\n', b'damaged', None):
        if marker is None:
            p.marker.unlink()
        else:
            p.marker.write_bytes(marker)
        for target in ('files', 'sqlite'):
            assert p.switch(target, ok=False)['mode'] == 'unknown'
            assert not p.db.exists()


def test_wrong_profile_unclaimed_stage_and_failed_reopen(tmp_path, core):
    p = Profile(tmp_path, core)
    config = p.config.read_bytes()
    p.config.write_bytes(json.dumps({'tree': str(tmp_path / 'other')}).encode())
    assert p.switch('sqlite', ok=False)['error'] == 'profile'
    assert not (p.tree / '.desktop-owner.lock').exists()
    p.config.write_bytes(config)
    p.db.write_bytes(b'independent stage')
    assert p.switch('sqlite', ok=False)['mode'] == 'unknown'
    assert p.db.read_bytes() == b'independent stage'
    p.db.unlink()
    result = p.switch('sqlite', ok=False, inject='''
original = svc._maintain_locked
def fail(*args, **kwargs):
    if args[2] == 'verify':
        raise RuntimeError('post-cut refusal')
    return original(*args, **kwargs)
svc._maintain_locked = fail
''')
    assert result['error'] == 'verify' and result['mode'] == 'sqlite'
    assert Path(result['backup']).is_file()
    assert p.marker.read_bytes() == b'active\n'
