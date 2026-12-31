"""Exercise the Linux installer and real v2 importer, without Docker or a live profile."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile

DESK = Path(__file__).resolve().parents[1]

# Only the container boundary is synthetic. A build requires app & tree and a
# start requires a committed archive and owner Stop, like the real target.
DOCKER = r'''#!/bin/sh
set -eu
printf '%s\n' "$*" >> "$LAB/calls"
case "$1" in
  info) ;;
  container)
    case "$*" in
      *transfer-transfer*) if [ -e "$LAB/worker" ]; then echo running; fi;;
      *label=com.docker.compose.project=transfer\ *)
      if [ -e "$LAB/foreign" ]; then echo foreign; elif [ -e "$LAB/container" ]; then echo transfer; fi;;
    esac;;
  inspect)
    [ -e "$LAB/container" ] || exit 1
    case "$*" in
      *working_dir*) echo "$HELENE_DIR/server";;
      *project*) echo transfer;;
      *Status*) cat "$LAB/container";;
    esac;;
  compose)
    case "$*" in
      *updater*) ;;
      *build*)
        test -f app/localharness/carry.py && test -f tree/forks_runtime.py || exit 8
        case "$*" in *' up '*)
          if [ ! -e .window-install.json ]; then
            test -s data/.owner-stop/stop.json && test -s .transfer-import.sha256 || exit 9
          fi
          echo created > "$LAB/container"
          if [ -e "$LAB/crash-create" ]; then exit 10; fi
          echo running > "$LAB/container"
          mkdir -p data/.serverboot; echo synthetic > data/.serverboot/desk-token;;
        esac;;
    esac;;
  start) echo running > "$LAB/container";;
  run)
    case "$*" in *'--name transfer-transfer '*) ;; *) exit 11;; esac
    case "$*" in
      *server/import_agent.py*)
        case "$*" in *"$LAB/kit:/bootstrap:ro"*'-w /bootstrap'*) ;; *) exit 12;; esac
        cd "$LAB/kit"; exec python3 -B "$LAB/importer.py";;
      *server_prepare.py*) [ ! -e "$LAB/fail-prepare" ];;
      *) exit 13;;
    esac;;
  exec)
    case "$*" in
      *' plan '*) if flock -n "$HELENE_DIR/.install.lock" true; then exit 14; fi; echo id;;
      *' watch '*) flock -n "$HELENE_DIR/.install.lock" true;;
    esac;;
  *) exit 15;;
esac
'''

IMPORTER = '''
import os, runpy, sys
from pathlib import Path
lab = Path(os.environ['LAB'])
target = Path(os.environ['HELENE_DIR'])
sys.path[:0] = ['app/localharness', 'app', 'server']
import carry
original = carry.import_
def counted(*args, **kwargs):
    with (lab/'imports').open('a') as f: f.write('import\\n')
    return original(*args, **kwargs)
carry.import_ = counted
rename = Path.rename
def interrupt(self, dest):
    result = rename(self, dest)
    if self.parent == target and self.name == os.getenv('CRASH'):
        os._exit(51)
    return result
Path.rename = interrupt
sys.argv = ['server/import_agent.py', '--root', str(target), '--archive', str(lab/'agent.zip')]
runpy.run_path(sys.argv[0], run_name='__main__')
'''


@unittest.skipUnless(sys.platform.startswith('linux') and sys.version_info >= (3, 11), 'Linux installer, image Python 3.11+')
class InstallRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='helene-install-')
        self.addCleanup(temp.cleanup)
        self.lab = Path(temp.name)
        self.kit = self.lab / 'kit'
        self.target = self.lab / 'target'
        self.target.mkdir()
        for name in ('tree', 'app/localharness', 'server/updater'):
            (self.kit / name).mkdir(parents=True)
        for name in ('install.sh', 'helene.server.json', 'docker-compose.yml', 'import_agent.py'):
            shutil.copyfile(DESK / 'server' / name, self.kit / 'server' / name)
        for name in ('carry', 'carry_inventory', 'carry_scope', 'data_relocation',
                     'private_files', 'life_storage', 'package_notice', 'windows_paths'):
            file = Path('localharness') / (name + '.py')
            shutil.copyfile(DESK / file, self.kit / 'app' / file)
        (self.kit / 'server/updater/updater.py').write_text('# version one')
        (self.kit / 'tree/forks_service.py').touch()
        (self.kit / 'tree/forks_runtime.py').write_text('VERSION=11\nPORTABLE_LIFE=1\n')
        (self.kit / 'helene-build.json').write_text(json.dumps({'version':'3.10.0'}, indent=2))
        (self.lab / 'docker').write_text(DOCKER)
        (self.lab / 'docker').chmod(0o700)
        (self.lab / 'importer.py').write_text(IMPORTER)
        self.zip = self.lab / 'agent.zip'
        epoch = 'a' * 32
        with closing(sqlite3.connect(self.lab/'db')) as db:
            db.execute('PRAGMA user_version=11')
            db.execute('CREATE TABLE control(id,incarnation,status,root)')
            db.execute("INSERT INTO control VALUES(1,?,'ready','former machine')", (epoch,))
            db.commit()
        sys.path.insert(0, str(DESK))
        try:
            from localharness import carry_inventory
        finally:
            sys.path.pop(0)
        with zipfile.ZipFile(self.zip, 'w') as archive:
            archive.writestr('helene-carry.json', json.dumps({'schema':'helene.carry.v2','life':'active'}))
            archive.writestr('helene.json', '{"agent":{"name":"Moved"}}')
            state = 'data/memory/.state/'
            archive.writestr(state + 'forks.mode', 'active\n')
            archive.writestr(state + 'forks.epoch', epoch+'\n')
            archive.writestr(state + 'forks.archive-only.json', '{}\n')
            archive.writestr(state + 'epoch/sql-'+epoch+'/', b'')
            archive.write(self.lab/'db', state + 'forks2.sqlite3')
            carry_inventory.seal(archive)
        digest = hashlib.sha256(self.zip.read_bytes()).hexdigest()
        self.env = dict(os.environ, PATH=str(self.lab)+':'+os.environ['PATH'], LAB=str(self.lab),
                        HELENE_DIR=str(self.target), HELENE_PROJECT='transfer', HELENE_CONTAINER='transfer',
                        HELENE_TRANSFER_ID='f'*24, HELENE_ARCHIVE_SHA=digest, TMPDIR=str(self.lab))
        (self.target/'.window-transfer.json').write_text(json.dumps({'id':'f'*24,'archive_sha':digest}))

    def install(self, *, archive=True, success=True, **extra):
        command = ['sh', str(self.kit/'server/install.sh')]
        env = self.env.copy()
        if archive:
            command.append(str(self.zip))
        else:
            del env['HELENE_TRANSFER_ID'], env['HELENE_ARCHIVE_SHA']
        result = subprocess.run(command, env={**env, **extra}, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)

    def test_application_gap(self): self.recover_gap('app')
    def test_core_gap(self): self.recover_gap('tree')
    def test_database_gap(self): self.recover_gap('data')
    def test_configuration_gap(self): self.recover_gap('helene.json')

    def recover_gap(self, name):
        self.install(success=False, CRASH=name)
        self.assertFalse((self.target/name).exists())
        self.assertTrue((self.target/'.transfer-import/previous'/name).exists())
        self.install(archive=False, success=False)
        self.assertFalse((self.target/name).exists())
        self.assertFalse((self.lab/'container').exists())
        self.install()
        self.assertEqual((self.lab/'imports').read_text(), 'import\n')
        self.assertEqual(json.loads((self.target/'helene.json').read_text())['agent']['name'], 'Moved')
        self.assertTrue((self.target/'data/.owner-stop/stop.json').is_file())
        with closing(sqlite3.connect(self.target/'data/memory/.state/forks2.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT status FROM control').fetchone(), ('ready',))

    def test_after_install_never_replaces_new_life_or_repeats_preparation(self):
        self.install()
        stop = self.target/'data/.owner-stop/stop.json'
        stop.write_text('{"by":"owner","generation":2}')
        story = self.target/'data/memory/story'
        story.write_text('server edits')
        self.install()
        (self.lab/'container').unlink()
        self.install()
        self.assertEqual(story.read_text(), 'server edits')
        self.assertEqual(json.loads(stop.read_text())['generation'], 2)
        log = (self.lab/'calls').read_text()
        self.assertEqual(log.count('server/import_agent.py'), 1)
        self.assertEqual(log.count('server_prepare.py'), 1)
        (self.target/'.window-transfer-stopped').touch()
        self.install(success=False)
        self.install(archive=False, success=False)

    def test_failed_prepare_and_created_container_resume_the_correct_phase(self):
        (self.lab/'fail-prepare').touch()
        self.install(success=False)
        self.install(archive=False, success=False)
        self.assertFalse((self.lab/'container').exists())
        (self.lab/'fail-prepare').unlink()
        (self.lab/'crash-create').touch()
        self.install(success=False)
        self.assertEqual((self.lab/'container').read_text().strip(), 'created')
        self.install()
        self.assertEqual((self.lab/'container').read_text().strip(), 'running')
        self.assertEqual((self.lab/'imports').read_text(), 'import\n')

    def test_refuse_foreign_claim_project_or_existing_offline_installation(self):
        self.install(success=False, HELENE_TRANSFER_ID='b'*24)
        self.install(success=False, HELENE_ARCHIVE_SHA='0'*64)
        (self.lab/'worker').touch()
        self.install(success=False)
        (self.lab/'worker').unlink()
        (self.lab/'foreign').touch()
        self.install(success=False)
        (self.lab/'foreign').unlink()
        (self.target/'data').mkdir()
        (self.target/'data/story').write_text('old')
        self.install(success=False)
        self.assertEqual((self.target/'data/story').read_text(), 'old')
        self.assertFalse((self.target/'.transfer-import').exists())
        self.assertNotIn('server/import_agent.py', (self.lab/'calls').read_text())

    def test_new_gui_install_without_an_archive_keeps_prewritten_configuration(self):
        (self.target/'.window-transfer.json').unlink()
        (self.target/'.window-install.json').write_text('{"kind":"fresh"}')
        config = self.target/'helene.json'
        config.write_text('{"agent":{"name":"New"}}')
        self.install(archive=False)
        self.install(archive=False)
        self.assertEqual(config.read_text(), '{"agent":{"name":"New"}}')
        self.assertFalse((self.target/'.transfer-import').exists())

    def test_pre_journal_established_transfer_still_updates_but_claim_alone_cannot_start(self):
        self.install(archive=False, success=False)
        (self.target/'data/.serverboot').mkdir(parents=True)
        (self.target/'data/.serverboot/desk-token').write_text('legacy-fixture')
        (self.target/'helene.json').write_text('{"tree":"data"}')
        (self.target/'helene-build.json').write_text(json.dumps({'version':'2.7.0'}, indent=2))
        shutil.copytree(self.kit/'server', self.target/'server')
        (self.lab/'container').write_text('running')
        self.install(archive=False)
        self.assertIn(' watch id', (self.lab/'calls').read_text())
        self.assertFalse((self.target/'.transfer-import.sha256').exists())

    def test_updater_has_the_lock_during_watch_but_not_plan(self):
        self.install()
        (self.kit/'helene-build.json').write_text(json.dumps({'version':'3.11.0'}, indent=2))
        (self.target/'.updater').mkdir()
        state = self.target/'.updater/state.json'
        state.write_text('{"state":"running"}')
        self.install(archive=False, success=False)
        self.assertNotIn(' plan ', (self.lab/'calls').read_text())
        state.write_text('{"state":"done"}')
        self.install(archive=False)
        calls = (self.lab/'calls').read_text()
        self.assertIn('--force-recreate', calls)
        self.assertIn(' watch id', calls)


if __name__ == '__main__':
    unittest.main(verbosity=2)
