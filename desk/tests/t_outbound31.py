"""SQL outbound recovery. Disposable files; no SSH server, bot or Docker needed."""
from contextlib import closing, nullcontext
import ast
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK / 'localharness'), str(DESK / 'server'), str(DESK)]
import carry
import import_agent


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())


def profile(root):
    config = root / 'helene.json'
    put(config, json.dumps({'tree': 'data', 'code': 'tree', 'mode': 'local',
                           'telegram': {'bot_token': 'fixture', 'owner_id': 123}}))
    put(root/'helene-build.json', '{"version":"3.10.0"}')
    put(root/'server/install.sh', '# fixture')
    put(root/'server/relay-linux-x86_64/praxis-relay-headless', 'fixture-relay')
    put(root/'server/relay-linux-x86_64/BUILD-PASSPORT.json', '{}')
    put(root/'requirements.txt', '')
    put(root/'app/localharness/carry.py', 'LIFE_SCHEMA = ' + repr(carry.LIFE_SCHEMA))
    put(root/'app/localharness/runner.py', '')
    put(root/'app/localharness/life_storage.py', '')
    put(root/'tree/forks_service.py', '')
    put(root/'tree/forks_runtime.py', 'PORTABLE_LIFE = 1\nVERSION = 11\n')
    state = root/'data/memory/.state'
    epoch = 'b'*32
    put(state/'forks.mode', 'active\n')
    put(state/'forks.archive-only.json', '{}\n')
    put(state/'forks.epoch', epoch+'\n')
    (state/'epoch'/('sql-'+epoch)).mkdir(parents=True)
    db = state/'forks2.sqlite3'
    with closing(sqlite3.connect(db)) as conn:
        conn.execute('PRAGMA user_version=11')
        conn.execute('CREATE TABLE control(id,incarnation,status)')
        conn.execute("INSERT INTO control VALUES(1,?,'ready')", (epoch,))
        conn.commit()
    return config, db


class Outbound(unittest.TestCase):
    def setUp(self):
        from localharness import server_transfer as st, python_desktop_commands as commands
        self.st = st
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg, self.db = profile(self.root)
        agent = SimpleNamespace(config=self.cfg, tree=self.root/'data', id='fixture')
        self.owner = SimpleNamespace(current=lambda: agent, root=self.root, status=lambda: {},
                                     transfer_lock=threading.Lock(), resume_lock=threading.Lock())
        self.invoke = commands.invoke
        self.raw = {'host':'test.invalid','confirmed_host':True,'expected_config':str(self.cfg)}
        self.files = {}; self.exports = []; self.installs = 0
        self.claim = None; self.installed = False; self.fault = ''
        key = SimpleNamespace(asbytes=lambda: b'fixture')
        self.raw['fingerprint'] = st.fingerprint(key)
        transport = SimpleNamespace(start_client=lambda **kw: None, close=lambda: None, get_remote_server_key=lambda: key)
        client = SimpleNamespace(close=lambda: None, open_sftp=lambda: nullcontext(SimpleNamespace(put=self.upload)))
        for target, attr, value in ((st.owner_stop,'stopped',lambda:True), (st,'connect',lambda raw:client),
                                    (st,'execute',self.execute), (st.paramiko,'Transport',lambda *a:transport),
                                    (st.paramiko,'HostKeys',lambda: SimpleNamespace(load=lambda *a:None,lookup=lambda *a:None)),
                                    (st.remote_locator,'locate',lambda cfg:'https://test.invalid'),
                                    (st.remote_locator,'read',self.read)):
            change = patch.object(target, attr, value); change.start(); self.addCleanup(change.stop)

    def upload(self, path, remote):
        if remote.endswith('/agent.zip'):
            self.exports.append(self.st.digest(Path(path)))
            if self.fault == 'sftp': raise EOFError('SFTP disconnected')
        self.files[remote] = Path(path).read_bytes()

    def execute(self, client, cmd, **kwargs):
        row = self.st.saved_transfer(self.cfg)
        ok = lambda value='': (0, value, '')
        absent = (1,'','')
        if cmd == 'id -u': return ok('0')
        if cmd == 'cat /etc/os-release': return ok('ID=ubuntu')
        if cmd == 'uname -m': return ok('aarch64' if self.fault=='arm' else 'x86_64')
        if cmd.startswith('test -e '): return ok() if self.installed else absent
        if cmd.startswith('test -d '): return ok() if self.claim or self.fault=='occupied' else absent
        if cmd.startswith('test ! -e ') and '.window-transfer.json' in cmd:
            if self.fault=='recover': raise EOFError('preclaim check interrupted')
            return absent if self.claim else ok()
        if cmd.startswith('docker inspect '): return ok() if self.installed else absent
        if cmd.startswith('cat ') and cmd.endswith('/.window-transfer.json'):
            return ok(json.dumps(self.claim)) if self.claim else absent
        if cmd.startswith('if test -e ') and 'echo present' in cmd: return ok('present' if self.claim else '')
        if cmd.startswith('sha256sum '): return ok(hashlib.sha256(self.files[cmd.split()[1]]).hexdigest())
        if cmd.startswith('umask 077; python3 -I -c '):
            self.assertEqual(row['phase'], 'archive')
            self.claim = {k:row[k] for k in ('id','archive_sha','program_sha')}
            if self.fault == 'claim': raise EOFError('claim reply lost')
        if cmd.startswith('python3 -I -c ') and 'never_installed' in cmd:
            self.assertNotIn(str(self.root),cmd)
            self.assertIsNotNone(self.claim,'Do not create a remote lock in an unclaimed directory')
            return ok('{"ok":true}')
        if 'sh server/install.sh' in cmd:
            self.assertIn(row['phase'], ('installing','connecting','ready'))
            self.assertIn('HELENE_TRANSFER_ID='+self.claim['id'], cmd)
            self.assertIn('HELENE_ARCHIVE_SHA='+self.claim['archive_sha'], cmd)
            self.installs += 1
            if self.fault == 'before': raise EOFError('installer interrupted')
            self.installed = True
            if self.fault == 'after': raise EOFError('installer reply lost')
        if cmd.startswith('if test -e ') and '.transfer-import.sha256' in cmd:
            if self.fault=='retired': return ok('retired')
            if self.fault=='updater': return ok(row['archive_sha']+'\ntrue\nfalse\n')
            if self.fault=='no-import': return absent
            return ok(row['archive_sha']+'\ntrue\ntrue\n') if self.installed else absent
        if cmd.startswith('cat ') and cmd.endswith('/desk-token'):
            if self.fault == 'token': raise EOFError('token reply lost')
            return ok('private-window-key')
        if cmd.startswith('cat ') and cmd.endswith('/helene-build.json'): return ok('{"version":"3.10.0"}')
        return ok()

    @staticmethod
    def read(request):
        if request.full_url.endswith('/panic'): return {'stopped': True}
        if request.full_url.endswith('/supervisor'):
            return {'kind':'serverboot','alive':True,'children':[{'id':'channel','alive':True},{'id':'runner','alive':False}]}
        return {'agent':{'name':'fixture'},'desk':{'version':'3.10.0'}}

    def move(self):
        return self.invoke(self.owner, 'server_transfer', {'action':'run','request':json.dumps(self.raw)})

    def test_returned_profile_fresh_sql_departure_and_every_lost_reply(self):
        st = self.st
        retired = {'phase':'server-stopped','id':'c'*24, 'returned':{'id':'d'*16},
                   'fingerprint':self.raw['fingerprint'], 'destination':list(st.parameters(self.raw)),
                   'deployment':st.destination(self.raw)}
        st.save_transfer(self.cfg, retired)
        target = st.status(self.cfg)['next_deployment']
        self.assertEqual(st.destination({'deployment':target}), target)
        for key in ('directory','project','container'):
            self.assertNotEqual(target[key], retired['deployment'][key])
        self.raw['deployment'] = target
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('PRAGMA journal_mode=wal')
            db.execute('CREATE TABLE recent(value)'); db.execute('INSERT INTO recent VALUES(99)'); db.commit()
            self.assertGreater(self.db.with_name(self.db.name+'-wal').stat().st_size,0)
            for fault, phase in [('sftp','archive'), ('claim','archive'), ('before','installing'),
                                 ('after','installing'), ('token','connecting')]:
                self.fault = fault
                with self.assertRaises(EOFError): self.move()
                row = st.saved_transfer(self.cfg)
                self.assertEqual(row['phase'],phase)
                self.assertNotEqual(row['id'], retired['id'])
                self.assertTrue(st.probe(self.raw,self.cfg)['resumable'])
                with self.assertRaises(st.boot.LayoutError): st.boot.claim_tree(self.root/'data')
                if fault == 'after': put(self.root/'tree/new.py', 'post-move local change')
        self.fault = ''
        self.assertTrue(self.move()['stopped'])
        self.assertTrue(self.move()['stopped'])  # GUI failed to persist mode=remote
        self.assertEqual(self.installs,2)
        self.assertEqual(self.exports,[row['archive_sha']]*2)
        kit = next(blob for name,blob in self.files.items() if name.endswith('/program.tar.gz'))
        with tarfile.open(fileobj=io.BytesIO(kit)) as sent:
            self.assertEqual(sent.extractfile('server/relay-linux-x86_64/praxis-relay-headless').read(),b'fixture-relay')
            self.assertIn('server/relay-linux-x86_64/BUILD-PASSPORT.json',sent.getnames())
        self.assertEqual(st.saved_transfer(self.cfg)['phase'],'ready')
        self.assertNotIn('private-window-key',st.receipt_path(self.cfg).read_text())
        history = st.receipt_path(self.cfg).parent/'server-transfer-history'/(retired['id']+'.json')
        self.assertEqual(json.loads(history.read_bytes()),retired)
        with zipfile.ZipFile(row['archive']) as arc:
            self.assertFalse(any('server-transfer' in name or name.endswith(('-wal','-shm')) for name in arc.namelist()))
            self.assertEqual(json.loads(arc.read(carry.PASSPORT))['schema'],carry.LIFE_SCHEMA)
            target = self.root/'copy.db'; target.write_bytes(arc.read('data/memory/.state/forks2.sqlite3'))
            with closing(sqlite3.connect(target)) as db:
                self.assertEqual(db.execute('SELECT value FROM recent').fetchone(),(99,))

    def test_retired_or_returning_profile_cannot_be_unfenced(self):
        st = self.st
        for phase in ('returned-retired','returning','installing'):
            row = {'phase':phase,'id':'a'*24,'return':{'phase':'started'},'deployment':st.destination(self.raw),
                   'destination':list(st.parameters(self.raw)),'fingerprint':self.raw['fingerprint']}
            st.save_transfer(self.cfg,row)
            with self.assertRaises(st.TransferError): self.move()
            with self.assertRaises(st.TransferError): st.recover_local(self.raw,self.cfg)
            self.assertEqual(st.saved_transfer(self.cfg), row)
        self.assertFalse(self.files)

    def test_lost_or_different_claim_does_not_create_new_installation(self):
        self.fault='before'
        with self.assertRaises(EOFError): self.move()
        claim = self.claim
        for self.claim in (None, {**claim,'archive_sha':'0'*64}):
            with self.assertRaises(self.st.TransferError): self.move()
        self.assertEqual(self.installs,1)
        self.assertEqual(len(self.exports),1)

    def test_interrupted_upload_before_marker_can_return_to_local_stop(self):
        self.fault='sftp'
        with self.assertRaises(EOFError): self.move()
        self.assertIsNone(self.claim)
        self.assertTrue(self.st.probe(self.raw,self.cfg)['resumable'])
        self.fault='recover'
        with self.assertRaises(EOFError): self.st.recover_local(self.raw,self.cfg)
        self.assertEqual(self.st.saved_transfer(self.cfg)['phase'],'archive')
        self.fault='occupied'
        check=self.st.probe(self.raw,self.cfg)
        self.assertFalse(check['ok'] or check['resumable'])
        self.assertTrue(check['recoverable'])
        with self.assertRaises(self.st.TransferError): self.move()
        result=self.invoke(self.owner,'server_transfer',{'action':'recover-local','request':json.dumps(self.raw)})
        self.assertTrue(result['ok'])
        self.assertEqual(self.st.saved_transfer(self.cfg)['phase'],'server-stopped')
        self.assertTrue(self.st.owner_stop.stopped())
        self.assertEqual(self.installs,0)

    def test_committed_transfer_repairs_stopped_updater_without_second_upload(self):
        self.fault='token'
        with self.assertRaises(EOFError): self.move()
        row=self.st.saved_transfer(self.cfg)
        self.st.save_transfer(self.cfg,{**row,'return_offline':True})
        put(self.root/'tree/new.py','post-move local change')
        self.fault='updater'
        self.assertTrue(self.move()['stopped'])
        self.assertNotIn('return_offline',self.st.saved_transfer(self.cfg))
        self.assertEqual(self.installs,2)
        for self.fault in ('retired','no-import'):
            with self.assertRaises(self.st.TransferError): self.move()
        self.assertEqual(self.installs,2)
        self.assertEqual(len(self.exports),1)
        self.fault='retired'
        check=self.st.probe(self.raw,self.cfg)
        self.assertFalse(check['ok'] or check['resumable'])
        self.assertTrue(check['recoverable'])
        self.assertTrue(self.st.recover_local(self.raw,self.cfg)['ok'])

    def test_arm_detects_all_relay_dependencies_before_export(self):
        self.fault='arm'; initial=json.loads(self.cfg.read_bytes())
        for choice in ({'relay':{'enabled':True}}, {'model':{'framework':'chatgpt'}},
                       {'voice':{'codex_enabled':True}}, {'images':{'enabled':True}},
                       {'voice':{'enabled':True,'recognition':'astra'}}):
            put(self.cfg,json.dumps({**initial,**choice}))
            with self.assertRaisesRegex(self.st.TransferError,'x64'): self.move()
            self.assertFalse(self.st.saved_transfer(self.cfg))
        put(self.cfg,json.dumps(initial))
        self.assertTrue(self.move()['stopped'])
        self.assertEqual(len(self.exports),1)

    def test_runner_start_paused_before_reservation_rechecks_fence_under_lease(self):
        boot = self.st.boot; tree = self.root/'data'; lock = boot.tree_lock_path(tree)
        self.addCleanup(boot.release_tree)
        original_open=os.open
        def reserve(path, flags, *args, **kwargs):
            if Path(path)==lock and flags & os.O_EXCL:
                put(self.st.receipt_path(self.cfg),'{"phase":"archive"}')
            return original_open(path, flags, *args, **kwargs)
        with patch.object(os,'open',reserve), self.assertRaises(boot.LayoutError):
            boot.claim_tree(tree)
        self.assertFalse(lock.exists())
        self.assertIsNone(boot._LOCK['path'])

    def test_transfer_first_reservation_has_birth_and_legacy_gap_needs_dead_pid(self):
        import psutil
        boot = self.st.boot; tree = self.root/'data'; lock = boot.tree_lock_path(tree)
        self.addCleanup(boot.release_tree)
        self.assertFalse(boot.claim_tree(tree,role='server-transfer'))
        owner=boot._read_lock(lock)
        self.assertEqual(owner.pop('birth'),psutil.Process().create_time())
        boot.release_tree()
        put(lock,json.dumps(owner))
        self.assertEqual(boot.claim_tree(tree),owner)
        with patch.object(psutil,'pid_exists',return_value=False):
            self.assertFalse(boot.claim_tree(tree))
        self.assertNotEqual(boot._read_lock(lock)['token'],owner['token'])

    def test_sql_maintenance_cannot_unlink_a_racing_transfer_lease(self):
        from localharness import boot, config_transaction
        tree=self.root/'data'; lock=boot.tree_lock_path(tree)
        put(lock,'{"pid":123}')
        # A concurrent acquirer uses this same kernel lock. It must not be
        # able to replace the stale file until maintenance removes that file.
        def verify(path):
            self.assertEqual(path,lock)
            with self.assertRaises(OSError):
                with config_transaction.transaction(lock,timeout_sec=0):
                    self.fail('unguarded stale recovery')
            return True
        with patch.object(boot,'dead_local_owner',side_effect=verify) as checked:
            with boot.birth_custody(tree,maintenance=True):
                self.assertEqual(boot._read_lock(lock)['role'],'explicit first-create')
            checked.assert_called_once()
        self.assertFalse(lock.exists())


@unittest.skipUnless(sys.platform.startswith('linux'), 'POSIX import and fsync')
class Bootstrap(unittest.TestCase):
    def test_publish_retries_between_stage_and_claim_without_overwriting_either(self):
        # Exercise the actual host-side Python, independently of Paramiko.
        module=ast.parse((DESK/'localharness/server_transfer.py').read_bytes())
        script=next(ast.literal_eval(n.value) for n in module.body if isinstance(n,ast.Assign)
                    and getattr(n.targets[0],'id',None)=='_PUBLISH')
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp).resolve(); root=base/'agent'; stage=base/'kit'; work=base/'part'
            put(work/'agent.zip','original')
            put(root/'other','unrelated')
            claim=json.dumps({'id':'1'*24,'archive_sha':'2'*64,'program_sha':'3'*64})
            def publish(record,*args):
                return subprocess.run([sys.executable,'-I','-B','-c',script,str(root),str(stage),record,*args],
                                      capture_output=True,timeout=10).returncode
            self.assertNotEqual(publish(claim,work),0)
            self.assertFalse(work.exists())
            self.assertEqual((root/'other').read_text(),'unrelated')
            (root/'other').rename(base/'other')
            self.assertEqual(publish(claim),0)
            self.assertEqual(publish(claim),0)
            put(work/'agent.zip','replacement')
            self.assertNotEqual(publish(claim,work),0)
            self.assertNotEqual(publish('{}'),0)
            self.assertEqual((stage/'agent.zip').read_text(),'original')
            self.assertEqual((root/'.window-transfer.json').read_text(),claim)

    def test_source_importer_finishes_after_app_rename_and_preserves_later_life(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base/'installation'; config, _ = profile(root)
            kit = base/'bootstrap'; (kit/'server').mkdir(parents=True)
            entry = kit/'server/import_agent.py'
            shutil.copyfile(DESK/'server/import_agent.py',entry)
            shutil.copytree(DESK/'localharness',kit/'app/localharness',ignore=shutil.ignore_patterns('__pycache__'))
            archive = base/'move.zip'
            with zipfile.ZipFile(archive,'w') as bundle:
                bundle.writestr(carry.PASSPORT,json.dumps({'schema':carry.LIFE_SCHEMA,'life':'legacy'}))
                bundle.writestr('helene.json','{"agent":{"name":"synthetic"}}')
                bundle.writestr('data/memory/.state/forks.mode','legacy\n')
                from localharness import carry_inventory
                carry_inventory.seal(bundle)
            expected = hashlib.sha256(archive.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError,'receipt'): import_agent.install(root,archive,expected='f'*64)
            rename = Path.rename
            def crash(path, target):
                if path == root/'.transfer-import/incoming/app': raise OSError('app gap')
                return rename(path,target)
            with patch.object(Path,'rename',crash), self.assertRaisesRegex(OSError,'app gap'):
                import_agent.install(root,archive,expected=expected)
            self.assertFalse((root/'app').exists())
            def resume():
                out = subprocess.check_output([sys.executable,'-I','-B',str(entry),'--root',str(root),'--archive',str(archive)],
                                              env={**os.environ,'HELENE_ARCHIVE_SHA':expected})
                return json.loads(out)
            self.assertTrue(resume()['stopped'])
            self.assertEqual(json.loads(config.read_bytes())['agent']['name'],'synthetic')
            self.assertTrue((root/'data/.owner-stop/stop.json').is_file())
            recent = root/'data/memory/later.md'; put(recent,'after first boot')
            self.assertFalse(resume()['imported'])
            self.assertEqual(recent.read_text(),'after first boot')


if __name__ == '__main__': unittest.main()
