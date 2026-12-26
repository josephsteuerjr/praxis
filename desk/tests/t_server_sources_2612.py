"""Tiny source/ZIP fixtures only: neither execute nor qualify an ELF or Docker."""
from pathlib import Path
import json
import sys
import tempfile
import unittest
import zipfile

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK / 'installer'), str(DESK / 'server/updater')]
import build_server_bundle as server
import portable_sources as sources


class ServerSources(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.src, self.out, self.relay = root / 'src', root / 'stage', root / 'relay'
        for name in ('LICENSE', 'NOTICE', 'desk/installer/THIRD-PARTY.md',
                     'praxis/agent.py', 'praxis/turns.py', 'praxis/llm.py', 'praxis/requirements.txt',
                     'desk/localharness/runner.py', 'desk/deskd/agenda.py', 'desk/resources/help.md',
                     'desk/server/helene.server.json', 'desk/server/updater/shipped-code.json',
                     'desk/deskapp.py', 'desk/python_app.py', 'desk/python_migrate.py', 'desk/helene_setup.py',
                     'desk/windows_start.py', 'desk/first_start_window.py'):
            self.put(name, b'base')
        self.put('helene/core/agent.py', b'edition')
        for lang in ('ru', 'en', 'fr', 'zh'):
            self.put('desk/lang/' + lang + '.json', b'{}')
        for name in ('app', 'mobile', 'miniapp'):
            self.put(f'desk/{name}/dist/index.html', name.encode())

    def put(self, name, data):
        path = self.src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_direct_application_rejects_empty_client_even_without_receipt(self):
        path = self.put('desk/miniapp/dist/index.html', b'  ')
        for state in ('empty', 'absent'):
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, 'index: miniapp'):
                sources.application(self.src)
            if state == 'empty':
                path.unlink()

    def test_server_passport_matches_final_members_including_generated_prints(self):
        # Structural fixture following t_server_arm64_1111, never a runnable relay.
        self.relay.mkdir()
        header = b'\x7fELF\x02\x01' + bytes(12) + (183).to_bytes(2, 'little')
        (self.relay / 'praxis-relay-headless').write_bytes(header)
        (self.relay / 'LICENSE').write_bytes(b'fixture')
        (self.relay / 'BUILD-PASSPORT.json').write_text(json.dumps({
            'format': 'helene-server-relay.v1', 'source_commit': '0' * 40,
            'target': 'linux-arm64', 'sha256': server.digest(header)}), encoding='utf8')
        old = sys.path.copy()
        self.addCleanup(setattr, sys, 'path', old)
        archive = server.build(self.src, self.out, version='0.0.0', arch='arm64', relay=self.relay)
        with zipfile.ZipFile(archive) as z:
            passport = json.loads(z.read('Helene/SERVER-SOURCE.json'))
            for group in ('core', 'application', 'generated'):
                for name, row in passport[group].items():
                    raw = z.read(('Helene/tree/' if group == 'core' else 'Helene/') + name)
                    self.assertEqual(server.digest(raw), row['sha256'], name)
                    if group != 'generated':
                        self.assertEqual(raw, (self.src / row['origin']).read_bytes())
            self.assertEqual(z.read('Helene/tree/agent.py'), b'edition')
            self.assertEqual(z.read('Helene/app/static/index.html'), b'app')
            self.assertEqual(z.read('Helene/app/mobile/index.html'), b'mobile')
            self.assertEqual(z.read('Helene/app/miniapp/index.html'), b'miniapp')
            prints = 'server/updater/shipped-code.json'
            self.assertIn(prints, passport['generated'])
            self.assertNotIn(prints, passport['application'])
            inventory = json.loads(z.read('Helene/' + prints))['0.0.0/server-linux-arm64']
            self.assertEqual(inventory['tree/agent.py'], server.digest(b'edition'))
            self.assertIn('app/localharness/runner.py', inventory)


if __name__ == '__main__':
    unittest.main()
