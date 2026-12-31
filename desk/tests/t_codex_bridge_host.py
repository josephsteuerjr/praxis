"""Synthetic CPU-only voice host checks: no credentials, actual CLI, account or sound."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import desktop_supervisor as supervisor, standalone_relay as relay, voice_bridge as host
from localharness.codex_bridge import codex


class VoiceHost(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.tree = self.root / 'data'
        self.config = self.root / 'helene.json'
        self.cfg = {'app': 'deskapp.py', 'runner': 'deskapp.py', 'setup_complete': True,
                    'relay': {'enabled': True, 'key': 'synthetic-chat', 'port': 5011},
                    'voice': {'codex_enabled': True}}
        (self.root / 'deskapp.py').touch()
        self.exe = self.root / 'relay-product' / ('praxis-relay-headless.exe' if os.name == 'nt' else 'praxis-relay-headless')
        self.exe.parent.mkdir()
        self.exe.touch()
        self.media = {'HELENE_VOICE_PYTHON': sys.executable,
                      'PRAXIS_VOICE_CODEX': sys.executable, # native placeholder, never started
                      'HELENE_VOICE_CODEX_HOME': str(self.root / 'isolated')}
        (self.root / 'isolated').mkdir()
        self.ambient = {host.KEY: 'wrong', host.PORT: '1', 'RELAY_API_KEY': 'ambient',
                        'OPENAI_API_KEY': 'wrong', 'CODEX_HOME': 'wrong', 'HELENE_TOKEN': 'wrong',
                        'RELAY_PROXY_URL': 'wrong', 'PYTHONPATH': 'wrong'}
        self.enterContext(patch.dict(os.environ, {'HELENE_PINNED_RELAY': '', 'HELENE_SUPERVISOR': ''}))

    def plan(self, **add):
        self.config.write_text(json.dumps(self.cfg))
        return supervisor._specs(self.config, environ={**self.ambient, **add})[1]

    def test_explicit_opt_in_and_dictation_without_cli(self):
        for value in (None, False, 'true', 1):
            self.cfg['voice'] = {'codex_enabled': value, 'speak': True, 'voice': 'codex'}
            self.assertFalse(relay.audio_enabled(self.cfg))
            specs = self.plan(**self.media)
            self.assertNotIn('main:codex_voice', specs)
            for s in specs.values():
                self.assertNotIn(host.KEY, s.env)
                self.assertNotIn(host.PORT, s.env)
            self.assertFalse(host._token_path(self.tree).exists())
        self.cfg['voice'] = {'codex_enabled': True, 'enabled': True, 'recognition': 'codex'}
        self.assertTrue(relay.audio_enabled(self.cfg))
        specs = self.plan()
        self.assertNotIn('main:codex_voice', specs)
        key = host.voice_key(self.cfg, self.tree)
        self.assertRegex(key, '^[a-f0-9]{64}$')
        self.assertEqual(key, specs['main:relay'].env[host.KEY])
        self.assertNotIn(key, self.config.read_text())
        self.assertNotIn(key, repr(specs['main:runner'].env))
        self.assertEqual(specs, self.plan())
        self.cfg['voice']['codex_enabled'] = False
        self.assertEqual(host.voice_key(self.cfg, self.tree), '')
        self.assertNotIn(host.KEY, self.plan()['main:relay'].env)

    def test_managed_pair_and_review_lease_are_separate(self):
        specs = self.plan(**self.media)
        pair = specs['main:codex_voice']
        relay_spec = specs['main:relay']
        self.assertEqual(pair.port, 5027)
        self.assertEqual(pair.env['RELAY_PORT'], '5011')
        self.assertEqual(pair.env[host.KEY], relay_spec.env[host.KEY])
        self.assertNotIn(pair.env[host.KEY], repr(pair.argv))
        self.assertEqual(pair.env['CODEX_HOME'], self.media['HELENE_VOICE_CODEX_HOME'])
        self.assertEqual(pair.argv[1:3], ('-I', '-B'))
        for key in ('RELAY_API_KEY', 'OPENAI_API_KEY', 'HELENE_TOKEN', 'RELAY_AUTH_DIR', 'RELAY_PROXY_URL', 'PYTHONPATH'):
            self.assertNotIn(key, pair.env)
        for role in ('channel', 'runner'):
            for key in (*self.media, host.KEY, host.PORT):
                self.assertNotIn(key, specs['main:' + role].env)
        self.assertNotIn(host.KEY, codex.child_environment(pair.env))
        self.assertEqual(specs, self.plan(**self.media))
        supervisor.Coordinator({key: spec.role for key, spec in specs.items()})
        lease = supervisor.relay_spec(self.config, self.cfg, self.tree, Path(sys.executable),
                                      install_base=self.root, environ=self.ambient)
        self.assertNotIn(host.KEY, lease.env)
        self.assertEqual(lease.env['RELAY_API_KEY'], 'synthetic-chat')
        self.cfg['relay']['port'] = 65535
        next_pair = self.plan(**self.media)['main:codex_voice']
        self.assertTrue(1024 <= next_pair.port < 65535)
        self.assertNotEqual(pair.port, next_pair.port)
        self.assertEqual(pair.env[host.KEY], next_pair.env[host.KEY])

    def test_failed_provision_does_not_break_text_or_reuse_ambient_key(self):
        with patch('localharness.private_files.write_private', side_effect=OSError('disk full')):
            specs = self.plan(**self.media)
        self.assertNotIn(host.KEY, specs['main:relay'].env)
        self.assertNotIn('main:codex_voice', specs)
        self.assertFalse(specs['main:runner'].unavailable)
        self.assertFalse(host.available(self.cfg, self.tree))

    def test_bridge_never_claims_channel_or_neighbor_relay_port(self):
        from types import SimpleNamespace
        self.cfg['relay']['port'] = 8078
        specs = self.plan(**self.media)
        self.assertNotIn('main:codex_voice', specs)
        self.assertIn(host.KEY, specs['main:relay'].env)
        self.cfg['relay']['port'] = 5011
        self.assertIn('main:codex_voice', self.plan(**self.media))
        config = self.root / 'agents/second/helene.json'
        config.parent.mkdir(parents=True)
        cfg = {'app':str(self.root/'deskapp.py'), 'relay':{'enabled':True, 'port':5027}}
        config.write_text(json.dumps(cfg))
        other = SimpleNamespace(base=False, config=config, id='second', port=8095)
        with patch.object(supervisor, 'raisable', return_value=[other]):
            plans = supervisor._plans(self.config, session_host=True, environ=self.media)
        self.assertEqual(plans['second'][1]['second:relay'].port, 5027)
        self.assertNotIn('main:codex_voice', plans['main'][1])
        self.assertIn(host.KEY, plans['main'][1]['main:relay'].env)

    def test_local_proof_never_posts_bearer_to_unverified_listener(self):
        self.plan(**self.media)
        key = host.voice_key(self.cfg, self.tree)
        with patch.object(host.http.client, 'HTTPConnection') as connect, patch.object(host.secrets,'token_hex',return_value='b'*32):
            client = connect.return_value
            response = client.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'wrong'
            self.assertFalse(host.available(self.cfg, self.tree))
            response.read.return_value = host._proof(key, 5011, 'b'*32)
            self.assertTrue(host.available(self.cfg, self.tree))
            client.request.assert_called_with('GET', host.READY, headers={'X-Helene-Challenge':'b'*32})
            self.assertNotIn(key, repr(client.request.call_args))
            self.assertEqual(client.close.call_count, 2)

    def test_host_token_and_staging_do_not_travel_in_backups_or_carry(self):
        from localharness import carry, essential_backup, fence
        self.plan(**self.media)
        token = host._token_path(self.tree)
        self.assertIn(token.parent, fence.secret_paths(self.root, self.tree))
        staging = token.parent / '.private-test/content'
        staging.parent.mkdir()
        staging.write_bytes(b'host-private')
        keep = token.parent.parent / 'voice/owner-setting'
        keep.parent.mkdir()
        keep.write_bytes(b'keep')
        excluded = token.parent.relative_to(self.tree).as_posix() + '/'
        self.assertIn(token.relative_to(self.tree).as_posix(), carry.EPHEMERAL)
        self.assertTrue(carry._skip(excluded, token.parent.name))
        paths = {name for path, name in essential_backup.inventory(self.root)}
        self.assertIn('data/memory/.secrets/voice/owner-setting', paths)
        self.assertFalse(any(excluded in p for p in paths))
        essential_backup.snapshot(self.root, self.root / 'copies')
        with zipfile.ZipFile(next((self.root / 'copies').glob('*.zip'))) as bundle:
            self.assertFalse(any(excluded in p for p in bundle.namelist()))
            self.assertEqual(bundle.read('data/memory/.secrets/voice/owner-setting'), b'keep')

    def test_external_desktop_and_pinned_server_relay(self):
        external = self.root / 'separate-relay'
        external.touch()
        self.cfg['relay']['executable'] = str(external)
        self.assertEqual(self.plan()['main:relay'].argv[0], str(external))
        external.unlink()
        with patch.dict(os.environ, {'HELENE_PINNED_RELAY': str(self.exe)}), patch.object(relay, 'install') as install:
            relay.ensure_configured(self.root, self.cfg)
            self.assertEqual(relay.executable(self.root, self.cfg), self.exe)
            install.assert_not_called()
        self.assertEqual(self.cfg['relay']['executable'], str(external))

    @unittest.skipIf(os.name=='nt', 'POSIX split roles only')
    def test_server_permissions(self):
        from localharness import server_components
        who = {'desk':os.geteuid(), 'agent':os.geteuid(), 'gid':os.getegid()}
        with patch.object(server_components,'roles',return_value=who):
            pair = self.plan(**self.media, HELENE_SUPERVISOR='serverboot')['main:codex_voice']
            self.assertEqual(pair.env['HOME'], '/home/desk')
            self.assertEqual(host._token_path(self.tree).stat().st_mode & 0o777, 0o640)
            self.assertEqual(pair.env[host.KEY], host.voice_key(self.cfg, self.tree))


if __name__ == '__main__':
    unittest.main()
