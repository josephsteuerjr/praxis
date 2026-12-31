"""Synthetic owner DM: real transport writers → WAL → private activity navigation."""
from contextlib import redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

import agent
import forks_activity
import telegram_outbox
import test_forks_navigation as nav


@unittest.skipUnless(os.name == 'posix', 'requires POSIX evidence reads')
class ActivityTransport(unittest.TestCase):
    text = 'private-transport-body'
    call = 'private-transport-call'

    def setUp(self):
        turn = self.turn = nav.Navigation()
        self.addCleanup(turn.doCleanups)
        turn.setUp()
        self.addCleanup(turn.tearDown)
        turn.start()
        self.enterContext(patch.object(agent, 'BASE', turn.tmp))
        self.enterContext(patch.object(agent.turns, 'update_delivery', return_value=None))
        self.enterContext(patch.dict(agent._TELETHON, project_direct_outbox_acceptance=lambda *_: 'ok'))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(forks_activity.main([
                '--base', str(turn.tmp), '--owner-id', '42', '--access', 'on']), 0)
        channel = agent.ChannelContext(chat_id='42', room_id='42', principal_id='42', owner=True,
                                       known=True, is_dm=True, addressed=True, address_kind='direct',
                                       address_message_id=7, reply_targets=((7, 'Owner', 'continue'),))
        self.rid = agent._create_durable_run(ctx=channel, kind='chat_turn', goal='private-goal',
                                             conversation='private-conversation').run_id

    def event(self, kind, name):
        row, = [r for r in self.turn.manager.iter_events(self.rid, strict=True)
                if r['kind'] == kind and r.get('name') == name]
        return row

    def read(self, action, **args):
        page = nav.lookup(corpus='activity', action=action, limit=10, **args)
        self.assertTrue(page['ok'], page)
        self.assertTrue(page['coverage']['partial'])
        self.assertIsNone(page['next_offset'])
        encoded = json.dumps(page)
        for marker in ('call_id', 'result_id', self.call, self.text, 'private-goal',
                       'private-conversation', 'private-error', 'results/', 'telegram-outbox:'):
            self.assertNotIn(marker, encoded)
        return page['results']

    def trace(self):
        forks_activity.refresh(self.turn.tmp, '42', [self.rid])
        hit, = self.read('browse')
        self.assertEqual(hit['run_id'], self.rid)
        self.anchor = dict(address=hit['address'], version=hit['version'])
        return self.read('trace', **self.anchor)

    def check_receipts(self, steps, *expected):
        self.assertEqual([(s['seq'], s['start_seq']) for s in steps if s['kind'] == 'delivery_accepted'],
                         list(expected))

    def boundary(self, destination):
        start = agent.run_delivery_started(self.rid, chat_id=destination,
                                           text_chars=len(self.text), media_count=0)
        agent.run_delivery_text_accepted(self.rid, text=self.text, message_ids=['81'])
        self.assertTrue(agent.run_delivery_finalize_recovered(self.rid))
        prefix = self.event('tool_result', 'telegram-text')
        final = self.event('tool_result', 'telegram-delivery')
        self.assertEqual(prefix['call_id'], final['call_id'])
        self.assertLess(prefix['seq'], final['seq'])
        return final['seq'], start['seq']

    def test_text_and_composite_receipts_prove_one_delivery(self):
        proof = self.boundary('42')
        steps = self.trace()
        self.check_receipts(steps, proof)
        # Two transport ResultRefs do not mean two tool calls.
        self.assertLessEqual(sum(s['kind'] == 'tool_result' for s in steps), 1)
        # Unchanged index, WAL and inline preview cannot replace the proof file.
        final = self.event('tool_result', 'telegram-delivery')
        (self.turn.manager.path(self.rid) / final['result']['path']).unlink()
        lost = nav.lookup(corpus='activity', action='trace', limit=10, **self.anchor)
        self.check_receipts(lost.get('results', []))

    def test_filter_by_tool_alone_finds_transport_start_not_delivery(self):
        _, start = self.boundary('42')
        self.trace()
        hit, = self.read('filter', query='tool:telegram.deliver')
        self.assertEqual((hit['event'], hit['matched_seq']), ('tool_started', start))
        self.assertNotIn('outcome', hit)
        self.assertFalse(self.read('filter', query='tool:telegram.deliver outcome:ok'))

    def test_late_explicit_failure_after_close_remains_visible(self):
        with patch.dict(os.environ, TELEGRAM_API_ID='1', TELEGRAM_API_HASH='test'):
            from test_truth_runner import runner
        m = self.turn.manager
        key = f'telegram-outbox:{self.rid}:tool:{self.call}'
        start = m.start_tool(self.rid, self.call, 'reply', {'text': self.text}, side_effect=True, idempotency_key=key)
        box = telegram_outbox.TelegramOutbox(self.turn.tmp / 'outbox')
        box.prepare_text(key, peer_id=42, reply_to=7, text=self.text, run_id=self.rid,
                         call_id=self.call, purpose='tool:reply')
        m.store_result(self.rid, 'queued', name='reply', call_id=self.call)
        m.transition(self.rid, 'done')
        self.trace()
        dead = box.dead_letter(key, 'private-error')
        with patch.object(runner.owner_delivery.LEDGER, 'emit', return_value={'id': 'synthetic'}):
            self.assertTrue(runner._announce_direct_outbox_dead_letter(dead, 'private-error'))
        failure = self.event('tool_failed', 'telegram-outbox-dead-letter')
        steps = self.trace()
        self.assertEqual([(s['seq'], s['start_seq']) for s in steps if s.get('outcome') == 'failed'],
                         [(failure['seq'], start['seq'])])
        self.check_receipts(steps)

    def test_owner_run_alone_does_not_prove_the_transport_destination(self):
        self.boundary('43')
        self.check_receipts(self.trace())

    def race(self, path, lookup, *, restore_missing=False):
        # Mutate only the actual proof, after initial verification. The WAL,
        # index, access, manifest and Life message are unchanged throughout.
        import forks_activity_facts as facts
        raw = path.read_bytes()
        load = facts.load
        for change in (['restore'] if restore_missing else ['remove', 'replace']):
            with self.subTest(file=path.name, change=change):
                if restore_missing:
                    path.unlink()
                touched = []
                def after_read(*args, **kwargs):
                    snapshot, data = load(*args, **kwargs)
                    if path.parent.parent == snapshot.path.parent:
                        self.assertEqual(data['sent'], [81])
                        touched.append(True)
                        if change == 'remove':
                            path.unlink()
                        else:
                            path.write_bytes(raw if change == 'restore' else raw[:-1] + b'!')
                    return snapshot, data
                try:
                    with patch.object(facts, 'load', after_read):
                        page = lookup()
                    self.assertTrue(touched)
                    self.assertEqual(page, {'ok': False, 'reason': 'navigation_unavailable_or_stale'})
                    self.assertFalse({'results', 'next_offset', 'link_version'} & page.keys())
                    self.assertNotIn(path.name, str(page))
                finally:
                    path.write_bytes(raw)

    def test_trace_rechecks_composite_before_return(self):
        proof = self.boundary('42')
        self.check_receipts(self.trace(), proof)
        path = self.turn.manager.path(self.rid) / self.event('tool_result', 'telegram-delivery')['result']['path']
        self.race(path, lambda: nav.lookup(corpus='activity', action='trace', **self.anchor))
        self.check_receipts(self.read('trace', **self.anchor), proof)

    def test_receipt_removed_before_final_check(self):
        import forks_activity_query as query
        proof = self.boundary('42')
        self.check_receipts(self.trace(), proof)
        final = self.event('tool_result', 'telegram-delivery')
        receipt = self.turn.manager.path(self.rid) / final['result']['path']
        verify = query._Page.verify

        def with_missing_receipt(page):
            receipt.unlink()
            return verify(page)

        with patch.object(query._Page, 'verify', with_missing_receipt):
            answer = nav.lookup(corpus='activity', action='trace', limit=10, **self.anchor)
        self.assertFalse(receipt.exists())
        self.assertEqual(answer, {'ok': False, 'reason': 'navigation_unavailable_or_stale'})
        self.check_receipts(self.read('trace', **self.anchor))

    def test_returning_competing_receipt_invalidates_an_apparently_unique_match(self):
        manager = self.turn.manager
        key = f'telegram-outbox:{self.rid}:tool:{self.call}'
        manager.start_tool(self.rid, self.call, 'reply', {'text': self.text}, side_effect=True,
                           idempotency_key=key)
        box = telegram_outbox.TelegramOutbox(self.turn.tmp / 'outbox')
        entry = box.prepare_text(key, peer_id=42, reply_to=7, text=self.text, run_id=self.rid,
                                 call_id=self.call, purpose='tool:reply')
        agent.run_direct_outbox_prepared(entry, target_label='Owner')
        self.assertTrue(agent.project_direct_outbox_acceptance(box.mark_accepted(key, message_id=81)))
        manager.store_result(self.rid, 'sent', name='reply', call_id=self.call)
        self.boundary('42')  # a different transport record claims the same 81
        self.check_receipts(self.trace())
        path = manager.path(self.rid) / self.event('tool_result', 'telegram-delivery')['result']['path']
        self.race(path, lambda: nav.lookup(corpus='activity', action='trace', limit=10, **self.anchor),
                  restore_missing=True)
        self.check_receipts(self.read('trace', **self.anchor))

    def test_trace_rechecks_both_halves_of_late_reply(self):
        start = self.close_reply(attempted=True)
        self.assertTrue(agent.project_direct_outbox_acceptance(self.outbox.mark_accepted(self.key, message_id=81)))
        accepted = self.event('direct_outbox_projection', 'telegram-outbox-projection')
        self.check_receipts(self.trace(), (accepted['seq'], start))
        for row in (self.event('direct_outbox_intent', 'telegram-outbox-intent'), accepted):
            path = self.turn.manager.path(self.rid) / row['result']['path']
            self.race(path, lambda: nav.lookup(corpus='activity', action='trace', limit=10, **self.anchor))
        self.check_receipts(self.read('trace', **self.anchor), (accepted['seq'], start))

    def test_follow_rechecks_visible_lookahead_and_cursor_in_both_readers(self):
        import memory_life as life
        import test_forks_run_review as review
        cli = review.Review()
        cli.manager, cli.base = self.turn.manager, self.turn.tmp
        life.record_message('42', 'Praxis: marzipan', actor='Praxis', direction='out', is_dm=True,
                            source_id='81', ts=81., dedupe_key='telegram:42:81:out')
        paths = {}
        for rid in (self.rid, 'second'):
            if rid == 'second':
                cli.start(rid, origin_message_ids=[7])
                self.rid = rid
            cli.tool(rid, 'inspect', 'synthetic')
            self.boundary('42')
            paths[rid] = cli.manager.path(rid) / self.event('tool_result', 'telegram-delivery')['result']['path']
            cli.approve(next(c for c in cli.inventory('--run', rid) if c['address'].endswith(':result-0001')))
        forks_activity.refresh(cli.base, '42')
        hit, = nav.lookup(corpus='history', action='search', mode='fts', query='marzipan')['results']
        for corpus in ('activity', 'runs'):
            def follow(**extra):
                return nav.lookup(corpus=corpus, action='follow', limit=1, address=hit['address'],
                                  version=hit['version'], **extra)
            first = follow()
            self.assertEqual(first['next_offset'], 1, first)
            cursor = dict(offset=1, link_version=first['link_version'])
            second = follow(**cursor)
            pair = first['results'] + second['results']
            self.assertCountEqual([row['run_id'] for row in pair], paths.keys())
            self.assertEqual([row['relation'] for row in pair], ['reply_receipt'] * 2)
            for path in paths.values():
                self.race(path, follow)
                self.race(path, lambda: follow(**cursor))
            self.assertEqual(follow(), first)

    def test_receipt_io_failure_does_not_permanently_hide_the_message_link(self):
        import forks_runs
        import forks_activity_worker as background
        root = self.turn.tmp / 'memory'
        w = background._Worker(root, '42', forks_activity.permission(root, '42'))
        self.boundary('42')
        read = forks_runs.read_evidence_bytes
        def fail(path, **kw):
            if path.name.endswith('-telegram-delivery.log'):
                raise OSError(5, 'synthetic read failure')
            return read(path, **kw)
        with patch.object(forks_runs, 'read_evidence_bytes', fail):
            w.sweep()
            self.assertTrue(w.retry)
        w.sweep()
        with forks_activity._index(root, '42') as db:
            self.assertEqual(db.execute("SELECT run_id,mid FROM message WHERE direction='out'").fetchall(), [(self.rid, 81)])

    def test_media_and_silence_recorded_once_neither_implies_text_acceptance(self):
        for key in ('success', 'refusal'):
            agent.run_delivery_media_started(self.rid, key)
            with patch.object(agent, 'note_undelivered_media'):
                agent.run_delivery_media_result(self.rid, key, ok=key == 'success',
                                                permanent=key == 'refusal', message_id=71)
        self.turn.manager.transition(self.rid, 'failed')
        steps = self.trace()
        self.check_receipts(steps)
        self.assertFalse(any(s.get('outcome_missing') for s in steps))
        self.assertEqual([s['kind'] for s in steps if 'start_seq' in s],
                         ['transport_recorded', 'telegram_media_permanently_refused'])
        self.assertEqual(steps[-1]['outcome'], 'refused')

    def close_reply(self, *, attempted):
        # Reuse the runner fixture's isolated Telethon session. No connection,
        # owner notification or social bookkeeping; the receipts are real.
        with patch.dict(os.environ, TELEGRAM_API_ID='1', TELEGRAM_API_HASH='test'):
            from test_truth_runner import runner
        self.outbox = telegram_outbox.TelegramOutbox(self.turn.tmp / 'outbox', max_attempts=1)
        self.key = f'telegram-outbox:{self.rid}:tool:{self.call}'
        start = self.turn.manager.start_tool(self.rid, self.call, 'reply', {'text': self.text},
                                             side_effect=True, idempotency_key=self.key)
        entry = self.outbox.prepare_text(self.key, peer_id=42, reply_to=7, text=self.text,
                                         run_id=self.rid, call_id=self.call, purpose='tool:reply')
        agent.run_direct_outbox_prepared(entry, target_label='Owner')
        dead = (self.outbox.record_retry(self.key, 'private-error') if attempted else
                self.outbox.dead_letter(self.key, 'private-error'))
        self.assertEqual(dead['state'], 'dead_letter')
        with patch.object(runner.owner_delivery.LEDGER, 'emit', return_value={'id': 'synthetic'}):
            self.assertTrue(runner._announce_direct_outbox_dead_letter(dead, 'private-error'))
        # Even the successful completion of a silent plan is not acceptance.
        self.assertTrue(agent.run_delivery_completed(self.rid, silent=True))
        return start['seq']

    def check_outcome(self, steps, start, kind, outcome):
        original = self.event(kind, 'telegram-outbox-dead-letter')
        self.assertEqual([(s['kind'], s['seq'], s['start_seq'], s['outcome']) for s in steps
                          if s['kind'] in ('tool_failed', 'tool_result') and s.get('tool') == 'reply'],
                         [(kind, original['seq'], start, outcome)])

    def test_dead_letter_before_any_attempt_is_a_failure_not_acceptance(self):
        start = self.close_reply(attempted=False)
        steps = self.trace()
        self.check_outcome(steps, start, 'tool_failed', 'failed')
        self.check_receipts(steps)

    def test_late_projection_adds_evidence_without_rewriting_in_doubt(self):
        start = self.close_reply(attempted=True)
        before = self.trace()
        self.assertFalse(any(s.get('outcome_missing') for s in before))
        self.assertEqual(sum(s['kind'] == 'transport_recorded' for s in before), 1)
        self.check_outcome(before, start, 'tool_result', 'in_doubt')
        self.check_receipts(before)
        accepted = self.outbox.mark_accepted(self.key, message_id=81)
        self.assertTrue(agent.project_direct_outbox_acceptance(accepted))
        self.assertTrue(agent.project_direct_outbox_acceptance(accepted))  # replay
        receipt = self.event('direct_outbox_projection', 'telegram-outbox-projection')
        self.assertGreater(receipt['seq'], self.event('tool_result', 'telegram-delivery')['seq'])
        after = self.trace()
        self.check_outcome(after, start, 'tool_result', 'in_doubt')
        self.check_receipts(after, (receipt['seq'], start))
