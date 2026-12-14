"""Disposable OS workers. No model connection, tool execution, or user tree."""
from pathlib import Path
import sys
import json
import datetime as dt
import subprocess
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deskd import forge_reader
import forge_liveness as live


class ActiveWorkers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree = Path(tmp.name).resolve()
        self.root = self.tree / 'memory/.forge/tasks'
        self.work = self.root / 'code-fixture'
        self.script = self.tree / 'forge_worker.py'
        self.script.write_text('import sys; sys.stdin.read()', encoding='utf8')
        self.put(self.work/'task.json', dict(id=self.work.name, status='active'))
        self.units = {}
        self.addCleanup(live._last.pop, str(self.root), None)

    def put(self, path, row):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row), encoding='utf8')

    def worker(self, unit):
        d = self.work/'agents'/unit
        d.mkdir(parents=True)
        proc = subprocess.Popen([sys.executable, str(self.script), '--request', str(d/'request.json')],
                                stdin=subprocess.PIPE, cwd=self.tree)
        self.addCleanup(proc.wait, 6)
        self.addCleanup(proc.stdin.close)
        request = dict(task_id=self.work.name, id=unit, supervisor_pid=proc.pid, status='running',
                       process_identity=live.capture(proc.pid))
        self.put(d/'request.json', request)
        self.put(d/'progress.json', dict(generation=unit, phase='tool'))
        self.units[d] = request
        return d, proc

    def observe(self):
        live.refresh(self.root, self.put, self.units, interval=0)
        return self.ids()

    def ids(self):
        return sorted(w['id'] for w in forge_reader.live_workers(self.tree)['workers'])

    def test_damaged_history_and_real_neighbor(self):
        for i,size in enumerate((345,344,344,346)):
            unit = self.work/'agents'/f'agent-{i}'
            data = dict(id=unit.name,task_id=self.work.name,status='cancelled')
            self.put(unit/'request.json',data)
            (unit/'liveness.json').write_bytes(bytes(size))
            self.units[unit]=data
        self.worker('agent-live')
        for _ in range(2):
            self.assertEqual(self.observe(), ['agent-live'])
            result = forge_reader.live_workers(self.tree)
            self.assertFalse(result['incomplete'])
            self.assertEqual(len(result['history']),4)
        self.assertEqual(sorted(len(file.read_bytes()) for file in self.work.glob('agents/*/*.invalid')), [344,344,345,346])

    def test_broken_history_index_does_not_hide_verified_live_neighbor(self):
        self.worker("agent-live")
        self.assertEqual(self.observe(),["agent-live"])
        index = self.root.parent/"live-workers.json"
        snapshot = json.loads(index.read_bytes())
        for broken in (None, {}, "xy", [1], ["..","invalid"]):
            self.put(index,dict(snapshot,history=[broken,["code-old","agent-old"]]))
            result = forge_reader.live_workers(self.tree)
            self.assertEqual([w["id"] for w in result["workers"]],["agent-live"])
            self.assertEqual(result["history"],[["code-old","agent-old"]])
            self.assertTrue(result["incomplete"])

    def test_exact_workers_reused_pid_stale_and_terminal(self):
        a, pa = self.worker('agent-a')
        b, pb = self.worker('agent-b')
        self.assertEqual(self.observe(), ['agent-a','agent-b'])
        self.put(a/'request.json', {**self.units[b], 'id':a.name})
        self.assertEqual(self.observe(), ['agent-b'])  # same live birth, wrong argv
        req = self.units[a]
        self.put(a/'request.json', {**req,'process_identity':{**req['process_identity'],'birth':1}})
        self.assertEqual(self.observe(), ['agent-b'])
        self.put(a/'request.json', req)
        self.assertEqual(self.observe(), ['agent-a','agent-b'])
        for name in ('result.json','stop-request.json','stop.json'):
            self.put(a/name, {'status':'cancelled'})
            self.assertEqual(self.ids(), ['agent-b'])
            (a/name).unlink()
        proof = json.loads((b/'liveness.json').read_bytes())
        self.put(b/'liveness.json', {**proof, 'observed_at':(dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=12)).isoformat()})
        self.assertEqual(self.ids(), ['agent-a'])
        self.assertTrue(forge_reader.live_workers(self.tree)['incomplete'])
        pa.stdin.close()
        pa.wait(6)
        self.assertEqual(self.observe(), ['agent-b'])
        self.put(self.work/'task.json', dict(id=self.work.name,status='lost'))
        self.assertEqual(self.ids(), [])

    def test_paused_run_projects_only_retry_facts(self):
        from deskd import readers
        folder = self.tree / 'memory/runs/2026-12/run-20261213T043100Z-00000001'
        manifest = dict(status='paused', context=dict(kind='chat_turn', origin_chat_id='window'))
        self.put(folder/'manifest.json', manifest)
        wait = dict(family='empty_response', attempt=3, limit=10, not_before='2026-12-13T04:31:00Z')
        self.put(folder/'events.jsonl', dict(kind='status_changed', to_status='paused',
                 details={'road_wait':dict(wait, error='hidden')}))
        with patch.object(readers, 'tree', return_value=self.tree):
            self.assertEqual(readers.list_runs(with_titles=False)[0]['road_wait'], wait)
            self.put(folder/'manifest.json', dict(manifest, status='running'))
            self.assertNotIn('road_wait', readers.list_runs(with_titles=False)[0])

    def test_new_home_has_no_workers(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(forge_reader.live_workers(Path(home))['workers'], [])

    def test_process_matches_incremental_journal_until_result(self):
        import forge_runtime
        directory, worker = self.worker('agent-journal')
        journal = forge_runtime.Journal(directory)
        self.addCleanup(journal.close)
        journal.start(self.units[directory], {'next_boundary':'model_ready'})
        journal.event('tool_start', tool='inspect', call_id='one', input_ref=journal.payload('request'))
        journal.progress('tool')
        self.assertEqual(self.observe(), [directory.name])
        generation = forge_reader.live_workers(self.tree)['workers'][0]['generation']
        page = forge_reader.events(self.tree, self.work.name, directory.name, generation=generation)
        self.assertEqual(page['events'][-1]['kind'], 'tool_start')
        journal.event('tool_result', call_id='one', tool='inspect', outcome='ok', output_ref=journal.payload('answer'))
        update = forge_reader.events(self.tree, self.work.name, directory.name, generation=generation,
                                     offset=page['next_offset'], after_seq=page['next_after_seq'])
        self.assertEqual([r['kind'] for r in update['events']], ['tool_result'])
        self.assertEqual(update['events'][0]['generation'], generation)
        self.put(directory/'result.json', {'status':'done'})
        self.assertIsNone(worker.poll())
        self.assertEqual(self.ids(), [])

    def test_queue_and_unreadable(self):
        a, proc = self.worker('agent-a')
        self.put(a/'request.json', {**self.units[a], 'status':'queued'})
        self.assertEqual(self.observe(), [])
        self.put(a/'request.json', self.units[a])
        self.assertEqual(self.observe(), ['agent-a'])
        (a/'progress.json').write_bytes(b'{')
        self.assertTrue(forge_reader.live_workers(self.tree)['incomplete'])
        self.assertEqual(self.ids(), [])
        (self.root.parent/'live-workers.json').write_bytes(b'!')
        with self.assertRaises(forge_reader.ReadError):
            self.ids()


if __name__ == '__main__':
    unittest.main()
