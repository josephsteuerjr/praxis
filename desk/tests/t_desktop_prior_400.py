"""The last ordinary desktop stays in place. Only its proven roster travels."""
from contextlib import nullcontext
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localharness import agents, boot, desktop_layout, desktop_prior, desktop_status, first_start_profile
from localharness import legacy_desktop, package_notice, profile_move, session_exit, session_host, window_preferences
from localharness.config_transaction import transaction
from localharness.essential_backup import load
from localharness.python_platform import runtime_target


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())


class OrdinaryDesktop(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(tempfile, 'tempdir', str(base)))
        self.enterContext(patch.dict(os.environ, {'HOME':str(base), 'USERPROFILE':str(base),
                                                   'LOCALAPPDATA':str(base/'Local')}))
        self.old = base / 'Downloads/Helene 3.9/Helene'
        self.program = base / 'Downloads/Helene 4.0/Helene'
        self.profile = base / 'Helene'
        self.data = self.profile / 'data' if os.name == 'nt' else self.profile
        self.desktop = self.profile / 'desktop'
        self.session = self.data / 'memory/.control/desktop-session.json'
        self.enterContext(patch.object(desktop_layout, 'home', return_value=self.profile))
        self.enterContext(patch.object(boot, 'protect_profile_git'))
        self.enterContext(patch.object(legacy_desktop, '_quiescent'))
        self.show = self.enterContext(patch.object(desktop_status, 'show', side_effect=lambda _: nullcontext()))
        self.enterContext(patch.object(session_host, '_rpc', side_effect=AssertionError('unexpected RPC')))
        self.owner = self.enterContext(patch.object(session_host, 'process_state', return_value='absent'))
        put(self.program/'python-app.json', {'format':'helene-python-app.v1', 'version':'4.0.0',
            'desktop_profile':desktop_layout.FORMAT,'delivery':'portable','target':runtime_target()})
        # 3.9 Windows had neither delivery nor target in its manifest.
        put(self.old/'python-app.json', {'format':'helene-python-app.v1', 'version':'3.9.0'})
        put(self.old/'helene.json', {'tree':str(self.data), 'setup_complete':True, 'port':8111,
            'model':{'model':'prior'}, 'python':'runtime/python.exe', 'relay':{'executable':str(self.old/'relay')},
            'backup':{'dir':'backups'}, 'voice':{'tts_reference':'voice/example.wav'}})
        put(self.old/'voice/example.wav', b'voice')
        put(self.old/'backups/example.zip', b'backup')
        put(self.old/'window-preferences.json', {'draft.room':'hello', 'frame.theme':'dark'})
        put(self.old/'tree/agent.py', b'not executable authority')
        put(self.data/'memory/groups/chat', b'original')
        put(self.session, {'format':session_host.FORMAT,'tree':str(self.data),'program':str(self.old),
            'state':'stopped', 'pid':12345, 'birth':123, 'generation':'admitted'})
        self.peer = self.old / 'agents/friend'

    def prepare(self):
        return desktop_layout.prepare(self.program)

    def peer_at(self, tree, *, state='complete'):
        put(self.peer/'helene.json', {'tree':'data' if tree == self.peer/'data' else str(tree),
             'agent':{'name':'friend'}, 'enabled':False, 'port':8222})
        put(self.peer/'kit-birth.json', {'schema':1, 'state':state, 'tree':str(tree), 'source':'agents.create'})
        put(self.peer/'soul-seed.md', b'seed')
        put(self.peer/'skills-seed/a.md', b'kept')

    def test_exact_session_preserves_desktop_and_embedded_peer_across_reverse_switch(self):
        source = self.peer / 'data'
        self.peer_at(source)
        put(source/'memory/groups/history', b'peer')
        put(source/'memory/.control/profile-identity.json', {'id':'peer'})
        put(self.data/'memory/.control/profile-identity.json', {'id':'main'})
        put(self.old/'portable-program.json', {'format':'helene-portable-program.v1', 'program':str(self.old),
            'id':'installation', 'profiles':{'helene.json':{'id':'main'}, 'agents/friend/helene.json':{'id':'peer'}}})
        put(self.old/'agent-default.json', {'id':'friend'})
        put(self.old/'owner-stop.json', {'stopped':True})
        put(self.old/'agents-attic/retired/data/soul/SOUL.md', b'not active')
        put(self.peer/'kit-birth.json.claim', b'consumed')
        old = {p:p.read_bytes() for p in self.old.rglob('*') if p.is_file()}
        self.assertEqual(self.prepare(), self.desktop)
        self.show.assert_called_once_with('profile')
        self.assertEqual({p:p.read_bytes() for p in old}, old)
        self.assertFalse((self.desktop/'tree').exists())
        self.assertTrue(first_start_profile.prepared(self.program, SimpleNamespace(data=self.data)))
        self.assertEqual(window_preferences.storage(self.program)['draft.room'], 'hello')
        config = load(self.desktop/'helene.json')
        self.assertEqual(config['tree'], str(self.data))
        self.assertEqual(config['model']['model'], 'prior')
        self.assertEqual(config['port'], 8111)
        self.assertNotIn('executable',config['relay'])
        self.assertEqual(Path(config['voice']['tts_reference']).read_bytes(), b'voice')
        self.assertEqual((Path(config['backup']['dir'])/'example.zip').read_bytes(), b'backup')
        self.assertEqual(load(self.desktop/'agent-default.json'), {'id':'friend'})
        self.assertTrue(load(self.desktop/'owner-stop.json')['stopped'])
        self.assertEqual((self.desktop/'agents-attic/retired/data/soul/SOUL.md').read_bytes(),b'not active')
        self.assertIsNone(agents.find(self.program,'retired'))
        other = agents.find(self.program,'friend')
        self.assertFalse(other.enabled)
        self.assertTrue(other.tree.is_relative_to(self.profile))
        self.assertEqual((other.tree/'memory/groups/history').read_bytes(),b'peer')
        self.assertEqual(load(other.dir/'kit-birth.json')['tree'],str(other.tree))
        self.assertEqual((other.dir/'kit-birth.json.claim').read_bytes(),b'consumed')
        self.assertEqual((other.dir/'skills-seed/a.md').read_bytes(),b'kept')
        self.assertEqual(load(self.desktop/'portable-program.json')['profiles']['agents/friend/helene.json']['id'],'peer')
        self.assertEqual([p.name for p in self.program.iterdir()], ['python-app.json'])
        shutil.rmtree(self.old)
        second = self.program.parent.parent/'another'
        put(second/'python-app.json', load(self.program/'python-app.json'))
        for program in (second,self.program):
            desktop_layout.prepare(program)
            self.assertEqual(load(other.config)['code'],str(program/'tree'))
            self.assertEqual(load(self.desktop/'helene.json')['code'],str(program/'tree'))
            self.assertEqual(agents.find(program,'friend').tree,other.tree)
        self.show.assert_called_once()

    def test_manual_upgrade_notifies_only_imported_profiles_of_the_previous_program(self):
        source = self.peer/'data'
        self.peer_at(source)
        put(self.program/'python-app.json', dict(load(self.program/'python-app.json'), version='4.0.3'))
        for tree in (self.data, source):
            package_notice.observe(tree, self.old, {})
        receipt = load(self.data/'memory/.state/package-version.json')
        self.prepare()
        shutil.rmtree(self.old)
        for tree in (self.data, agents.find(self.program, 'friend').tree):
            package_notice.observe(tree, self.program, {})
            pending = package_notice.pending(tree)
            self.assertIsNotNone(pending)
            self.assertEqual((pending['from_version'], pending['to_version']), ('3.9.0', '4.0.3'))
            package_notice.mark(tree, pending, done=True)
            package_notice.observe(tree, self.program, {})
            self.assertIsNone(package_notice.pending(tree))
        for tree, prior in ((self.profile/'unrelated', receipt),
                            (self.data, dict(receipt, scope='other')),
                            (self.data, dict(receipt, version='3.10.0'))):
            put(tree/'memory/.state/package-version.json', prior)
            package_notice.observe(tree, self.program, {})
            self.assertIsNone(package_notice.pending(tree))

    def test_ordinary_310_and_external_legacy_peer(self):
        put(self.old/'python-app.json', {'format':'helene-python-app.v1','version':'3.10.0','delivery':'portable'})
        source = self.profile.parent / 'Helene-agents/friend-a/data'
        self.peer_at(source)
        put(source/'soul/SOUL.md', b'original')
        package_notice.observe(source, self.old, {})
        self.prepare()
        current = agents.find(self.program,'friend')
        self.assertTrue(current.tree.is_relative_to(self.profile/'agents'))
        package_notice.observe(current.tree, self.program, {})
        self.assertEqual(package_notice.pending(current.tree)['from_version'], '3.10.0')
        self.assertEqual((current.tree/'soul/SOUL.md').read_bytes(),b'original')
        self.assertTrue((self.old/'helene.json').exists())

    def test_no_second_birth_while_old_program_is_retained(self):
        for state in ('prepared','prepared','started'):
            self.peer_at(self.peer/'data',state=state)
            with self.assertRaisesRegex(ValueError,'Finish creating'):self.prepare()
            self.assertFalse(self.desktop.exists())
            put(self.peer/'kit-birth.json.claim', b'claimed')
            put(self.peer/'data/memory/.control/programme-exit-a.json', {})

    def test_discarded_program_does_not_resurrect_stale_exit(self):
        package_notice.observe(self.data, self.old, {})
        put(session_exit.profile_path(self.old,self.data), {'format':session_exit.FORMAT,'program':str(self.old)})
        put(self.session, dict(load(self.session),program=str(self.old.parent/'discarded')))
        self.prepare()
        self.assertFalse((self.desktop/'helene.json').exists())
        self.assertEqual(first_start_profile.selected(self.program,posix=os.name!='nt'),self.data)
        self.assertEqual((self.data/'memory/groups/chat').read_bytes(),b'original')
        self.show.assert_not_called()
        package_notice.observe(self.data, self.program, {})
        self.assertIsNone(package_notice.pending(self.data))

    def test_discarded_zip_with_matching_session_still_notifies_primary(self):
        package_notice.observe(self.data, self.old, {})
        shutil.rmtree(self.old)
        self.prepare()
        self.assertFalse((self.desktop/'helene.json').exists())
        self.assertEqual(first_start_profile.selected(self.program, posix=os.name!='nt'), self.data)
        package_notice.observe(self.data, self.program, {})
        self.assertEqual(package_notice.pending(self.data)['from_version'], '3.9.0')

    def test_new_extraction_in_old_location_notifies_without_reusing_old_settings(self):
        package_notice.observe(self.data, self.old, {})
        shutil.rmtree(self.old)
        self.program.rename(self.old)
        desktop_layout.prepare(self.old)
        self.assertFalse((self.desktop/'helene.json').exists())
        package_notice.observe(self.data, self.old, {})
        self.assertEqual(package_notice.pending(self.data)['from_version'], '3.9.0')

    def test_primary_before_roster_import_support_gets_letter_not_settings(self):
        self._primary_only('3.8.1')

    def test_older_three_series_primary_gets_the_same_handoff(self):
        self._primary_only('3.7.2')

    def _primary_only(self, version):
        put(self.old/'python-app.json', {'format':'helene-python-app.v1', 'version':version})
        package_notice.observe(self.data, self.old, {})
        self.prepare()
        self.assertFalse((self.desktop/'helene.json').exists())
        package_notice.observe(self.data, self.program, {})
        self.assertEqual(package_notice.pending(self.data)['from_version'], version)

    def test_exit_must_be_path_bound_and_unique(self):
        self.session.unlink()
        receipt = {'format':session_exit.FORMAT,'program':str(self.old)}
        put(self.session.with_name('programme-exit-unrelated.json'), receipt)
        self.assertFalse(desktop_prior.adopt(self.program,self.profile))
        put(session_exit.profile_path(self.old,self.data), receipt)
        another = self.old.parent.parent/'other'
        shutil.copytree(self.old,another)
        other = session_exit.profile_path(another,self.data)
        put(other,dict(receipt,program=str(another)))
        with self.assertRaisesRegex(ValueError,'More than one'):self.prepare()
        self.assertFalse(self.desktop.exists())
        other.unlink()
        self.prepare()
        self.assertEqual(load(self.desktop/'helene.json')['model']['model'],'prior')

    def test_unrelated_folder_or_hidden_session_is_not_a_source(self):
        owner = load(self.session)
        for changes in ({'tree':str(self.profile.parent/'other')}, {'format':'unknown'},
                        {'program':str(self.profile.parent/'.praxis-desktop/program')}, {'program':'relative'}):
            put(self.session,dict(owner,**changes))
            self.assertFalse(desktop_prior.adopt(self.program,self.profile))
        put(self.session,owner)
        for changes in ({'format':'other'}, {'version':'4.0.0'}, {'server':True}):
            put(self.old/'python-app.json',dict({'format':'helene-python-app.v1','version':'3.9.0'},**changes))
            self.assertFalse(desktop_prior.adopt(self.program,self.profile))
        self.assertFalse(self.desktop.exists())
        self.show.assert_not_called()

    def test_no_import_while_busy_or_unknown(self):
        for status in ('alive','unknown'):
            self.owner.return_value = status
            with self.assertRaisesRegex(ValueError,'previous'):self.prepare()
            self.assertFalse(self.desktop.exists())
        self.owner.return_value = 'absent'
        with transaction(self.session.with_name('desktop-session-launch')),self.assertRaises(OSError):self.prepare()
        self.assertFalse(self.desktop.exists())

    def test_live_session_with_temporarily_unavailable_program_can_retry(self):
        offline = self.old.rename(self.old.with_name('offline'))
        self.owner.return_value = 'alive'
        with self.assertRaises(ValueError):self.prepare()
        self.assertFalse(self.desktop.exists())
        offline.rename(self.old)
        self.owner.return_value = 'absent'
        self.prepare()
        self.assertEqual(load(self.desktop/'helene.json')['model']['model'],'prior')

    def return_from(self, source, tag):
        receipt = 'memory/.state/server-transfer.json'
        if (source/receipt).exists():
            previous = load(source/receipt)
            put(source/'memory/.state/server-transfer-history'/(previous['id']+'.json'),previous)
        stem = source.name + '-r' + tag*8
        unit = source.with_name(stem+'-2')
        archive = source.with_name(stem+'.payload')/'payload.zip'
        put(archive,b'payload')
        tree = unit/'roots/data'
        digest = hashlib.sha256(b'payload').hexdigest()
        put(unit/'.payload-ready.json',{'prepared':True,'roots':{'data':str(tree),
            'project-1':str(unit/'roots/project-1')},'sha256':digest})
        returned = {'id':tag*16,'home':str(unit),'previous_data':str(source),'archive':str(archive),
                    'sha256':digest,'code':{'server_code':str(unit/'roots/code')}}
        put(source/receipt,{'id':tag*24,'phase':'returned-retired','return':{'id':tag*16,'phase':'done'}})
        put(tree/receipt,{'id':tag*24,'phase':'server-stopped','returned':returned})
        put(tree/'memory/groups/live',tag.encode())
        return tree

    def assert_returned(self, target):
        details = load(target/'memory/.state/server-transfer.json')['returned']
        self.assertEqual(Path(details['home']),target.parent.parent)
        self.assertEqual(Path(details['archive']).read_bytes(),b'payload')
        self.assertEqual(Path(details['code']['server_code']),target.parent/'code')
        roots = load(target.parent.parent/'.payload-ready.json')['roots']
        self.assertEqual(Path(roots['data']),target)
        self.assertEqual(Path(roots['project-1']),target.parent/'project-1')

    def test_two_posix_main_returns_survive_interruption_without_flattening(self):
        # Use the POSIX 3.10 root even on a Windows runner.
        first = self.return_from(self.profile,'a')
        last = self.return_from(first,'b')
        put(self.desktop/'helene.json',{'tree':str(last),'setup_complete':True})
        target = profile_move.return_destination(self.desktop,last)/'roots/data'
        with patch.object(profile_move,'_write',side_effect=OSError('power failure')):
            with self.assertRaisesRegex(OSError,'power failure'):self.prepare()
        self.prepare()
        self.assertFalse(first.exists())
        self.assertEqual(agents.find(self.program,'main').tree,target)
        self.assertEqual((target/'memory/groups/live').read_bytes(),b'b')
        self.assertEqual((target.parents[2]/'data/memory/groups/live').read_bytes(),b'a')
        self.assert_returned(target)

    def test_ordinary_repeated_returns_require_exact_archived_link(self):
        first = self.return_from(self.data,'c')
        last = self.return_from(first,'d')
        put(self.old/'helene.json',{'tree':str(last),'setup_complete':True})
        history = first/'memory/.state/server-transfer-history'/('c'*24+'.json')
        original = load(history)
        put(history,dict(original,id='f'*24))
        with self.assertRaisesRegex(ValueError,'Unrecognized'):self.prepare()
        self.assertFalse(self.desktop.exists())
        self.assertTrue(last.is_dir())
        put(history,original)
        self.prepare()
        target = agents.find(self.program,'main').tree
        self.assertTrue(target.is_relative_to(self.profile))
        self.assertEqual((target/'memory/groups/live').read_bytes(),b'd')

    def test_returned_then_redeployed_stays_remote(self):
        self._redeployed('ready', 'remote')

    def test_returned_then_recovered_locally_keeps_earlier_return(self):
        self._redeployed('server-stopped', 'local')

    def _redeployed(self, phase, mode):
        tree = self.return_from(self.profile,'a')
        receipt = tree/'memory/.state/server-transfer.json'
        history = 'memory/.state/server-transfer-history/'+'a'*24+'.json'
        put(tree/history,load(receipt))
        put(receipt,{'phase':phase,'id':'e'*24,'archive':str(tree/'outbound.zip')})
        put(tree/'outbound.zip',b'outbound')
        put(self.desktop/'helene.json',{'tree':str(tree),'mode':mode,'setup_complete':True})
        self.prepare()
        target = agents.find(self.program,'main').tree
        self.assertTrue(target.is_relative_to(self.desktop/'returns'))
        self.assertEqual(load(self.desktop/'helene.json')['mode'],mode)
        self.assertEqual(load(target/'memory/.state/server-transfer.json'),
                         {'phase':phase,'id':'e'*24,'archive':str(target/'outbound.zip')})
        self.assertEqual(load(target/history)['returned']['home'],str(target.parent.parent))

    def test_discarded_program_cannot_select_retired_primary(self):
        latest = self.return_from(self.data,'a')
        put(self.old/'helene.json',{'tree':str(latest),'setup_complete':True})
        offline = self.old.rename(self.old.with_name('offline'))
        with self.assertRaisesRegex(ValueError,'Restore'):self.prepare()
        self.assertFalse(self.desktop.exists())
        offline.rename(self.old)
        self.prepare()
        self.assertEqual((agents.find(self.program,'main').tree/'memory/groups/live').read_bytes(),b'a')

    def test_returned_peer_moves_its_whole_profile_and_archives_once(self):
        source = self.profile.parent/'Helene-agents'/('friend-'+'a'*32)/'data'
        first = self.return_from(source,'a')
        last = self.return_from(first,'b')
        self.peer_at(last)
        target = profile_move.peer_destination(self.desktop,last)/'data'
        put(source.parent/'backups/example.zip',b'archive')
        with patch.object(profile_move,'_write',side_effect=OSError('power failure')):
            with self.assertRaisesRegex(OSError,'power failure'):self.prepare()
        self.prepare()
        peer = agents.find(self.program,'friend')
        self.assertEqual(peer.tree,target)
        self.assertTrue(peer.tree.is_relative_to(self.profile/'agents'))
        self.assertEqual(load(peer.dir/'kit-birth.json')['tree'],str(target))
        self.assertEqual((target/'memory/groups/live').read_bytes(),b'b')
        self.assertEqual((self.profile/'agents'/source.parent.name/'backups/example.zip').read_bytes(),b'archive')
        self.assert_returned(target)

    def test_returned_peer_requires_idle_predecessor(self):
        source = self.profile.parent/'Helene-agents'/('friend-'+'b'*32)/'data'
        last = self.return_from(source,'a')
        self.peer_at(last)
        put(source/'memory/.control/desktop-session.json', {'state':'unknown'})
        self.owner.side_effect = lambda value: 'unknown' if value['state']=='unknown' else 'absent'
        with self.assertRaisesRegex(RuntimeError,'in use'):self.prepare()
        self.assertTrue(last.is_dir())
        self.assertFalse(self.desktop.exists())
        self.owner.side_effect = None
        self.prepare()
        self.assert_returned(agents.find(self.program,'friend').tree)

    def test_foreign_tree_and_identity_conflict_fail_before_publication(self):
        source = self.profile.parent/'unrelated/data'
        self.peer_at(source)
        put(source/'memory/groups/item', b'untouched')
        with self.assertRaises(ValueError):self.prepare()
        self.assertFalse(self.desktop.exists())
        self.assertEqual((source/'memory/groups/item').read_bytes(),b'untouched')
        shutil.rmtree(self.peer)
        put(self.old/'portable-program.json', {'format':'helene-portable-program.v1',
            'profiles':{'helene.json':{'id':'different'}}})
        put(self.data/'memory/.control/profile-identity.json', {'id':'main'})
        with self.assertRaisesRegex(ValueError,'identity'):self.prepare()
        self.assertFalse(self.desktop.exists())

    def test_interruption_and_changed_copy_leave_no_partial_desktop(self):
        with self.assertRaises(InterruptedError):
            desktop_layout.prepare(self.program,stopped=lambda:True)
        self.assertFalse(self.desktop.exists())
        copy = legacy_desktop._copy
        def corrupt(source,dest):
            copy(source,dest)
            if source.name == 'window-preferences.json':dest.write_bytes(b'changed')
        with patch.object(legacy_desktop,'_copy',side_effect=corrupt),self.assertRaises(ValueError):self.prepare()
        self.assertFalse(self.desktop.exists())
        self.prepare()
        self.assertEqual(window_preferences.storage(self.program)['draft.room'],'hello')


if __name__ == '__main__':
    unittest.main()
