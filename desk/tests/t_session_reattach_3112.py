"""A transferred profile reopens on its new channel, not the last window's events."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import python_app
from localharness import session_host as session
from localharness.package_notice import read, write


class Reattach(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HELENE_USER_DATA=str(home/'main')))
        self.enterContext(patch.object(Path, 'home', return_value=home))
        self.root = home/'program'
        for name, cfg in [('main', 'helene.json'), ('peer', 'agents/peer/helene.json')]:
            (home/name).mkdir()
            write(self.root/cfg, {'tree': str(home/name), 'mode': 'local', 'setup_complete': True})
        write(self.root/'app/static/index.html', {})
        self.host = session.Host(self.root)
        self.addCleanup(self.host.server.server_close)
        self.enterContext(patch.object(self.host.owner, 'start'))
        self.enterContext(patch.object(self.host.owner, 'readiness', return_value={}))
        self.enterContext(patch.object(session.owner_stop, 'stopped', return_value=False))
        self.host.publish('running')
        # Real admission, selection and event delivery; no child or external service.
        self.enterContext(patch.object(session, '_rpc', self.transport))

    def transport(self, descriptor, action, args=None, **kwargs):
        self.assertEqual(descriptor['generation'], self.host.descriptor['generation'])
        return self.host.dispatch(action, args or {})

    def test_reattach_ignores_old_local_replacement_but_keeps_first_live_event(self):
        first = session.SessionClient(self.root, self.host.descriptor, lambda *_: None, agent='peer')
        self.addCleanup(first.close)
        first.invoke('switch_agent', {'id': 'main'})
        self.assertEqual(self.host.observers[first.observer]['agent'], 'main')
        with patch.object(self.host.owner.storage, 'invoke', return_value={'ok': True}):
            self.assertTrue(first.invoke('memory_storage_status', {'agent_id': 'main'})['ok'])
        self.assertEqual(self.host.events[-1]['name'], 'replace-window')
        cfg = self.root/'helene.json'
        write(cfg, dict(read(cfg), mode='remote', base='https://server.invalid', key='fixture'))
        self.host.publish('owner-stopped')
        first.close()

        app = python_app.Application(self.root, self.root/'app/static')
        self.addCleanup(app.close)
        delivered = threading.Event()

        def receive(name, data):
            app.event(name, data)
            if name == 'notification':
                delivered.set()

        def in_flight(descriptor, action, args=None, **kwargs):
            result = self.transport(descriptor, action, args, **kwargs)
            if action == 'attach':
                # The event precedes the attach reply. Draining history in a
                # separate request would lose this window's first notification.
                self.host.event('notification', {'body': 'live'})
            return result

        with patch.object(session, '_rpc', in_flight):
            app.host = session.SessionClient(self.root, self.host.descriptor, receive, app.origin, 'main')
        app.channel = app.host.channel()
        app.bridge()
        proxy = app.window_proxy
        self.assertIsNotNone(proxy)
        self.assertTrue(delivered.wait(5))
        self.assertEqual(app.events, [{'name': 'notification', 'data': {'body': 'live'}}])
        self.assertIs(app.window_proxy, proxy)
        self.assertFalse(app.channel['local_agent'])

    def test_replacement_arrives_before_switch_reply(self):
        fetched, delivered = threading.Event(), threading.Event()
        def delayed(descriptor, action, args=None, **kwargs):
            result = self.transport(descriptor, action, args, **kwargs)
            if action == 'events' and result['events']:
                fetched.set()
            if action == 'invoke' and args['command'] == 'switch_agent':
                self.assertTrue(fetched.wait(5))
            return result

        def receive(name, data):
            if name == 'replace-window':
                delivered.set()

        with patch.object(session, '_rpc', delayed):
            client = session.SessionClient(self.root, self.host.descriptor, receive, agent='main')
            try:
                client.invoke('switch_agent', {'id': 'peer'})
                self.assertTrue(delivered.wait(5))
                self.assertEqual(client.selected, 'peer')
            finally:
                client.close()

    def test_relaunch_uses_selected_peer_without_changing_default(self):
        def render(app):
            self.assertEqual(app.channel['agent_id'], 'main')
            app.invoke('switch_agent', {'id': 'peer'})
            app.invoke('restart_self', {})
            app.invoke('python_window', {'action': 'exit'})

        for flag in ([], ['--agent', 'main'], ['--agent=main']):
            with self.subTest(flag=flag), patch.object(python_app.Application, 'serve', render), \
                    patch('webbrowser.open'), patch.object(os, 'execv') as execute:
                self.assertEqual(python_app._main(['--root', str(self.root), '--browser', *flag]), 0)
                command = execute.call_args.args[1]
                self.assertEqual(command[2:], ['--root', str(self.root), '--browser', '--agent', 'peer',
                                               '--launch-intent', 'manual'])
                self.assertFalse((self.root/'agent-default.json').exists())
                self.assertFalse(self.host.observers)


if __name__ == '__main__':
    unittest.main()
