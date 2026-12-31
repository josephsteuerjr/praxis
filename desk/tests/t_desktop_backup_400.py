"""One desktop backup belongs to the whole roster, never a single transfer."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from t_server_return_1211 import Scenario, link, write
from localharness import (carry, carry_payload, desktop_layout, essential_backup,
                          program_commands, server_return, server_transfer)


class DesktopBoundary(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.scene = Scenario(self.base)
        self.program = self.scene.program
        self.home = self.base / 'customer/Helene'
        self.folder = self.home / 'desktop'
        self.data = self.home / 'data'
        self.peer = self.home / 'agents/second/data'
        self.config = self.folder / 'helene.json'
        self.other = self.folder / 'agents/second/helene.json'
        self.enterContext(patch.object(Path, 'home', return_value=self.home.parent))
        self.enterContext(patch.object(desktop_layout, 'home', return_value=self.home))
        self.enterContext(patch.object(desktop_layout, '__file__', str(self.program / 'app/localharness/desktop_layout.py')))
        self.enterContext(patch.object(server_transfer.owner_stop, 'stopped', return_value=True))
        write(self.program / 'python-app.json', json.dumps({'delivery':'portable', 'desktop_profile':desktop_layout.FORMAT}))
        self.scene.config.unlink()
        write(self.data / 'memory/story.md', 'main only')
        write(self.peer / 'memory/story.md', 'second only')
        write(self.other, json.dumps({'tree':str(self.peer), 'agent':{'name':'second'}}))
        self.configure(self.data)

    def configure(self, tree, destination=''):
        write(self.config, json.dumps({'tree':str(tree), 'backup':{'dir':str(destination)}}))

    def test_backup_commands_and_writer_keep_all_profiles_out_of_the_destination(self):
        safe = self.folder / 'backups'
        for path in (self.data / 'backups', self.data / 'memory/custom', self.peer / 'files',
                     self.folder / 'imports/peer/data/custom', self.folder / 'returns/unit/roots/data',
                     self.program / 'backups', self.base / 'external', '../data/copies'):
            with self.subTest(path=path):
                self.configure(self.data, path)
                self.assertEqual(essential_backup.destination(self.program), safe)
                result = program_commands.invoke(self.folder, self.program, 'backup_now', {})
                self.assertEqual(Path(result['path']).parent, safe)
                self.assertEqual(program_commands.invoke(self.folder, self.program, 'backup_list', {})['dir'], str(safe))
        result = essential_backup.snapshot(self.program, self.peer / 'files')
        self.assertEqual(Path(result['path']).parent, safe)
        self.configure(self.home, 'copies')
        self.assertEqual(essential_backup.destination(self.program), self.folder / 'copies')
        link(self.folder / 'redirect', self.peer)
        self.configure(self.data, 'redirect')
        with self.assertRaises(ValueError):
            essential_backup.destination(self.program)

    def test_old_roster_archives_not_in_preview_or_next_move_after_dir_change(self):
        self.configure(self.data, self.data / 'custom')
        snapshot = Path(program_commands.invoke(self.program, self.program, 'backup_now', {})['path'])
        with zipfile.ZipFile(snapshot) as archive:
            self.assertEqual(archive.read('data/memory/story.md'), b'main only')
            self.assertEqual(archive.read('agents/second/data/memory/story.md'), b'second only')
        raw = snapshot.read_bytes()
        for dest in ('backups', 'retained-assets/1234/backups', 'custom', 'memory/saved'):
            write(self.data / dest / snapshot.name, raw)
        write(self.data / 'custom/renamed.zip', raw)
        write(self.data / 'custom' / (snapshot.name + '.tmp'), raw[:32])
        write(self.data / 'retained-assets/1234/sample.wav', 'my sample')
        project = self.base / 'outside-project'
        write(project / snapshot.name, raw)
        write(project / 'ordinary.txt', 'mine')
        with zipfile.ZipFile(self.data / 'backups/my-project.zip', 'w') as archive:
            archive.writestr('helene.json', '{}')
            archive.writestr('story.md', 'mine')
        self.configure(self.data, 'other')
        scope = server_transfer.transfer_scope(self.config)['scope']
        preview = next(root for root in scope['roots'] if root['kind'] == 'data')
        self.assertEqual(len(preview['host_backups']), 6)
        self.assertEqual(preview['files'], 3)
        for transfer in (False, True):
            mover = server_transfer.carry if transfer else carry
            result = mover.export(self.config, program=self.program, projects=[project], preserve_phone_lease=transfer)
            with zipfile.ZipFile(result['archive']) as archive:
                self.assertFalse(any(snapshot.name in name or 'renamed.zip' in name for name in archive.namelist()))
                self.assertIn('data/workspace/projects/outside-project/ordinary.txt', archive.namelist())
                self.assertIn('data/backups/my-project.zip', archive.namelist())
                self.assertIn('data/retained-assets/1234/sample.wav', archive.namelist())
            self.assertTrue(set(preview['host_backups']).issubset(result['skipped']))
        self.assertEqual((self.data / 'custom' / snapshot.name).read_bytes(), raw)
        write(self.base / 'ordinary/helene.json', json.dumps({'tree':'data', 'backup':{'dir':'custom'}}))
        write(self.base / 'ordinary/data' / snapshot.name, raw)
        self.assertEqual(essential_backup.destination(self.base / 'ordinary'), self.base / 'ordinary/custom')
        ordinary = carry.export(self.base / 'ordinary/helene.json')
        with zipfile.ZipFile(ordinary['archive']) as archive:
            self.assertEqual(archive.read('data/' + snapshot.name), raw)

    def test_own_returned_project_can_travel_again_but_not_with_peer_or_stale_receipt(self):
        scene = self.scene
        identity = 'af0123456789abcd'
        server = self.base / 'snapshot'
        write(server / 'data/memory/story.md', 'back from VPS')
        write(server / 'project-1/notes.md', 'own project')
        link(server / 'data/workspace/mnt/shared', server / 'project-1')
        decisions = [{'path':'/srv/shared', 'bring':True}]
        meta = {'version':'2.7.0', 'config':{}, 'git':[], 'projects':decisions,
                'transfer_id':scene.row['id'], 'return_id':identity, 'archive_sha':scene.row['archive_sha']}
        payload = server_return.places(self.config, identity)['payload'] / 'payload.zip'
        receipt = carry_payload.create(payload, {name:server / name for name in ('data', 'project-1')}, metadata=meta)
        state = {'id':identity, 'phase':'downloaded', 'projects':decisions,
                 'remote':{'sha256':receipt['sha256'], 'version':meta['version']}}
        server_transfer.save_transfer(self.config, dict(scene.row, **{'return':state}))
        result = server_return.run(scene.raw, self.config, self.program, projects=decisions)
        returned = Path(result['data'])
        project = returned.parent / 'project-1'
        self.assertEqual((returned / 'workspace/mnt/shared/notes.md').read_bytes(), b'own project')
        plan = [{'path':str(project), 'bring':True}]
        selected = server_transfer.chosen_projects(self.config, plan)
        sent = carry.export(self.config, projects=selected, preserve_phone_lease=True)
        with zipfile.ZipFile(sent['archive']) as archive:
            self.assertEqual(archive.read('data/workspace/projects/project-1/notes.md'), b'own project')
            self.assertEqual(json.loads(archive.read(carry.LINKS))['links'][0]['target'], 'workspace/projects/project-1')
        # A second deployment was cancelled by stopping only the server copy.
        # The returned project still belongs to this unchanged local profile.
        live = server_transfer.receipt_path(self.config)
        history = live.parent / 'server-transfer-history' / (scene.row['id'] + '.json')
        write(history, live.read_bytes())
        server_transfer.save_transfer(self.config, dict(scene.row, id='1' * 24))
        with patch.object(server_transfer, 'connect'), patch.object(server_transfer, 'execute', return_value=(0, '{"ok":true}', '')):
            server_transfer.recover_local(dict(scene.raw, fingerprint=scene.row['fingerprint']), self.config)
        self.assertEqual(server_transfer.chosen_projects(self.config, plan), selected)
        carry.export(self.config, projects=selected)
        for path in (project, self.data, self.data / 'memory', self.home, returned):
            with self.assertRaises(ValueError):
                carry.export(self.other, projects=[path])
        ready = returned.parent.parent / '.payload-ready.json'
        write(ready, json.dumps(dict(json.loads(ready.read_bytes()), sha256='0' * 64)))
        with self.assertRaises(server_transfer.TransferError):
            server_transfer.chosen_projects(self.config, plan)
        with self.assertRaises(ValueError):
            carry.export(self.config, projects=[project])


if __name__ == '__main__':
    unittest.main()
