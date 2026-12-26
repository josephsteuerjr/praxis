"""Disposable native views: reply delivery and profile-channel readiness."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import python_app
from localharness import session_host, owner_stop, owner_resume, startup_diagnostics
from localharness.package_notice import write


class NativeTransport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_window_lost_during_reply_does_not_turn_success_into_command_failure(self):
        # No network timing dependency: fail the real handler's first/second write.
        app = object.__new__(python_app.Application)
        app.root = self.root
        app.origin = 'http://127.0.0.1:42135'
        app.token = 'fixture'
        handler = app._handler()
        for failure, at in [(ConnectionAbortedError, 1), (BrokenPipeError, 2), (ConnectionResetError, 2)]:
            with self.subTest(failure=failure, write=at):
                request = object.__new__(handler)
                request.path = '/__python__/invoke'
                request.requestline = 'POST /__python__/invoke HTTP/1.1'
                request.command = 'POST'
                request.request_version = 'HTTP/1.1'
                body = json.dumps({'command': 'fixture', 'args': {'case': at}}).encode()
                request.headers = {'Host': '127.0.0.1:42135', 'Origin': app.origin,
                                   'X-Helene-Window': app.token, 'Content-Length': str(len(body))}
                request.rfile = io.BytesIO(body)
                request.wfile = Mock()
                request.wfile.write.side_effect = [1] * (at - 1) + [failure(), 1, 1]
                app.invoke = Mock(return_value={'applied': True})
                with patch('localharness.operation_diagnostics.record') as diag:
                    request.do_POST()
                app.invoke.assert_called_once_with('fixture', {'case': at})
                diag.assert_not_called()
                self.assertEqual(request.wfile.write.call_count, at)
                self.assertTrue(request.close_connection)

        # An error *from the operation* must still be recorded and returned to the caller.
        request.rfile = io.BytesIO(body)
        request.wfile = io.BytesIO()
        app.invoke = Mock(side_effect=ConnectionResetError('fixture'))
        with patch('localharness.operation_diagnostics.record') as diag:
            request.do_POST()
        diag.assert_called_once()
        self.assertEqual(json.loads(request.wfile.getvalue().split(b'\r\n\r\n', 1)[1])['error_type'],
                         'ConnectionResetError')

    def test_resume_reopens_exact_observer_before_channel_readiness(self):
        from localharness import server_transfer
        cfg = self.root / 'helene.json'
        write(cfg, {'tree': str(self.root / 'data'), 'code': 'tree', 'setup_complete': True})
        host = session_host.Host(self.root)
        self.addCleanup(host.server.server_close)
        origin = 'http://127.0.0.1:42135'
        host.observers['view'] = {'origin': origin, 'agent': 'main'}
        host.publish('owner-stopped')
        stopped = True
        observed = []

        def clear(**kwargs):
            nonlocal stopped
            self.assertFalse(session_host.configured_origin(cfg, origin))
            stopped = False

        def at_start():
            observed.append(session_host.configured_origin(cfg, origin))
            self.assertFalse(session_host.configured_origin(cfg, 'http://127.0.0.1:42136'))

        with patch.dict(os.environ, {'HELENE_MIGRATION_SESSION_TREE': '', 'HELENE_MIGRATION_SESSION_JOB': ''}), \
             patch.object(owner_stop, 'stopped', side_effect=lambda: stopped), \
             patch.object(owner_resume, 'clear', side_effect=clear), \
             patch.object(host.owner, 'start', side_effect=at_start), \
             patch.object(server_transfer, 'saved_transfer', return_value={}), \
             patch.object(host.owner, 'readiness', return_value={}), \
             patch.object(startup_diagnostics, 'owner_result'):
            host.dispatch('invoke', {'agent': 'main', 'command': 'owner_control', 'arguments': {'action': 'resume'}})
            self.assertEqual(observed, [True])
            self.assertTrue(session_host.configured_origin(cfg, origin))
            host.dispatch('detach', {'observer': 'view', 'agent': 'main'})
            self.assertFalse(session_host.configured_origin(cfg, origin))


if __name__ == '__main__':
    unittest.main()
