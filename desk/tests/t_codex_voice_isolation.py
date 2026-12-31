"""Two synthetic local profiles; neither real processes nor sockets are used."""
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import agents, codex_speech, desktop_supervisor, voice, voice_bridge


class Isolation(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root = temp / 'program'
        root.mkdir()
        self.enterContext(patch.object(Path, 'home', return_value=temp / 'user'))
        self.enterContext(patch.dict(os.environ, HELENE_SUPERVISOR='', HELENE_PINNED_RELAY=''))
        self.config = root / 'helene.json'
        self.main = {'app': sys.executable, 'python': sys.executable, 'runner': sys.executable,
                     'model': {'model': 'gpt-6.3-astra', 'base_url': 'http://127.0.0.1:5011'},
                     'relay': {'enabled': True, 'port': 5011, 'executable': sys.executable},
                     'voice': {'codex_enabled': True, 'recognition': 'codex', 'enabled': True}}
        self.config.write_text(json.dumps(self.main))
        self.peer = agents.create(root, 'peer')
        self.cfg = agents.read_config(self.peer.config)
        self.media = dict(HELENE_VOICE_PYTHON=sys.executable, PRAXIS_VOICE_CODEX=sys.executable,
                          HELENE_VOICE_CODEX_HOME=str(root))
        self.connect = self.enterContext(patch.object(voice_bridge.http.client, 'HTTPConnection'))
        self.process = self.enterContext(patch.object(psutil, 'Process')).return_value
        self.process.create_time.return_value = 55.0
        self.process.net_connections.return_value = [SimpleNamespace(
            status=psutil.CONN_LISTEN, laddr=('127.0.0.1', 5011))]

    def plans(self):
        self.peer.config.write_text(json.dumps(self.cfg))
        return desktop_supervisor._plans(self.config, session_host=True, environ=self.media)

    def test_inherited_port_never_inherits_voice_authority(self):
        self.assertNotIn('codex_enabled', self.cfg['voice'])
        self.cfg['relay']['enabled'] = True
        self.assertFalse(voice_bridge.voice_key(self.cfg, self.peer.tree))
        self.cfg['voice'].update(codex_enabled=True, enabled=True)
        plans = self.plans()
        tree, main = plans['main']
        _, peer = plans['peer']
        self.assertIn('main:codex_voice', main)
        self.assertIn('5011', peer['peer:relay'].unavailable)
        self.assertNotIn(voice_bridge.KEY, peer['peer:relay'].env)
        self.assertNotIn('peer:codex_voice', peer)
        # A local key exists in both trees, even though only one Relay ran.
        self.assertTrue(voice_bridge.voice_key(self.cfg, self.peer.tree))
        self.assertFalse(voice.stt_state(tree, self.main)['ready'])
        stop = Event()
        with patch.object(desktop_supervisor.owner_stop, 'stopped', return_value=False), \
             patch.object(desktop_supervisor, '_port_busy', return_value=False), \
             patch.object(desktop_supervisor.JobChild, 'spawn', return_value=Mock(pid=123)) as spawn, \
             patch('localharness.desktop_control.Control.tick', return_value=False), \
             patch.object(stop, 'wait', side_effect=lambda _: stop.set()):
            desktop_supervisor.run(self.config, session_host=True, stop=stop, environ=self.media)
        relays = [c.kwargs['env'] for c in spawn.call_args_list if 'RELAY_AUTH_DIR' in c.kwargs['env']]
        self.assertEqual(relays, [main['main:relay'].env])
        self.assertTrue(voice.stt_state(tree, self.main)['ready'])
        self.assertFalse(voice.stt_state(self.peer.tree, self.cfg)['ready'])
        with self.assertRaisesRegex(codex_speech.VoiceError, 'voice_not_configured'):
            codex_speech.client(self.cfg, self.peer.tree, synthesis=True)
        self.connect.assert_not_called()
        self.assertEqual(self.plans(), plans)
        # Giving the peer its own pair works without resetting the main agent.
        self.cfg['relay']['port'] = 5012
        self.cfg['model']['base_url'] = 'http://127.0.0.1:5012'
        own = self.plans()['peer'][1]
        self.assertFalse(own['peer:relay'].unavailable)
        self.assertEqual(own['peer:codex_voice'].port, 5028)
        voice_bridge.bind_relay(own['peer:relay'].env, 456)
        self.assertFalse(voice.stt_state(self.peer.tree, self.cfg)['ready'])
        self.process.net_connections.return_value[0].laddr = ('127.0.0.1', 5012)
        self.assertTrue(voice.stt_state(self.peer.tree, self.cfg)['ready'])

    def test_lost_listener_between_admission_and_post(self):
        tree, main = self.plans()['main']
        voice_bridge.bind_relay(main['main:relay'].env, 123)
        with patch.object(voice_bridge, 'available', return_value=True):
            model, transport = codex_speech.client(self.main, tree, synthesis=True)
        self.process.create_time.return_value = 56.0
        with patch('httpx.Client.stream') as sync, patch('httpx.AsyncClient.stream') as asynchronous:
            with self.assertRaisesRegex(codex_speech.VoiceError, 'voice_not_configured'):
                transport.voices(model)
            with self.assertRaisesRegex(codex_speech.VoiceError, 'voice_not_configured'):
                list(transport.speech(model, 'cove', 'private'))
            sync.assert_not_called()
            asynchronous.assert_not_called()
        self.connect.assert_not_called()
        self.process.create_time.return_value = 55.0
        self.process.net_connections.side_effect = psutil.AccessDenied(123)
        self.assertFalse(voice.stt_state(tree, self.main)['ready'])

    def test_distinct_relay_ports_do_not_imply_distinct_bridges(self):
        self.main['relay']['port'] = 512
        self.config.write_text(json.dumps(self.main))
        self.cfg['relay'].update(enabled=True, port=65024)
        self.cfg['voice']['codex_enabled'] = True
        plans = self.plans()
        self.assertIn('main:codex_voice', plans['main'][1])
        self.assertNotIn('peer:codex_voice', plans['peer'][1])
        self.assertFalse(plans['peer'][1]['peer:relay'].unavailable)
