"""A VPS is not a local runner: window admission, gateway, and strict proofs."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import t_server_return_1211 as fixture
from localharness import agents, owner_stop, remote_locator, session_host
from localharness.python_controller import Controller


class RemoteWindow(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=root / 'user'))
        self.enterContext(patch.object(owner_stop, 'stopped', return_value=False))
        self.scene = fixture.Scenario(root)
        self.cfg = self.scene.config
        fixture.write(self.scene.program/'agents/peer/helene.json', json.dumps({
            'mode': 'local', 'tree': str(root/'peer'), 'port': 8194, 'agent': {'name':'Peer'}}))
        self.host = object.__new__(session_host.Host)
        self.host.root = self.scene.program
        self.host.stop = threading.Event()
        self.owner = self.host.owner = Controller(self.scene.program, Mock(), agent='peer')
        self.locate = self.enterContext(patch.object(remote_locator, 'locate', side_effect=OSError('offline')))

    def test_ready_receipt_and_live_peer_do_not_require_https_for_controls(self):
        self.assertEqual(self.owner.current().id, 'peer')
        with patch.object(self.owner, 'readiness', side_effect=RuntimeError('local listener unconfirmed')) as ready:
            self.assertEqual(self.host.dispatch('readiness', {'agent':'main', 'window':True}),
                             {'remote':True, 'deferred':True})
            self.assertTrue(self.owner.invoke('switch_agent', {'id':'main'})['ok'])
            self.assertTrue(self.owner.channel()['discover_server'])
            self.assertTrue(self.owner.invoke('server_transfer', {'action':'status'})['pending'])
            bootstrap = self.host.dispatch('program_channel', {'agent':'main', 'ready':True})
            self.assertFalse(bootstrap.get('discover_server'))
            self.assertFalse(bootstrap['key'] or bootstrap['base'])
            ready.assert_not_called()
            self.locate.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, 'unconfirmed'):
                self.owner.invoke('switch_agent', {'id':'peer'})
            self.assertEqual(self.owner.selected, 'main')
        with patch('localharness.python_updates.request_json') as send:
            for args in ({}, {'window':True, 'require_runner':True}):
                with self.assertRaisesRegex(OSError, 'offline'):
                    self.host.dispatch('readiness', {'agent':'main', **args})
            with self.assertRaisesRegex(OSError, 'offline'):
                self.host.dispatch('program_channel', {'agent':'main'})
            send.assert_not_called()

    def test_resume_of_transferred_profile_cannot_clear_local_stop(self):
        with self.owner.selection('main'), patch.object(owner_stop, 'stopped', return_value=True), \
             patch.object(self.owner, 'start') as start:
            with self.assertRaisesRegex(RuntimeError, 'серверную копию'):
                self.owner.invoke('owner_control', {'action':'resume'})
            start.assert_not_called()
            self.assertTrue(self.owner.invoke('owner_state', {})['stopped'])

    def test_fresh_authenticated_home_proof_and_fresh_gateway_after_rotation(self):
        seen = []
        class Home(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                seen.append((self.path, self.headers.get('Authorization')))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"tree":"/vps/data"}' if len(seen)==1 else b'{}')
        server = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), Home))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        fresh = f'http://127.0.0.1:{server.server_port}'
        self.locate.side_effect = [fresh, fresh, fresh, 'https://rotated.invalid']
        args = {'agent':'main', 'require_runner':True}
        proof = self.host.dispatch('readiness', args)
        self.assertEqual(proof['base'], agents.read_config(self.cfg)['base'])
        self.assertEqual(proof['connected_base'], fresh)
        self.assertTrue(proof['connected'])
        with self.assertRaisesRegex(ValueError, 'identity unavailable'):
            self.host.dispatch('readiness', args)
        self.assertEqual(seen, [('/api/home', 'Bearer window-key')]*2)
        for origin in (fresh, 'https://rotated.invalid'):
            channel = self.host.dispatch('program_channel', {'agent':'main'})
            self.assertEqual(channel['base'], origin)
            self.assertFalse(channel.get('discover_server'))

    def test_lost_fence_during_discovery_cancels_gateway_admission(self):
        def locate(cfg):
            fixture.back.transfer.save_transfer(self.cfg, {**self.scene.row, 'return_offline':True})
            return 'https://rotated.invalid'
        self.locate.side_effect = locate
        with self.assertRaisesRegex(RuntimeError, 'changed during discovery'):
            self.host.dispatch('program_channel', {'agent':'main'})
        held = self.host.dispatch('program_channel', {'agent':'main'})
        self.assertEqual((held['base'], held['key'], held['control_only']), ('','',True))
        self.locate.assert_called_once()


if __name__ == '__main__':
    unittest.main()
