"""Current Life after an update: cold server snapshot -> resumed desktop return.

The Linux tests use the real host helpers, simulating only Docker responses and
SSH/SFTP transport. Every profile lives inside the temporary directory.
"""
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import t_server_return_1211 as fixture

back = fixture.back
write = fixture.write
VERSION = '3.10.0'
PROFILE = 'memory/.control/profile-identity.json'
SQL = 'memory/.state/forks2.sqlite3'


def readers(root):
    write(root / 'tree/forks_runtime.py', 'PORTABLE_LIFE=1\nVERSION=11\n')
    for path in ('tree/forks_service.py', 'app/localharness/runner.py', 'app/localharness/life_storage.py'):
        write(root / path, '# current reader\n')
    write(root / 'helene-build.json', json.dumps({'version': VERSION}))


def enroll(data):
    epoch = 'c' * 32
    state = (data / SQL).parent
    write(data / PROFILE, '{"id":"atlas"}')
    write(state / 'forks.mode', 'active\n')
    write(state / 'forks.service', 'enrolled\n')
    write(state / 'forks.epoch', epoch + '\n')
    write(state / 'forks.archive-only.json', '{}\n')
    write(state / 'epoch' / ('sql-' + epoch) / 'room.json', '{"pending_id":"later"}')
    with closing(sqlite3.connect(data / SQL)) as db:
        db.execute('PRAGMA user_version=11')
        db.execute('CREATE TABLE control(id,incarnation,status,root)')
        db.execute("INSERT INTO control VALUES(1,?,'ready','/opt/helene/data/memory')", (epoch,))
        db.execute('CREATE TABLE test_messages(id INTEGER PRIMARY KEY, message TEXT)')
        db.execute("INSERT INTO test_messages VALUES(1, 'desktop')")
        db.commit()


class Local(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=root / 'user'))
        self.enterContext(patch.object(back.transfer.owner_stop, 'stopped', return_value=True))
        self.scene = fixture.Scenario(root)
        self.remote = root / 'installation'
        self.row = dict(self.scene.row, version='3.9.0')
        self.config = self.scene.config
        self.program = self.scene.program
        self.old = self.scene.data
        readers(self.program)
        readers(self.remote)
        enroll(self.old)
        enroll(self.remote / 'data')
        back.transfer.save_transfer(self.config, self.row)

    def prepare(self, **changes):
        identity = '0123456789abcdef'
        meta = dict(format='helene.return.v1', transfer_id=self.row['id'], return_id=identity,
                    archive_sha=self.row['archive_sha'], projects=[], version=VERSION, config={})
        meta.update(changes)
        payload = back.places(self.config, identity)['payload'] / 'payload.zip'
        receipt = fixture.carry_payload.create(payload, {'data': self.remote / 'data', 'code': self.remote / 'tree',
                                                        'app': self.remote / 'app'}, metadata=meta)
        state = {'id': identity, 'phase': 'downloaded', 'projects': [], 'remote': {
            'format': meta['format'], 'version': VERSION, 'sha256': receipt['sha256']}}
        back.transfer.save_transfer(self.config, {**self.row, 'return': state})
        return state

    def bring(self):
        return back.run(self.scene.raw, self.config, self.program)

    def test_interrupted_return_allows_window_not_migration_or_runner_admission(self):
        from localharness import session_host
        from localharness.python_controller import Controller
        host = object.__new__(session_host.Host)
        host.root = self.program
        host.stop = threading.Event()
        owner = host.owner = Controller(self.program, Mock())
        owner.readiness = Mock(side_effect=RuntimeError('channel stopped'))
        def verify():
            self.assertEqual(host.dispatch('readiness', {'agent': 'main', 'window': True}), {'control_only': True})
            for args in ({}, {'require_runner': True, 'window': True}):
                with self.assertRaisesRegex(RuntimeError, 'channel stopped'):
                    host.dispatch('readiness', {'agent': 'main', **args})
            channel = host.dispatch('program_channel', {'agent': 'main', 'ready': True})
            self.assertEqual((channel['base'], channel['key'], channel['control_only']), ('', '', True))
            self.assertEqual(owner.invoke('switch_agent', {'id': 'main'})['id'], 'main')
            self.assertEqual(owner.event.call_args.args[0], 'replace-window')
        self.prepare()
        verify()
        back.cancel(self.config)
        verify()
        self.prepare()
        with patch.object(back.transfer.owner_stop, 'stopped', return_value=False):
            self.bring()
        verify()
        back.release_pending(self.config)
        with self.assertRaisesRegex(RuntimeError, 'channel stopped'):
            host.dispatch('readiness', {'agent': 'main', 'window': True})
        self.assertIsNone(session_host.invoke_timeout('server_transfer', {'action': 'return'}))
        self.assertIsNone(session_host.invoke_timeout('server_install', {'action': 'update'}))
        self.assertEqual(session_host.invoke_timeout('server_transfer', {'action': 'status'}), 180)

    def test_lost_fence_ack_and_cancel_keep_offline_controls(self):
        from localharness.python_controller import Controller
        owner = Controller(self.program, Mock())
        owner.readiness = Mock(side_effect=AssertionError('no live channel after fence'))
        with patch.object(back, '_connect'), patch.object(back, 'upload_helper', return_value='helper'), \
             patch.object(back.transfer, 'execute', return_value=(0, '', '')):
            with self.assertRaises(back.ReturnError):
                self.bring()
        self.assertEqual(back.status(self.config)['phase'], 'started')
        back.cancel(self.config)
        self.assertTrue(owner.channel()['control_only'])
        self.assertTrue(owner.invoke('switch_agent', {'id': 'main'})['ok'])
        self.assertEqual(back.transfer.saved_transfer(self.config)['phase'], 'ready')

    def test_version_refusal_is_not_a_lost_fence_ack(self):
        from localharness.python_controller import Controller
        reply = json.dumps({'ok': False, 'version_refused': True, 'message': 'upgrade'})
        with patch.object(back, '_connect'), patch.object(back, 'upload_helper', return_value='helper'), \
             patch.object(back.transfer, 'execute', return_value=(0, reply, '')):
            with self.assertRaisesRegex(back.ReturnError, 'upgrade'):
                self.bring()
        back.cancel(self.config)
        self.assertNotIn('control_only', Controller(self.program, Mock()).channel())

    def legacy_internal(self, activating):
        state = self.prepare()
        state['remote'].pop('format')  # durable receipt from before this release
        payload = back.places(self.config, state['id'])['payload']
        internal = self.program / 'data'
        self.old.rename(internal)
        write(self.config, json.dumps(dict(back._config(self.config), tree='data')))
        old = self.program / ('data-r' + state['id'][:8])
        payload.rename(old.with_suffix('.payload'))
        archive = old.with_suffix('.payload') / 'payload.zip'
        birth = self.program / 'kit-birth.json'
        if activating:
            state.update(phase='activating', attempt=1, home=str(old))
            fixture.carry_payload.stage(archive, old, expected_sha256=state['remote']['sha256'])
            write(birth, json.dumps(dict(schema=1, state='complete', tree=str(old / 'roots/data'))))
        back.transfer.save_transfer(self.config, {**self.row, 'return': state})
        with patch.object(back, '_connect', side_effect=AssertionError('already downloaded')):
            result = self.bring()
        self.assertFalse(Path(result['data']).is_relative_to(self.program))
        self.assertTrue(archive.is_file())
        saved = Path(back.transfer.saved_transfer(self.config)['returned']['archive'])
        self.assertEqual(saved.read_bytes(), archive.read_bytes())
        self.assertFalse(saved.is_relative_to(self.program))
        if activating:
            self.assertTrue((old / 'roots/data' / SQL).is_file())
            self.assertEqual(json.loads(birth.read_bytes())['tree'], result['data'])

    def test_internal_download_moves_outside_program_before_staging(self):
        self.legacy_internal(False)

    def test_internal_activation_restages_without_losing_prior_birth_or_archive(self):
        self.legacy_internal(True)

    def test_return_and_profile_must_match_before_code_or_config_switch(self):
        for mismatch in ({'return_id': 'a' * 16}, {'transfer_id': 'd' * 24}, {'archive_sha': 'f' * 64},
                         {'projects': [{'path': '/elsewhere', 'bring': True}]}, {'version': '2.7.0'}, {}):
            with self.subTest(mismatch=mismatch):
                if not mismatch:
                    write(self.remote / 'data' / PROFILE, '{"id":"another"}')
                self.prepare(**mismatch)
                with patch.object(back, 'merge_code') as merge, self.assertRaises(back.ReturnError):
                    self.bring()
                merge.assert_not_called()
                self.assertEqual(back._data(self.config), self.old)
                self.assertEqual(back.transfer.saved_transfer(self.config)['phase'], 'returning')
                back.cancel(self.config)
                self.assertEqual(back.transfer.saved_transfer(self.config)['phase'], 'ready')

    def test_version_wait_then_activation_retains_committed_wal_and_owner_hold(self):
        write(self.program / 'helene-build.json', '{"version":"3.9.0"}')
        write(self.config, json.dumps(dict(back._config(self.config), relay={'executable': 'local-relay'})))
        with closing(sqlite3.connect(self.remote / 'data' / SQL)) as db:
            db.execute('PRAGMA journal_mode=wal')
            db.execute("INSERT INTO test_messages VALUES(2, 'server')")
            db.commit()
            self.assertGreater((self.remote / 'data' / (SQL + '-wal')).stat().st_size, 0)
            self.prepare(config={'relay': {'enabled': True, 'executable': '/opt/helene/server-relay'}})
        with self.assertRaisesRegex(back.ReturnError, 'обнови программу'):
            self.bring()
        self.assertEqual(back._data(self.config), self.old)
        readers(self.program)
        with patch.object(back, '_connect', side_effect=AssertionError('already staged')), \
             patch.object(back.transfer.owner_stop, 'stopped', return_value=False):
            result = self.bring()
        self.assertEqual(result['restart'], 'profile')
        self.assertEqual(back._config(self.config)['relay'], {'enabled': True, 'executable': 'local-relay'})
        self.assertTrue(back.status(self.config)['pending_resume'])
        self.assertNotEqual(back._data(self.config), self.old)
        self.assertEqual(back.pending_marker(self.config, back._config(self.config)), self.row['id'])
        with closing(sqlite3.connect(Path(result['data']) / SQL)) as db:
            self.assertEqual(db.execute('SELECT message FROM test_messages ORDER BY id').fetchall(),
                             [('desktop',), ('server',)])
        self.assertTrue(list((Path(result['data']) / 'memory/.state/epoch').glob('sql-*/room.json')))
        self.assertEqual(json.loads((self.old / 'memory/.state/server-transfer.json').read_bytes())['phase'],
                         'returned-retired')
        with self.assertRaises(back.ReturnError):
            self.bring()

    @unittest.skipUnless(importlib.util.find_spec('psutil'), 'desktop process birth requires packaged psutil')
    def test_previous_stop_only_recovery_is_fenced_before_config_commit(self):
        self.row['phase'] = 'server-stopped'
        self.prepare()
        with patch.object(back, 'retire', side_effect=OSError('interrupted after config commit')):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.bring()
        self.assertTrue(back.status(self.config)['returned'])
        self.assertNotEqual(back._data(self.config), self.old)
        retired = json.loads((self.old / 'memory/.state/server-transfer.json').read_bytes())
        self.assertEqual(retired['phase'], 'returning')
        with self.assertRaises(back.transfer.boot.LayoutError):
            back.transfer.boot.claim_tree(self.old)


@unittest.skipUnless(os.name == 'posix', 'server flock requires POSIX')
class Server(unittest.TestCase):
    def setUp(self):
        import transfer_return
        self.helper = transfer_return
        self.host = transfer_return.ownership
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=root / 'home'))
        self.enterContext(patch.object(back.transfer.owner_stop, 'stopped', return_value=True))
        self.scene = fixture.Scenario(root)
        self.root = root / 'installation'
        self.row = dict(self.scene.row, version='3.9.0', phase='installing',
                        local_version=VERSION,
                        deployment={**self.scene.row['deployment'], 'directory': str(self.root)})
        self.plan = {'return_id': 'fedcba9876543210', 'projects': []}
        self.marker = self.root / '.transfer-import.sha256'
        write(self.root / '.window-transfer.json', json.dumps({'id': self.row['id'], 'archive_sha': self.row['archive_sha']}))
        write(self.marker, self.row['archive_sha'])
        write(self.root / 'helene.json', '{"tree":"data","code":"tree"}')
        readers(self.root)
        enroll(self.root / 'data')
        self.command = self.enterContext(patch.object(self.host, 'command', side_effect=fixture.docker_without_containers))

    def test_import_update_and_replacement_containers_cannot_race_fencing(self):
        fence = self.root / '.window-transfer-stopped'
        outdated = self.host.recover(dict(self.row, local_version='3.9.0'), returning=True)
        self.assertFalse(outdated['ok'])
        self.assertFalse(fence.exists())
        self.marker.unlink()
        with self.assertRaises(ValueError):
            self.host.recover(self.row, returning=True)
        write(self.marker, '0' * 64)
        with self.assertRaises(ValueError):
            self.helper.scope(self.row)
        write(self.marker, self.row['archive_sha'])
        updater = self.root / '.updater/state.json'
        self.command.reset_mock()
        for phase in ('checking', 'running', 'trial', 'confirmed'):
            write(updater, json.dumps({'state': phase}))
            with self.assertRaises(ValueError):
                self.host.recover(self.row)
        self.command.assert_not_called()
        write(updater, '{"state":"success"}')
        self.command.side_effect = lambda args: 'a' * 12 if args[4].endswith('-transfer$') else ''
        with self.assertRaises(ValueError):
            self.host.recover(self.row, returning=True)
        self.assertFalse(fence.exists())
        self.command.side_effect = fixture.docker_without_containers
        write(fence, '{"id":"other"}')
        with self.assertRaises(ValueError):
            self.host.recover(self.row)
        self.assertEqual(json.loads(fence.read_bytes()), {'id': 'other'})

    def test_interrupted_after_first_stop_retries_owned_ids_only(self):
        ids = {'helene-updater': 'a' * 64, 'helene': 'b' * 64}
        running = set(ids.values())
        stopped = []
        def docker(args):
            if args[:2] == ['container', 'ls']:
                return ids.get(args[4][7:-1], '')[:12]
            if args[0] == 'stop':
                self.assertTrue(self.host.fenced(self.row, self.root))
                identity = args[-1]
                stopped.append(identity)
                running.discard(identity)
                if len(stopped) == 1:
                    raise OSError('lost response')
                return identity
            name = next(k for k, v in ids.items() if args[1] in (k, v))
            updater = name.endswith('-updater')
            return json.dumps([{'Id': ids[name], 'Name': '/' + name, 'State': {'Running': ids[name] in running},
                                'Config': {'Labels': {'com.docker.compose.project': name}},
                                'Mounts': ([{'Source': str(self.root), 'Destination': str(self.root)}] if updater
                                           else self.agent_mounts())}])
        self.command.side_effect = docker
        with self.assertRaisesRegex(OSError, 'lost response'):
            self.host.recover(self.row, returning=True)
        self.assertTrue(self.host.recover(self.row, returning=True)['ok'])
        self.assertFalse(running)
        self.assertEqual(set(stopped), set(ids.values()))

    def agent_mounts(self):
        return [{'Source': str(self.root / name), 'Destination': '/opt/helene/' + name, 'Type': 'bind'}
                for name in ('data', 'helene.json', 'app', 'tree')]

    def test_return_requires_visible_host_profile_but_stop_does_not(self):
        identity = 'b' * 64
        info = {'Id': identity, 'State': {'Running': True},
                'Config': {'Labels': {'com.docker.compose.project': 'helene'}}}
        stops = []
        def docker(args):
            if args[:2] == ['container', 'ls']:
                return identity[:12] if args[4].endswith('/helene$') else ''
            if args[0] == 'stop':
                stops.append(args[-1])
                info['State']['Running'] = False
                return identity
            self.assertEqual(args[0], 'inspect')
            return json.dumps([info])
        self.command.side_effect = docker
        legacy = [{'Source': str(self.root), 'Destination': '/opt/helene'}]
        overlay = {'Destination': '/opt/helene/data/memory', 'Source': '/fast/memory'}
        bad = [legacy + [overlay], self.agent_mounts() + [overlay], self.agent_mounts()[:-1],
               self.agent_mounts() + [{'Destination': '/opt/helene/app/ui', 'Source': '/other'}]]
        for index in range(4):
            wrong = self.agent_mounts()
            wrong[index]['Source'] = '/other'
            bad.append(wrong)
        for mounts in bad:
            with self.subTest(mounts=mounts):
                info['Mounts'] = mounts
                with self.assertRaises(self.host.UnsupportedMounts):
                    self.helper.scope(self.row)
                with self.assertRaises(self.host.UnsupportedMounts):
                    self.host.recover(self.row, returning=True)
                self.assertFalse(self.host.fenced(self.row, self.root))
                self.assertFalse(stops)
        info['Mounts'] = self.agent_mounts() + [overlay]
        self.assertTrue(self.host.recover(self.row)['ok'])
        self.assertEqual(stops, [identity])
        with self.assertRaises(self.host.UnsupportedMounts):
            self.helper.snapshot(self.row, self.plan)
        self.assertFalse(Path(str(self.root) + '.return-' + self.plan['return_id']).exists())
        info['Mounts'] = legacy
        self.assertTrue(self.helper.snapshot(self.row, self.plan)['ok'])
        info['Mounts'] = legacy + [overlay]
        with self.assertRaises(self.host.UnsupportedMounts):
            self.helper.snapshot(self.row, self.plan)  # Not even a cached receipt.

    def test_transferred_profile_after_update_resume_with_new_snapshot_and_pristine(self):
        import fcntl
        import tarfile
        # An outdated kit still exists. Do not copy upstream changes from
        # that kit onto the newly upgraded local programme as agent edits.
        scene = self.scene
        old_kit = Path(str(self.root) + '.transfer-' + self.row['id']) / 'program.tar.gz'
        old_kit.parent.mkdir()
        with tarfile.open(old_kit, 'w:gz') as archive:
            archive.add(scene.program / 'tree', arcname='tree')
        self.row['program_sha'] = self.helper.kit_signature(old_kit)
        write(self.root / 'tree/b.py', 'new upstream server code\n')
        write(self.root / 'tree/custom.py', 'agent edit\n')
        base = self.root / '.updater/pristine' / VERSION
        readers(base)
        write(base / 'tree/b.py', 'new upstream server code\n')
        write(self.root / 'data/owner-stop.json', 'server only')
        write(self.root / 'data/memory/.secrets/helene-codex-voice-ipc/token', 'server only')
        write(self.root / 'data/memory/.secrets/voice/sample', 'owner')
        write(self.root / 'data/workspace/chunk', os.urandom(1100000))
        readers(scene.program)
        enroll(scene.data)
        local_row = {**self.row, 'deployment': scene.row['deployment']}
        back.transfer.save_transfer(scene.config, local_row)
        snapshot = self.helper.snapshot
        fence = self.host.recover
        def move(client, helper, row):
            self.assertEqual(row['local_version'], VERSION)
            return fence(self.row, returning=True)
        def request(client, helper, req):
            self.assertEqual(req['row']['phase'], 'installing')
            result = snapshot(self.row, req['plan'])
            self.assertNotIn('departure', result['roots'])
            self.assertIn('base', result['roots'])
            return result
        class Link(fixture.Download.Remote):
            def close(self):
                pass
            def stat(self, path):
                self.data = Path(path).read_bytes()
                return super().stat(path)
        link = Link(b'', fail_after=1000000)
        self.enterContext(patch.object(back, '_connect', return_value=link))
        self.enterContext(patch.object(back, 'upload_helper', return_value='helper'))
        self.enterContext(patch.object(back, 'fence', side_effect=move))
        self.enterContext(patch.object(back, 'helper_call', side_effect=request))
        def run():
            return back.run(scene.raw, scene.config, scene.program)
        with closing(sqlite3.connect(self.root / 'data' / SQL)) as db:
            db.execute('PRAGMA journal_mode=wal')
            db.execute("INSERT INTO test_messages VALUES(2, 'server')")
            db.commit()
            with self.assertRaisesRegex(back.ReturnError, 'оборвалась'):
                run()
            state = back.transfer.saved_transfer(scene.config)['return']
            self.assertEqual(state['phase'], 'snapshot')
            self.assertEqual(back._data(scene.config), scene.data)
            plan = dict(self.plan, return_id=state['id'])
            with (self.root / 'data/memory/.state/forks.service').open('rb') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    snapshot(self.row, plan)
            retained = snapshot(self.row, plan)
            self.assertTrue(retained['reused'])
            write(Path(retained['archive']), 'damaged')
            link.fail_after = None
            result = run()
        self.assertEqual(result['code']['base'], 'pristine')
        self.assertEqual((scene.program / 'tree/b.py').read_text(), 'b clean\n')
        self.assertEqual((scene.program / 'tree/custom.py').read_text(), 'agent edit\n')
        returned = Path(result['data'])
        self.assertFalse((returned / 'owner-stop.json').exists())
        self.assertFalse((returned / 'memory/.secrets/helene-codex-voice-ipc').exists())
        self.assertEqual((returned / 'memory/.secrets/voice/sample').read_text(), 'owner')
        with closing(sqlite3.connect(returned / SQL)) as db:
            self.assertEqual(db.execute('SELECT message FROM test_messages WHERE id=2').fetchall(), [('server',)])
        self.assertEqual(back.transfer.saved_transfer(scene.config)['phase'], 'server-stopped')
        self.assertTrue(self.host.fenced(self.row, self.root))


if __name__ == '__main__':
    unittest.main()
