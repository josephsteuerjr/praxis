"""One logical wait, two native non-breakaway Jobs, no live model."""
import json
import os
from pathlib import Path
import unittest
from unittest import mock

import forge
import forge_runtime
import forge_windows_custody as custody
import test_forge_windows_custody_1511 as native
import work_receipts
from test_work_receipts_1612 import ROOT, WORKER


@unittest.skipUnless(os.name == 'nt', 'native Windows Job ownership')
class WaitJobs(unittest.TestCase):
    setUp = native.WindowsCustody.setUp
    unit = native.WindowsCustody.unit
    launch = native.WindowsCustody.launch

    def parked(self):
        self.tid = ROOT
        forge._save_task(dict(id=ROOT, root=str(self.root), scope='self', status='active', linked_work=True))
        d = self.unit(WORKER)
        req = forge._read_json(d/'request.json')
        req.update(role='scout', supervisor_publication_required=True, queued_reason='')
        forge._atomic_json(d/'request.json', req)
        proc = self.launch(d)
        req = forge._read_json(d/'request.json')
        req.update(process_identity=dict(pid=proc.pid, birth=req['supervisor_started_at']))
        forge._atomic_json(d/'request.json', req)
        child = self.unit('agent-12345678', parent=d.name)
        forge._atomic_json(child/'request.json', dict(forge._read_json(child/'request.json'), role='reviewer'))
        forge._atomic_json(child/'result.json', dict(status='done', complete=True, result='fixture'))
        forge.release_worker_root(child/'request.json')
        forge._atomic_json(child/'stop.json', dict(state='settled',
                           result_sha256=forge._result_identity(child/'result.json')))
        args = dict(action='wait', agent_id=child.name)
        call = dict(id='call-1', name='delegate', input=args)
        jr = forge_runtime.Journal(d)
        try:
            jr.start(req, dict(next_boundary='tool_in_flight', frame_language='ru', iteration=1,
                trace=[], pending=dict(calls=[call], next_call=0, results=[])))
            jr.event('tool_start', call_id=call['id'], tool='delegate',
                     input_ref=jr.payload(json.dumps(args, sort_keys=True)))
            jr.event('tool_dispatch', call_id=call['id'], tool='delegate')
        finally:
            jr.close()
        _, binding = forge_runtime.wait_checkpoint(d, req, child.name)
        forge._save_worker_handoff(d, dict(state='waiting', child_unit_id=child.name, wait=binding))
        self.assertIsNotNone(forge._bound_child_wait(d, req))
        return d, proc

    def reserve(self, d):
        with forge._mutation_lock(self.tid) as beat:
            return forge._resume_child_wait(self.tid, d, forge._read_json(d/'request.json'), beat)

    def retire_and_interrupt(self, d, proc):
        self.assertTrue(proc.stop_tree()[0])
        with mock.patch.object(forge, '_launch_agent_unlocked', side_effect=InterruptedError('crash')), \
             self.assertRaises(InterruptedError):
            self.reserve(d)
        proof = forge._read_json(d/'handoff.json')['retired_job']
        self.assertFalse((d/custody.BINDING).exists())
        self.assertEqual(custody.wait_exit(d), proof)
        return d/('windows-job-' + proof['binding_sha256'] + '.json')

    def test_descendants_hold_then_replacement_consumes_the_same_event_after_crash(self):
        d, proc = self.parked()
        previous = (d/custody.BINDING).read_bytes()
        self.assertIsNone(self.reserve(d))
        self.assertFalse((d/'resume.json').exists())
        self.assertIsNone(proc.poll())
        archive = self.retire_and_interrupt(d, proc)
        receipt = forge._read_json(d/'resume.json')
        archive.write_bytes(previous + b' ')
        self.assertIsNone(self.reserve(d))
        archive.write_bytes(previous)
        with mock.patch('command_process.WindowsJob', side_effect=PermissionError('cannot query')):
            self.assertIsNone(self.reserve(d))
        self.script.write_text(f'''import sys, time, json
from pathlib import Path
sys.path.insert(0, {str(Path(forge.__file__).parent)!r})
import forge_runtime as runtime
p = Path(sys.argv[-1]); d = p.parent
receipt = runtime._read(d/'resume.json')
for _ in range(500):
    if runtime.owns_wait_launch(d, receipt): break
    time.sleep(.01)
j = runtime.Journal(d)
try:
    state = j.start(runtime._read(p), {{}})
    runtime.atomic_json(d/'consumed.json', json.loads(state['pending']['results'][0]['content']))
finally:
    j.close()
''', encoding='utf8')
        with mock.patch.object(forge, '_worker_script', return_value=self.script):
            pid = self.reserve(d)
        self.assertIsNotNone(pid)
        replacement = forge._RUNNERS[pid]
        self.addCleanup(lambda: forge._RUNNERS.pop(pid, None))
        self.addCleanup(replacement.stop_tree)
        self.assertEqual(replacement.wait(timeout=15), 0, forge._tail(d/'supervisor.log'))
        self.assertEqual(previous, archive.read_bytes())
        self.assertNotEqual(json.loads(previous)['job_name'], forge._read_json(d/custody.BINDING)['job_name'])
        self.assertEqual(forge._read_json(d/'consumed.json')['result_sha256'], receipt['child_result_sha256'])
        events = forge_runtime.read_events(d)['events']
        self.assertEqual(sum(row['kind'] == 'tool_result' for row in events), 1)
        self.assertIsNone(self.reserve(d))

    def test_stop_in_the_archive_gap_is_not_a_never_started_result(self):
        d, proc = self.parked()
        self.retire_and_interrupt(d, proc)
        forge._atomic_json(d/'stop.json', dict(state='pending'))
        self.assertIsNone(self.reserve(d))
        self.assertTrue(forge._wait_stopped_before_launch(d, forge._read_json(d/'request.json')))
        self.assertEqual('settled', forge.control(self.tid, 'stop', d.name)['status'])
        result = forge._read_json(d/'result.json')
        self.assertEqual(result['status'], 'stopped')
        self.assertNotIn('never_started', result)
        self.assertEqual(forge._read_json(d/'stop.json')['state'], 'settled')
        fact = work_receipts.recover(self.base, self.tid, d.name)
        self.assertTrue(fact['terminal'] and fact['quiet'], fact)
        self.assertEqual(fact['execution'], 'cancelled')
        self.assertIsNone(self.reserve(d))

    def test_job_stop_preserves_racing_worker_cancellation(self):
        d, proc = self.parked()
        forge._atomic_json(d/'result.json', dict(status='stopped', finished=forge._now()))
        raw = (d/'result.json').read_bytes()
        self.assertEqual('settled', forge.control(self.tid, 'stop', d.name)['status'])
        self.assertEqual((d/'result.json').read_bytes(), raw)
        self.assertIsNotNone(custody.read_recovery(d))
        fact = work_receipts.recover(self.base, self.tid, d.name)
        self.assertTrue(fact['terminal'] and fact['quiet'], fact)
        self.assertEqual(fact['execution'], 'cancelled')

    def test_prebind_failure_does_not_publish_dead_pid(self):
        d = self.unit()
        with mock.patch.object(custody, 'bind', side_effect=OSError('no writes')), \
             mock.patch.object(forge, 'emit_unit_event'), mock.patch.object(forge, '_worker_script', return_value=self.script), \
             forge._mutation_lock(self.tid) as beat, self.assertRaisesRegex(OSError, 'no writes'):
            forge._launch_agent_unlocked(self.tid, d, forge._read_json(d/'request.json'), beat)
        request = forge._read_json(d/'request.json')
        self.assertNotIn('supervisor_pid', request)
        self.assertTrue(forge._failed_agent_start(d, request))
        self.assertFalse((d/'child.pid').exists())
