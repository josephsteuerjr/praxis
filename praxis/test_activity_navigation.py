"""Synthetic owner DM → private activity receipts. No worker, network or actual delivery."""
from contextlib import redirect_stdout
from dataclasses import replace
import io
import os
import unittest
from unittest.mock import patch

import agent
import forks_activity as catalogue
import forks_activity_facts as facts
import run_context
import test_forks_activity as v1
import test_forks_navigation as nav


QUERY = 'tool:inspect outcome:failed after:model_completed model:voice-1 status:done'
BODY = 'unreviewedmarimba'


def ref(hit):
    return dict(address=hit['address'], version=hit['version'])


def lookup(action, **args):
    return nav.lookup(corpus='activity', action=action, **args)


@unittest.skipUnless(os.name == 'posix', 'requires POSIX evidence reads')
class ActivityNavigation(unittest.TestCase):
    def setUp(self):
        fixture = v1.Activity()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.turn, self.cli = fixture.turn, fixture.cli
        self.m, self.base = self.turn.manager, self.turn.tmp
        self.seed = ref(fixture.questions[71])
        self.access('on')

    def access(self, mode):
        with redirect_stdout(io.StringIO()) as buf:
            code = catalogue.main(['--base', str(self.base), '--owner-id', '42', '--access', mode])
        self.assertEqual(code, 0, buf.getvalue())

    def model(self, rid, model='voice-1'):
        self.m.append_event(rid, 'model_started', call_id='private-model-call')
        return self.m.append_event(rid, 'model_completed', call_id='private-model-call',
                                   model=model, duration_ms=90)['seq']

    def start(self, rid, cid='private-call', tool='inspect'):
        return self.m.start_tool(rid, cid, tool, {'path': 'private-argument'}, side_effect=False)['seq']

    def finish(self, rid, outcome, cid='private-call', tool='inspect'):
        self.m.store_result(rid, BODY, name=tool, call_id=cid,
                            metadata=dict(outcome=outcome, target='private-target'))

    def publish(self, rid, *outcomes, **extra):
        self.cli.start(rid, origin_message_ids=[71], **extra)
        model = self.model(rid)
        starts = []
        for i, outcome in enumerate(outcomes):
            cid = f'private-call-{i}'
            starts.append(self.start(rid, cid))
            self.finish(rid, outcome, cid)
        self.m.transition(rid, 'done')
        results = [r['seq'] for r in self.m.events(rid, strict=True) if r['kind'] == 'tool_result']
        return model, starts, results

    def page(self, action, **args):
        page = lookup(action, **args)
        self.assertTrue(page['ok'], page)
        self.assertEqual(page['corpus'], 'activity')
        self.assertIs(page['coverage']['partial'], True)
        for marker in (BODY, 'private-argument', 'private-target', 'private-call', 'private-model-call',
                       'private goal', 'private snapshot', 'call_id', 'result_id', 'result-0001'):
            self.assertNotIn(marker, str(page))
        return page

    def pages(self, action, **args):
        offset, stamp = 0, ''
        for _ in range(10):  # Seven pages for the largest fixture, never spin on a broken cursor.
            page = self.page(action, offset=offset, link_version=stamp, **args)
            self.assertLessEqual(len(page['results']), args['limit'])
            yield from page['results']
            if page['next_offset'] is None:
                return
            self.assertGreater(page['next_offset'], offset)
            offset, stamp = page['next_offset'], page['link_version']
            self.assertTrue(stamp)
        self.fail('unterminated pagination')

    def test_exact_order_requires_a_matching_model_before_start_in_the_same_run(self):
        model, starts, results = self.publish('retry', 'failed', 'ok')
        for rid in ('overlap', 'tool-only', 'model-only', 'wrong-tool', 'wrong-model'):
            self.cli.start(rid, origin_message_ids=[72])
            if rid == 'overlap':
                self.start(rid)  # Its result is after the model, its start is not.
            if rid == 'tool-only':
                # A completion in model-only has a smaller seq than this start, but is unrelated.
                self.m.append_event(rid, 'model_started', call_id='m')
                self.m.append_event(rid, 'model_failed', call_id='m', model='voice-1')
            else:
                self.model(rid, 'voice-2' if rid == 'wrong-model' else 'voice-1')
            if rid == 'wrong-tool':
                self.start(rid, tool='other')
                self.finish(rid, 'failed', tool='other')
                self.start(rid, 'second')
                self.finish(rid, 'ok', 'second')
            elif rid != 'model-only':
                if rid != 'overlap':
                    self.start(rid)
                self.finish(rid, 'failed')
            self.m.transition(rid, 'done')
        catalogue.refresh(self.base, '42')
        hit, = self.page('filter', query=QUERY)['results']
        self.assertEqual((hit['run_id'], hit['model_seq'], hit['matched_seq']), ('retry', model, results[0]))
        follow, = self.page('follow', **self.seed)['results']
        self.assertEqual(ref(follow), ref(hit))
        steps = list(self.pages('trace', limit=2, **ref(hit)))
        self.assertEqual([s['seq'] for s in steps], sorted({s['seq'] for s in steps}))
        self.assertEqual([s['seq'] for s in steps if s['kind'] == 'model_completed'], [model])
        self.assertEqual([(s['tool'], s['outcome'], s['start_seq'], s['seq']) for s in steps
                          if s['kind'] == 'tool_result'],
                         [('inspect', 'failed', starts[0], results[0]), ('inspect', 'ok', starts[1], results[1])])
        self.assertFalse(lookup('trace', address=hit['address'], version='0' * 64)['ok'])
        self.turn._delete(71, chat='42')
        self.assertFalse(lookup('follow', **self.seed)['ok'])

    def test_outcome_is_not_inferred_from_the_body_or_another_call(self):
        _, _, results = self.publish('different', 'refused', 'in_doubt')
        catalogue.refresh(self.base, '42')
        for outcome, seq in zip(('refused', 'in_doubt'), results, strict=True):
            hit, = self.page('filter', query=f'tool:inspect outcome:{outcome}')['results']
            self.assertEqual(hit['matched_seq'], seq)
        for term in ('outcome:ok', 'outcome:failed', 'tool:inspec', 'status:failed'):
            self.assertEqual(self.page('filter', query=term)['results'], [])
        for term in ('tool:inspect tool:other', 'tool:inspect after:unrecognised', 'path:private'):
            self.assertFalse(lookup('filter', query=term)['ok'])

    def test_more_than_64_runs_without_body_pins_and_bound_cursors(self):
        ids = [f'archive-{i:03d}' for i in range(67)]
        for rid in ids:
            self.publish(rid, 'failed')
        catalogue.refresh(self.base, '42', ids=ids)
        self.assertCountEqual([row['run_id'] for row in self.pages('browse', limit=10)], ids)
        first = self.page('filter', query=QUERY, limit=1)
        cursor = dict(offset=first['next_offset'], link_version=first['link_version'], limit=1)
        self.assertTrue(cursor['offset'] and cursor['link_version'])
        second, = self.page('filter', query=QUERY, **cursor)['results']
        self.assertNotEqual(first['results'][0]['run_id'], second['run_id'])
        self.assertFalse(lookup('filter', query='tool:inspect', **cursor)['ok'])
        self.assertFalse(lookup('filter', query=QUERY, **dict(cursor, link_version=''))['ok'])
        self.assertFalse(nav.lookup(corpus='runs', action='search', mode='fts', query=BODY)['results'])
        self.assertFalse(nav.lookup(corpus='runs', action='filter', query='tool:inspect')['results'])
        self.assertFalse(v1.runs(first['results'][0], 'open')['ok'])
        self.assertFalse(lookup('open', **ref(first['results'][0]))['ok'])

    def test_hidden_and_missing_are_indistinguishable_and_stale_sql_cannot_show_a_run(self):
        self.publish('visible', 'ok')
        catalogue.refresh(self.base, '42', ['visible'])
        requests = [('browse', {}), ('filter', dict(query=QUERY)), ('follow', self.seed), ('status', {})]
        baseline = [self.page(action, **args) for action, args in requests]
        self.publish('hidden-desk', 'failed', work_id='case-desk-' + 'e' * 32)
        self.publish('hidden-dm', 'failed', principal_id='43', origin_chat_id='43', delivery_chat_id='43')
        catalogue.refresh(self.base, '42', ['hidden-desk', 'hidden-dm'])
        self.assertEqual([self.page(action, **args) for action, args in requests], baseline)
        self.publish('vanishing', 'failed')
        catalogue.refresh(self.base, '42', ['vanishing'])
        hit, = self.page('filter', query=QUERY)['results']
        self.assertTrue(self.page('trace', **ref(hit))['results'])
        wal = self.m.path('vanishing') / 'events.jsonl'
        original = wal.read_bytes()
        wal.unlink()
        missing = lookup('trace', **ref(hit))
        self.assertFalse(missing['ok'])
        self.assertNotIn('vanishing', str(missing))
        self.assertFalse(self.page('filter', query=QUERY)['results'])
        wal.write_bytes(original)
        self.m.append_event('vanishing', 'tool_model_response', projection='desk')
        self.assertEqual(lookup('trace', **ref(hit)), missing)
        self.assertFalse(self.page('filter', query=QUERY)['results'])

    def test_private_context_and_access_rechecked_on_read_without_revoking_body_pins(self):
        self.publish('archived', 'failed')
        source, = self.cli.inventory('--run', 'archived')
        self.cli.approve(source)
        catalogue.refresh(self.base, '42')
        hit, = self.page('browse')['results']
        self.assertFalse(lookup('trace', **ref(source))['ok'])
        for ctx in (replace(self.turn.ctx, unattended_mail=True), replace(self.turn.ctx, is_dm=False),
                    replace(self.turn.ctx, owner=False, _scope_override='owner')):
            self.turn.bind(ctx)
            self.assertFalse(lookup('status')['ok'])
            self.assertFalse(lookup('trace', **ref(hit))['ok'])
        self.turn.bind(self.turn.ctx)
        with run_context.bind_run(replace(self.turn.current, delivery_chat_id='43')):
            self.assertFalse(lookup('browse')['ok'])
        load = facts.load

        def revoke(*args, **kwargs):
            item = load(*args, **kwargs)
            self.access('off')
            return item

        with patch.object(facts, 'load', side_effect=revoke) as reads:
            blocked = lookup('trace', **ref(hit))
            self.assertTrue(reads.called)
        self.assertFalse(blocked['ok'])
        self.assertNotIn(hit['address'], str(blocked))
        self.assertFalse(lookup('browse')['ok'])
        self.assertFalse(lookup('trace', **ref(hit))['ok'])
        self.assertEqual(v1.runs(source, 'open')['results'][0]['text'], BODY)

    def test_owner_dm_model_uses_only_returned_coordinates(self):
        import turns
        import work_loop
        self.publish('earlier-visit', 'failed', 'ok')
        catalogue.refresh(self.base, '42')
        state = self.base / 'memory' / '.state'
        self.enterContext(patch.multiple(turns, BASE=self.base, STATE_DIR=state, PATH=state/'turns.jsonl',
                          ARCHIVE_DIR=self.base/'memory'/'self', _RING=None, _FILE_LINES=0, _ARCHIVED_IDS=set()))
        self.enterContext(patch.object(agent, 'BASE', self.base))
        self.enterContext(patch.dict(os.environ, PRAXIS_CHAT_REPLY_HAND='on', PRAXIS_TOOLS_POINTERS='off',
                                     PRAXIS_OWNER_ID='42', PRAXIS_AUTO_RECALL_K='0', PRAXIS_KEAT_CAPTURE='off'))
        calls, errors = [], []

        def provider(role, *, messages, tools, system, **kw):
            calls.append(len(calls) + 1)
            try:
                self.assertNotIn(BODY, str((system, messages)))
                if len(calls) == 1:
                    self.assertNotIn('earlier-visit', str((system, messages)))
                    tool, = [t for t in tools if t.get('name') == 'memory_navigate']
                    self.assertIn('activity', tool['input_schema']['properties']['corpus']['enum'])
                    return nav.call('find', 'memory_navigate', corpus='activity', action='filter', query=QUERY)
                if len(calls) == 2:
                    hit, = nav.result(messages, 'find')['results']
                    self.assertEqual(hit['run_id'], 'earlier-visit')
                    return nav.call('steps', 'memory_navigate', corpus='activity', action='trace', limit=10, **ref(hit))
                trace = nav.result(messages, 'steps')
                self.assertEqual([s['outcome'] for s in trace['results'] if s['kind'] == 'tool_result'],
                                 ['failed', 'ok'])
            except Exception as exc:  # The turn converts a provider exception into a failed reply.
                errors.append(exc)
            return nav.call('close', 'end_turn', outcome='done')

        ctx = replace(self.turn.ctx, origin_message_id=73, origin_text='Что проверили?')
        with run_context.bind_run(None), patch.object(agent.llm, 'configured', return_value=True), \
                patch.object(agent.llm, 'chat', provider):
            turn = agent.voice_turn_envelope('42', ctx.origin_text, 'Owner', ctx=ctx)
        self.addCleanup(work_loop.release, turn.run_id)
        if errors:
            raise errors[0]
        self.assertFalse(turn.failed or turn.deferred, turn)
        self.assertEqual(calls, [1, 2, 3])
        results = [r for r in self.m.events(turn.run_id, strict=True)
                   if r['kind'] == 'tool_result' and r['name'] == 'memory_navigate']
        self.assertEqual([r['result']['projection'] for r in results], ['memory_navigate'] * 2)
