"""Server switch + rollback against real, disposable Life witnesses. No network or Docker."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK / 'tests'), str(DESK / 'server/updater'), str(DESK / 'server'), str(DESK)]
import t_updater_2709 as fake
import image_relay
import serverboot
from localharness import carry, life_storage

up = fake.up
LINUX = sys.platform.startswith('linux')
if LINUX:
    import life_admission


class Release(unittest.TestCase):
    def test_updater_does_not_need_to_import_mutable_agent_code(self):
        self.assertEqual(up.LIFE_MARKERS, life_storage.ENROLLMENT_MARKERS)
        self.assertEqual(up.LIFE_READERS, carry.LIFE_READERS)

    def test_image_pins_native_bytes_even_with_an_old_relay_mount(self):
        for target, native in [('linux-x86_64', None), ('linux-arm64', 'linux-arm64')]:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'helene-build.json').write_text(json.dumps({'server_target': native}))
                product = root / 'server' / ('relay-' + target)
                product.mkdir(parents=True)
                binary = 'praxis-relay-headless'
                for name in (binary, 'LICENSE', 'LICENSE-APACHE', 'NOTICE'):
                    (product / name).write_bytes(b'edition')
                (product / 'BUILD-PASSPORT.json').write_text(json.dumps({
                    'format': 'helene-server-relay.v1', 'version': '1.6.0', 'target': target,
                    'sha256': hashlib.sha256(b'edition').hexdigest()}))
                (root / 'relay-product').mkdir()
                (root / 'relay-product' / binary).write_bytes(b'old')
                relay = SimpleNamespace(runtime_target=lambda: target, PIN={'version':'1.6.0'})
                with patch.object(image_relay.subprocess, 'check_output', return_value='Praxis Relay 1.6.0 (build)'):
                    image_relay.prepare(root, root / 'image', relay)
                    exe = root / 'image/relay-product' / binary
                    self.assertEqual(exe.read_bytes(), b'edition')
                    if LINUX:
                        self.assertTrue(os.access(exe, os.X_OK))
                    with patch.dict(os.environ, {'HELENE_PINNED_RELAY':str(exe)}, clear=True):
                        child = serverboot.relay_child(root, {'relay':{'enabled':True}}, root / 'data', {}, check_port=False)
                        self.assertEqual(child.argv, [str(exe), 'serve'])
                    (product / binary).write_bytes(b'wrong')
                    with self.assertRaises(ValueError):
                        image_relay.prepare(root, root / 'other', relay)

    def test_bridge_settings_do_not_reach_the_agent(self):
        names = ('PRAXIS_VOICE_KEY', 'PRAXIS_VOICE_BRIDGE_PORT', 'PRAXIS_VOICE_CODEX',
                 'HELENE_VOICE_PYTHON', 'HELENE_VOICE_CODEX_HOME')
        env = serverboot.child_env(dict.fromkeys(names, 'fixture'), Path('data'), 'channel')
        self.assertFalse(set(names) & set(env))


@unittest.skipUnless(LINUX, 'Linux server locks and receipts')
class Switching(fake.Base):
    def setUp(self):
        super().setUp()
        self.data = self.install / 'data'
        self.state = self.data / 'memory/.state'
        self.state.mkdir()
        self.db = self.state / 'forks2.sqlite3'
        self.epoch = 'd' * 32
        (self.state / 'forks.mode').write_bytes(b'active\n')
        (self.state / 'forks.epoch').write_bytes((self.epoch + '\n').encode())
        (self.state / 'forks.archive-only.json').write_bytes(b'{}\n')
        (self.state / 'epoch' / ('sql-' + self.epoch)).mkdir(parents=True)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('PRAGMA user_version=11')
            db.execute('CREATE TABLE control(id,incarnation,status)')
            db.execute("INSERT INTO control VALUES(1,?,'ready')", (self.epoch,))
            db.commit()
        self.files = {'tree/forks_runtime.py': b'VERSION = 11\nPORTABLE_LIFE = 1\n',
                      'tree/forks_service.py': b'# service', 'app/localharness/life_storage.py': b'# admission',
                      'server/emergency_stop.py': b'# latch'}
        for name, blob in self.files.items():
            self.edit_agent(name, blob)
        self.net.publish(fake.OLD, fake.make_zip(fake.OLD, self.files), latest=False)
        self.net.publish(fake.NEW, fake.make_zip(fake.NEW, self.files))
        run = self.docker.run
        self.admissions = []

        def answer(args, **kw):
            if 'server/life_admission.py' in args:
                self.assertFalse(self.docker.running)
                self.assertIn(fake.NEW_ID, self.docker.images)
                self.assertIn(fake.NEW_ID, args)
                self.assertIn('10001:10000', args)
                self.assertIn('--read-only', args)
                self.assertIn(f'{self.install}/app:/candidate/app:ro', args)
                self.admissions.append(self.u.current_version())
                try:
                    with patch.object(sys, 'path', sys.path.copy()):
                        result = life_admission.check(self.install, self.install, self.install / 'helene.json')
                except RuntimeError as exc:
                    return 1, '', str(exc)
                return 0, result, ''
            return run(args, **kw)
        self.docker.run = answer

    def test_sql_readers_from_release_not_edits_and_cold_backup(self):
        self.edit_agent('tree/forks_service.py', b'# unrelated old reader')
        self.edit_agent('app/localharness/runner.py', None)
        self.edit_agent('tree/local.py', b'# keep')
        result = self.run_update()
        self.assertEqual(result['state'], 'done', result['note'])
        self.assertEqual(self.admissions, [fake.NEW])
        self.assertEqual(self.code('tree/forks_service.py'), '# service')
        self.assertEqual(self.code('app/localharness/runner.py'), '# runner\n')
        self.assertEqual(self.code('tree/local.py'), '# keep')
        self.assertEqual({row['path'] for row in result['agent_code']['conflicts']},
                         {'tree/forks_service.py', 'app/localharness/runner.py'})
        self.assertEqual((Path(self.u.state['backup_dir']) / self.db.relative_to(self.install)).read_bytes(), self.db.read_bytes())

    def test_new_reader_mismatch_rolls_back_before_launch(self):
        self.files['tree/forks_runtime.py'] = b'VERSION=12\nPORTABLE_LIFE=1\n'
        self.net.publish(fake.NEW, fake.make_zip(fake.NEW, self.files))
        result = self.run_update()
        self.assertEqual(result['state'], 'rolled_back', result['note'])
        self.assertEqual(self.admissions, [fake.NEW, fake.OLD])
        self.assertEqual(sum('up' in call for call in self.docker.calls), 1)
        self.assertEqual(self.docker.image, fake.OLD_ID)

    def test_recovery_after_image_cleanup_keeps_verified_rollback_running(self):
        self.docker.fail_up = 1
        run = self.docker.run
        def interrupt(args, **kw):
            answer = run(args, **kw)
            if args == ['rmi', fake.NEW_ID]:
                self.assertNotIn(fake.NEW_ID, self.docker.images)
                raise SystemExit('lost response after image cleanup')
            return answer
        with patch.object(self.docker, 'run', interrupt), self.assertRaises(SystemExit):
            self.run_update()
        calls = list(self.docker.calls)
        worker = self.again()
        worker.tick()
        self.assertEqual(worker.state['state'], 'rolled_back')
        self.assertEqual(calls, self.docker.calls)
        self.assertTrue(self.docker.running)
        self.assertEqual(self.docker.image, fake.OLD_ID)

    def test_unwritten_rollback_keeps_image_for_replayed_life_check(self):
        self.docker.fail_up = 1
        replace = up.os.replace
        def fail_final(source, target, **kw):
            if target == self.u._state_path() and self.u.state['state'] == 'rolled_back':
                raise OSError('disk full')
            return replace(source, target, **kw)
        with patch.object(up.os, 'replace', fail_final):
            self.run_update()
        self.assertTrue(self.u.save_error)
        self.assertEqual(self.again().state['state'], 'running')
        self.assertIn(fake.NEW_ID, self.docker.images)
        self.again().tick()
        self.assertEqual(self.again().state['state'], 'rolled_back')
        self.assertEqual(self.admissions, [fake.NEW, fake.OLD, fake.OLD])
        self.assertNotIn(fake.NEW_ID, self.docker.images)

    def test_failed_admission_blocks_installer_and_new_plans_until_verified_retry(self):
        from t_install_recovery31 import DOCKER
        self.docker.alive[fake.NEW_ID] = False
        self.docker.falls[fake.NEW_ID] = 3
        check = life_admission.check
        def refuse_old(*args):
            if self.u.current_version() == fake.OLD:
                raise RuntimeError('busy Life')
            return check(*args)
        with patch.object(life_admission, 'check', refuse_old):
            with self.assertRaises(up.UpdateError):
                self.run_update()
            self.again().tick()
            self.again().tick()
        failed = self.again().state
        self.assertEqual((failed['state'], failed['rollback_tries']), ('failed', 3))
        self.assertEqual(self.admissions, [fake.NEW] + [fake.OLD] * 3)
        self.assertEqual(self.docker.image, fake.NEW_ID)
        self.assertFalse(self.docker.running)
        lab = self.install.parent
        (lab / 'docker').write_text(DOCKER)
        (lab / 'docker').chmod(0o700)
        (lab / 'container').write_text('exited')
        (lab / 'kit/server').mkdir(parents=True)
        (lab / 'kit/helene-build.json').write_text(json.dumps({'version': fake.NEW}, indent=2))
        script = lab / 'kit/server/install.sh'
        script.write_bytes((DESK / 'server/install.sh').read_bytes())
        env = dict(os.environ, PATH=str(lab) + ':' + os.environ['PATH'], LAB=str(lab),
                   HELENE_DIR=str(self.install), HELENE_PROJECT='transfer', HELENE_CONTAINER='transfer')
        result = subprocess.run(['sh', script], env=env, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Откат не проверен', result.stderr)
        self.assertNotIn('start transfer', (lab / 'calls').read_text())
        self.plan(version=fake.NEW, consent='host')
        self.again().tick()
        self.assertEqual(self.again().state, failed)
        with patch.object(up.Config, 'from_env', return_value=self.cfg):
            self.assertEqual(up.cli(['plan', fake.NEW]), 3)
            self.assertEqual(up.cli(['retry-rollback']), 0)
        self.again().tick()
        self.assertEqual(self.receipt()['state'], 'rolled_back')
        self.assertEqual(self.admissions, [fake.NEW] + [fake.OLD] * 4)
        self.assertEqual(self.docker.image, fake.OLD_ID)

    def test_failed_compose_up_leaves_created_container_for_rollback(self):
        run = self.docker.run
        self.docker.fail_up = 1
        def created(args, **kw):
            code, out, err = run(args, **kw)
            if 'up' in args and code:
                self.docker.image = fake.NEW_ID
            if args[0] == 'inspect' and self.docker.image == fake.NEW_ID:
                row, = json.loads(out)
                row['State']['Status'] = 'created'
                out = json.dumps([row])
            return code, out, err
        with patch.object(self.docker, 'run', created):
            result = self.run_update()
        self.assertEqual(result['state'], 'rolled_back', result['note'])
        self.assertEqual(self.admissions, [fake.NEW, fake.OLD])
        self.assertEqual(self.docker.image, fake.OLD_ID)

    def test_unknown_or_stale_image_aborts_before_stop(self):
        run = self.docker.run
        for answer in ((1, '', 'daemon error'), (0, 'sha256:abc', ''), (0, fake.OLD_ID, '')):
            def missing(args, **kw):
                return answer if args[:2] == ['image', 'inspect'] else run(args, **kw)
            with self.subTest(answer=answer), patch.object(self.docker, 'run', missing):
                result = self.run_update()
                self.assertEqual(result['state'], 'failed', result['note'])
                self.assertFalse(self.docker.did('stop'))
                self.assertEqual(self.docker.tags['helene-helene:latest'], fake.OLD_ID)
                self.assertTrue(self.docker.running)

    def test_rollback_health_cannot_certify_wrong_image(self):
        self.docker.fail_up = 1
        row = self.docker.row
        def mismatched():
            result = row()
            if self.docker.did('up') and self.docker.running:
                result['Image'] = fake.NEW_ID
            return result
        with patch.object(self.docker, 'row', mismatched):
            result = self.run_update(wait_min=2)
        self.assertEqual(result['state'], 'failed')
        self.assertEqual([r['name'] for r in result['rollback_checks'] if not r['ok']], ['running'])
        self.assertFalse(result.get('data_restored'))

    def test_foreign_partial_or_shadowed_code_mount_refused_before_build(self):
        for kind in ('foreign', 'partial', 'memory', 'tmpfs', 'shadowed'):
            row = self.docker.row()
            if kind == 'foreign':
                row['Mounts'][-1]['Source'] = '/elsewhere/app'
            elif kind == 'partial':
                row['Mounts'].pop()
            elif kind == 'memory':
                row['Mounts'].append({'Source': '/fast/memory', 'Destination': '/opt/helene/data/memory'})
            elif kind == 'tmpfs':
                row['HostConfig']['Tmpfs'] = {'/opt/helene/data/memory/.state': 'rw'}
            else:
                row['Mounts'].append({'Source': '/elsewhere', 'Destination': '/opt/helene/app/localharness'})
            with self.subTest(kind=kind), patch.object(self.docker, 'row', return_value=row):
                self.plan(version=fake.NEW, consent='host')
                self.u.tick()
                self.assertEqual(self.receipt()['state'], 'refused')
                self.assertFalse(self.docker.did('build'))
                self.assertFalse(self.docker.did('stop'))

    def test_compose_memory_overlay_refused_before_backup_or_admission(self):
        run = self.docker.run
        def overlay(args, **kw):
            code, out, err = run(args, **kw)
            if '--format' in args:
                config = json.loads(out)
                config['services']['helene']['volumes'].append({
                    'type': 'bind', 'source': '/fast/memory', 'target': '/opt/helene/data/memory'})
                out = json.dumps(config)
            return code, out, err
        with patch.object(self.docker, 'run', overlay):
            result = self.run_update()
        self.assertEqual(result['state'], 'failed', result['note'])
        self.assertFalse(self.docker.did('build'))
        self.assertFalse(self.docker.did('stop'))
        self.assertNotIn('data_backup', self.u.state)
        self.assertFalse(self.admissions)

    def test_changed_override_after_build_never_launches_another_reader(self):
        run = self.docker.run
        def override(args, **kw):
            code, out, err = run(args, **kw)
            if '--format' in args and self.u.current_version() == fake.NEW:
                service = json.loads(out)
                service['services']['helene']['volumes'][-1]['source'] = '/different/app'
                out = json.dumps(service)
            return code, out, err
        with patch.object(self.docker, 'run', override):
            result = self.run_update()
        self.assertEqual(result['state'], 'rolled_back', result['note'])
        self.assertEqual(self.admissions, [fake.OLD])
        self.assertEqual(sum('up' in call for call in self.docker.calls), 1)

    def test_recovery_between_server_renames_preserves_pending_stop(self):
        (self.data / 'memory/.control').mkdir(exist_ok=True)
        (self.data / 'memory/.control/panic.json').write_bytes(b'{}')
        move = up._move
        def interrupt(source, dest):
            move(source, dest)
            if source == self.install / 'server':
                self.assertFalse(self.docker.running)
                raise SystemExit('power cut')
        with patch.object(up, '_move', interrupt), self.assertRaises(SystemExit):
            self.run_update()
        self.assertFalse((self.install / 'server').exists())
        self.assertTrue(self.again().state['cold'])
        self.again().tick()
        self.assertEqual(self.receipt()['state'], 'rolled_back')
        self.assertTrue((self.data / '.owner-stop/stop.json').is_file())
        self.assertTrue((self.install / 'server/docker-compose.yml').is_file())
        self.assertEqual(self.admissions, [fake.OLD])

    def test_no_memory_restore_on_rollback_even_when_old_health_fails(self):
        self.docker.alive = dict.fromkeys(self.docker.alive, False)
        def write(image):
            if image == fake.NEW_ID:
                with closing(sqlite3.connect(self.db)) as db:
                    db.execute("UPDATE control SET status='append'")
                    db.commit()
                (self.data / 'memory/.control/panic.json').write_bytes(b'{}')
        self.docker.on_up = write
        result = self.run_update()
        self.assertEqual(result['state'], 'failed', result['note'])
        self.assertFalse(result.get('data_restored'))
        self.assertTrue((self.data / '.owner-stop/stop.json').exists())
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute('SELECT status FROM control').fetchone(), ('append',))

    def test_transfer_lock_and_return_fence_block_new_plan(self):
        self.plan(version=fake.NEW, consent='host')
        with up._exclusive(self.install / '.install.lock'):
            self.u.tick()
        self.assertFalse(self.docker.calls)
        (self.install / '.window-transfer-stopped').touch()
        self.u.tick()
        self.u.beat()
        self.assertFalse(self.docker.calls)
        self.assertFalse(self.u.state)

    def test_duplicate_supervisor_never_unlinks_existing_lock(self):
        lock = self.state / 'harness.lock'
        lock.write_bytes(b'owner')
        with up._exclusive(self.data, directory=True), patch.object(sys, 'argv',
                ['serverboot.py', '--config', str(self.install / 'helene.json')]), self.assertRaises(BlockingIOError):
            serverboot.main()
        self.assertEqual(lock.read_bytes(), b'owner')

    def test_existing_offline_lease_blocks_both_backup_and_admission(self):
        for name in ('forks.service', 'forks2.lease'):
            with self.subTest(name=name), up._exclusive(self.state / name):
                with self.assertRaises(BlockingIOError), self.u.shared.offline():
                    self.fail('a live profile was admitted to a cold backup')
                with patch.object(sys, 'path', sys.path.copy()), self.assertRaises(BlockingIOError):
                    life_admission.check(self.install, self.install, self.install / 'helene.json')

    def test_host_consent_does_not_discard_rollback_in_progress(self):
        self.plan(version=fake.NEW, consent='host')
        self.docker.fail_up = 2
        with self.assertRaises(up.UpdateError):
            self.u.tick()
        self.assertEqual(self.receipt()['state'], 'running')
        self.assertEqual(self.receipt()['phase'], 'rollback')
        self.again().tick()
        self.assertEqual(self.receipt()['state'], 'rolled_back')

    def test_journal_failure_does_not_start_a_switch(self):
        self.plan(version=fake.NEW, consent='host')
        old = up.os.replace
        def full(source, target, **kw):
            if target == self.u._state_path():
                raise OSError('disk full')
            return old(source, target, **kw)
        with patch.object(up.os, 'replace', full):
            self.u.tick()
        self.assertEqual(self.receipt()['state'], 'failed')
        self.assertFalse(self.docker.did('stop'))
        self.assertEqual(self.u.current_version(), fake.OLD)


if __name__ == '__main__':
    unittest.main()
