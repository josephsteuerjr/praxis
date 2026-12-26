"""The window alerts on a waiting intake note, not idle time or historical telemetry."""
import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

DESK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK))
from deskd import readers, forge_reader


class AlertFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.state = self.base / 'memory/.state'
        self.inbox = self.base / 'memory/.control/desk_inbox'
        self.inbox.mkdir(parents=True)
        self.state.mkdir()
        self.enterContext(patch.object(readers, 'tree', return_value=self.base))
        self.enterContext(patch.object(readers, 'product_config', return_value={}))
        self.enterContext(patch.object(readers, 'mode_state', return_value={}))
        self.enterContext(patch.object(readers, '_key_present', return_value=True))
        self.now = time.time()
        self.enterContext(patch.object(time, 'time', return_value=self.now))
        self.write(self.state/'anatomy.json', {'agent_name':'Hélène','model':{'model':'fixture'}})
        self.write(self.base/'memory/tasks.json', [])
        self.write(self.state/'llm_calls.jsonl', {'ts': self.now - 33 * 60})
        self.receipt()

    @staticmethod
    def write(path, value):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(json.dumps(value) + '\n', encoding='utf8')

    def receipt(self, **kw):
        data = dict(at=self.now, started=dt.datetime.fromtimestamp(self.now-7200, dt.timezone.utc).isoformat(),
                    pid=123, busy=False, run='', autonomy={'protocol':1, 'paused':False, 'stopped':False})
        self.write(self.inbox/'.reader.json', dict(data, **kw))

    def note(self, name='20261226T010000123456Z.md', age=1980):
        path = self.inbox/name
        path.write_text('PRIVATE', encoding='utf8')
        os.utime(path, (self.now-age, self.now-age))
        return path

    def test_quiet_with_ten_journal_entries_no_alert(self):
        journal = self.state/'core_events.jsonl'
        journal.write_text(''.join(json.dumps(dict(kind='subagent_result', id=f'event-{i}',
                           ts=self.now-7200, dedup_key=f'forge:fixture:{i}'))+'\n' for i in range(10)), encoding='utf8')
        before = journal.read_bytes()
        for quiet in (33, 120):
            self.write(self.state/'llm_calls.jsonl', {'ts': self.now - quiet * 60})
            probe = readers.health()
            self.assertEqual((probe['last_call_min_ago'],probe['undelivered']), (quiet,10))
            self.assertEqual(probe['alarms'], [])
            self.assertEqual(readers.state()['alarms'], [])
        self.assertEqual(journal.read_bytes(), before)

    def test_real_stale_note_separate_from_sleep_restart_pause_and_pickup(self):
        self.note('.tmp-stale-20261226T010000123456Z.md')
        self.note('20261226T010000123457Z.md', age=3)
        self.note('unrelated.md')
        self.assertEqual(readers.health()['alarms'], [])
        note = self.note('20261226T010000123456Z__to__window-afbb7711.md')
        for kw in (dict(busy=True, run='sleep'), dict(busy=True, run='other'), dict(at=self.now-60),
                   dict(autonomy=dict(paused=True, stopped=False)),dict(autonomy=dict(paused=False, stopped=True)),
                   dict(started=dt.datetime.fromtimestamp(self.now-10, dt.timezone.utc).isoformat())):
            self.receipt(**kw)
            self.assertEqual(readers.health()['alarms'], [], kw)
        self.receipt()
        paused = self.inbox.parent / 'autonomy-paused.json'
        self.write(paused, {'paused': True})
        self.assertEqual(readers.health()['alarms'], [])
        paused.unlink()
        signal, = readers.state()['alarms']
        self.assertEqual(signal['kind'], 'inbox_stalled')
        self.assertEqual(signal['display_text']['values'], {'minutes': 33})
        self.assertNotIn('PRIVATE', str(signal))
        self.assertNotIn(note.name, str(signal))
        self.assertEqual(note.read_text(encoding='utf8'), 'PRIVATE')
        (self.inbox/'processed').mkdir()
        note.rename(self.inbox/'processed'/note.name)
        self.assertEqual(readers.state()['alarms'], [])

    def test_fresh_skip_storm_and_read_failure_still_surface(self):
        (self.state/'perception_skips.jsonl').write_text((json.dumps({'ts':self.now-1})+'\n')*150, encoding='utf8')
        self.assertEqual([item['kind'] for item in readers.state()['alarms']], ['defer_storm'])
        with self.assertLogs('helene.readers', level='ERROR'), patch.object(readers, '_health_impl', side_effect=OSError()):
            self.assertEqual(readers.state()['alarms'][0]['kind'], 'reader_failed')

    def test_archived_observation_in_details_not_a_live_error(self):
        root = self.base/'memory/.forge'
        unit = root/'tasks/code-old/agents/agent-old'
        self.write(unit.parents[1]/'task.json', {'id':'code-old', 'status':'done'})
        self.write(unit/'request.json', {'id':'agent-old', 'task_id':'code-old', 'status':'done'})
        self.write(unit/'result.json', {'status':'done'})
        self.write(unit/'liveness.json', {'schema':1, 'unit_id':'agent-old', 'task_id':'code-old', 'state':'exited'})
        self.write(unit/'liveness-error.json', {'schema':1, 'sha256':'a'*64})
        old = unit/('liveness-'+'a'*64+'.invalid')
        old.write_bytes(bytes(346))
        self.write(root/'live-workers.json', {'schema':1,'workers':[], 'history':[['code-old','agent-old'], None]})
        live = forge_reader.live_workers(self.base)
        self.assertEqual(live['history'], [['code-old','agent-old']])
        self.assertTrue(live['incomplete'])
        self.assertFalse(live['workers_incomplete'])
        self.write(root/'live-workers.json', {'schema':1,'workers':[]})
        page = forge_reader.activity(self.base)
        self.assertFalse(page['active'])
        row = page['recent'][0]['agents'][0]
        self.assertEqual(row['liveness'], {'state':'exited','archived_error':True})
        self.assertEqual(row['status'],'done')
        self.assertEqual(old.read_bytes(), bytes(346))
        self.write(root/'live-workers.json', {'schema':1,'workers':[['code-live','agent-live']], 'history':[]})
        self.assertTrue(forge_reader.live_workers(self.base)['workers_incomplete'])


if __name__ == '__main__':
    unittest.main()
