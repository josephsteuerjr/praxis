"""Synthetic RunManager publications -> local operator CLI -> private turn reader."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import forks_navigation
import forks_run_review as cli
import forks_runs as runs
from run_context import RunContext
from run_manager import RunManager


@unittest.skipUnless(os.name == 'posix', 'requires descriptor-relative POSIX reads')
class Review(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.manager = RunManager(self.base)
        self.manager.root.mkdir(parents=True)
        self.state = self.base / 'memory' / '.state'
        self.encoded = []

        def encode(texts):
            self.encoded.extend(texts)
            return [[1., 0.] for _ in texts]

        self.store = SimpleNamespace(root=self.state.parent, _stack=self.enterContext(ExitStack()),
                                     recall=SimpleNamespace(encode=encode, model='synthetic'), check=lambda: None)
        self.enterContext(patch('forks_runtime.active', return_value=self.store))

    def invoke(self, *args, ok=True, owner='42'):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(['--base', str(self.base), '--owner-id', owner, *args])
        self.assertEqual(code, int(not ok), buf.getvalue())
        return [json.loads(line) for line in buf.getvalue().splitlines()]

    def inventory(self, *args):
        *items, report = self.invoke('inventory', *args)
        self.assertEqual(len(items), report['summary']['candidates'])
        return [item['candidate'] for item in items]

    def approve(self, row, **kwargs):
        # Review the independently opened bytes, not just the inventory digest.
        digest = hashlib.sha256((self.base / row['path']).read_bytes()).hexdigest()
        return self.invoke('approve', row['address'], row['version'], '--reviewed-sha256', digest, **kwargs)

    def start(self, rid, **extra):
        fields = dict(kind='chat_turn', goal='private goal', principal_id='telegram:42', scope='owner',
                      origin_chat_id='42', delivery_chat_id='42')
        self.manager.create(RunContext.create(run_id=rid, **(fields | extra)), 'private snapshot')
        self.manager.transition(rid, 'running')

    def close(self, rid, text):
        self.manager.transition(rid, 'done')
        self.manager.write_recap(rid, text, promote=False)

    def tool(self, rid, name, value):
        self.manager.start_tool(rid, name, name, {}, side_effect=False)
        return self.manager.store_result(rid, value, name=name, call_id=name)

    def lookup(self, query='', *, action='search', owner='42', **fields):
        ctx = SimpleNamespace(unattended_mail=False, owner_audience=True, chat_id=None, room_id=None,
                              praxis_self=True)
        current = RunContext.create(kind='wake', goal='test', principal_id='praxis:self', scope='owner')
        args = dict(ordinary_group=False, owner=owner, action=action, corpus='runs', mode='fts',
                    query=query, address='', version='', limit=5, offset=0)
        return forks_navigation.navigate(ctx, current, **(args | fields))

    def test_old_and_new_review_open_and_revoke_without_rereading_other_runs(self):
        self.start('old-import')
        self.close('old-import', 'amber')
        self.assertFalse(self.state.exists())
        self.invoke('watch', 'on')
        old, = self.inventory('--all')
        self.assertFalse(self.inventory())
        self.approve(old)
        self.assertEqual(self.lookup('amber')['results'][0]['address'], old['address'])
        self.start('new', kind='task_window', principal_id='praxis:self',
                   origin_chat_id=None, delivery_chat_id=None)
        self.manager.store_result('new', 'private checkpoint', event_kind='tool_loop_checkpoint', name='checkpoint')
        self.tool('new', 'inspect', 'sapphire')
        self.tool('new', 'image', b'binary')
        self.assertFalse(self.inventory())
        with (patch.object(cli, '_existing', side_effect=AssertionError('full scan')),
              patch.object(runs, '_snapshot', wraps=runs._snapshot) as snapshots):
            self.manager.transition('new', 'failed')
            self.assertFalse(snapshots.called)  # close does not read WALs for discovery
            tool, = self.inventory('--consume')
            self.assertTrue(tool['address'].endswith('result-0002'))
            self.assertFalse(self.inventory())
            self.manager.write_recap('new', 'late recap', promote=False)
            later, recap = self.inventory('--consume')
            self.assertNotEqual(later['version'], tool['version'])
            self.approve(tool, ok=False)
            self.assertFalse(self.lookup('sapphire')['results'])
            self.approve(later)
            hit, = self.lookup('sapphire')['results']
            ref = dict(address=hit['address'], version=hit['version'])
            self.assertEqual(self.lookup(action='open', **ref)['results'][0]['text'], 'sapphire')
            self.assertEqual(self.encoded, ['amber\n', 'sapphire'])
            self.assertFalse(self.lookup('recap')['results'])
            self.assertFalse(self.lookup('checkpoint')['results'])
            self.invoke('revoke', later['address'])
            self.assertFalse(self.lookup(action='open', **ref)['ok'])
            self.assertFalse(self.lookup('sapphire')['results'])
            self.assertFalse(self.lookup(action='similar', **ref)['results'])
            self.assertEqual(self.encoded, ['amber\n', 'sapphire'])
            self.assertEqual({call.args[1] for call in snapshots.call_args_list}, {'new'})
        self.assertEqual(self.invoke('selected')[0]['total'], 1)
        self.assertEqual(self.lookup('amber')['results'][0]['version'], old['version'])
        self.invoke('watch', 'off')
        self.start('off')
        self.close('off', 'undiscovered')
        self.assertFalse(self.inventory())
        self.assertEqual(len(self.inventory('--run', 'off')), 1)

    def test_inventory_suppresses_unselected_bodies_and_ineligible_addresses(self):
        self.invoke('watch', 'on')
        secret = 'sk-' + 'x' * 36
        for label in ('wrong', 'desk', 'secret', 'memory_link', 'memory_navigate', 'nested', 'normal', secret):
            extra = {'scope': 'group'} if label == 'wrong' else {}
            if label == 'desk':
                extra['work_id'] = 'case-desk-' + 'e' * 32
            self.start(label, **extra)
            if label in ('memory_link', 'memory_navigate', 'nested'):
                self.tool(label, label, 'hidden marker')
            self.close(label, secret if label == 'secret' else 'identical duplicate')
            if label == 'nested':
                wal = self.manager.path(label) / 'events.jsonl'
                rows = [json.loads(row) for row in wal.read_bytes().splitlines()]
                next(row['result'] for row in rows if row['kind'] == 'tool_result')['projection'] = 'desk'
                wal.write_bytes(b''.join(json.dumps(row).encode() + b'\n' for row in rows))
        old, = self.inventory('--all')
        self.assertEqual(old['address'], 'run:normal:RECAP.md')
        self.assertNotIn('identical duplicate', str(old))
        self.assertNotIn(secret, str(self.invoke('inventory')))
        self.assertFalse(self.encoded)
        self.assertEqual(self.lookup('duplicate')['coverage'], 'no_selected_runs')
        self.approve(old, ok=False, owner='43')
        self.approve(old)
        self.assertEqual(self.lookup('duplicate')['results'][0]['address'], old['address'])
        self.assertFalse(self.lookup('duplicate', owner='43')['ok'])
        self.invoke('revoke', old['address'])
        self.assertFalse(self.lookup('duplicate')['results'])

    def test_stale_pin_and_mid_read_wal_change_are_rejected(self):
        self.invoke('watch', 'on')
        self.start('run')
        self.close('run', 'orchid')
        candidate, = self.inventory('--consume')
        self.approve(candidate)
        ref = dict(address=candidate['address'], version=candidate['version'])
        self.assertTrue(self.lookup(action='open', **ref)['ok'])
        self.manager.append_event('run', 'observation', text='new timeline')
        self.assertFalse(self.lookup('orchid')['results'])
        self.assertFalse(self.encoded)
        self.assertFalse(self.lookup(action='open', **ref)['ok'])
        self.approve(candidate, ok=False)
        newer, = self.inventory('--consume')
        self.approve(newer)
        self.assertEqual(self.lookup('orchid')['results'][0]['version'], newer['version'])
        original_read = runs.read_evidence_bytes

        def append_after_wal(path, **kwargs):
            if path.name == 'RECAP.md':
                with path.with_name('events.jsonl').open('ab') as stream:
                    stream.write(b'{"projection":"desk"}\n')
            return original_read(path, **kwargs)

        with patch.object(runs, 'read_evidence_bytes', side_effect=append_after_wal):
            self.assertFalse(self.lookup('orchid')['results'])
        self.invoke('revoke', newer['address'])  # revocation never requires a readable WAL

    def test_single_journal_scan_and_reapproval_after_body_repair(self):
        self.start('multi')
        self.tool('multi', 'inspect', 'pearl')
        self.close('multi', 'emerald')
        with patch.object(runs, '_receipts', wraps=runs._receipts) as journals:
            pearl, emerald = self.inventory('--run', 'multi')
            self.assertEqual(journals.call_count, 1)
            self.approve(pearl)
            self.approve(emerald)
            journals.reset_mock()
            self.assertFalse(self.lookup('unrelated')['results'])
            self.assertEqual(journals.call_count, 1)
            self.assertEqual(self.encoded, ['pearl', 'emerald\n'])
            body = self.base / pearl['path']
            original = body.read_bytes()
            body.write_bytes(b'glass')
            self.assertFalse(self.lookup('pearl')['results'])
            self.approve(pearl, ok=False)
            body.write_bytes(original)
            self.approve(pearl)
            self.assertEqual(self.lookup('pearl')['results'][0]['version'], pearl['version'])
            self.assertEqual(self.encoded, ['pearl', 'emerald\n', 'pearl'])

    def test_legacy_body_pin_is_not_reapproved_during_another_review(self):
        self.invoke('watch', 'on')
        self.start('legacy')
        self.close('legacy', 'diamond')
        legacy, = self.inventory('--consume')
        pins = self.state / 'forks-runs.json'
        pins.write_text(json.dumps(dict(schema='praxis.forks.runs.v1', owner_id='42',
                                        sources=[dict(run_id='legacy', sha256=legacy['sha256'])])))
        self.start('other')
        self.close('other', 'opal')
        new, = self.inventory('--consume')
        self.approve(new)
        old, added = self.invoke('selected')[0]['selected']
        self.assertIsNone(old['version'])
        self.assertEqual(added['version'], new['version'])
        self.assertEqual(self.lookup('diamond')['results'][0]['version'], legacy['version'])
        self.invoke('revoke', legacy['address'])
        self.assertFalse(self.lookup('diamond')['results'])
        self.assertEqual(self.lookup('opal')['results'][0]['version'], new['version'])

    def test_revocation_while_search_is_in_flight_prevents_return(self):
        self.start('live')
        self.close('live', 'yellow amber')
        candidate, = self.inventory('--all')
        self.approve(candidate)
        original = runs.RunRecall.search

        def race(reader, *args, **kwargs):
            hits = original(reader, *args, **kwargs)
            self.assertTrue(hits)
            self.invoke('revoke', candidate['address'])
            return hits

        with patch.object(runs.RunRecall, 'search', race):
            response = self.lookup('amber')
        self.assertFalse(response['ok'])
        self.assertNotIn('yellow', str(response))
        self.assertNotIn(candidate['address'], str(response))

    def test_new_marker_survives_pending_ack_and_bad_selection_is_not_overwritten(self):
        self.invoke('watch', 'on')
        self.start('pending')
        self.manager.transition('pending', 'done')
        output = cli._emit

        def publish_during_output(**fields):
            if 'summary' in fields:
                self.manager.write_recap('pending', 'late', promote=False)
            output(**fields)

        with patch.object(cli, '_emit', side_effect=publish_during_output):
            self.assertFalse(self.inventory('--consume'))
        row, = self.inventory('--consume')
        pins = self.state / 'forks-runs.json'
        pins.write_bytes(b'{"invalid":')
        self.approve(row, ok=False)
        self.assertEqual(pins.read_bytes(), b'{"invalid":')
        pins.unlink()
        pins.symlink_to(self.base / row['path'])
        self.approve(row, ok=False)
        self.assertTrue(pins.is_symlink())
        self.assertEqual(pins.read_bytes(), b'late\n')
