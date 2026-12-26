"""Owner projection joins current attempts without exporting peer mail or faking custody."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'desk'), str(ROOT / 'helene/core')]
from deskd import forge_reader as reader
import forge_finish


def put(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(row), encoding='utf8')


class Mesh(unittest.TestCase):
    def setUp(self):
        self.tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.task = self.tree / 'memory/.forge/tasks/task-1'
        self.card = dict(id='task-1', status='active')
        put(self.task/'task.json', self.card)

    def detail(self):
        return reader.task_detail(self.tree, 'task-1')

    def test_attempt_not_logical_node_controls_identity(self):
        for aid in ('agent-prior', 'agent-next'):
            put(self.task/'agents'/aid/'request.json', dict(id=aid, task_id='task-1', node_id='N',
                status='queued', queued_for_memory=True, queued_reason='RAM'))
        node = dict(id='N', agent_id='agent-next', status='queued', deps=['A'], parent_id='A',
                    mesh_wait=dict(agent_id='agent-prior', mode='all', targets=['A']))
        plan = dict(nodes=[node, dict(id='A', status='pending')], started=True, mesh_ops={'body': 'SECRET'})
        put(self.task/'swarm.json', plan)
        snapshot = self.detail()
        self.assertNotIn('SECRET', json.dumps(snapshot))
        current, prior = snapshot['agents']
        self.assertNotIn('mesh', prior)
        self.assertNotIn('wait', current['mesh'])
        self.assertEqual(current['mesh']['parent'], 'A')
        self.assertEqual(current['mesh']['deps'], ['A'])
        self.assertEqual(current['parent_unit_id'], '')
        self.assertTrue(current['queued_for_memory'])
        node['mesh_wait']['agent_id'] = 'agent-next'
        put(self.task/'swarm.json', plan)
        self.assertEqual(self.detail()['agents'][0]['mesh']['wait'], dict(mode='all', targets=['A']))
        node['mesh_cancel'] = dict(state='pending', agent_id='agent-next')
        put(self.task/'swarm.json', plan)
        stopped = self.detail()['agents'][0]
        self.assertTrue(stopped['mesh']['stop_pending'])
        self.assertNotIn('wait', stopped['mesh'])
        self.assertNotEqual(stopped['status'], 'stopped')
        (self.task/'swarm.json').write_text('{')
        self.assertTrue(self.detail()['team']['unavailable'])
        self.assertEqual(len(self.detail()['agents']), 2)

    def test_partial_reservation_not_a_corrupt_worker(self):
        unit = self.task/'agents/agent-123'
        put(unit/'request.json.a123.tmp', {})
        put(self.task/'swarm.json', dict(started=True, nodes=[dict(id='N', status='starting', agent_id=unit.name)]))
        item, = reader.activity(self.tree)['active']
        self.assertEqual(item['team']['pending'], ['N'])
        self.assertFalse(item['agents'])
        put(unit/'result.json', {'status': 'error'})
        with self.assertRaises(reader.ReadError):
            self.detail()

    def test_completion_receipt_verifies_subject_and_content(self):
        operation = forge_finish.identity('coding_session', None)
        row = forge_finish.seal(operation, 'merged', forge_task_id='task-1', proposal_id='', merge_sha='a'*40,
                                message='Do not infer outcome from this text')
        self.card.update(last_finish=operation, finish_operations={operation['operation_id']: row})
        put(self.task/'task.json', self.card)
        self.assertEqual(self.detail()['finish']['merge_sha'], 'a'*40)
        row['merge_sha'] = 'b'*40
        put(self.task/'task.json', self.card)
        self.assertEqual(self.detail()['finish'], {'state':'unknown'})
        row.update(forge_finish.seal(operation, 'closed', forge_task_id='other', proposal_id=''))
        put(self.task/'task.json', self.card)
        self.assertEqual(self.detail()['finish'], {'state':'unknown'})


if __name__ == '__main__':
    unittest.main()
