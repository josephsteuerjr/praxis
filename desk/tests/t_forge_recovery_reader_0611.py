"""The actual desktop reader validates reboot proofs without starting Forge."""
from contextlib import nullcontext
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'desk'))
from deskd import forge_reader as reader

spec = importlib.util.spec_from_file_location('reader_fixture_recovery',ROOT/'helene/core/forge_recovery.py')
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


class RecoveredReader(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.task = self.base/'memory/.forge/tasks/code-reader-recovery'
        self.unit = self.task/'agents/agent-old'
        self.unit.mkdir(parents=True)
        boot = int(dt.datetime.now(dt.timezone.utc).timestamp())-600
        old = dt.datetime.fromtimestamp(boot-3600,dt.timezone.utc).isoformat()
        self.put(self.task/'task.json',{'id':self.task.name,'status':'active','root':str(self.base/'workspace'),'scope':'self'})
        self.put(self.unit/'request.json',{'id':self.unit.name,'task_id':self.task.name,
            'root':str(self.base/'workspace'),'scope':'self','role':'worker','status':'running',
            'supervisor_pid':111,'supervisor_started_at':'old-birth','created':old})
        self.put(self.unit/'stop.json',{'state':'unresolved','note':'historical stop'})
        (self.task/'events.jsonl').write_text(json.dumps({'at':old,'kind':'agent_spawned','agent_id':self.unit.name})+'\n',encoding='utf-8')
        original = Path.read_text
        kernel = {'/proc/sys/kernel/random/boot_id':'fixture-boot',
                  '/proc/stat':'btime '+str(boot)+'\n',
                  '/sys/class/dmi/id/product_uuid':'fixture-host'}
        def read_text(path,*args,**kwargs):
            name = str(path).replace('\\','/')
            return kernel[name] if name in kernel else original(path,*args,**kwargs)
        patch = mock.patch.object(Path,'read_text',read_text)
        patch.start();self.addCleanup(patch.stop)
        patch = mock.patch.object(sys,'platform','linux')
        patch.start();self.addCleanup(patch.stop)

    def put(self,path,value):
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(value),encoding='utf-8')

    def prove(self):
        owner = SimpleNamespace(
            _unit_dir=lambda *args:self.unit,
            _mutation_lock=lambda *args:nullcontext(),
            _pid_alive=lambda *args:False,
            _atomic_json=self.put,
            _event=mock.Mock(),
            get=lambda *args:json.loads((self.task/'task.json').read_text(encoding='utf-8')))
        return recovery.reconcile_unit(owner,self.task.name,'agents',self.unit.name,
            actor='fixture-owner',reason='verified execution host reboot',
            host_binding='verified-local-execution-host')

    def history_control(self,action):
        def read(path,default=None):
            try:return json.loads(path.read_bytes())
            except FileNotFoundError:return default
        owner=SimpleNamespace(_unit_dir=lambda *args:self.unit,_mutation_lock=lambda *args:nullcontext(),
            _pid_alive=lambda *args:False,_atomic_json=self.put,_event=mock.Mock(),
            _read_json=read,get=lambda *args:read(self.task/'task.json'),
            _units=lambda task,kind:[{'id':self.unit.name,'status':'unknown'}] if kind=='agents' else [],
            _in_subtree=lambda *args:True)
        return recovery.recovery_control(owner,self.task.name,action,self.unit.name,'',
            host_binding='verified-local-execution-host',reason='owner confirmed execution host')

    def test_damaged_history_is_diagnosed_without_hiding_team_or_starting_forge(self):
        journal=self.task/'events.jsonl';journal.write_bytes(journal.read_bytes()+b'{broken\n')
        before=self.snapshot();row=self.row()
        self.assertEqual(row['recovery']['diagnostic']['code'],'forge_history_corrupt')
        self.assertEqual(row['recovery']['diagnostic']['line'],2)
        self.assertEqual(row['status'],'stop_pending');self.assertEqual(self.snapshot(),before)

    def test_reader_accepts_prepared_history_proof_after_later_boot_and_keeps_stop(self):
        journal=self.task/'events.jsonl';journal.write_bytes(journal.read_bytes()+b'{broken\n')
        original=reader._validator().kernel_boundary()
        later={**original,'boot_id':'later-boot','boot_time':original['boot_time']+300}
        self.assertEqual(self.history_control('prepare_recovery')['status'],'prepared')
        self.assertTrue(self.row()['recovery']['witness_recorded']);self.assertEqual(self.row()['status'],'stop_pending')
        with mock.patch.object(recovery,'kernel_boundary',return_value=later),mock.patch.object(reader._validator(),'kernel_boundary',return_value=later):
            self.assertEqual(self.history_control('recover')['status'],'settled')
            before=self.snapshot();row=self.row()
            self.assertTrue(row['custody_recovered']);self.assertEqual(row['status'],'lost')
            self.assertEqual(row['stop']['state'],'unresolved');self.assertEqual(self.snapshot(),before)

    def row(self):
        return reader.task_detail(self.base,self.task.name)['agents'][0]

    def snapshot(self):
        return {str(path.relative_to(self.base)):path.read_bytes()
                for path in self.base.rglob('*') if path.is_file()}

    def test_valid_proof_releases_derived_pending_stop_and_retains_history(self):
        self.assertEqual(self.row()['status'],'stop_pending')
        self.prove()
        before = self.snapshot()
        had_forge = 'forge' in sys.modules
        row = self.row()
        self.assertEqual(row['status'],'lost')
        self.assertEqual(row['custody'],'recovered_boundary')
        self.assertTrue(row['custody_recovered'])
        self.assertEqual(row['stop']['state'],'unresolved')
        self.assertEqual(self.snapshot(),before)
        self.assertEqual('forge' in sys.modules,had_forge)

    def test_historical_failure_remains_failed(self):
        self.put(self.unit/'result.json',{'status':'failed','result':'fixture failure'})
        self.prove()
        before = self.snapshot()
        row = self.row()
        self.assertEqual(row['status'],'failed')
        self.assertTrue(row['custody_recovered'])
        self.assertEqual(self.snapshot(),before)

    def test_changed_subject_invalidates_recovery(self):
        self.prove()
        # Prime the reusable validator; its verdict must still use fresh inputs.
        self.assertTrue(self.row()['custody_recovered'])
        path = self.unit/'request.json'
        request = json.loads(path.read_text(encoding='utf-8'))
        self.put(path,dict(request,supervisor_pid=222))
        row = self.row()
        self.assertEqual(row['status'],'stop_pending')
        self.assertFalse(row.get('custody_recovered'))

    def test_persisted_flag_and_malformed_proof_do_not_release_custody(self):
        self.put(self.unit/'result.json',{'status':'lost','custody_recovered':True})
        (self.unit/recovery.FILE).write_text('{malformed',encoding='utf-8')
        row = self.row()
        self.assertEqual(row['status'],'stop_pending')
        self.assertFalse(row.get('custody_recovered'))
        self.assertEqual(len(reader.activity(self.base)['active']),1)

    def test_recovered_terminal_outcomes_leave_active_activity(self):
        for status in ('timed_out','stalled','passed','passed_with_skips'):
            with self.subTest(status=status):
                (self.unit/recovery.FILE).unlink(missing_ok=True)
                self.put(self.unit/'result.json',{'status':status})
                self.prove()
                before = self.snapshot()
                activity = reader.activity(self.base)
                self.assertEqual(activity['active'],[])
                self.assertEqual(activity['recent'][0]['agents'][0]['status'],status)
                self.assertEqual(self.snapshot(),before)

    def test_recovered_parent_does_not_hide_an_unrecovered_child(self):
        self.prove()
        child = self.task/'agents/agent-child'
        request = json.loads((self.unit/'request.json').read_text(encoding='utf-8'))
        self.put(child/'request.json',dict(request,id=child.name,parent_unit_id=self.unit.name))
        self.put(child/'stop.json',{'state':'unresolved'})
        row = reader.activity(self.base)['active'][0]
        states = {unit['id']:unit['status'] for unit in row['agents']}
        self.assertEqual(states,{self.unit.name:'lost',child.name:'stop_pending'})

    def test_installed_stock_tree_path_uses_the_same_validator(self):
        self.prove()
        stock = self.base/'programme/tree/forge_recovery.py'
        stock.parent.mkdir(parents=True)
        stock.write_bytes((ROOT/'praxis/forge_recovery.py').read_bytes())
        with mock.patch.object(reader,'__file__',str(self.base/'programme/app/deskd/forge_reader.py')):
            self.assertTrue(self.row()['custody_recovered'])
            stock.write_text('def read_recovery(folder): return None\n',encoding='utf-8')
            self.assertEqual(self.row()['status'],'stop_pending')
            stock.unlink()
            self.assertEqual(self.row()['status'],'stop_pending')


@unittest.skipUnless(os.name == 'nt', 'Windows same-host proof reader')
class WindowsProofReader(unittest.TestCase):
    def test_shipped_companion_validates_proof_without_ambient_profile_imports(self):
        with tempfile.TemporaryDirectory() as temporary:
            base=Path(temporary);root=base/'workspace';root.mkdir()
            task=base/'memory/.forge/tasks/code-windows-reader'
            unit=task/'agents/agent-old';unit.mkdir(parents=True)
            def put(path,value): path.write_text(json.dumps(value),encoding='utf-8')
            put(task/'task.json',{'id':task.name,'root':str(root),'scope':'self','status':'active'})
            put(unit/'request.json',{'id':unit.name,'task_id':task.name,'root':str(root),'scope':'self',
                'status':'running','supervisor_pid':111,'supervisor_started_at':'fixture-birth'})
            put(unit/'stop.json',{'state':'unresolved'})
            code=ROOT/'helene/core/forge_recovery.py'
            stat=code.stat();validator=reader._recovery_validator(code,(stat.st_ino,stat.st_mtime_ns,stat.st_size))
            custody=validator.windows_custody()
            owner=SimpleNamespace(_mutation_lock=lambda *a:nullcontext(),_atomic_json=put,
                                  _proc_started_at=lambda *a:'fixture-birth',_event=mock.Mock())
            proc=SimpleNamespace(pid=111,custody_identity=lambda:{'kind':'windows-job','job_name':custody.new_job_name()})
            custody.bind(owner,unit,proc)
            with mock.patch.object(custody,'stop_job',return_value='job_empty'): custody.reconcile(owner,unit)
            before={p:p.read_bytes() for p in unit.iterdir() if p.is_file()}
            with mock.patch.dict(sys.modules,{'forge_windows_custody':None,'forge_recovery':None}):
                row=reader.task_detail(base,task.name)['agents'][0]
            self.assertTrue(row['custody_recovered']);self.assertEqual(row['status'],'lost')
            self.assertFalse(row['recovery']['available'])
            self.assertEqual({p:p.read_bytes() for p in unit.iterdir() if p.is_file()},before)
            put(unit/'progress.json',{'generation':'changed-after-recovery'})
            self.assertFalse(reader.task_detail(base,task.name)['agents'][0]['custody_recovered'])

    def test_a_stop_answered_by_its_proof_reads_settled_and_any_other_receipt_stays(self):
        # 3.1.1: a Stop that proves the tree extinct answers its own receipt inside the proof.
        with tempfile.TemporaryDirectory() as temporary:
            base=Path(temporary);root=base/'workspace';root.mkdir()
            task=base/'memory/.forge/tasks/code-windows-receipt';task.mkdir(parents=True)
            def put(path,value): path.write_text(json.dumps(value),encoding='utf-8')
            put(task/'task.json',{'id':task.name,'root':str(root),'scope':'self','status':'active'})
            code=ROOT/'helene/core/forge_recovery.py'
            stat=code.stat();validator=reader._recovery_validator(code,(stat.st_ino,stat.st_mtime_ns,stat.st_size))
            custody=validator.windows_custody()
            owner=SimpleNamespace(_mutation_lock=lambda *a:nullcontext(),_atomic_json=put,
                                  _proc_started_at=lambda *a:'fixture-birth',_event=mock.Mock())
            def unit(name):
                folder=task/'agents'/name;folder.mkdir(parents=True)
                put(folder/'request.json',{'id':name,'task_id':task.name,'root':str(root),'scope':'self',
                    'status':'running','supervisor_pid':111,'supervisor_started_at':'fixture-birth'})
                put(folder/'stop.json',{'state':'pending','requested_by':'root'})
                proc=SimpleNamespace(pid=111,custody_identity=lambda:{'kind':'windows-job','job_name':custody.new_job_name()})
                custody.bind(owner,folder,proc)
                return folder
            answered,untouched=unit('agent-stopped'),unit('agent-elsewhere')
            with mock.patch.object(custody,'stop_job',return_value='job_empty'):
                custody.reconcile(owner,answered,settle_stop=True)
                custody.reconcile(owner,untouched)
            rows={row['id']:row for row in reader.task_detail(base,task.name)['agents']}
            self.assertEqual({name:(row['custody_recovered'],row['status'],row['stop']['state']) for name,row in rows.items()},
                             {'agent-stopped':(True,'lost','settled'),'agent-elsewhere':(True,'lost','pending')})


if __name__=='__main__':
    unittest.main()
