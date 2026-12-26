"""All fixtures are disposable; do not open the configured tree or load an agent."""
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deskd import own_hours, readers


def manifest(root, i, *, status='done', at=None, bucket=None, **extra):
    when = datetime(2026, 11, 30, tzinfo=timezone.utc) + timedelta(hours=i)
    rid = f'run-{when:%Y%m%dT%H%M%S%fZ}-{i:08x}'
    path = root / 'memory/runs' / (bucket or when.strftime('%Y-%m')) / rid / 'manifest.json'
    ctx = dict(kind='task_window', scope='owner', principal_id='praxis:self', run_id=rid,
               goal='PRIVATE', status='pending', hourly_pulse_id=f'pulse_{i:012x}',
               origin_chat_id=None, delivery_chat_id=None, origin_message_ids=[])
    ctx.update(extra)
    data = dict(created_at=at or when.isoformat(), status=status, context=ctx, recap='PRIVATE')
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data), encoding='utf8')
    temp.replace(path)
    return path


class History(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_246_from_237_indexed_and_nine_manifest_only_without_rescan(self):
        state = self.root / 'memory/.state'
        state.mkdir(parents=True)
        runs = [manifest(self.root, i).parent.name for i in range(246)]
        recent = runs[9:]
        self.assertEqual(len(recent), 237)
        (state / 'turns.jsonl').write_text(''.join(json.dumps(dict(kind='task_window', run_id=rid,
            out='PRIVATE')) + '\n' for rid in recent), encoding='utf8')
        (state / 'social_pulse.json').write_text(json.dumps(dict(runs=[
            dict(window_run_id=rid, status='failed', detail='PRIVATE') for rid in recent[-100:]])), encoding='utf8')
        manifest(self.root, 247, hourly_pulse_id='')
        messages = [dict(timestamp='2026-12-01T10:30:00Z', text='one'), dict(text='two')]
        with patch.object(readers, 'tree', return_value=self.root), \
             patch.object(readers, 'chat_tail', return_value=messages) as chat:
            with patch.object(own_hours, '_read', wraps=own_hours._read) as reads:
                preview = readers.window_timeline(120, 250, fast=True)
                self.assertEqual(reads.call_count, 237)
                self.assertEqual([r['source_id'] for r in preview if r.get('system')],
                                 ['hour:' + rid for rid in recent])
            self.assertFalse(own_hours.page(self.root, 250)['incomplete'])
            chat.reset_mock()
            timeline = readers.window_timeline(120, 250)
            chat.assert_called_once_with('window', 120)
            rows = [r for r in timeline if r.get('system')]
            self.assertEqual([r for r in timeline if not r.get('system')], messages)
            self.assertEqual([r['source_id'] for r in rows], ['hour:' + rid for rid in runs])
            self.assertEqual({r['outcome'] for r in rows}, {'done'})
            self.assertNotIn('PRIVATE', str(timeline))
            with patch.object(own_hours.os, 'scandir', side_effect=AssertionError('rescanned')), \
                 patch.object(own_hours, '_read', side_effect=AssertionError('reopened manifest')):
                self.assertEqual(readers.window_timeline(120, 250), timeline)
                self.assertEqual(readers.window_timeline(120, 250, fast=True), timeline)
                self.assertEqual(own_hours.page(self.root, 2)['rows'], rows[-2:])
            with patch.object(own_hours, '_read', wraps=own_hours._read) as reads:
                manifest(self.root, 1, status='failed')
                self.assertEqual(readers.window_timeline(120, 250)[1]['outcome'], 'failed')
                self.assertEqual(reads.call_count, 1)
                manifest(self.root, 248, status='blocked')
                self.assertEqual(own_hours.page(self.root, 1)['rows'][0]['outcome'], 'blocked')
                self.assertEqual(reads.call_count, 2)

    def test_cursor_uses_created_at_and_id_across_prune_and_new_hour(self):
        a = manifest(self.root, 48, at='2026-12-01T02:00:00+04:00', bucket='2026-11')
        b = manifest(self.root, 1, at='2026-11-30T23:00:00Z')
        c = manifest(self.root, 2, at='2026-12-01T00:00:00+01:00')
        d = manifest(self.root, 3, at='2026-12-01T01:00:00Z')
        first = own_hours.page(self.root, 2)
        c.unlink()
        manifest(self.root, 50)
        second = own_hours.page(self.root, 2, first['next_before'])
        self.assertEqual([r['source_id'] for r in second['rows'] + first['rows']],
                         ['hour:' + x.parent.name for x in (a, b, c, d)])
        self.assertEqual(second['next_before'], '')
        for invalid in ('bad', '2026-11-30T23:00:00Z!../other', 'no-date!' + a.parent.name):
            with self.assertRaises(ValueError):
                own_hours.page(self.root, 5, invalid)

    def test_identity_unknowns_damage_and_profile_switch(self):
        other = self.root / 'other'
        manifest(other, 1, status='running')
        manifest(self.root, 1, status='in_doubt')
        manifest(self.root, 2, status='PRIVATE')
        for i, extra in enumerate((dict(origin_message_ids=[1]), dict(origin_chat_id=''),
                dict(delivery_chat_id='window'), dict(scope='group'), dict(kind='chat_turn'),
                dict(principal_id='other'), dict(run_id='other'), dict(hourly_pulse_id=' ')), 3):
            manifest(self.root, i, **extra)
        manifest(self.root, 11, at='2026-12-01T00:00:00')
        manifest(self.root, 12).write_text('{', encoding='utf8')
        m = manifest(self.root, 13)
        m.write_text('{"status":"failed",' + m.read_text('utf8')[1:], encoding='utf8')
        ambiguous = manifest(self.root, 14, status='paused')
        manifest(self.root, 14, bucket='2026-12', status='done')
        late = manifest(self.root, 15)
        late.unlink()
        def outcomes(root): return [r['outcome'] for r in own_hours.page(root, 250)['rows']]
        self.assertEqual(outcomes(self.root), ['unknown', 'unknown'])
        self.assertEqual(outcomes(other), ['running'])
        ambiguous.unlink()
        ambiguous.parent.rmdir()
        manifest(self.root, 12, status='cancelled')
        manifest(self.root, 15, status='failed')
        self.assertEqual(outcomes(self.root), ['unknown', 'unknown', 'cancelled', 'done', 'failed'])
        manifest(self.root, 1, principal_id='other')
        self.assertEqual(outcomes(self.root), ['unknown', 'cancelled', 'done', 'failed'])

    def test_linked_manifest_is_not_a_profile_event(self):
        foreign = manifest(self.root / 'other', 1)
        local = manifest(self.root, 1)
        local.unlink()
        os.link(foreign, local)
        self.assertEqual(own_hours.page(self.root, 250)['rows'], [])
        self.assertTrue(own_hours.page(self.root, 250)['incomplete'])

    def test_preview_does_not_wait_for_historical_io(self):
        cold = manifest(self.root, 1)
        fresh = manifest(self.root, 2)
        reading, resume = Event(), Event()
        original = own_hours._read
        def held(file, version):
            if file == cold:
                reading.set()
                self.assertTrue(resume.wait(10))
            return original(file, version)
        with patch.object(own_hours, '_read', side_effect=held), ThreadPoolExecutor(2) as pool:
            full = pool.submit(own_hours.page, self.root, 250)
            try:
                self.assertTrue(reading.wait(5))
                preview = pool.submit(own_hours.page, self.root, 250, recent={fresh.parent.name})
                self.assertEqual([r['source_id'] for r in preview.result(timeout=5)['rows']],
                                 ['hour:' + fresh.parent.name])
            finally:
                resume.set()
            self.assertEqual(len(full.result(timeout=5)['rows']), 2)

    def test_incomplete_is_not_an_empty_or_successful_history(self):
        self.assertTrue(own_hours.page(self.root, 10)['incomplete'])
        original = manifest(self.root, 1, status='failed')
        with patch.object(own_hours, '_read', side_effect=PermissionError):
            self.assertTrue(own_hours.page(self.root, 10)['incomplete'])
        self.assertFalse(own_hours.page(self.root, 10)['incomplete'])
        manifest(self.root, 2, hourly_pulse_id='pulse_000000000001')
        view = own_hours.page(self.root, 10)
        self.assertTrue(view['incomplete'])
        self.assertEqual([(r['source_id'], r['outcome']) for r in view['rows']],
                         [('hour:' + original.parent.name, 'failed')])
        original.write_text('{', encoding='utf8')
        self.assertTrue(own_hours.page(self.root, 10)['incomplete'])


if __name__ == '__main__':
    unittest.main()
