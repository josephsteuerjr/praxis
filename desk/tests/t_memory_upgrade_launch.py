"""Desktop admission and readiness on synthetic profiles, without model or updater."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import desktop_supervisor as supervisor, runner_startup, session_host
from localharness.package_notice import write


class MemoryLaunch(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()/'program'
        self.data = self.root.parent/'data'
        self.root.mkdir()
        self.data.mkdir()
        self.env = dict(HELENE_MEMORY_UPGRADE='1', HELENE_WINDOW_ROOT=str(self.root),
                        HELENE_SUPERVISOR='python-owner', HELENE_TREE=str(self.data))

    def allowed(self, env=None):
        child = (self.env if env is None else env).copy()
        with patch.object(runner_startup, 'os', Mock(wraps=os, environ=child, getenv=child.get)):
            value = runner_startup.take_memory_upgrade()
            self.assertNotIn('HELENE_MEMORY_UPGRADE', child)
            self.assertFalse(runner_startup.take_memory_upgrade())
            return value

    def test_trial_and_acceptance_defer_until_relaunch(self):
        self.assertTrue(self.allowed())
        path = self.root/'python-migration.json'
        path.write_text('{')
        self.assertFalse(self.allowed())
        for state in ('prepared', 'new_app_started', 'retiring_old', 'failed_before_retirement',
                      'completed', 'retirement_incomplete'):
            write(path, dict(state=state, startup_proof={'runner_pid': 1}))
            self.assertEqual(self.allowed(), state in ('completed', 'retirement_incomplete'))
        path.unlink()
        trial = self.root/'.helene/retirement.json'
        for state in ('prepared', 'probation', 'paused', 'partial', 'completed'):
            write(trial, dict(mode='archive', state=state))
            self.assertEqual(self.allowed(), state == 'completed')
        write(trial, dict(mode='update', state='completed'))
        self.assertFalse(self.allowed())
        write(trial, dict(mode='update', state='completed', finalized_at='now'))
        self.assertTrue(self.allowed())

    def test_direct_and_isolated_runners_do_not_enroll(self):
        (self.root/'data').mkdir()
        for env in ({}, {'HELENE_SUPERVISOR':'python-owner'}, dict(self.env, PRAXIS_TEST='1'),
                    dict(self.env, HELENE_TREE=str(self.root/'data')),
                    dict(self.env, HELENE_SUPERVISOR='serverboot'), dict(self.env, HELENE_TEST_SOURCE_ROOT='test')):
            self.assertFalse(self.allowed(env))

    def test_session_owner_opens_channel_before_runner_and_skips_late_returns(self):
        # Real Host, controller thread and refresh loop. Only the children are stand-ins.
        for name in ('runner.py', 'channel.py'):
            (self.root/name).touch()
        cfg = {'app':str(self.root/'channel.py'), 'runner':str(self.root/'runner.py'),
               'setup_complete':True, 'code':'tree', 'tree':str(self.data)}
        write(self.root/'helene.json', cfg)
        write(self.data/'memory/.control/desk_inbox/.reader.json', {'pid':42, 'at':0})
        peer = self.root/'agents/peer/helene.json'
        peer_cfg = dict(cfg, tree=str(self.root.parent/'peer-data'))
        write(peer, dict(peer_cfg, return_pending='held'))
        host = session_host.Host(self.root)
        self.addCleanup(host.server.server_close)
        owner = host.owner
        children = {}
        def spawn(argv, *, env, **kwargs):
            key = (Path(env['HELENE_CONFIG']).parent, Path(argv[2]).stem)
            children[key] = env
            return Mock(pid=40 + len(children), poll=Mock(return_value=None), handle=None)
        def reply(url, **kwargs):
            value = ({'pid':41, 'product':'Hélène', 'root':str(self.root)} if '/api/who' in url
                     else {'tree':str(self.data)})
            return io.BytesIO(json.dumps(value).encode())
        with (patch.dict(os.environ, HELENE_MEMORY_UPGRADE='1', PRAXIS_TEST='', HELENE_TEST_SOURCE_ROOT=''),
              patch.object(supervisor.owner_stop, 'stopped', return_value=False),
              patch.object(supervisor, '_port_busy', return_value=False),
              patch.object(supervisor.JobChild, 'spawn', side_effect=spawn),
              patch.object(owner, 'sync_publishers'), patch('localharness.windows_mcp_runtime.manager'),
              patch('localharness.desktop_update_request.watch'), patch('localharness.channel_port.ensure_available'),
              patch('urllib.request.build_opener', return_value=Mock(open=reply))):
            try:
                host.dispatch('start', {})
                owner.refresh()
                self.assertNotIn('HELENE_MEMORY_UPGRADE', children[self.root,'channel'])
                self.assertTrue(self.allowed(children[self.root,'runner']))
                self.assertEqual(owner.readiness(timeout=0)['channel_pid'], 41)
                with self.assertRaisesRegex(TimeoutError, 'heartbeat'):
                    owner.readiness(timeout=0, require_runner=True)
                write(peer, peer_cfg)
                owner.refresh()
                self.assertFalse(self.allowed(children[peer.parent,'runner']))
                new = self.root/'agents/new/helene.json'
                home = self.root.parent/'fresh-data'
                home.mkdir()
                write(new.with_name('kit-birth.json'), dict(state='prepared', tree=str(home)))
                write(new, dict(cfg, tree=str(home), port=8191))
                owner.refresh()
                self.assertTrue(self.allowed(children[new.parent,'runner']))
            finally:
                owner.close()
            for lock in (owner.resume_lock, owner.transfer_lock):
                with lock:
                    children.clear()
                    try:
                        owner.start()
                        owner.refresh()
                        self.assertFalse(self.allowed(children[self.root,'runner']))
                    finally:
                        owner.close()
            owner.bootstrap = True
            owner.update_job = dict(kind='migration', tree=str(self.data), id='fixture')
            children.clear()
            try:
                owner.start()
                owner.refresh()
                self.assertFalse(self.allowed(children[self.root,'runner']))
            finally:
                owner.close()


if __name__ == '__main__':
    unittest.main()
