"""Offline clean-switch commit, failed retirement and POSIX lease transfer."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import app_migration, clean_update as clean, migration_lifecycle as lifecycle
from localharness import migration_posix, package_notice as notice, program_state, session_host
from localharness.package_notice import read, write


class Handoff(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.old, self.new, self.data = base/'Previous', base/'Helene 3.7.1', base/'data'
        self.data.mkdir()
        for root, version in [(self.old, '3.7.0'), (self.new, '3.7.1')]:
            (root/'tree').mkdir(parents=True)
            write(root/'python-app.json', {'format':'helene-python-app.v1', 'version':version})
        write(self.old/'helene.json', {'tree':str(self.data), 'code':'tree', 'mode':'local'})
        notice.observe(self.data, self.old, {})
        self.enterContext(patch('localharness.portable_profile.default_data', return_value=base/'default/data'))
        self.enterContext(patch('localharness.login_migration.commit', return_value={}))
        for name in ('stop', 'cleanup_installation', 'install_shortcuts'):
            self.enterContext(patch.object(lifecycle, name, return_value={}))
        self.processes = self.enterContext(patch.object(migration_posix, '_processes', return_value=[]))
        if os.name == 'nt':
            self.enterContext(patch.object(lifecycle, 'quiescent', return_value=True))
        self.value = clean.prepare(self.old, self.new)
        self.path = self.new/'python-migration.json'

    def acknowledge(self):
        agent = dict(id='main', tree=str(self.data), channel_pid=101, runner_pid=102, code=str(self.new/'tree'))
        return app_migration.confirm_started(self.new, self.value['note']['id'], proof=dict(agent, agents=[agent]))

    def test_committed_cleanup_error_does_not_hide_notice_or_lose_retry_cursor(self):
        args = NS(old=self.old, new=self.new, browser=False, job=None)
        def launch(*unused, **kw):
            self.acknowledge()
            self.assertIs(notice.observe(self.data, self.new, {}), False)
            return NS(poll=lambda:None)
        with patch.object(clean, 'startup_helper', return_value={}), patch.object(clean.subprocess, 'Popen', side_effect=launch), \
                patch.object(lifecycle, 'cleanup_installation', side_effect=OSError('fixture cleanup failure')):
            with self.assertRaisesRegex(OSError, 'fixture cleanup failure'):
                clean.run(args, self.value, None, lambda:False)
        note = read(self.path)
        self.assertEqual(note['state'], 'retiring_old')
        self.assertTrue(note['cleanup_errors'])
        self.assertTrue(self.old.is_dir())
        for change in ({'id':'other'}, {'state':'failed_before_retirement'}, {'startup_proof':{}},
                       {'old_root':str(self.new)}, {'cleanup_committed':None}, {'cleanup_errors':[]}):
            with self.subTest(change=change):
                write(self.path, dict(note, **change))
                self.assertIs(notice.observe(self.data, self.new, {}), False)
                self.assertIsNone(notice.pending(self.data))
        write(self.path, note)
        manifest = read(self.new/'python-app.json')
        write(self.new/'python-app.json', dict(manifest, version='3.7.2'))
        self.assertIs(notice.observe(self.data, self.new, {}), False)
        write(self.new/'python-app.json', manifest)
        notice.observe(self.data, self.new, {})
        letter = notice.pending(self.data)
        self.assertEqual((letter['from_version'], letter['to_version']), ('3.7.0', '3.7.1'))
        notice.mark(self.data, letter, done=True)
        with patch.object(clean.subprocess, 'Popen', side_effect=AssertionError('no new launch')):
            self.assertEqual(clean.run(args, self.value, None, lambda:False), 0)
        self.assertFalse(self.old.exists())
        notice.observe(self.data, self.new, {})
        self.assertIsNone(notice.pending(self.data))

    @unittest.skipIf(os.name == 'nt', 'POSIX flock')
    def test_shared_lease_requires_actual_new_supervisor_and_same_descriptor(self):
        from localharness.posix_process import tree_hold
        with tree_hold(self.data), self.assertRaises(RuntimeError):
            clean.relocate(self.old, self.new, self.value)
        clean.relocate(self.old, self.new, self.value)
        note = self.acknowledge()
        generation = dict(tree=str(self.data), pid=99, birth=1.25, generation='synthetic')
        descriptor = dict(generation, format=session_host.FORMAT, program=str(self.new), state='running')
        write(program_state.directory(self.new, 'desktop-supervisor')/'session-location.json', generation)
        control = session_host.control_path(self.new)
        write(control, descriptor)
        pids = dict(channel=101, runner=102)
        owner = NS(status=lambda:{'agents':{'main':{'pids':pids}}})
        host = NS(root=self.new, migration_request=None, owner=owner, descriptor=descriptor, stop=threading.Event())
        def rpc(target, action, args, *, timeout):
            self.assertEqual(target, descriptor)
            return session_host.Host.dispatch(host, action, args)
        def refused():
            with self.assertRaises(RuntimeError):clean.finish(self.old, self.new, note)
            self.assertTrue(self.old.is_dir())
            self.assertEqual(read(self.path)['state'], 'new_app_started')
        with patch.object(session_host, 'process_state', return_value='alive') as live, \
                patch.object(session_host, '_rpc', side_effect=rpc), tree_hold(self.data):
            with self.assertRaises(RuntimeError):migration_posix.quiescent(self.old)
            live.return_value = 'unknown'; refused(); live.return_value = 'alive'
            for mismatch in ({'generation':'other'}, {'program':str(self.old)}, {'birth':7.5}):
                write(control, dict(descriptor, **mismatch)); refused()
            write(control, descriptor)
            pids['channel'] = 999; refused(); pids['channel'] = 101
            self.processes.return_value = [(NS(pid=5), {'create_time':1.0})]; refused()
            self.processes.return_value = []
            lock = self.data/'.desktop-owner.lock'
            lock.rename(self.data/'original')
            # An unrelated holder on a replaced inode must not count as NEW.
            import fcntl
            with lock.open('wb') as other:
                fcntl.flock(other, fcntl.LOCK_EX|fcntl.LOCK_NB)
                refused()
            (self.data/'original').replace(lock)
            clean.finish(self.old, self.new, note)
            self.assertFalse(self.old.exists())
            self.assertFalse(migration_posix.owner_lease_available(lock))
            self.assertEqual(read(self.path)['state'], 'completed')


if __name__ == '__main__':unittest.main()
