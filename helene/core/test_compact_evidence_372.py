"""Synthetic day damage must stop publication, not lose or disclose a draft."""
import hashlib
import json
import os
import subprocess
import sys
from unittest import mock

import memory_life as life
import memory_provenance as proof
from test_coverage_vs_current import Base, ROOM


class CompactEvidence(Base):
    def setUp(self):
        super().setUp()
        self._msg(1, 'source one')
        self._msg(2, 'source two')
        self.day = life._event_file(1)
        self.clean = self.day.read_bytes()
        self.text = '  Draft 中文\r\nСохранить.  '

    def refused(self, result, why, line, *, day='1970-01-01', stage='compact_evidence_unavailable'):
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], stage)
        self.assertEqual(result['folded'], 0)
        self.assertEqual(result['retained_text'], self.text)
        self.assertEqual(result['next_step'], 'memory_check')
        self.assertEqual(result['evidence_issue'], dict(day=day, line=line, reason=why))
        self.assertNotIn('proof_changed', result)
        public = json.dumps(result, ensure_ascii=False)
        for value in (self.tmp.name, 'private', 'source one', 'source two', ROOM):
            self.assertNotIn(value, public)
        self.assertFalse(list(life.COMPACTS_DIR.glob('*/*.md')))
        self.assertEqual(len(life.hot_records(ROOM)), 2)

    def test_group_tolerant_draft_then_strict_nul_gap_and_explicit_retry(self):
        first, second = self.clean.splitlines(keepends=True)
        # A run of NUL bytes *before* an otherwise valid row, not a row of zeros.
        damaged = first + b'\r\n' + b'\0' * 4096 + second
        self.day.write_bytes(damaged)
        snapshot = life.group_compact_prepare(ROOM, 1, 1)['snapshot']
        result = life.group_compact_write(ROOM, snapshot, self.text)
        self.refused(result, 'nul_gap', 3)
        self.assertEqual(result['error'], result['reason'])
        self.assertEqual(self.day.read_bytes(), damaged)
        self.day.write_bytes(self.clean)
        result = life.group_compact_write(ROOM, snapshot, self.text)
        self.assertTrue(result['ok'], result)
        self.assertEqual([r['source_id'] for r in life.hot_records(ROOM)], ['2'])
        # CRLF in the retained recap survives publication and the next fold.
        cid = result['compact_id']
        raw = (life.BASE / result['path']).read_bytes()
        self.assertIn(self.text.strip().encode('utf-8'), raw)
        self.assertEqual(life.read_compact(cid, ROOM)['text'].encode('utf-8'), raw)
        self.assertEqual(life.compact_text(cid, ROOM), self.text.strip())
        next_draft = life.group_compact_prepare(ROOM, 2, 2)
        self.assertEqual(next_draft['previous']['sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual(next_draft['previous']['recap'], self.text.strip())
        hidden = life.group_compact_write(ROOM, next_draft['snapshot'], 'Intro\r## hidden')
        self.assertFalse(hidden['ok'])
        merged = life.group_compact_write(ROOM, next_draft['snapshot'], 'combined')
        self.assertEqual(merged['merged_compact_id'], cid)
        evidence, _ = proof.publication_evidence_index(life.MEM_DIR)
        self.assertTrue(proof.compact_evidence(merged['compact_id'], evidence)['valid'])

    def test_private_fold_rejects_bad_rows_without_echoing_path_or_content(self):
        marker = life.prepare_authored_fold(ROOM, source_kind='hot')['selection']
        for bad, why in ((b'\xffprivate\n', 'invalid_utf8'), (b'{"private":1}', 'missing_final_lf'),
                         (b'{"private":1,"private":2}\n', 'invalid_json'), (b'private\n', 'invalid_json'),
                         (b'[]\n', 'invalid_json'), (b'\0\n', 'nul_gap')):
            with self.subTest(why=why):
                self.day.write_bytes(self.clean + bad)
                self.refused(life.apply_authored_fold(ROOM, marker, self.text), why, 3)
        self.day.write_bytes(self.clean)
        for name in ('private', '2026-02-31', '20260101'):
            path = life.EVENTS_DIR / (name + '.jsonl')
            path.write_bytes(b'private\n')
            self.refused(life.apply_authored_fold(ROOM, marker, self.text), 'invalid_json', 1, day='')
            path.unlink()

    def test_late_damage_in_strict_state_read_or_final_tail_check(self):
        snapshot = life.group_compact_prepare(ROOM, 1, 2)['snapshot']
        for module, name, stage in ((life, '_rebuild_state_locked', 'compact_evidence_unavailable'),
                                    (proof, 'publication_drift', 'compact_readback_failed')):
            self.day.write_bytes(self.clean)
            original = getattr(module, name)

            def damage(*args, **kwargs):
                with self.day.open('ab') as stream:
                    stream.write(b'\n\x00private\n')
                return original(*args, **kwargs)

            with self.subTest(stage=stage), mock.patch.object(module, name, damage):
                self.refused(life.group_compact_write(ROOM, snapshot, self.text), 'nul_gap', 4, stage=stage)

    def test_tail_retries_only_recheck_and_accept_a_completed_foreign_row(self):
        evidence, stamp = proof.publication_evidence_index(life.MEM_DIR)
        self.day.write_bytes(self.clean + b'{"kind":"private"}')

        def finish(_):
            with self.day.open('ab') as stream:
                stream.write(b'\n')

        with mock.patch.object(proof._time, 'sleep', side_effect=finish) as wait:
            result = proof.publication_drift(life.MEM_DIR, evidence, stamp, place=ROOM)
        self.assertEqual(wait.call_count, 1)
        self.assertEqual(result, {'changed': 1, 'foreign': 1})

    def test_actual_append_and_replace_share_a_kernel_lock(self):
        # Probe from a different process: an RLock alone cannot pass this test.
        lock = self.day.parent / '.journal-locks' / (self.day.stem + '.lock')
        probe = '''
import errno, os, sys
with open(sys.argv[1], 'r+b') as f:
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise
        print('held')
    else:
        print('free')
'''
        def state():
            return subprocess.check_output([sys.executable, '-I', '-B', '-c', probe, str(lock)],
                                           cwd=self.tmp, timeout=15, text=True).strip()

        with life._event_write_guard(self.day):
            replacement = self.day.with_suffix('.tmp')
            replacement.write_bytes(self.clean)
            replacement.replace(self.day)
            self.assertEqual(state(), 'held')
        write = os.write

        def probe_write(fd, data):
            self.assertEqual(state(), 'held')
            return write(fd, data)

        with mock.patch.object(life.os, 'write', side_effect=probe_write) as writer:
            life.append_event('observation', text='append', ts=3)
        writer.assert_called_once()
        self.assertEqual(state(), 'free')
        self.assertEqual(json.loads(self.day.read_bytes().splitlines()[-1])['text'], 'append')
