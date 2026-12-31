"""Essential ZIPs from disposable, live desktop profiles."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

DESK = Path(__file__).resolve().parents[1]
CORE = Path(os.environ.get('HELENE_TREE_SRC') or DESK.parent / 'helene/core')
sys.path.insert(0, str(DESK))
from localharness import essential_backup as backup, life_storage


class LifeBackup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / 'program'
        self.tree = self.base / 'data #α'
        self.root.mkdir()
        (self.root / 'helene.json').write_text(json.dumps({'tree': str(self.tree)}))
        self.folder = backup.destination(self.root)
        self.state = self.tree / 'memory/.state'
        self.epoch = 'a' * 32
        self.active = self.state / 'epoch' / ('sql-' + self.epoch)
        self.active.mkdir(parents=True)
        (self.state / 'forks.mode').write_bytes(b'active\n')
        (self.state / 'forks.epoch').write_bytes((self.epoch + '\n').encode())
        (self.state / 'forks.archive-only.json').write_bytes(b'{}\n')
        self.day = self.tree / 'memory/life/events/2026-12-30.jsonl'
        self.day.parent.mkdir(parents=True)
        self.day.write_bytes(b'{"id":1}\n')
        self.path = self.state / 'forks2.sqlite3'
        self.db = self.enterContext(closing(sqlite3.connect(self.path, timeout=0)))
        self.db.execute('PRAGMA journal_mode=wal')
        self.db.execute('PRAGMA user_version=11')
        self.db.execute('CREATE TABLE control(id PRIMARY KEY, incarnation, status)')
        self.db.execute("INSERT INTO control VALUES(1,?,'ready')", (self.epoch,))
        self.db.execute('CREATE TABLE ev(id PRIMARY KEY)')
        self.db.execute('INSERT INTO ev VALUES(1)')
        self.db.commit()

    def test_committed_wal_and_empty_epoch_reopen_after_extract(self):
        self.assertEqual(self.folder, self.base / 'data #α-backups')
        self.assertGreater((self.state / 'forks2.sqlite3-wal').stat().st_size, 0)
        self.db.execute('INSERT INTO ev VALUES(2)')  # not committed
        result = backup.snapshot(self.root, self.folder, 'auto')
        restored = self.base / 'restored'
        with zipfile.ZipFile(result['path']) as saved:
            self.assertIsNone(saved.testzip())
            self.assertFalse(any(n.endswith(('-wal', '-shm', '-journal')) for n in saved.namelist()))
            self.assertEqual(result['files'], sum(not f.is_dir() for f in saved.infolist()))
            self.assertEqual(result['bytes'], sum(f.file_size for f in saved.infolist()))
            saved.extractall(restored)
        tree = restored / 'data'
        self.assertTrue((tree / self.active.relative_to(self.tree)).is_dir())
        with closing(sqlite3.connect(tree / self.path.relative_to(self.tree))) as db:
            self.assertEqual(db.execute('SELECT id FROM ev').fetchall(), [(1,)])
        self.assertEqual(life_storage.check_portable(tree, CORE), 'active')

    def during_copy(self, change):
        original = zipfile.ZipFile.open
        def observe(archive, name, *args, **kwargs):
            if name == 'data/memory/life/events/' + self.day.name:
                change()
            return original(archive, name, *args, **kwargs)
        with patch.object(zipfile.ZipFile, 'open', observe):
            return backup.snapshot(self.root, self.folder)

    def test_concurrent_append_keeps_old_archive_without_stalling_writer(self):
        prior = Path(backup.snapshot(self.root, self.folder)['path'])
        contents = prior.read_bytes()
        def append():
            with self.day.open('ab') as stream:
                stream.write(b'{"id":2}\n')
            self.db.execute('INSERT INTO ev VALUES(2)')
            self.db.commit()
        with self.assertRaisesRegex(ValueError, 'Life changed'):
            self.during_copy(append)
        self.assertEqual(self.db.execute('SELECT count(*) FROM ev').fetchone(), (2,))
        self.assertEqual(list(self.folder.iterdir()), [prior])
        self.assertEqual(prior.read_bytes(), contents)

    def test_detect_new_original_but_not_unrelated_memory_activity(self):
        other = self.day.with_name('2026-12-31.jsonl')
        with self.assertRaisesRegex(ValueError, 'Life changed'):
            self.during_copy(lambda: other.write_bytes(b'{"id":2}\n'))
        other.unlink()
        result = self.during_copy(lambda: (self.state / 'runner.json').write_bytes(b'{}'))
        self.assertTrue(Path(result['path']).is_file())

    def test_writer_can_commit_between_sql_steps_without_endless_restart(self):
        self.db.execute('CREATE TABLE body AS SELECT zeroblob(6000000) AS payload')
        self.db.commit()
        connect = sqlite3.connect
        copying = False
        writes = []
        def observe(*args, **kwargs):
            nonlocal copying
            copying = True
            return connect(*args, **kwargs)
        def progress():
            if copying:
                self.assertLess(len(writes), 3, 'backup keeps restarting')
                self.db.execute('INSERT INTO body VALUES(1)')
                self.db.commit()
                writes.append(1)
            return False
        with patch.object(sqlite3, 'connect', observe), self.assertRaisesRegex(ValueError, 'busy'):
            backup.snapshot(self.root, self.folder, stopped=progress)
        self.assertTrue(writes)
        self.assertFalse(list(self.folder.iterdir()))

    def test_incomplete_or_wrong_epoch_cannot_publish(self):
        for status, epoch in [('append', self.epoch), ('ready', 'b' * 32)]:
            self.db.execute('UPDATE control SET status=?,incarnation=?', (status, epoch))
            self.db.commit()
            with self.assertRaises(ValueError):
                backup.snapshot(self.root, self.folder)
        self.active.rmdir()
        with self.assertRaisesRegex(ValueError, 'epoch directory'):
            backup.snapshot(self.root, self.folder)
        self.assertFalse(list(self.folder.iterdir()))

    def test_missing_database_allowed_only_after_rollback(self):
        self.db.close()
        self.path.unlink()
        with self.assertRaises((ValueError, OSError)):
            backup.snapshot(self.root, self.folder)
        (self.state / 'forks.mode').write_bytes(b'legacy\n')
        self.assertTrue(backup.snapshot(self.root, self.folder)['ok'])


class ReopenLife(unittest.TestCase):
    def test_running_core_then_offline_verify_on_another_path(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            tree, root = home / 'profile', home / 'program'
            root.mkdir()
            (tree / 'memory').mkdir(parents=True)
            config = root / 'helene.json'
            env = {k:v for k,v in os.environ.items() if k.upper() in {
                'PATH', 'WINDIR', 'SYSTEMROOT', 'LANG', 'COMSPEC', 'SYSTEMDRIVE', 'PATHEXT', 'PROCESSOR_ARCHITECTURE'}}
            env.update({k:temp for k in ('TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA')})
            env.update(PYTHON_DOTENV_DISABLED='1', PRAXIS_ACTIVITY_RAM='0', HELENE_CONFIG=str(config))
            paths = [DESK, DESK/'localharness', CORE, CORE/'pyhands', DESK.parent/'praxis']
            setup = f'''import sys, os
from pathlib import Path
sys.path[:0] = {list(map(str, paths))!r}
import sitecustomize
import memory_life as ml, forks_service as svc
from localharness import essential_backup as backup
assert ml.MEM_DIR.resolve() == Path(os.environ['PRAXIS_BASE']) / 'memory'
root = Path(os.environ['HELENE_CONFIG']).parent
'''
            def run(profile, body):
                config.write_text(json.dumps({'tree':str(profile)}))
                child = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', '-c', setup + body],
                    cwd=home, capture_output=True, timeout=60, env=dict(env, PRAXIS_BASE=str(profile),
                        HELENE_TREE=str(profile), TELEGRAM_SESSION=str(profile/'offline')))
                self.assertEqual(child.returncode, 0, child.stderr.decode('utf8', 'replace'))
            run(tree, '''svc.maintain('enable')
with svc.service():
    ml.record_message('window', 'example', actor='Local', direction='in', source='window',
                      source_id='note:example', is_dm=True, dedupe_key='window:note:example:in')
    backup.snapshot(root, backup.destination(root))
''')
            with zipfile.ZipFile(next(backup.destination(root).glob('*.zip'))) as saved:
                saved.extractall(home / 'restored')
            run(home / 'restored/data', '''assert svc.maintain('verify')['verified']
with svc.service():
    assert [r['line'] for r in ml.hot_records('window')] == ['example']
''')
