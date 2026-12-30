"""Frozen critic: real admission, SDK lowering, journal, replay and CLEAR; no provider."""
import contextlib
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import forge
import forge_review as review
import forge_review_worker
import forge_review_windows as w
import forge_runtime as rt
import forge_wire
import frame_language
import llm
import test_forge_critic_crash as fixture
import test_forge_wave2_server as wave
from test_forge_review_windows import _tools, note, read, question, answer


class CriticSDK:
    """Only requests one initial read; never enumerates the remaining gaps."""
    base_url = fixture.URL

    def __init__(self):
        self.chat = NS(completions=self)
        self.requests = []

    def with_options(self, **kwargs):
        return self

    def create(self, **kw):
        self.requests.append(kw)
        book = json.loads(kw['messages'][1]['content'])
        calls, text = [], None
        if book.get('verdict_due'):
            assert ('tools' in kw) == (book['protocol'] == w.CURRENT)
            # Deliberately overclaim every opaque path too: only the host's
            # replayed text ranges, not the model's coverage, can prove CLEAR.
            coverage = sorted(set(book['reads']).union(book.get('opaque', {})))
            text = json.dumps(dict(subject_sha256=book['subject_sha256'], verdict='clear',
                                   summary='Compared all supplied pages.', findings=[], coverage=coverage))
        else:
            assert kw['tools']
            if book['awaiting_note']:
                actions = [note(memo=f"Assessed batch {len(self.requests)-1}")]
            else:
                gap = book['first_gap']
                actions = [read(gap['path'], gap['offset'], side=gap['side'])]
            for i, (name, args) in enumerate(actions):
                calls.append(NS(id=f'call-{len(self.requests)}-{i}', type='function', index=i,
                                function=NS(name=name, arguments=json.dumps(args))))
        return NS(choices=[NS(message=NS(content=text, tool_calls=calls),
                              finish_reason='tool_calls' if calls else 'stop')], model=kw['model'],
                  usage=NS(prompt_tokens=30, completion_tokens=10))


class Packing(unittest.TestCase):
    def setUp(self):
        self.fixture = wave.ServerWave2()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.tid = self.fixture.root, self.fixture.tid
        stack = self.enterContext(contextlib.ExitStack())
        fixture.setup(self.fixture.base, stack)
        self.policy = dict(fixture.POLICY, method=forge_wire.RELAY_METHOD)
        self.sdk = CriticSDK()
        self.enterContext(patch.object(frame_language, 'settings', return_value={
            'lang': 'zh', 'agent': {'frame_language': 'en'}}))
        self.enterContext(patch.object(llm, '_client_for', return_value=self.sdk))
        # Admit this process as the writer; no supervisor or external service is launched.
        self.enterContext(patch.object(forge, '_spawn_runner', return_value=os.getpid()))
        self.enterContext(patch.dict(os.environ, PRAXIS_REVIEW_BOUND_V1=json.dumps(self.policy)))

    def start(self, **options):
        self.rid = review.prepare(self.tid)['id']
        result = review.start(self.tid, self.rid, model=self.policy['model'], **options)
        self.directory = forge._unit_dir(result['review_task_id'], 'agents', result['units'][0]['id'])
        self.request = self.directory / 'request.json'
        self.assertEqual(rt._read(self.request)['model'], self.policy['model'])

    def run_critic(self):
        code = forge_review_worker.run(self.request)
        self.assertEqual(code, 0, (rt._read(self.directory / 'result.json', {}) or {}).get('error'))
        self.assertEqual({kw['model'] for kw in self.sdk.requests}, {self.policy['model']})
        return rt._read(self.directory / 'checkpoint.json')

    def test_only_new_review_work_revives_lost_parent(self):
        def lose():
            forge._save_task(dict(forge.get(self.tid), status='lost', lost_count=1))
        lose()
        rid = review.prepare(self.tid)['id']
        self.assertEqual(forge.get(self.tid)['status'], 'active')
        lose()
        review.status(self.tid, rid)
        self.assertEqual(forge.get(self.tid)['status'], 'lost')
        review.start(self.tid, rid)
        self.assertEqual(forge.get(self.tid)['status'], 'active')
        lose()
        review.start(self.tid, rid)
        self.assertEqual(forge.get(self.tid)['status'], 'lost')

    def test_one_initial_read_covers_large_manifest_at_physical_sdk(self):
        expected = {}
        for i in range(18):
            name = 'code.py' if i == 0 else f'source-{i}.py'
            text = (f'line {i}: λ😀 "quoted"\n' * 11000)[:183334]
            expected['candidate/' + name] = text
            (self.root / name).write_bytes(text.encode())
        self.assertGreaterEqual(sum(map(len, expected.values())), 3_300_000)
        self.start()
        self.assertEqual(rt._read(self.request)['max_iters'], 32)
        state = self.run_critic()
        self.assertEqual(state['review_book']['protocol'], w.CURRENT)
        self.assertEqual(state['max_iters'], 32)
        self.assertLessEqual(state['iteration'], state['max_iters'])
        self.assertEqual(state['iteration'], len(self.sdk.requests))
        delivered, sizes = {}, []
        for kw in self.sdk.requests:
            self.assertLessEqual(forge_wire._bound(self.policy, kw) + self.policy['reserve'], forge_wire.REVIEW_LIMIT)
            for msg in kw['messages']:
                if msg['role'] != 'tool':
                    continue
                data = json.loads(msg['content'])
                pages = data.get('mandatory_pages', [] if data.get('note_saved') else [data])
                sizes.append(len(pages))
                for page in pages:
                    key = page['side'] + '/' + page['path']
                    self.assertEqual(page['offset'], len(delivered.get(key, '')))
                    delivered[key] = delivered.get(key, '') + page['text']
        self.assertIn(16, sizes)
        self.assertEqual(delivered, expected)
        self.assertEqual(state['review_book']['progress'], dict(assessed=18, remaining=0, opaque=0))
        self.assertEqual(state['review_book']['frame_language'], 'en')
        with frame_language.use('zh'):
            self.assertEqual(review.status(self.tid, self.rid)['verdict'], 'clear')
        # An assessed batch still has to replay from its exact tool payload.
        ref = state['trace'][1]['output_ref']
        rt._payload_path(self.directory, ref['sha256']).write_bytes(b'changed')
        self.assertEqual(review.status(self.tid, self.rid)['verdict'], 'insufficient')

    def test_opaque_first_and_in_pack_never_cover_or_starve_later_text(self):
        opaque = {'a.bin': b'\xff', 'b.bin': b'\x80'}
        for name, data in opaque.items():
            (self.root / name).write_bytes(data)
        text = 'λ' * 17000
        (self.root / 'code.py').write_bytes(text.encode())
        self.start()
        state = self.run_critic()
        self.assertEqual(state['iteration'], 4)
        book = state['review_book']
        self.assertTrue(book['verdict_due'])
        self.assertEqual(book['progress'], dict(assessed=1, remaining=0, opaque=2))
        self.assertEqual(book['opaque'], {'candidate/' + k: w.sha(v) for k, v in opaque.items()})
        self.assertEqual(set(book['reads']), {'candidate/code.py'})
        self.assertEqual(book['reads']['candidate/code.py']['ranges'], [[0, len(text)]])
        pack = json.loads(self.sdk.requests[2]['messages'][-1]['content'])['mandatory_pages']
        self.assertEqual([p['path'] for p in pack], ['b.bin'] + ['code.py'] * 3)
        self.assertEqual(''.join(p.get('text', '') for p in pack), text)
        final = json.loads(self.sdk.requests[3]['messages'][-1]['content'])
        self.assertIn('never clear', final['coverage_gap'])
        result = review.status(self.tid, self.rid)
        self.assertEqual(result['verdict'], 'insufficient')
        self.assertIn('exact source ranges', result['critics'][0]['error'])

    def test_opaque_is_new_progress_only_on_assessment_and_never_a_read(self):
        for i in range(w.NO_PROGRESS + 1):
            (self.root / f'a{i:02}.bin').write_bytes(b'\xff')
        self.start()
        request = rt._read(self.request)
        subject = rt._read(Path(request['root']) / 'subject.json')
        src = w.Source(request['root'], subject, request['self_review']['subject_sha256'])
        data = w.initial(request, subject, self.policy, w.PACKED)
        book, view = data['review_book'], data['messages']

        def send(*calls):
            nonlocal book, view
            book, view, _ = w.transition(subject, book, view, _tools(*calls), src, cap=w.MAX_PAGE)

        send(read('a00.bin'))
        send(note(memo=''))
        self.assertFalse(book.get('opaque'))
        self.assertEqual(book['first_gap']['path'], 'a00.bin')
        send(note(), read('a01.bin'))
        self.assertEqual(set(book['opaque']), {'candidate/a00.bin'})
        self.assertEqual(book['no_progress'], 0)
        for i in range(1, w.NO_PROGRESS + 1):
            self.assertEqual(book['first_gap']['path'], f'a{i:02}.bin')
            send(note())
            self.assertEqual(book['no_progress'], 0)
            self.assertEqual(book['reads'], {})
        self.assertEqual(book['first_gap']['path'], 'code.py')
        send(note())
        self.assertTrue(book['verdict_due'])
        self.assertEqual(set(book['reads']), {'candidate/code.py'})

    def test_small_wire_reduces_pack_and_replays_escaped_unicode(self):
        os.environ['PRAXIS_REVIEW_BOUND_V1'] = json.dumps(dict(self.policy, route_limit=33000))
        (self.root / 'code.py').write_bytes(('λ😀"\\\n\x01' * 9000).encode())
        self.start()
        state = self.run_critic()
        self.assertTrue(any(0 < step['cap'] < w.MAX_PAGE for step in state['review_steps'][1:-2]))
        for kw in self.sdk.requests:
            self.assertLessEqual(forge_wire._bound(self.policy, kw) + self.policy['reserve'], 33000)
        self.assertEqual(review.status(self.tid, self.rid)['verdict'], 'clear')

    def test_edition_adapter_limits_input_and_keeps_the_recorded_language(self):
        os.environ['PRAXIS_REVIEW_BOUND_V1'] = ''
        text = 'α😀' * 25500
        (self.root / 'code.py').write_bytes(text.encode())
        with frame_language.use('fr'):
            self.start()
            state = self.run_critic()
            self.assertEqual(state['review_policy']['method'], forge_wire.EDITION_METHOD)
            self.assertEqual(state['review_book']['frame_language'], 'fr')
            self.assertIn('Examine indépendamment', self.sdk.requests[0]['messages'][0]['content'])
            actual = [t['function']['description'] for t in self.sdk.requests[0]['tools']]
            self.assertEqual(actual, [frame_language.text('forge.review.v5.' + key) for key in ('source', 'note')])
            schema = self.sdk.requests[0]['tools'][1]['function']['parameters']
            self.assertIn('keep_last_pages', schema['required'])
            self.assertEqual(schema['properties']['keep_last_pages']['anyOf'], [
                {'type': 'integer', 'minimum': 0, 'description': frame_language.text('forge.review.v6.keep')},
                {'type': 'null'}])
            self.assertTrue(any(w.MAX_PAGE <= s['cap'] < w.MAX_BATCH for s in state['review_steps'][1:-2]))
            receipt = json.loads(self.sdk.requests[2]['messages'][-1]['content'])
            self.assertEqual(receipt['next'], frame_language.text('forge.review.v3.assess'))
            self.assertEqual(receipt['mandatory_pages'][0]['text'], text[w.MAX_PAGE:2*w.MAX_PAGE])
        with frame_language.use('ru'):
            request = dict(rt._read(self.request), _verified_request_path=str(self.request))
            adapter = forge_review_worker.ReviewAdapter()
            adapter.prepare(llm, request)
            self.assertEqual(adapter.review_initial(request)['system'], state['system'])
            self.assertEqual(review.status(self.tid, self.rid)['verdict'], 'clear')

    def test_legacy_checkpoint_uses_single_page_contract(self):
        (self.root / 'code.py').write_bytes(b'X' * 20000)
        self.start()
        request = dict(rt._read(self.request), _verified_request_path=str(self.request))
        for version in (w.LEGACY, w.PROTOCOL):
            # Prepare selects the protocol; Journal.start separately validates a complete checkpoint.
            rt.atomic_json(self.directory / 'checkpoint.json', {'review_book': {'protocol': version}})
            adapter = forge_review_worker.ReviewAdapter()
            adapter.prepare(llm, request)
            data = adapter.review_initial(request)
            book, view = data['review_book'], data['messages']
            self.assertEqual(book['protocol'], version)
            self.assertNotIn('progress', book)
            self.assertNotIn('mandatory_pages', data['system'])
            src = w.Source(request['root'], adapter.subject, adapter.expected)
            for call in (read('code.py'), note()):
                book, view, cap = w.transition(adapter.subject, book, view, _tools(call), src, fit=lambda _: True)
                self.assertEqual(cap, w.MAX_PAGE)
            self.assertFalse(book['awaiting_note'])
            self.assertEqual(book['first_gap']['offset'], w.MAX_PAGE)
            self.assertNotIn('mandatory_pages', json.loads(view[-1]['content'][0]['content']))

    def test_limit_with_unassessed_pack_cannot_clear(self):
        (self.root / 'code.py').write_bytes(b'x' * 22000)
        self.start(max_iters=2)
        state = self.run_critic()
        book = state['review_book']
        self.assertTrue(book['awaiting_note'])
        self.assertEqual(book['progress'], dict(assessed=0, remaining=1, opaque=0))
        self.assertEqual(book['reads']['candidate/code.py']['ranges'], [[0, 8000]])
        self.assertEqual(state['model_stop_reason'], 'review_iteration_limit')
        interrupted = review.status(self.tid, self.rid)['critics'][0]
        self.assertEqual(interrupted['stop_reason'], 'review_iteration_limit')
        self.assertEqual(interrupted['unverified_notes']['memo'], book['memo'])
        self.assertNotIn('report', interrupted)
        self.assertEqual(review.status(self.tid, self.rid)['verdict'], 'insufficient')

    def test_holes_and_correction_preserve_unassessed_pack(self):
        (self.root / 'code.py').write_bytes(b'abcde' * 7000)
        self.start()
        request = rt._read(self.request)
        subject = rt._read(Path(request['root']) / 'subject.json')
        src = w.Source(request['root'], subject, request['self_review']['subject_sha256'])
        data = w.initial(request, subject, self.policy, w.PACKED)
        book, view = data['review_book'], data['messages']
        def send(*calls):
            nonlocal book, view
            book, view, _ = w.transition(subject, book, view, _tools(*calls), src, fit=lambda _: True)
        send(read('code.py', 4200, 300))
        send(note(questions=[question('check', 'candidate/code.py')]), read('code.py', 21000, 50))
        pages = json.loads(view[2]['content'][0]['content'])['mandatory_pages']
        self.assertEqual([(p['offset'], len(p['text'])) for p in pages],
                         [(0, 4200), (4500, 8000), (12500, 8000), (20500, 500), (21050, 8000), (29050, 5950)])
        original = view[1:3]
        finding = {'path': 'candidate/code.py', 'reason': 'retained across a correction'}
        send(note(memo='', findings=[finding]))
        self.assertEqual(view[1:3], original)
        self.assertEqual(book['reads']['candidate/code.py']['ranges'], [[4200, 4500]])
        send(note(findings=[finding], answers=[answer('check', ('candidate/code.py', 'abcde'))]))
        self.assertTrue(book['verdict_due'])
        self.assertEqual(book['findings'], [finding])
        self.assertEqual(book['answers'][0]['evidence'][0]['start'], 0)
        self.assertEqual(book['reads']['candidate/code.py']['ranges'], [[0, 35000]])
