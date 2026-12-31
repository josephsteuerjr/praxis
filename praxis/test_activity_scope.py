"""Synthetic closed runs, actual channel writer and WAL. No model or transport."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agent
import forks_activity_facts as facts
from forks_activity_scope import eligible
import forks_runs as runs
from run_context import RunContext
from run_manager import RunManager


@unittest.skipUnless(os.name == 'posix', 'uses POSIX no-follow evidence reads')
class ActivityScope(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.manager = RunManager(self.base)

    def document(self, version='v1', kind='task_window', conversation='private fixture', **channel):
        ctx = agent.ChannelContext(principal_id='praxis:self', _scope_override='owner', **channel)
        with patch.dict(os.environ, PRAXIS_SNAPSHOT_WRITE=version):
            return agent._run_context_markdown(ctx=ctx, kind=kind, goal='example',
                                               conversation=conversation, extra='private frame')

    def closed(self, document, kind='task_window', **channel):
        ctx = RunContext.create(kind=kind, goal='example', scope='owner',
                                **(channel or dict(principal_id='praxis:self')))
        self.manager.create(ctx, document)
        self.manager.transition(ctx.run_id, 'running')
        self.manager.transition(ctx.run_id, 'done')
        return facts.load(self.base, '42', ctx.run_id)

    def test_exact_self_profile_both_writers_no_text_in_projection(self):
        for version in ('v1', 'v2'):
            for kind in ('task_window', 'coding_window', 'wake'):
                with self.subTest(version=version, kind=kind):
                    snapshot, data = self.closed(self.document(version, kind), kind)
                    before = json.dumps(data)
                    self.assertTrue(eligible(snapshot, data))
                    self.assertEqual(json.dumps(data), before)
                    self.assertNotIn('private', before)

    def test_owner_dm_needs_no_context_read(self):
        pair = self.closed('fixture', 'chat_turn', principal_id='telegram:42',
                           origin_chat_id='42', delivery_chat_id='42')
        with patch.object(runs, 'read_evidence_bytes', side_effect=AssertionError):
            self.assertTrue(eligible(*pair))

    def test_verified_manifest_is_not_a_private_window_grant(self):
        for version in ('v1', 'v2'):
            for change in (dict(unattended_mail=True), dict(origin_text=agent._MAIL_EVENT_ORIGIN),
                           dict(origin_text=agent._MAIL_EVENT_ORIGIN, unattended_mail=True),
                           dict(room_id='43'), dict(owner=True), dict(is_dm=False),
                           dict(kind='wake'), dict(conversation='case-desk-' + 'e' * 32)):
                with self.subTest(version=version, fields=tuple(change)):
                    self.assertFalse(eligible(*self.closed(self.document(version, **change))))

    def test_guest_header_ambiguous_only_in_legacy_and_no_downgrade(self):
        fake = '## Authority and address\n\n```json\n{}\n```'
        legacy = self.document('v1', conversation=fake)
        sealed = self.document('v2', conversation=fake)
        self.assertFalse(eligible(*self.closed(legacy)))
        self.assertTrue(eligible(*self.closed(sealed)))
        self.assertFalse(eligible(*self.closed(sealed.replace('praxis.payload', 'broken', 1))))
        for replacement in ('"owner": 0', '"owner": true, "owner": false',
                            '"owner": false, "unattended_mail": 0'):
            self.assertFalse(eligible(*self.closed(self.document().replace('"owner": false', replacement))))

    def test_rereads_bound_context_and_rejects_replacement_or_missing(self):
        pair = self.closed(self.document())
        self.assertTrue(eligible(*pair))
        path = pair[0].path.with_name('context.md')
        original = path.read_bytes()
        path.write_bytes(original.replace(b'private frame', b'changed frame'))
        self.assertFalse(eligible(*pair))
        path.unlink()
        self.assertFalse(eligible(*pair))
        other = self.base / 'other'
        other.write_bytes(original)
        path.symlink_to(other)
        self.assertFalse(eligible(*pair))

    def test_new_wal_head_invalidates_checked_profile(self):
        pair = self.closed(self.document())
        self.manager.append_event(pair[1]['run_id'], 'tool_model_response', projection='desk')
        self.assertFalse(eligible(*pair))
