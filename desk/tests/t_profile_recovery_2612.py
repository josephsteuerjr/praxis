"""Synthetic startup and archive checks. No live channel, profile, or installer."""
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import python_app
import python_migrate
from localharness import agents, app_migration, clean_update, cleanup_notice, migration_lifecycle
from localharness import python_source_updater, server_return, update_progress
from localharness.package_notice import read, write
from deskd import rooms
import t_clean_switch_0511 as clean_fixture
import t_work_status_2612 as fixture


class Returned(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.trees = [self.root/'main-data', self.root/'peer-data']
        self.paths = [self.root/'helene.json', self.root/'agents/peer/helene.json']
        self.code = self.root/'tree'
        self.code.mkdir()
        for path, tree in zip(self.paths, self.trees):
            tree.mkdir()
            write(path, dict(mode='local', tree=str(tree), code=str(self.code), runner='runner.py', setup_complete=True))
        self.note = dict(id='migration', state='prepared', new_root=str(self.root),
                         data_paths=list(map(str,self.trees)), source_paths=[dict(selected=str(self.code))])
        self.record = self.root/'python-migration.json'
        write(self.record, self.note)
        self.host = Mock()
        self.host.readiness.side_effect = lambda agent, **kw: dict(id=agent.id, tree=str(agent.tree),
            code=str(self.code), channel_pid=7, runner_pid=8)

    def hold(self, index):
        marker = 'a'*24
        path = self.paths[index]
        write(path, dict(read(path),return_pending=marker))
        receipt = self.trees[index]/'memory/.state/server-transfer.json'
        write(receipt, dict(id=marker,phase='server-stopped',returned={'id':'return'}))
        return receipt

    def test_ready_peer_not_a_substitute_for_pending_main_or_reverse(self):
        for index, other in enumerate(('peer','main')):
            with self.subTest(index=index):
                self.host.reset_mock()
                receipt = self.hold(index)
                proof = python_app.migration_proof(self.host,self.root)
                self.host.readiness.assert_called_once()
                self.assertEqual([a['id'] for a in proof['agents']], [other])
                self.assertEqual(proof['id'],other)
                with self.assertRaises(ValueError):
                    app_migration.confirm_started(self.root,'migration',proof=dict(proof,pending_returns={}))
                ack = app_migration.confirm_started(self.root,'migration',proof=proof)
                self.assertEqual(ack['state'],'new_app_started')
                target = agents.find(self.root,other)
                responses = [dict(product='Hélène',root=str(target.config.parent)),dict(tree=str(target.tree))]
                with patch('localharness.python_updates.request_json',side_effect=responses), \
                     patch('localharness.desktop_supervisor._token',return_value='fixture'):
                    python_migrate.retained_startup(self.root,ack)
                self.assertEqual(read(self.paths[index])['return_pending'],read(receipt)['id'])
                server_return.release_pending(self.paths[index])
                self.assertNotIn('return_pending', read(self.paths[index]))
                write(self.record, self.note)

    def test_no_phantom_success_for_all_held_or_mismatched_receipt(self):
        receipt = self.hold(1); self.hold(0)
        with self.assertRaises(RuntimeError):
            python_app.migration_proof(self.host, self.root)
        write(receipt, dict(read(receipt),id='b'*24))
        with self.assertRaises(server_return.ReturnError):
            agents.update_roster(self.root)
        self.host.readiness.assert_not_called()
        self.assertEqual(read(self.record), self.note)


def test_clean_ack_with_shortcut_failure_is_not_a_rollback():
    case = clean_fixture.CleanSwitch()
    try:
        case.setUp()
        value,args,spawn = case.internal_fixture()
        with patch.object(clean_update.subprocess,'Popen',side_effect=spawn), \
             patch.object(migration_lifecycle,'install_shortcuts',side_effect=OSError('shortcut')), \
             patch.object(python_source_updater,'_job_report') as publish:
            assert clean_update.run(args,value,None,lambda:False) == 0
        receipt = read(case.new/'python-migration.json')
        assert receipt['state'] == 'retirement_incomplete'
        result = publish.call_args.kwargs['result']
        assert result['effect'] == 'committed' and result['cleanup_errors'] == ['shortcut']
        assert update_progress.status(case.new)['cleanup_state'] == receipt['state']
        warning = cleanup_notice.status(case.new)
        assert warning['startup_confirmed'] and warning['old_folder_removed']
        assert not case.old.exists()
        assert (Path(receipt['data_paths'][0])/'memory/history').read_bytes() == b'irreplaceable owner history'
    finally:
        case.doCleanups()


def test_archive_check_is_private_read_only_and_bound_to_revision_and_profile():
    f = fixture.WorkStatus()
    try:
        f.setUp()
        key = f.case_id()
        token = 'continuity-report:' + key
        report = dict(state='unknown', delivery_key=token, text=fixture.SECRET)
        f.case(status='verifying', report=report)
        path = f.tree/'memory/work/tasks'/key/'TASK.md'
        path.write_bytes(path.read_bytes().replace(b'---\n', b'---\nphase: "deliver"\n', 1))
        base = '?section=cards&check='+key+'&revision='
        archive = f.put('memory/groups/'+fixture.ROOM+'.jsonl', b'')
        entry = dict(delivery_key=token, timestamp=fixture.NOW, outgoing=True, text=fixture.SECRET,
                     message_id=rooms.delivery_id(token),source_audience=dict(chat=fixture.ROOM,is_dm=True,owner=True))
        raw = (json.dumps(entry)+'\n').encode()
        assert f.dispatch(base+'1', role='device')['status']==403
        for data, expected in [(b'', 'absent'), (raw,'match'), (raw*2,'conflict'),
                               (raw.replace(b'private-sentinel',b'changed'),'conflict'),(raw+b'{','unavailable')]:
            archive.write_bytes(data)
            before = f.state()
            assert f.view(base+'1') == {'archive':expected}
            assert f.view(base+'2') == {'archive':'unavailable'}
            assert f.state() == before
        archive.write_bytes(raw)
        moved = f.put('other/helene.json', f.config.read_bytes())
        with patch.object(fixture.readers,'config_path',return_value=moved):
            assert f.view(base+'1') == {'archive':'unavailable'}
            page = f.view('?section=cards')['cards']
            assert page['issues']['profile'] == 1 and not page['items']
    finally:
        f.doCleanups()
