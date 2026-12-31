"""Portable desktop: one extraction supplies code, one profile owns the transfer.

No SSH/Docker: the return starts with a fully downloaded, verified payload.
The legacy POSIX home layout is also exercised by Windows builds.
"""
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent), str(HERE.parent / 'localharness')]
from t_server_return_1211 import Scenario, CLEAN, link, write
from localharness import (carry, carry_payload, carry_scope, component_store, data_relocation,
                          desktop_layout, profile_paths, server_connections, server_return, server_transfer)


class DesktopCarry(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(temp).resolve()
        self.scene = Scenario(self.base)
        self.program = self.scene.program
        self.home = self.base / 'user' / 'Helene'
        self.folder = self.home / 'desktop'
        self.config = self.folder / 'helene.json'
        self.enterContext(patch.object(Path, 'home', return_value=self.home.parent))
        self.enterContext(patch.object(desktop_layout, 'home', return_value=self.home))
        self.enterContext(patch.object(desktop_layout, '__file__', str(self.program / 'app/localharness/desktop_layout.py')))
        self.enterContext(patch.object(component_store, '__file__', str(self.program / 'app/localharness/component_store.py')))
        self.enterContext(patch.object(server_transfer.owner_stop, 'stopped', return_value=True))
        write(self.program / 'python-app.json', json.dumps({'desktop_profile': desktop_layout.FORMAT,
                                                            'delivery': 'portable'}))
        write(self.program / 'server/install.sh', 'installer')
        write(self.program / 'requirements.txt', '')
        self.stale = self.base / 'discarded'
        write(self.stale / 'tree/agent.py', 'old code')
        write(self.stale / 'app/deskapp.py', 'old app')
        cfg = json.loads(self.scene.config.read_bytes())
        self.scene.config.unlink()
        cfg.update(tree=str(self.home), code=str(self.stale / 'tree'), app=str(self.stale / 'app/deskapp.py'),
                   runner=str(self.stale / 'runner.py'), python=str(self.stale / 'python'),
                   installed={'version': '2.8.0'})
        write(self.config, json.dumps(cfg))
        write(self.home / 'memory/story.md', 'previous life')
        write(self.home / 'agents/other/data/memory/secret', 'neighbor')
        write(self.folder / 'backups/old.zip', 'private backup')
        self.before = sorted(p.relative_to(self.program) for p in self.program.rglob('*'))

    def assert_program_paths(self):
        cfg = json.loads(self.config.read_bytes())
        for field in ('python', 'app', 'runner', 'code'):
            self.assertTrue(Path(cfg[field]).is_relative_to(self.program), field)
        self.assertEqual(self.before, sorted(p.relative_to(self.program) for p in self.program.rglob('*')))

    def test_carry_cli_uses_only_registered_desktop_locations(self):
        with patch.object(carry, '__file__', str(self.program/'app/localharness/carry.py')):
            self.assertEqual(carry._cli_config('helene.json'), self.config)
            self.assertEqual(carry._cli_config(str(self.program/'helene.json')), self.config)
            peer = self.folder/'agents/peer/helene.json'
            write(peer, '{}')
            self.assertEqual(carry._cli_config(str(peer)), peer)
            with self.assertRaises(ValueError):
                carry._cli_config(str(self.program/'agents/peer/helene.json'))
            self.assertFalse((self.program/'helene.json').exists())

    def test_preview_archive_and_kit_do_not_collect_the_roster_or_old_program(self):
        link(self.home / 'workspace/neighbors', self.home / 'agents')
        write(self.home / 'workspace/desktop/notes.txt', 'ordinary folder')
        write(self.home / '.desktop-download.json', 'host receipt')
        write(self.home / 'data/owner-stop.json', 'host stop')
        write(self.home / 'data/owner-stop.json.resume-first', 'host stop')
        write(self.home / 'data/.private-temp', 'host stop update')
        review = server_transfer.transfer_scope(self.config)
        roots = {item['kind']: item for item in review['scope']['roots']}
        self.assertEqual(roots['data']['files'], 2)
        self.assertTrue({'desktop', 'agents'} <= {item['path'] for item in review['host_exclusions']})
        self.assertEqual(roots['code']['path'], str(self.program / 'tree'))
        self.assertEqual(roots['application']['path'], str(self.program / 'app'))
        for _ in range(2):
            passport = carry.export(self.config, program=self.program)
            self.assertEqual(passport['version'], '2.7.0')
            self.assertEqual(passport['code']['version'], '2.7.0')
            self.assertEqual(Path(passport['archive']).parent, self.folder / 'exports')
            with zipfile.ZipFile(passport['archive']) as archive:
                self.assertIn('data/workspace/desktop/notes.txt', archive.namelist())
                self.assertEqual(archive.read('data/memory/story.md'), b'previous life')
                self.assertNotIn('data/.desktop-download.json', archive.namelist())
                self.assertFalse(any(n.startswith('data/data/') and not n.endswith('/') for n in archive.namelist()))
                self.assertFalse(any(n.startswith(('data/desktop/', 'data/agents/')) for n in archive.namelist()))
                self.assertEqual(json.loads(archive.read(carry.LINKS))['links'], [])
                self.assertEqual(json.loads(archive.read('helene.json'))['app'], str(self.program / 'app/deskapp.py'))
        kit = self.base / 'kit.tar.gz'
        server_transfer.make_program(self.program, kit, profile_roots=carry_scope.configured_roots(
            self.config, json.loads(self.config.read_bytes())))
        with tarfile.open(kit) as tar:
            self.assertEqual(tar.extractfile('tree/agent.py').read(), CLEAN['tree/agent.py'].encode())
            self.assertNotIn('helene.json', tar.getnames())

    def test_external_projects_never_reintroduce_the_desktop_or_other_agents(self):
        data = self.home / 'data'
        write(data / 'memory/story.md', 'only mine')
        link(self.base / 'alias', self.folder)
        reserved = [self.base / 'alias', self.home / 'agents/other', self.folder / 'backups']
        cfg = json.loads(self.config.read_bytes())
        cfg.update(tree=str(data), sandbox={'mounts': [str(p) for p in reserved]})
        write(self.config, json.dumps(cfg))
        self.assertEqual(carry_scope.discover(self.config)['projects'], [])
        for path in reserved:
            with self.assertRaises(ValueError):
                carry.export(self.config, projects=[path])
        for path in [*reserved, self.stale]:
            write(self.config, json.dumps(dict(cfg, tree=str(path))))
            with self.assertRaises(ValueError):
                carry.export(self.config)
            with self.assertRaises(ValueError):
                server_transfer.receipt_path(self.config)

    def test_peers_use_the_extraction_even_when_the_main_is_not_created(self):
        peer = self.folder / 'agents/other/helene.json'
        write(peer, json.dumps(dict(json.loads(self.config.read_bytes()), tree=str(self.home / 'agents/other/data'))))
        self.config.unlink()
        self.assertEqual(server_return.code_scope(peer, self.program)['agents'], ['main'])
        self.assertEqual(carry_scope.discover(peer)['roots'][1]['path'], str(self.program / 'tree'))

    def test_import_does_not_inherit_the_senders_relay_or_backup_destination(self):
        source = self.base / 'sender'
        write(source / 'helene.json', json.dumps({'tree': 'data', 'backup': {'dir': str(self.stale)},
            'relay': {'enabled': True, 'executable': str(self.stale / 'exe')}}))
        write(source / 'data/memory/story.md', 'new life')
        archive = Path(carry.export(source / 'helene.json')['archive'])
        write(self.config, json.dumps(dict(json.loads(self.config.read_bytes()), mode='local')))
        carry.import_(self.config, archive)
        imported = json.loads(self.config.read_bytes())
        self.assertEqual(imported['relay'], {'enabled': True})
        self.assertNotIn('backup', imported)
        self.assert_program_paths()

    def test_import_never_renames_shared_home_and_rolls_back_bindings(self):
        identity = 'memory/.control/profile-identity.json'
        write(self.home / identity, '{"id":"before"}')
        birth = self.folder / 'kit-birth.json'
        marker = self.folder / 'portable-program.json'
        write(birth, json.dumps({'schema': 1, 'state': 'complete', 'tree': str(self.home)}))
        write(marker, json.dumps({'format': 'helene-portable-program.v1', 'profiles': {
            'helene.json': {'id': 'before', 'path': str(self.home)}}}))
        source = self.base / 'sender'
        write(source / 'helene.json', '{"tree":"data","agent":{"name":"other"}}')
        write(source / 'data/memory/story.md', 'new life')
        write(source / 'data' / identity, '{"id":"after"}')
        archive = Path(carry.export(source / 'helene.json')['archive'])
        previous = json.loads(self.config.read_bytes())
        previous['mode'] = 'local'
        write(self.config, json.dumps(previous))
        with patch.object(carry, '_write_config', side_effect=OSError('full')), self.assertRaises(OSError):
            carry.import_(self.config, archive, keep_config=True)
        self.assertEqual(json.loads(self.config.read_bytes()), previous)
        self.assertEqual(json.loads(birth.read_bytes())['tree'], str(self.home))
        self.assertEqual(json.loads(marker.read_bytes())['profiles']['helene.json']['id'], 'before')
        result = carry.import_(self.config, archive, keep_config=True)
        new = Path(result['data'])
        self.assertTrue(new.is_relative_to(self.folder / 'imports'))
        self.assertEqual((new / 'memory/story.md').read_bytes(), b'new life')
        self.assertEqual((self.home / 'memory/story.md').read_bytes(), b'previous life')
        self.assertEqual((self.home / 'agents/other/data/memory/secret').read_bytes(), b'neighbor')
        self.assertEqual(json.loads(self.config.read_bytes())['agent'], previous['agent'])
        self.assertEqual(json.loads(self.config.read_bytes())['tree'], str(new))
        self.assertEqual(json.loads(birth.read_bytes())['tree'], str(new))
        self.assertEqual(json.loads(marker.read_bytes())['profiles']['helene.json'], {'id': 'after', 'path': str(new)})
        self.assert_program_paths()

    def test_downloaded_return_rehomes_archive_and_never_activates_a_private_program(self):
        server = self.base / 'snapshot'
        for name, text in CLEAN.items():
            write(server / name.replace('tree/', 'code/'), text)
            write(server / 'base' / name, text)
        write(server / 'code/b.py', 'server edit')
        write(server / 'data/memory/learned.md', 'returned life')
        identity = 'abcdef1234567890'
        legacy = server_return._beside(self.home, identity, 1)['payload'] / 'payload.zip'
        legacy.parent.mkdir()
        receipt = carry_payload.create(legacy, {n: server / n for n in ('code', 'app', 'data', 'base')},
                                       metadata={'version': '2.7.0', 'config': {}, 'git': []})
        state = {'id': identity, 'phase': 'downloaded', 'projects': [],
                 'remote': {'sha256': receipt['sha256'], 'version': '2.7.0'}}
        server_transfer.save_transfer(self.config, dict(self.scene.row, **{'return': state}))
        with patch.object(server_transfer.owner_stop, 'stopped', return_value=False):
            result = server_return.run(self.scene.raw, self.config, self.program)
        new = Path(result['data'])
        self.assertTrue(new.is_relative_to(self.folder / 'returns'))
        self.assertEqual((new / 'memory/learned.md').read_bytes(), b'returned life')
        self.assertTrue(legacy.is_file())
        details = server_return.status(self.config)['details']
        self.assertTrue(Path(details['archive']).is_relative_to(self.folder / 'returns'))
        self.assertEqual((Path(details['code']['review_copy']['code']) / 'b.py').read_bytes(), b'server edit')
        self.assertEqual((self.program / 'tree/b.py').read_bytes(), CLEAN['tree/b.py'].encode())
        self.assertEqual((self.stale / 'tree/agent.py').read_bytes(), b'old code')
        self.assertEqual(server_return.status(self.config)['pending_resume'], True)
        self.assert_program_paths()

    def test_cold_sql_to_server_and_back_survives_another_extraction(self):
        from t_return31 import readers, enroll, SQL, VERSION
        from localharness import portable_profile, session_host

        data, server = self.home / 'data', self.base / 'installed-on-server'
        readers(self.program)
        enroll(data)
        cfg = dict(json.loads(self.config.read_bytes()), mode='local', tree=str(data))
        write(self.config, json.dumps(cfg))
        original = carry.export(self.config)
        self.assertEqual(original['schema'], carry.LIFE_SCHEMA)
        readers(server)
        write(server / 'helene.json', '{"tree":"data","code":"tree"}')
        moved = carry.import_(server / 'helene.json', Path(original['archive']))
        self.assertEqual(Path(moved['data']), server / 'data')
        with closing(sqlite3.connect(server / 'data' / SQL)) as db:
            db.execute("INSERT INTO test_messages VALUES(2, 'server')")
            db.commit()
        write(self.config, json.dumps(dict(cfg, mode='remote')))
        identity = 'af0123456789abcd'
        payload = server_return.places(self.config, identity)['payload'] / 'payload.zip'
        receipt = carry_payload.create(payload, {'data': server / 'data', 'code': server / 'tree',
                                                'app': server / 'app'}, metadata={'version':VERSION, 'config':{}})
        state = {'id': identity, 'phase':'downloaded', 'projects':[],
                 'remote':{'sha256': receipt['sha256'], 'version':VERSION}}
        server_transfer.save_transfer(self.config, dict(self.scene.row, **{'return':state}))
        result = server_return.run(self.scene.raw, self.config, self.program)
        new = Path(result['data'])
        self.assertTrue(new.is_relative_to(self.folder / 'returns'))
        replacement = self.base / 'fresh'
        shutil.copytree(self.program, replacement)
        self.program.rename(self.base / 'retired')
        with patch.object(session_host, 'ensure_available', return_value=False), \
             patch.object(session_host, 'control_path', return_value=self.folder / 'control'):
            marker = portable_profile.bind_program(replacement)
        self.assertEqual(marker['profiles']['helene.json'], {'id':'atlas','path':str(new)})
        self.assertEqual(Path(json.loads(self.config.read_bytes())['code']), replacement / 'tree')
        for path, messages in ((new, ['desktop', 'server']), (data, ['desktop'])):
            with closing(sqlite3.connect(path / SQL)) as db:
                self.assertEqual([r[0] for r in db.execute('SELECT message FROM test_messages ORDER BY id')], messages)

    def completed_return(self, attempt=1):
        from t_return31 import readers, enroll, SQL, VERSION
        readers(self.program)
        server = self.base / 'snapshot'
        enroll(server / 'data')
        readers(server)
        identity = 'af0123456789abcd'
        places = server_return._beside(self.home, identity, attempt)
        source = places['home']
        archive = places['payload'] / 'payload.zip'
        receipt = carry_payload.create(archive, {'data': server / 'data', 'code': server / 'tree',
                                                'app': server / 'app'}, metadata={'version':VERSION, 'config':{}})
        carry_payload.stage(archive, source, expected_sha256=receipt['sha256'])
        returned = {'id':identity, 'home':str(source), 'archive':str(archive),
                    'previous_data':str(self.home), 'sha256':receipt['sha256'],
                    'code':{'server_code':str(source / 'roots/code')}}
        tree = source / 'roots/data'
        with closing(sqlite3.connect(tree / SQL)) as db:
            db.execute("INSERT INTO test_messages VALUES(2, 'after the return')")
            db.commit()
        write(tree / 'memory/.state/server-transfer.json', json.dumps(dict(self.scene.row,
              phase='server-stopped', returned=returned)))
        write(self.config, json.dumps(dict(json.loads(self.config.read_bytes()), mode='local',
               tree=str(tree), return_pending=self.scene.row['id'], backup={'dir':str(tree / 'backups')})))
        write(self.config.with_name('kit-birth.json'), json.dumps({'schema':1,'state':'complete','tree':str(tree)}))
        return tree, archive

    def test_completed_posix_return_migrates_newest_data_not_the_archive_and_resumes(self):
        from localharness import portable_profile, profile_move
        from t_return31 import SQL
        tree, archive = self.completed_return(attempt=2)
        archive_bytes = archive.read_bytes()
        self.assertEqual(portable_profile.desktop_tree(self.folder, tree, legacy=True), tree)
        with self.assertRaises(ValueError):
            portable_profile.desktop_tree(self.folder, tree)
        profile_move.check_peer_move(self.program, self.folder, tree)
        with patch.object(profile_move, '_write', side_effect=OSError('power failure')):
            with self.assertRaisesRegex(OSError, 'power failure'):
                portable_profile.bind_program(self.program)
        self.assertFalse(tree.exists())
        marker = portable_profile.bind_program(self.program)
        self.assertNotIn('moving', marker)
        self.assertEqual(marker, portable_profile.bind_program(self.program))
        new = self.folder / 'returns' / tree.parent.parent.name / 'roots/data'
        self.assertEqual(marker['profiles']['helene.json'], {'id':'atlas','path':str(new)})
        self.assertEqual(Path(json.loads(self.config.read_bytes())['backup']['dir']), new / 'backups')
        self.assertEqual(json.loads(self.config.with_name('kit-birth.json').read_bytes())['tree'], str(new))
        details = server_return.status(self.config)['details']
        self.assertEqual(Path(details['archive']).read_bytes(), archive_bytes)
        self.assertTrue(Path(details['archive']).is_relative_to(self.folder / 'returns'))
        self.assertEqual(Path(details['code']['server_code']), new.parent / 'code')
        self.assertTrue(server_return.status(self.config)['pending_resume'])
        with closing(sqlite3.connect(new / SQL)) as db:
            self.assertEqual(db.execute('SELECT message FROM test_messages WHERE id=2').fetchone()[0], 'after the return')
        self.assertEqual((self.home / 'memory/story.md').read_bytes(), b'previous life')

    def test_unrecognized_or_conflicting_posix_return_never_moves(self):
        from localharness import portable_profile, profile_move, session_host
        tree, archive = self.completed_return()
        descriptor = tree / 'memory/.control/desktop-session.json'
        write(descriptor, '{"pid":1}')
        with patch.object(session_host, 'process_state', return_value='unknown'), self.assertRaises(RuntimeError):
            portable_profile.bind_program(self.program)
        descriptor.unlink()
        target = self.folder / 'returns' / tree.parent.parent.name
        target.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            profile_move.check_peer_move(self.program, self.folder, tree)
        target.rmdir()
        archive.write_bytes(b'wrong archive')
        with self.assertRaisesRegex(ValueError, 'archive'):
            portable_profile.bind_program(self.program)
        self.assertTrue(tree.is_dir())
        self.assertFalse(target.exists())
        self.assertFalse(self.config.with_name('portable-program.json').exists())

    def test_connection_migration_is_private_complete_and_once(self):
        old = self.base / 'legacy' / 'server-connections-v1'
        new = self.folder / old.name
        key = 'a' * 32
        record = key + '.json'
        write(old / record, json.dumps({'format': server_connections.FORMAT, 'id': key, 'name': 'demo'}))
        write(old / 'bridges' / record, 'bridge settings')
        write(old / 'bridge-operations' / record, 'operation settings')
        write(old / 'bridges' / key / 'runtime.lock', 'host lock')
        write(old / 'unrelated.txt', 'not ours')
        with patch.object(component_store, 'legacy_root', return_value=old.parent / 'component-store-v1'):
            with patch('localharness.private_files.write_private', side_effect=OSError('full')), self.assertRaises(OSError):
                server_connections.root()
            self.assertFalse(new.exists())
            self.assertEqual(server_connections.read(key)['name'], 'demo')
            self.assertEqual((new / 'bridges' / record).read_bytes(), b'bridge settings')
            self.assertEqual((new / 'bridge-operations' / record).read_bytes(), b'operation settings')
            self.assertFalse((new / 'unrelated.txt').exists())
            self.assertFalse((new / 'bridges' / key).exists())
            (new / record).unlink()
            self.assertEqual(server_connections.profiles(), [])
            self.assertTrue((old / record).is_file())

    def test_old_offline_movers_refuse_before_writing_program_or_profile(self):
        for action in (profile_paths.preview_offline, profile_paths.prepare_offline):
            with self.assertRaisesRegex(ValueError, 'carry.py import'):
                action(self.stale, self.program, self.base / 'other', {})
        with self.assertRaisesRegex(ValueError, 'carry.py import'):
            data_relocation.plan([], self.home, self.base / 'other', self.program, self.stale, self.base / 'receipt')
        self.assertFalse((self.base / 'other').exists())
        self.assertEqual(self.before, sorted(p.relative_to(self.program) for p in self.program.rglob('*')))


if __name__ == '__main__':
    unittest.main()
