"""Frozen inputs and real Forge publication, with only the SDK reply scripted."""
import json
from unittest import TestCase
from unittest.mock import patch

from core import events, subagents
import forge_review as review
import forge_review_chain as chain
import forge_review_windows as w
import forge_runtime as runtime
import frame_language
import work_receipts
import work_return
import test_forge_review_packing as packing
import test_forge_review_rechecks as rechecks
from test_forge_review_windows import _tools, _final, read, note


class View(TestCase):
    def setUp(self):
        self.lab = rechecks.Rechecks()
        self.addCleanup(self.lab.doCleanups)
        self.lab.setUp()
        self.f = self.lab.f

    def drive(self, *turns, protocol=w.CURRENT):
        return self.lab.drive([*turns, _final(self.f.report)], protocol=protocol)

    def test_v5_prompt_tools_and_proof_remain_frozen(self):
        req = dict(task_id='code-1', id='agent-1', self_review={'subject_sha256': 'a' * 64})
        sub = dict(criteria='trial', scope='selected paths', manifests={})
        # Desktop v5 uses localized tools and a language-bound book. These
        # digests come from the pre-v6 desktop code, not the server fixtures.
        frozen = {
            'en': ('f8e0421b6eeb07d316c2b44b9ee79dd2358321b6ac811edd583e70a3e1d075eb',
                   '8760f1ce6408d2b60a876dd7dfcd8ba124064c3acbf251feed2134b780135756'),
            'ru': ('4ae7c5efd16aed76cdf6b16c9df9dc026de949d5eb234dbc18627dd7ddc3ea2d',
                   'd7b88936e6143389eeec58992a2cfb282801b736d49a28ba1b397fd8c9f2397f'),
            'fr': ('d757c816f32a585df458135cc1cbe44e30180b2ea351c7c6a63078f8e9b0652d',
                   '5e99ff41fb6db0321b0ab904c7eeec0f4c51e2b60184351838161af3cb1de256'),
            'zh': ('4b32b552e3264f89be167afe2c50f648a280515c02709e8421a1c83f2bc2fd21',
                   '9c9cf43217babd4c9b8ffa5b5d2156c55ae1076cdf055564d5139e970ca6b34b'),
        }
        for language, (initial, tools) in frozen.items():
            data = w.initial(req, sub, {}, w.V5, language=language)
            self.assertEqual(w.sha(w.dump(data).encode()), initial)
            self.assertEqual(w.sha(w.dump(w.offered(data['messages'])).encode()), tools)
        self.assertEqual(w.sha(w.dump(w.tools_for(w.V5)).encode()),
                         '81bf8b62b4c1274c7510f3594b120ae2ee0b2a27661b4f8d19c5fa3c9513ef42')
        state = self.drive(_tools(read('a'), read('b')), _tools(note()), protocol=w.V5)
        self.assertEqual(w.offered(state['messages']), [])
        self.assertNotIn('assessed_pages', state['review_book'])
        self.assertEqual(self.f.judge(*self.lab.result)['verdict'], 'clear')
        state['review_steps'][0]['view'] = [0, 0]
        with self.assertRaisesRegex(ValueError, 'unexpected review view'):
            chain.replay(self.f.unit, self.f.subject, self.f.request, state)

    def test_v6_nested_schema_and_reopen_use_the_recorded_frame(self):
        src = w.Source(self.f.root, self.f.subject, self.f.expected)
        raw = w.dump(w.tools_for(w.CURRENT))
        for language in frame_language.LANGUAGES:
            data = w.initial(self.f.request, self.f.subject, self.f.p, w.CURRENT, language=language)
            book, view = data['review_book'], data['messages']
            self.assertIn('keep_last_pages', data['system'])
            for batch in (_tools(read('a'), read('b')), _tools(note())):
                book, view, _ = w.transition(self.f.subject, book, view, batch, src, cap=8000)
            keep = w.offered(view)[1]['input_schema']['properties']['keep_last_pages']
            self.assertEqual(keep['description'], frame_language.catalog(language)['forge.review.v6.keep'])
            self.assertEqual(json.loads(view[2]['content'][0]['content'])['next'],
                             frame_language.catalog(language)['forge.review.v6.reopen'])
            self.assertEqual(w.dump(w.tools_for(w.CURRENT)), raw)
            self.assertEqual(frame_language.language(), 'en')

    def test_reopening_needs_assessment_again(self):
        state = self.drive(_tools(read('a'), read('b')), _tools(note()), _tools(read('a')))
        self.assertFalse(state['review_book'].get('verdict_due'))
        self.assertTrue(state['review_book']['awaiting_note'])
        self.assertEqual(self.f.judge(*self.lab.result)['verdict'], 'insufficient')

    def test_reopening_and_deliberate_fold_replay(self):
        name, args = note(memo='Keep b. Check a again.')
        state = self.drive(_tools(read('a'), read('b')), _tools((name, dict(args, keep_last_pages=1))),
                           _tools(read('a')), _tools(note()))
        inputs = [json.loads(runtime.read_payload_full(self.f.unit, step['input']))
                  for step in state['review_steps']]
        book = json.loads(inputs[2]['messages'][0]['content'])
        self.assertTrue(book['folded'] and book['verdict_due'])
        self.assertEqual([p['path'] for p in book['assessed_pages']], ['candidate/b'])
        self.assertEqual([p['path'] for p in state['review_book']['assessed_pages']], ['candidate/b', 'candidate/a'])
        self.assertEqual(self.f.judge(*self.lab.result)['verdict'], 'clear')
        step = state['review_steps'][1]
        del step['view']
        with self.assertRaisesRegex(ValueError, 'missing review view'):
            chain.replay(self.f.unit, self.f.subject, self.f.request, state)
        step['view'] = [True, 0]
        with self.assertRaisesRegex(ValueError, 'invalid review view'):
            chain.replay(self.f.unit, self.f.subject, self.f.request, state)
        step['view'] = [0, 0]
        with self.assertRaisesRegex(ValueError, 'input or route mismatch'):
            chain.replay(self.f.unit, self.f.subject, self.f.request, state)
        runtime.atomic_json(self.f.unit / 'checkpoint.json', state)
        self.assertEqual(self.f.judge(*self.lab.result)['verdict'], 'insufficient')

    def test_strict_null_retains_pages_but_zero_folds_them_all(self):
        name, args = note()
        state = self.drive(_tools(read('a'), read('b')), _tools((name, dict(args, keep_last_pages=None))),
                           _tools(read('a')), _tools((name, dict(args, keep_last_pages=0))))
        seen = json.loads(runtime.read_payload_full(self.f.unit, state['review_steps'][2]['input']))
        self.assertEqual(len(json.loads(seen['messages'][0]['content'])['assessed_pages']), 2)
        self.assertTrue(state['review_book']['folded'])
        self.assertEqual(state['review_book']['assessed_pages'], [])
        self.assertEqual(self.f.judge(*self.lab.result)['verdict'], 'clear')

    def test_rejected_note_does_not_replace_or_credit_the_pending_batch(self):
        name, args = note()
        state = self.drive(_tools(read('a')), _tools(note()), _tools((name, dict(args, keep_last_pages=-1))),
                           _tools(note()))
        bad = json.loads(runtime.read_payload_full(self.f.unit, state['review_steps'][3]['input']))
        book = json.loads(bad['messages'][0]['content'])
        self.assertIn('keep_last_pages', book['protocol_error'])
        self.assertEqual(set(book['reads']), {'candidate/a'})
        self.assertEqual([p['path'] for p in book['assessed_pages']], ['candidate/a'])
        self.assertIn('candidate', bad['messages'][2]['content'][0]['content'])
        self.assertEqual(self.f.judge(*self.lab.result)['verdict'], 'clear')

    def test_short_second_refusal_after_a_compact_retry_replays(self):
        import test_forge_review_windows as fixture
        self.f.p = fixture._policy(16000)
        oversized = note(memo='x' * 18000, questions=[dict(question='absent?', paths=['candidate/absent'])])
        state = self.drive(_tools(read('a'), read('b')), _tools(oversized), _tools(note(memo='')), _tools(note()))
        self.assertTrue(state['review_steps'][1]['compact_retry'])
        self.assertNotIn('compact_retry', state['review_steps'][2])
        self.assertEqual(self.f.judge(*self.lab.result)['verdict'], 'clear')

    def test_invalid_fold_cannot_erase_a_grounded_finding(self):
        finding = {'path': 'candidate/a', 'reason': 'concrete problem'}
        name, args = note(findings=[finding])
        state = self.drive(_tools(read('a'), read('b')), _tools((name, dict(args, keep_last_pages=False))),
                           _tools(note()))
        self.assertEqual(state['review_book']['retry_findings'], [finding])
        self.assertEqual(self.f.judge(*self.lab.result)['verdict'], 'insufficient')

    def test_repeated_reopening_is_not_progress(self):
        state = self.drive(_tools(read('a'), read('b')), _tools(note()),
                           *[_tools(x) for _ in range(w.NO_PROGRESS+1) for x in (read('a'), note())])
        self.assertTrue(w.at_stall_verdict(state['review_book']))
        self.assertEqual(w.offered(state['messages']), [])
        self.assertEqual([p['path'] for p in state['review_book']['assessed_pages']], ['candidate/b', 'candidate/a'])
        self.assertEqual(self.f.judge(*self.lab.result)['verdict'], 'clear')

    def test_small_view_names_the_exact_excerpt(self):
        self.f.freeze({'a': 'α' * 8000, 'b': 'β' * 8000})
        src = w.Source(self.f.root, self.f.subject, self.f.expected)
        data = w.initial(self.f.request, self.f.subject, self.f.p, w.CURRENT)
        book, view, _ = w.transition(self.f.subject, data['review_book'], data['messages'],
                                     _tools(read('a'), read('b')), src, cap=8000)
        result = w.transition(self.f.subject, book, view, _tools(note()), src,
                              fit=lambda messages: len(w.dump(messages).encode()) < 7000)
        new, messages, cap = result
        self.assertTrue(new['verdict_due'] and new['folded'])
        page, = new['assessed_pages']
        self.assertEqual(page['text'], ('β' * 8000)[page['offset']:])
        self.assertTrue(page['excerpt'])
        self.assertEqual(new['reads']['candidate/b']['ranges'], [[0, 8000]])
        self.assertEqual(result, w.transition(self.f.subject, book, view, _tools(note()), src,
                                               view=new['view'], cap=cap))

    def test_repeat_at_one_byte_short_shrinks_the_new_page(self):
        self.f.freeze({'a': 'x' * 8000})
        src = w.Source(self.f.root, self.f.subject, self.f.expected)
        data = w.initial(self.f.request, self.f.subject, self.f.p, w.CURRENT)
        book, view = data['review_book'], data['messages']
        for call in [read('a'), note()]:
            book, view, _ = w.transition(self.f.subject, book, view, _tools(call), src, cap=8000)
        trial = w.transition(self.f.subject, book, view, _tools(read('a')), src, cap=8000)
        limit = len(w.dump(trial[1]).encode()) - 1
        _, messages, cap = w.transition(self.f.subject, book, view, _tools(read('a')), src,
                                        fit=lambda m: len(w.dump(m).encode()) <= limit)
        self.assertLess(cap, 8000)
        self.assertLessEqual(len(w.dump(messages).encode()), limit)


class Publication(TestCase):
    def test_final_answer_after_rejected_note_keeps_its_provisional_lead(self):
        lab = packing.Packing()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        issue = dict(path='candidate/code.py', reason='Provisional only')
        original = lab.sdk.create

        def respond(**kwargs):
            value = original(**kwargs)
            message = value.choices[0].message
            if len(lab.sdk.requests) == 2:
                message.tool_calls[0].function.arguments = json.dumps(dict(note(findings=[issue])[1], keep_last_pages=-1))
            if len(lab.sdk.requests) == 3:
                value.choices[0].finish_reason = 'stop'
                message.tool_calls = []
                message.content = json.dumps(dict(subject_sha256=json.loads(kwargs['messages'][1]['content'])['subject_sha256'],
                                                  verdict='insufficient', findings=[], coverage=[], summary='Not sure'))
            return value

        self.enterContext(patch.object(lab.sdk, 'create', side_effect=respond))
        lab.start()
        lab.run_critic()
        status = review.status(lab.tid, lab.rid)
        self.assertEqual(status['verdict'], 'insufficient')
        lead = status['review_leads'][lab.directory.name]
        self.assertEqual(lead['retry_findings'], [issue])
        self.assertNotIn('review_findings', lead)
        path = lab.directory / 'checkpoint.json'
        saved = runtime._read(path)
        del saved['route_identity']
        runtime.atomic_json(path, saved)
        damaged = review.status(lab.tid, lab.rid)
        self.assertNotIn('review_leads', damaged)
        self.assertEqual(damaged['critics'], status['critics'])

    def test_book_finding_survives_insufficient_and_rework(self):
        lab = packing.Packing()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        issue = dict(path='candidate/code.py', reason='Recheck the missing receipt at commit time.')
        original = lab.sdk.create
        def respond(**kwargs):
            value = original(**kwargs)
            message = value.choices[0].message
            if message.content:
                book = json.loads(kwargs['messages'][1]['content'])
                self.assertEqual(book['assessed_pages'][0]['text'].encode(), (lab.root / 'code.py').read_bytes())
                self.assertTrue(kwargs['tools'])
                message.content = json.dumps(dict(json.loads(message.content), verdict='insufficient',
                                                  coverage=[], findings=[], summary='Need another source.'))
            else:
                call = message.tool_calls[0].function
                if call.name == 'review_note':
                    call.arguments = json.dumps(note(findings=[issue])[1])
            return value
        self.enterContext(patch.object(lab.sdk, 'create', side_effect=respond))
        lab.start()
        lab.run_critic()
        rid, tid = lab.rid, lab.tid
        root, record = review._record(tid, rid)
        state = json.loads(review.command(tid, action='status', review_id=rid))
        row, = state['critics']
        self.assertEqual(state['verdict'], 'insufficient')
        self.assertEqual(row['report']['findings'], [])
        self.assertEqual(state['verification_activity']['review_note_count'], 1)
        lead = state['review_leads'][row['unit_id']]
        self.assertEqual(lead['result_sha256'], row['result_sha256'])
        self.assertEqual(lead['review_findings'], [issue])
        self.assertFalse(lead['independently_verified'])
        with patch.object(events, 'emit', side_effect=lambda *a, **k: {'dedup_key': k['dedup_key']}) as emit:
            self.assertEqual(review.tick(), 1)
            self.assertEqual(review.tick(), 0)
            payload = emit.call_args.kwargs['payload']
        fact = work_receipts.review_status(lab.fixture.base, tid, rid)
        self.assertTrue(fact['can_finish_wait'], fact)
        self.assertFalse(fact['can_prove_criterion'])
        self.assertEqual(fact['result_sha'], payload['outcome_sha256'])
        event = work_return._event(dict(fact=fact, publications={}))
        for text in (subagents.invitation([payload]), subagents.invitation([event['payload']]),
                     work_return._supplement_text(dict(bundle='{}', events=[event]))):
            self.assertIn('review_leads', text)
            self.assertIn(rid, text)
            self.assertNotIn(issue['reason'], text)
        decision = review.decide(tid, rid, state['subject_sha256'], 'reject', 'reproduced')
        self.assertEqual(decision['critic_evidence_sha256'], fact['critic_evidence_sha256'])
        self.assertEqual(decision, review.decide(tid, rid, state['subject_sha256'], 'reject', 'reproduced'))
        (lab.root / 'code.py').write_text('answer = 2\n')
        follow = review.prepare(tid, previous_review_id=rid)
        nxt, _ = review._record(tid, follow['id'])
        subject = review.validate_snapshot(nxt, follow['subject_sha256'])
        req = dict(task_id=tid, id='agent-aabbccdd', self_review=dict(subject_sha256=follow['subject_sha256']))
        self.assertIn(issue['reason'], w.system(req, subject, w.CURRENT))
