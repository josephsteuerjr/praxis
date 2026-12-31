"""Actual isolated test execution bound to exact frozen review composition."""
import json
from pathlib import Path
import re
import sys
import time
import types
import unittest
from unittest import mock
import forge
import forge_battery
import forge_review
import forge_review_worker
import forge_runtime
import forge_worker
import test_forge_wave2_server as fixtures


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

    def test_stand_rechecks_coordinator_control_before_reservation(self):
        stand = self.plan['task_id']
        parent = forge._task_dir(self.tid)
        reserve = forge._reserve_verification
        def pause(*args):
            forge._atomic_json(parent / 'control.json', {'action': 'pause'})
            return reserve(*args)
        with mock.patch.object(forge, '_spawn_runner') as launch, \
             mock.patch.object(forge, '_reserve_verification', side_effect=pause):
            reply = forge.verify(stand, 'start', full=True)
            self.assertIn(forge.frame_language.text('forge.workers.8', v1='pause'), reply)
            launch.assert_not_called()
        self.assertFalse(list(forge._task_dir(stand).glob('verifications/*/request.json')))

    def test_stale_stand_does_not_revive_or_start(self):
        folder, record = forge_review._record(self.tid, self.rid)
        record['verification']['task_id'] = 'code-99999999'
        forge_runtime.atomic_json(folder / 'record.json', record)
        forge._save_task(dict(forge.get(self.tid), status='lost', lost_count=1))
        with mock.patch.object(forge, '_spawn_runner') as launch:
            reply = forge.verify(self.plan['task_id'], 'start', full=True)
            self.assertIn(forge.frame_language.text('forge.review.stand_changed'), reply)
            launch.assert_not_called()
        self.assertEqual(forge.get(self.tid)['status'], 'lost')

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
        writers = []
        def critics(script, request, log):
            pid = spawn(Path(__file__).resolve(), request, log)
            writers.append(forge._RUNNERS[pid])
            return pid
        try:
            with mock.patch.object(forge,'_spawn_runner',side_effect=critics):
                started=forge_review.start(self.tid,subject['id'],critics=2,max_iters=3)
            review_tid=started['review_task_id']
            # The journal can still change after result.json appears. Wait for
            # both real writers, not a 20-second poll on a loaded desktop.
            self.assertEqual([proc.wait(timeout=90) for proc in writers], [0, 0])
            status=forge_review.status(self.tid,subject['id'])
            self.assertEqual(status['verdict'],'clear',status)
            self.assertTrue(status['tested_and_reviewed'])
            self.assertIsNone(status['author_disposition'])
            requests=[forge_runtime._read(forge._unit_dir(review_tid,'agents',u['id'])/'request.json') for u in started['units']]
            self.assertEqual(len({r['supervisor_pid'] for r in requests}),2)
            self.assertEqual(len({r['id'] for r in requests}),2)
        finally:
            for proc in writers:
                proc.wait(timeout=10)
                forge._RUNNERS.pop(proc.pid, None)


def process_critic(path):
    path=Path(path).resolve();request=json.loads(path.read_text())
    forge.TASKS_DIR=path.parents[3];forge.STATE_DIR=forge.TASKS_DIR.parent;forge.BASE=forge.TASKS_DIR.parents[2]
    directory=Path(request['root']);subject=json.loads((directory/'subject.json').read_text())
    coverage=[side+'/'+name for side,rows in subject['manifests'].items() for name,row in rows.items() if row['exists']]
    # Exercise the typed multi-side critic, including request budgeting, real
    # lowering, answered-page receipts and an explicit note before the verdict.
    import contextlib
    from test_forge_critic_crash import setup, URL
    ns = types.SimpleNamespace
    def create(**kwargs):
        n = forge_runtime._read(path.parent / 'checkpoint.json')['iteration']
        calls, text = [], None
        def tool(name, args):
            i = len(calls)
            calls.append(ns(id=f'c{n}-{i}', index=i, type='function',
                            function=ns(name=name, arguments=json.dumps(args))))
        if n == 1:
            for key in coverage:
                side, name = key.split('/', 1)
                tool('review_source', dict(action='read', side=side, path=name))
        elif n == 2:
            tool('review_note', dict(memo='checked candidate and evidence', findings=[], questions=[], answers=[]))
        else:
            assert n == 3 and json.loads(kwargs['messages'][1]['content'])['verdict_due']
            assert {t['function']['name'] for t in kwargs['tools']} == {'review_source', 'review_note'}
            text = json.dumps(dict(subject_sha256=request['self_review']['subject_sha256'], verdict='clear',
                                   summary='actual frozen-source and battery-log reads', findings=[], coverage=coverage))
        return ns(choices=[ns(message=ns(content=text, tool_calls=calls),
                              finish_reason='tool_calls' if calls else 'stop')], model='fixture')
    sdk = ns(base_url=URL, chat=ns(completions=ns(create=create)), with_options=lambda **k: sdk)
    with contextlib.ExitStack() as stack:
        setup(forge.BASE, stack)
        stack.enter_context(mock.patch.object(forge_worker.llm, '_client_for', return_value=sdk))
        return forge_review_worker.run(path)


if __name__=='__main__':
    if len(sys.argv)==3 and sys.argv[1]=='--request':raise SystemExit(process_critic(sys.argv[2]))
    unittest.main()
