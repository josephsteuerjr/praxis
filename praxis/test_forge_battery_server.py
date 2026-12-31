"""Actual isolated test execution bound to exact frozen review composition."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import sys
import time
import unittest
from unittest import mock
import forge
import forge_battery
import forge_review
import forge_review_worker
import forge_runtime
import forge_worker
import test_forge_wave2_server as fixtures
from test_forge_critic_crash import POLICY, setup
from test_forge_review_packing import CriticSDK
from test_forge_review_windows import read


class BatteryLogs(unittest.TestCase):
    def collect(self,*outputs,kinds=None):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            unit=Path(tmp);(unit/'logs').mkdir();checks=[]
            for i,text in enumerate(outputs):
                log=unit/'logs'/str(i);log.write_bytes(text.encode())
                checks.append(dict(id=str(i),kind=kinds[i] if kinds else 'test',command='test',exit=0,status='passed',log=str(log)))
            return forge_battery._collect_logs(unit,checks,['test']*len(checks),checks)

    def test_skip_only_exit_zero_is_not_execution(self):
        import subprocess
        script='''import unittest
class Cases(unittest.TestCase):
    @unittest.skip("offline")
    def test_skip(self): self.fail()
unittest.main()
'''
        result=subprocess.run([sys.executable,'-I','-c',script,'-q'],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('OK (skipped=1)',result.stderr)
        with self.assertRaisesRegex(forge_review._InvalidReviewInput,'no actual'):
            self.collect(result.stderr)

    def test_fixture_skip_can_look_identical_to_skip_only(self):
        import io
        class Fixture(unittest.TestCase):
            @classmethod
            def setUpClass(cls): raise unittest.SkipTest('fixture')
            def test_unreachable(self): self.fail()

        stream=io.StringIO()
        suite=unittest.TestSuite([unittest.FunctionTestCase(lambda: None),Fixture('test_unreachable')])
        result=unittest.TextTestRunner(stream=stream,verbosity=0).run(suite)
        self.assertTrue(result.wasSuccessful())
        self.assertEqual((result.testsRun,len(result.skipped)),(1,1))
        # Without the runner's callbacks we cannot prove the pass from this log.
        with self.assertRaisesRegex(forge_review._InvalidReviewInput,'no actual'):
            self.collect(stream.getvalue())

    def test_per_log_counts_and_raw_bytes(self):
        outputs=['Ran 3 tests in 0.001s\n\nOK (skipped=2)\n',
                 'Ran 2 tests in 0.001s\r\n\r\nOK\r\n',
                 '=== 4 passed, 2 skipped in 0.10s ===\n', '2 skipped in 0.01s',
                 'Ran 0 tests in 0.000s\n\nOK (skipped=1)\n']
        logs,contents,total=self.collect(*outputs)
        self.assertEqual([row['tests_observed'] for row in logs],[1,2,4,0,0])
        self.assertEqual(total,7)
        self.assertEqual(contents,[s.encode() for s in outputs])

    def test_only_test_contracts_supply_passes(self):
        with self.assertRaisesRegex(forge_review._InvalidReviewInput,'no actual'):
            self.collect('2 passed in 0.02s','Ran 1 test in 0.1s\nOK (skipped=1)',kinds=['diagnostic','test'])
        logs,_,total=self.collect('OK: fixture ready\nRan 3 tests in 0.1s\nOK (skipped=1, expected failures=1)\ntrailer',
                                  'Ran 2 tests in 0.1s\nOK (expected failures=1)')
        self.assertEqual([x['tests_observed'] for x in logs],[1,1])
        self.assertEqual(total,2)

    def test_no_unambiguous_positive_evidence(self):
        ran='Ran 1 test in 0.001s\n\n'
        for output in ['', 'Ran 0 tests in 0.000s\n\nOK', '1 skipped in 0.01s',
                       ran, ran+'OK (skipped=?)', ran+'OK (expected failures=1)',
                       ran+'OK\n'+ran+'OK (skipped=1)', 'debug: 99 passed\n'+ran+'OK (skipped=1)',
                       '1 passed in 0.01s\n1 skipped in 0.02s']:
            with self.subTest(output=output), self.assertRaisesRegex(forge_review._InvalidReviewInput,'no actual'):
                self.collect(output)


class BoundBattery(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.ServerWave2();self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root=self.fixture.root;self.tid=self.fixture.tid
        (self.root/'test_candidate.py').write_text('import unittest,runpy\nclass Actual(unittest.TestCase):\n def test_answer(self):\n  self.assertEqual(runpy.run_path("code.py")["answer"],1)\n')
        value=forge_review.prepare(self.tid)
        self.rid=value['id']
        self.plan=forge_battery.prepare(self.tid,self.rid)

    def execute(self):
        text=forge.verify(self.plan['task_id'],'start',full=True,max_parallel=2,timeout=30)
        match=re.search(r'verify-[0-9a-f]{8}',text)
        self.assertIsNotNone(match,text)
        unit=forge._unit_dir(self.plan['task_id'],'verifications',match.group())
        end=time.monotonic()+15
        while not (unit/'result.json').exists() and time.monotonic()<end:time.sleep(.03)
        self.assertTrue((unit/'result.json').exists(),text)
        self.assertEqual(json.loads((unit/'result.json').read_text())['status'],'passed')
        return match.group(),unit

    def test_real_skipped_battery_cannot_be_bound(self):
        (self.root/'test_candidate.py').write_text('import unittest\nclass Case(unittest.TestCase):\n @unittest.skip("offline")\n def test_no(self):self.fail()\n')
        self.rid=forge_review.prepare(self.tid)['id']
        self.plan=forge_battery.prepare(self.tid,self.rid)
        vid,_=self.execute()
        with self.assertRaisesRegex(ValueError,'no actual'):
            forge_battery.bind(self.tid,self.rid,vid,self.plan['candidate_sha256'])
        self.assertFalse(forge_battery.status(self.tid,self.rid)['qualified'])

    def test_stand_publishes_request_under_coordinator_mutex(self):
        save = forge._atomic_json
        locked = []
        def capture(path, value):
            if path.name == 'request.json' and value.get('status') == 'starting':
                locked.append((forge._task_dir(self.tid)/'.mutation.lock').exists())
            return save(path, value)
        with mock.patch.object(forge, '_atomic_json', capture):
            self.execute()
        self.assertEqual(locked, [True])

    def test_actual_battery_attaches_exact_logs_to_fresh_critic_subject(self):
        forge._save_task(dict(forge.get(self.tid), status='lost', lost_count=1))
        vid,unit=self.execute()
        self.assertEqual(forge.get(self.tid)['status'], 'active')
        forge._save_task(dict(forge.get(self.tid), status='lost', lost_count=2))
        bound=forge_battery.bind(self.tid,self.rid,vid,self.plan['candidate_sha256'])
        self.assertEqual(forge.get(self.tid)['status'], 'active')
        self.assertTrue(bound['qualified']);self.assertGreater(bound['report']['tests_observed'],0)
        self.assertEqual(forge_battery.bind(self.tid,self.rid,vid,self.plan['candidate_sha256'])['report'],bound['report'])
        value=forge_review.prepare(self.tid,previous_review_id=self.rid)
        directory,record=forge_review._record(self.tid,value['id'])
        subject=json.loads((directory/'subject.json').read_text())
        self.assertTrue(subject['verification']['qualified'])
        self.assertIn('evidence',subject['manifests'])
        self.assertFalse((directory/'author-disposition.json').exists())
        (Path(self.plan['root'])/'code.py').write_text('answer=9\n')
        self.assertFalse(forge_battery.status(self.tid,self.rid)['qualified'])

    def test_substituted_matrix_or_failed_result_is_not_qualification(self):
        vid,unit=self.execute()
        result=json.loads((unit/'result.json').read_text())
        (unit/'result.json').write_text(json.dumps({**result,'status':'failed'}))
        with self.assertRaises(ValueError):forge_battery.bind(self.tid,self.rid,vid,self.plan['candidate_sha256'])
        (unit/'result.json').write_text(json.dumps(result))
        request=json.loads((unit/'request.json').read_text());request['checks']=request['checks'][:1]
        (unit/'request.json').write_text(json.dumps(request))
        with self.assertRaises(ValueError):forge_battery.bind(self.tid,self.rid,vid,self.plan['candidate_sha256'])

    def test_same_command_at_another_cwd_cannot_claim_complete_composition(self):
        vid,unit=self.execute()
        request=json.loads((unit/'request.json').read_text())
        request['checks'][0]['cwd']='unrelated-tests'
        (unit/'request.json').write_text(json.dumps(request))
        with self.assertRaisesRegex(ValueError,'contract'):forge_battery.bind(self.tid,self.rid,vid,self.plan['candidate_sha256'])

    def test_bound_evidence_or_producer_corruption_revokes_qualification(self):
        vid,unit=self.execute()
        bound=forge_battery.bind(self.tid,self.rid,vid,self.plan['candidate_sha256'])
        directory,_=forge_review._record(self.tid,self.rid)
        path=directory/'verification/evidence'/bound['report']['logs'][0]['file'];raw=path.read_bytes()
        path.write_bytes(b'corrupted archived evidence')
        self.assertFalse(forge_battery.status(self.tid,self.rid)['qualified'])
        path.write_bytes(raw)
        self.assertTrue(forge_battery.status(self.tid,self.rid)['qualified'])
        (unit/'result.json').write_text('{}')
        self.assertFalse(forge_battery.status(self.tid,self.rid)['qualified'])

    def test_ALBM_finished_candidate_actual_battery_and_two_fresh_process_critics(self):
        roots={side:self.fixture.base/side for side in ('A','L','B')}
        test_source=(self.root/'test_candidate.py').read_text().replace('],1)','],4)')
        for side,root in roots.items():
            root.mkdir();(root/'code.py').write_text('answer='+{'A':'1','L':'2','B':'3'}[side]+'\n')
            (root/'test_candidate.py').write_text(test_source)
        merged=forge_review.prepare_merge(self.tid,roots['A'],roots['L'],roots['B'])
        directory,record=forge_review._record(self.tid,merged['id'])
        merge_tid='code-44556677'
        forge.source_update_task(merge_tid,str(directory),record['plan_id'],record['input_sha256'],str(Path(forge_review_worker.__file__).resolve()))
        unit=forge._unit_dir(merge_tid,'agents','agent-11223344')
        request={'id':unit.name,'task_id':merge_tid,'root':str(directory),'role':'worker','status':'running',
                 '_verified_request_path':str(unit/'request.json'),'source_update':forge.get(merge_tid)['source_update']}
        forge._atomic_json(unit/'request.json',request)
        adapter=forge_review_worker.MergeAdapter();adapter.prepare(None,request)
        for action,fields in [('resolve',{'path':'code.py','content':'answer=4\n','reason':'retain both intended changes'}),('finish',{})]:
            adapter.dispatch(request,'merge_source',{'action':action,**fields,'expected_input_sha256':record['input_sha256'],
                'expected_candidate_sha256':forge_review.candidate_signature(directory)})
        forge._atomic_json(unit/'result.json',{'status':'done'});forge.release_worker_root(unit/'request.json')
        self.rid=merged['id'];self.plan=forge_battery.prepare(self.tid,self.rid)
        vid,_=self.execute();forge_battery.bind(self.tid,self.rid,vid,self.plan['candidate_sha256'])
        subject=forge_review.prepare(self.tid,merge_id=merged['id'])
        spawn=forge._spawn_runner
        def critics(script,request,log):return spawn(Path(__file__).resolve(),request,log)
        with mock.patch.object(forge,'_spawn_runner',side_effect=critics), \
             mock.patch.dict(os.environ,PRAXIS_REVIEW_BOUND_V1=json.dumps(POLICY)):
            started=forge_review.start(self.tid,subject['id'],critics=2,max_iters=3)
        review_tid=started['review_task_id']
        try:
            end=time.monotonic()+20
            while time.monotonic()<end:
                if all((forge._unit_dir(review_tid,'agents',u['id'])/'result.json').exists() for u in started['units']):break
                time.sleep(.03)
            status=forge_review.status(self.tid,subject['id'])
            self.assertEqual(status['verdict'],'clear',status)
            self.assertTrue(status['tested_and_reviewed'])
            self.assertIsNone(status['author_disposition'])
            requests=[forge_runtime._read(forge._unit_dir(review_tid,'agents',u['id'])/'request.json') for u in started['units']]
            self.assertEqual(len({r['supervisor_pid'] for r in requests}),2)
            self.assertEqual(len({r['id'] for r in requests}),2)
        finally:
            for u in started['units']:
                req=forge_runtime._read(forge._unit_dir(review_tid,'agents',u['id'])/'request.json')
                proc=forge._RUNNERS.get(req.get('supervisor_pid'))
                if proc:proc.wait(timeout=10)


def process_critic(path):
    path=Path(path).resolve();request=json.loads(path.read_text())
    directory=Path(request['root']);subject=json.loads((directory/'subject.json').read_text())
    reads = [read(name, side=side) for side, rows in subject['manifests'].items()
             for name, row in rows.items() if row['exists']]
    # Keep both real subprocess critics and the real wire/proof adapter. The
    # SDK receives the pages, acknowledges them, then returns a separate verdict.
    with ExitStack() as stack:
        setup(path.parents[6], stack)
        stack.enter_context(mock.patch.object(forge_worker.llm, '_client_for', return_value=CriticSDK(reads)))
        return forge_review_worker.run(path)


if __name__=='__main__':
    if len(sys.argv)==3 and sys.argv[1]=='--request':raise SystemExit(process_critic(sys.argv[2]))
    unittest.main()
