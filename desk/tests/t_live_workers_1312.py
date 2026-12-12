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
