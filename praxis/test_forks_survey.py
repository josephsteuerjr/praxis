"""Only synthetic, isolated POSIX inputs. The survey never opens a Store."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch

import forks_archive as archive
import forks_dated as dated
import forks_rehearse as probe
import forks_runtime as runtime
import forks_service as service
import forks_survey as survey
import group_context as gc
from bench_forks import _archive
from test_forks_events import GROUP, TOPIC, at
import test_forks_historical as historical


@unittest.skipUnless(os.name == 'posix', 'POSIX offline file permissions')
class Survey(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base, self.out = tmp / 'frozen', tmp / 'private.json'
        self.root = self.base / 'memory'
        self.root.mkdir(parents=True)

    def cli(self, *, base=None, out=None, ok=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
              patch.object(runtime, 'Store', side_effect=AssertionError('store')),
              patch.object(archive, '_replay', side_effect=AssertionError('replay'))):
            result = survey.main(['--offline', '--copy', str(base or self.base), '--out', str(out or self.out)])
        if not ok:
            self.assertEqual((result, stdout.getvalue()), (1, ''))
            self.assertRegex(stderr.getvalue(), r'^survey failed: [A-Za-z]+\n$')
            return
        self.assertEqual((result, stderr.getvalue()), (0, ''))
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        report = json.loads(self.out.read_bytes())
        self.assertEqual(report['schema'], 'praxis.forks.survey.v1')
        self.assertEqual(stdout.getvalue(), f"{len(report['receipts'])}\n")
        return report['receipts']

    def test_exact_parity_with_historical_import_on_separate_stage(self):
        fixture = historical.EarlyEdits()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        fixture._mixed_cut()
        probe._copy(fixture.tmp, self.root)

        def snapshot():
            return {p: p.read_bytes() if p.is_file() else None for p in self.base.rglob('*')}
        before = snapshot()
        receipts = self.cli()
        self.assertEqual(snapshot(), before)
        self.assertEqual([r['mid'] for r in receipts], [*range(25, 37), 36])
        self.assertNotIn(b'Unconfirmed', self.out.read_bytes())
        for receipt in receipts:
            path = self.base / receipt.pop('path')
            raw = before[path][receipt['offset']:receipt['end']]
            self.assertTrue(raw.endswith(b'\n'))
            self.assertEqual(hashlib.sha256(raw).hexdigest(), receipt['sha256'])
            self.assertEqual(json.loads(raw)['message_id'], receipt['mid'])
        # Use only the independent fixture tree for the SQL oracle.
        with self.assertRaises(dated.UnpairedEdits):
            service.maintain('migrate-dated')
        db = fixture.tmp / 'memory/.state/forks2.sqlite3'
        with contextlib.closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
            self.assertEqual(receipts, dated.review_unpaired(conn))

    def test_physical_order_peer_wide_keys_and_original_with_edit_date(self):
        path = self.root / gc.archive_path(GROUP).relative_to(gc.MEM_DIR)
        path.parent.mkdir(parents=True)
        with path.open('wb') as stream:
            for mid, stamp in [(1, 90), (2, 91), (3, 92), (4, 93), (1, 80)]:
                row = json.loads(_archive(gc, GROUP, mid, 10, 'закрыто', topic=7))
                if mid != 3:
                    row.pop('life_source')
                if mid == 4:
                    row['origin'] = 'backfill'
                row['edited_at'] = gc._iso(stamp)
                stream.write((json.dumps(row, ensure_ascii=False) + '\r\n').encode())
        day = self.root / 'life/events/2026-12-26.jsonl'
        day.parent.mkdir(parents=True)
        day.write_bytes(b''.join((json.dumps(r) + '\n').encode() for r in
                                 [at('-999', 1, '1'), at(TOPIC, 2, '2:delete')]))
        receipts = self.cli()
        self.assertEqual([(r['chat'], r['mid'], r['edited_at']) for r in receipts],
                         [(GROUP + '__topic__7', 1, gc._iso(t)) for t in (90, 80)])
        for r in receipts:
            raw = path.read_bytes()[r['offset']:r['end']]
            self.assertTrue(raw.endswith(b'\r\n'))
            self.assertEqual(hashlib.sha256(raw).hexdigest(), r['sha256'])

    def test_no_overwrite_or_write_under_copy_even_via_symlink(self):
        alias = self.out.parent / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        for out in (self.base / 'new', alias / 'new', Path('relative.json')):
            self.cli(out=out, ok=False)
            self.assertFalse(out.exists())
        self.out.write_bytes(b'untouched')
        self.cli(ok=False)
        self.assertEqual(self.out.read_bytes(), b'untouched')
        self.cli(out=self.out.parent / 'linked', base=Path('relative'), ok=False)

    def test_no_report_for_symlink_active_torn_or_changed_input(self):
        link = self.root / 'groups'
        link.symlink_to(self.base, target_is_directory=True)
        self.cli(ok=False)
        link.unlink()
        marker = self.root / '.state/forks.mode'
        marker.parent.mkdir()
        marker.write_bytes(b'active\n')
        self.cli(ok=False)
        marker.unlink()
        day = self.root / 'life/events/2026-12-26.jsonl'
        day.parent.mkdir(parents=True)
        day.write_bytes(b'{"private":"never print"}')
        self.cli(ok=False)
        day.write_bytes(b'')
        manifest = probe._manifest
        def changed(*args):
            saved = manifest(*args)
            day.write_bytes((json.dumps(at(TOPIC, 1, '1')) + '\n').encode())
            return saved
        with patch.object(probe, '_manifest', side_effect=changed):
            self.cli(ok=False)
        self.assertFalse(self.out.exists())

    def test_explicit_offline_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            survey.main(['--copy', str(self.base), '--out', str(self.out)])
        self.assertFalse(self.out.exists())
