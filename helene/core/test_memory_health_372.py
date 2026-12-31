"""Synthetic event journals only. Exercise the append, evidence and publication readers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import memory_health as health
import memory_life as life
import memory_provenance as proof


class JournalHealth(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.memory = self.base / 'memory'
        self.events = self.memory / 'life/events'
        self.enterContext(patch.multiple(life, MEM_DIR=self.memory, EVENTS_DIR=self.events,
                                         _EVENTS_CACHE={}, _EVENT_LOOKUPS={}))
        self.enterContext(patch.multiple(proof, _EVIDENCE_CACHE={}, _EVIDENCE_FILE_CACHE={},
                                         _CURRENT_PREFIX_CACHE={}, _SIGNATURE_CACHE={},
                                         _VERIFIED_DAYS=None))
        self.rows = [life.append_event('note', text=f'private message }}{{ №{i}', ts=i)
                     for i in (1, 2, 3)]
        self.path = life._event_file(1)
        self.day = self.path.stem
        self.clean = self.path.read_bytes()
        self.a, self.b, self.c = self.clean.splitlines()

    def preview(self):
        return health.repair(day=self.day)

    def apply(self, preview):
        return health.repair('apply', self.day, preview['token'])

    def undo(self, applied):
        return health.repair('undo', self.day, applied['token'])

    def test_nul_hole_before_valid_suffix_is_unknown_loss_not_framing(self):
        # A long, otherwise readable day with an opaque hole and a valid suffix.
        prefix = self.a + b'\n'
        suffix = self.c + b'\n'
        prefix = prefix[:-1].ljust(800000 - 16000 - len(suffix) - 1) + b'\n'
        broken = prefix + b'\0' * 16000 + suffix
        self.assertEqual(len(broken), 800000)
        self.path.write_bytes(broken)
        before = set(self.memory.rglob('*'))
        # Ordinary tolerant readers can hide the problem. A warm cache must not.
        self.assertEqual(life.iter_events(), self.rows[:1])
        with self.assertRaises(ValueError):
            proof.publication_evidence_index(self.memory)
        scan, preview = health.check(), self.preview()
        self.assertEqual(scan['status'], 'damaged')
        self.assertEqual(preview['reason'], 'unproven_loss')
        self.assertNotIn('token', preview)
        for data in (scan, preview, health.repair('apply', self.day, '0' * 64)):
            self.assertFalse(data['ok'])
            self.assertIsNone(data['lost_events'])
            self.assertTrue(data['needs_original_copy'])
            self.assertEqual(data['issues'], [dict(day=self.day, line=2, reason='nul_gap',
                                                  byte_offset=len(prefix), nul_bytes=16000,
                                                  nul_runs=1, valid_suffix_event=True)])
            wire = json.dumps(data)
            for private in ('private message', self.rows[0]['id'], self.base.name):
                self.assertNotIn(private, wire)
        self.assertEqual(self.path.read_bytes(), broken)
        self.assertEqual(set(self.memory.rglob('*')), before)

    def test_issue_sample_limit_is_not_a_repair_or_loss_limit(self):
        broken = b'broken\n' * 30 + b'\0\0A\0' + self.a + b'\n'
        self.path.write_bytes(broken)
        for data in (health.check(), self.preview()):
            self.assertTrue(data['sample_truncated'])
            self.assertEqual(data['issue_count'], 31)
            self.assertEqual((data['nul_bytes'], data['nul_runs']), (3, 2))
            self.assertNotIn('token', data)
        self.assertEqual(self.path.read_bytes(), broken)

    def test_framing_restore_and_undo_exact_bytes_with_warm_readers(self):
        broken = b'\xef\xbb\xbf' + self.a + self.b + b'\r\n' + self.c
        expected = self.a + b'\n' + self.b + b'\r\n' + self.c + b'\n'
        self.path.write_bytes(broken)
        self.assertEqual(life.iter_events(), self.rows[-1:])
        self.assertEqual(set(proof.claim_evidence_index(self.memory)['events']), {self.rows[-1]['id']})
        self.assertFalse(life._lookup_events(event_id=self.rows[0]['id']))
        before = set(self.memory.rglob('*'))
        preview = self.preview()
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual({issue['reason'] for issue in preview['issues']},
                         {'utf8_bom', 'joined_events', 'missing_final_lf'})
        self.assertEqual(self.path.read_bytes(), broken)
        self.assertEqual(set(self.memory.rglob('*')), before)
        applied = self.apply(preview)
        self.assertEqual(applied['status'], 'applied', applied)
        self.assertNotEqual(applied['token'], preview['token'])
        self.assertEqual(self.path.read_bytes(), expected)
        backup, = self.memory.rglob('*.bak')
        self.assertEqual(backup.read_bytes(), broken)
        self.assertEqual(health.check()['status'], 'clean')
        self.assertEqual(life.iter_events(), self.rows)
        self.assertEqual(life._lookup_events(event_id=self.rows[0]['id']), self.rows[:1])
        evidence, _ = proof.publication_evidence_index(self.memory)
        self.assertEqual(list(evidence['events'].values()), self.rows)
        self.assertEqual(proof.claim_evidence_index(self.memory)['events'], evidence['events'])
        self.assertEqual(self.undo(applied)['status'], 'undone')
        self.assertEqual(self.path.read_bytes(), broken)
        self.assertEqual(backup.read_bytes(), broken)
        self.assertEqual(life.iter_events(), self.rows[-1:])
        self.assertFalse(life._lookup_events(event_id=self.rows[0]['id']))
        with self.assertRaises(ValueError):
            proof.publication_evidence_index(self.memory)
        self.assertEqual(self.apply(self.preview())['status'], 'applied')

    def test_unhiding_a_message_needs_offline_reconciliation(self):
        with patch.object(life, 'STATE_DIR', self.memory/'.state/life'):
            message = life.append_event('conversation_message', chat_id='window', text='example', ts=5)
        last = self.path.read_bytes().splitlines()[-1]
        for damaged in (b'\xef\xbb\xbf' + last + b'\n', self.a + last + b'\n'):
            self.path.write_bytes(damaged)
            preview = self.preview()
            self.assertEqual(preview['warnings'][0]['reason'], 'offline_reconciliation_required')
            self.assertNotIn('token', preview)
            self.assertEqual(self.path.read_bytes(), damaged)
        self.path.write_bytes(last)
        self.assertEqual(life.iter_events(), [message])
        self.assertEqual(self.apply(self.preview())['status'], 'applied')
        self.assertEqual(life.iter_events(), [message])

    def test_undo_from_file_mode_cannot_replace_an_enrolled_day(self):
        self.path.write_bytes(self.clean[:-1])
        applied = self.apply(self.preview())
        self.assertEqual(applied['status'], 'applied')
        for mode in (b'active\n', b'rollback\n'):
            (self.memory / '.state/forks.mode').write_bytes(mode)
            result = self.undo(applied)
            self.assertEqual(result['reason'], 'offline_reconciliation_required')
            self.assertFalse(result['changed'])
            self.assertEqual(self.path.read_bytes(), self.clean)

    def test_append_and_repair_obtain_local_lock_before_file_lease(self):
        import forks_runtime
        from contextlib import contextmanager
        from concurrent.futures import ThreadPoolExecutor
        lease = forks_runtime.legacy_write
        observed = []

        @contextmanager
        def watch(root):
            def available():
                if not life._WRITE_LOCK.acquire(blocking=False):
                    return False
                life._WRITE_LOCK.release()
                return True
            with ThreadPoolExecutor(max_workers=1) as other:
                observed.append(other.submit(available).result(timeout=5))
            with lease(root):
                yield

        with patch.object(forks_runtime, 'legacy_write', watch):
            life.append_event('note', text='direct', ts=4)
            self.path.write_bytes(self.path.read_bytes()[:-1])
            self.assertTrue(self.apply(self.preview())['ok'])
        self.assertEqual(observed, [False, False])

    def test_invalid_or_ambiguous_never_gets_a_token(self):
        before = set(self.memory.rglob('*'))
        for raw in (self.clean, self.clean[:-3], b'\xff\n', b'{"text":"oops"}\n',
                    self.a + self.a, self.a + self.b + self.c, self.a + b'garbage' + self.b,
                    self.a.replace(b'"meta":{}', b'"meta":{"x":1,"x":2}'),
                    self.a.replace(b'"direction":"internal"', b'"direction":[]'),
                    self.a.replace(b'private', 'private\u2028'.encode()),
                    self.a.replace(b'1970-01-01', b'1970-01-02'), b'\xef\xbb\xbf\n',
                    self.a + b'\n' + b'\x00' + self.b + b'\n' + self.c):
            with self.subTest(length=len(raw)):
                self.path.write_bytes(raw)
                self.assertNotIn('token', self.preview())
                self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(set(self.memory.rglob('*')), before)

    def test_same_size_edit_and_real_append_invalidate_preview_or_undo(self):
        self.path.write_bytes(self.clean[:-1])
        stamp, preview = self.path.stat(), self.preview()
        edited = self.clean[:-1].replace(b'private', b'changed')
        self.path.write_bytes(edited)
        os.utime(self.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.apply(preview)['reason'], 'stale_token')
        self.assertEqual(self.path.read_bytes(), edited)
        applied = self.apply(self.preview())
        life.append_event('note', ts=4, text='concurrent')
        changed = self.path.read_bytes()
        self.assertEqual(self.undo(applied)['reason'], 'stale_token')
        self.assertEqual(self.path.read_bytes(), changed)
        self.assertIn(b'concurrent', changed)

    def test_tampered_backup_is_neither_a_restore_nor_an_overwrite_source(self):
        self.path.write_bytes(self.clean[:-1])
        applied = self.apply(self.preview())
        backup, = self.memory.rglob('*.bak')
        backup.write_bytes(b'\xef\xbb\xbf' + self.clean)  # another preimage of the same target
        self.assertFalse(self.undo(applied)['ok'])
        self.assertEqual(self.path.read_bytes(), self.clean)
        self.path.write_bytes(self.clean[:-1])
        self.assertEqual(self.apply(self.preview())['reason'], 'backup_mismatch')
        self.assertEqual(backup.read_bytes(), b'\xef\xbb\xbf' + self.clean)

    def test_guards_fixed_paths_and_unavailable_sources(self):
        for bad in ('', [], None, '1970-01-01/../malicious', '1970-01-01.jsonl', '1970-02-31'):
            self.assertEqual(health.repair(day=bad)['reason'], 'invalid_day')
        for bad in (None, '', 'F' * 64, '0' * 65, '../malicious'):
            self.assertEqual(health.repair('undo', self.day, bad)['reason'], 'invalid_token')
        self.assertEqual(health.repair('restore', self.day)['reason'], 'invalid_action')
        twin = self.base / 'twin'
        os.link(self.path, twin)
        self.assertEqual(health.check()['status'], 'unavailable')
        self.assertEqual(self.preview()['reason'], 'unsafe_path')
        twin.unlink()
        (self.events / 'private-filename.jsonl').write_bytes(b'private')
        scan = health.check()
        self.assertEqual(scan['status'], 'unavailable')
        self.assertNotIn('private', json.dumps(scan))
        with patch.object(health, '_MAX_REPAIR', 1):
            self.assertEqual(self.preview()['reason'], 'day_too_large')
        with patch.object(health, '_MAX_ROW', 1):
            self.assertEqual(self.preview()['reason'], 'row_too_large')

    def test_backup_directory_link_is_not_followed(self):
        self.path.write_bytes(self.clean[:-1])
        other = self.base / 'unrelated'
        other.mkdir()
        (self.memory / '.state').rename(self.base / 'saved-state')
        try:
            (self.memory / '.state').symlink_to(other, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f'directory symlink not supported: {exc.errno}')
        self.assertEqual(self.apply(self.preview())['reason'], 'unsafe_path')
        self.assertEqual(list(other.iterdir()), [])
        self.assertEqual(self.path.read_bytes(), self.clean[:-1])

    def test_before_and_after_atomic_replace_failures_are_distinct(self):
        self.path.write_bytes(self.clean[:-1])
        preview = self.preview()
        with patch.object(health.os, 'replace', side_effect=OSError('private')):
            failed = self.apply(preview)
        self.assertEqual(failed['status'], 'refused')
        self.assertFalse(failed['changed'])
        self.assertEqual(self.path.read_bytes(), self.clean[:-1])
        self.assertNotIn('private', json.dumps(failed))
        self.assertFalse(list(self.events.glob('*.tmp')))
        with patch.object(health, '_sync_directory', side_effect=[None]*4 + [OSError('private')]):
            late = self.apply(preview)
        self.assertEqual(late['status'], 'unverified')
        self.assertTrue(late['changed'])
        self.assertFalse(late['ok'])
        self.assertEqual(self.path.read_bytes(), self.clean)
        self.assertEqual(self.undo(late)['status'], 'undone')

    def test_appender_in_another_process_waits_for_replace(self):
        self.path.write_bytes(self.clean[:-1])
        publish = health._publish
        marker = self.base / 'ready'
        child = None

        def start_writer(*args):
            nonlocal child
            script = ("import sys; sys.path.insert(0,sys.argv[1]); import memory_life as m; "
                      "(m.BASE/'ready').touch(); m.append_event('note',ts=4,text='other writer')")
            child = subprocess.Popen([sys.executable, '-B', '-c', script, str(Path(life.__file__).parent)],
                                     cwd=Path(life.__file__).parent,
                                     env=dict(os.environ, PRAXIS_BASE=str(self.base), PRAXIS_TEST='1'))
            until = time.monotonic() + 10
            while not marker.exists() and child.poll() is None and time.monotonic() < until:
                time.sleep(.02)
            self.assertTrue(marker.exists())
            with self.assertRaises(subprocess.TimeoutExpired):
                child.wait(.2)
            publish(*args)

        try:
            with patch.object(health, '_publish', side_effect=start_writer):
                applied = self.apply(self.preview())
            self.assertEqual(applied['status'], 'applied')
            self.assertEqual(child.wait(10), 0)
        finally:
            if child is not None and child.poll() is None:
                child.kill()
                child.wait()
        self.assertTrue(self.path.read_bytes().startswith(self.clean))
        self.assertEqual(life.iter_events()[-1]['text'], 'other writer')
        self.assertFalse(self.undo(applied)['ok'])


if __name__ == '__main__':
    unittest.main()
