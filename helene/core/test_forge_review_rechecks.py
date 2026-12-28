"""Offline frozen-review windows: evidence navigation, bounded progress and exact replay."""
import json
import unittest

import forge_review_chain as chain
import forge_review_windows as w
import forge_runtime as runtime
import frame_language
import test_forge_review_windows as fixture
from test_forge_review_windows import _final, _tools, answer, note, question, read


def find(path, literal, offset=0, limit=8000):
    tool, args = read(path, offset, limit)
    return tool, dict(args, find=literal)


class Rechecks(unittest.TestCase):
    def setUp(self):
        self.enterContext(frame_language.use("en"))
        self.f = fixture.Windows()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def drive(self, turns, *, protocol=w.PACKED, limit=736):
        f = self.f
        worker = fixture._Worker(f.llm, turns)
        journal = runtime.Journal(f.unit)
        try:
            initial = w.initial(f.request, f.subject, f.p, protocol)
            journal.start(f.request, dict(next_boundary='model_ready', iteration=0, max_iters=limit,
                tools=w.tools_for(protocol), adapter_id='forge_review_worker.ReviewAdapter',
                route_identity=worker.route, call_options={'max_tokens': f.p['reserve']},
                trace=[], pending={}, reply='', model='', stopped_himself=False, **initial))
            w.run(journal, f.unit / 'request.json', f.request, worker, f.subject)
            state = journal.state
            if state['stopped_himself']:
                self.result = fixture._publish(journal, f.request)
            chain.replay(f.unit, f.subject, f.request, state)
            return state
        finally:
            journal.close()

    def test_three_file_question_survives_iteration_43_and_closes_with_one_batch(self):
        f = self.f
        # 23 files, 399 pages incl. one initial read, 25 automatic batches.
        files = {'agent.py': 'λ' * 590000 + 'dispatch_cursor()',
                 'run_manager.py': ' ' * 146000 + 'archive_cursor()' + ' ' * 2100,
                 'work_desk.py': 'hot_cursor()' + ' ' * 17000,
                 'z.py': 'x' * (284 * w.MAX_PAGE)}
        files.update({f'f{i}': '#' for i in range(19)})
        f.freeze(files)
        a, r, d = 'candidate/agent.py', 'candidate/run_manager.py', 'candidate/work_desk.py'
        q = 'Do hot, archive and dispatch agree?'
        turns = [_tools(read('agent.py')), *[_tools(note()) for _ in range(25)],
                 _tools(note(questions=[question(q, a, r, d)]))]
        for calls in ([(read('agent.py', i * 8000),) for i in range(4)] + [
                (read('run_manager.py', 130000, 12000),), (read('work_desk.py', 0, 17000),),
                (read('work_desk.py', 0, 5500), read('run_manager.py', 132000, 32000),
                 read('agent.py', 510000, 35000)), (read('run_manager.py', 140000, 11000),)]):
            turns.extend((_tools(*calls), _tools(note(memo='Checking dispatch'))))
        self.assertEqual(len(turns), 43)
        turns.extend((_tools(find('agent.py', 'dispatch_cursor'), find('work_desk.py', 'hot_cursor'),
                             find('run_manager.py', 'archive_cursor')),
                      _tools(note(answers=[answer(q, (a, 'dispatch_cursor()'), (r, 'archive_cursor()'),
                                                  (d, 'hot_cursor()'))])), _final(f.report)))
        state = self.drive(turns)
        before = json.loads(runtime.read_payload_full(f.unit, state['review_steps'][43]['input']))
        pending = json.loads(before['messages'][0]['content'])
        self.assertEqual(pending['no_progress'], 0)
        self.assertEqual(pending['recheck_ranges'][r], [[130000, 148000]])
        self.assertEqual(pending['missing_for_first_question'], [a, r, d])
        book = state['review_book']
        self.assertTrue(book['verdict_due'])
        self.assertFalse(book['questions'])
        self.assertEqual(book['answers'][0]['evidence'][0]['start'], 590000)
        self.assertEqual(f.judge(*self.result)['verdict'], 'clear')
        book['recheck_ranges'][a] = []
        with self.assertRaisesRegex(ValueError, 'checkpoint differs'):
            chain.replay(f.unit, f.subject, f.request, state)

    def test_overlaps_relabelling_misses_and_unrelated_reads_still_stop(self):
        self.f.freeze({'a': 'abcdef', 'b': 'other'})
        q = question('What is in a?', 'candidate/a')
        turns = [_tools(read('a'), read('b')), _tools(note(questions=[q]), read('a')),
                 _tools(note(), read('a', 1, 2))]
        for i in range(w.NO_PROGRESS):
            turns.append(_tools(note(memo=f'reword {i}', questions=[question(str(i), 'candidate/a')]),
                                read('b'), read('a', 1, 2), find('a', 'miss')))
        state = self.drive(turns)
        self.assertEqual(state['model_stop_reason'], 'review_no_progress')
        self.assertEqual(state['review_book']['recheck_ranges'], {'candidate/a': [[0, 6]]})
        self.assertEqual(state['review_book']['no_progress'], w.NO_PROGRESS)
        self.assertFalse(state['stopped_himself'])

    def test_recheck_ranges_cannot_supply_old_quotes_or_clear_an_open_issue(self):
        q, a, b = 'agree?', 'candidate/a', 'candidate/b'
        state = self.drive([_tools(read('a'), read('b')),
                            _tools(note(questions=[question(q, a, b)]), read('a')),
                            _tools(note(), read('b')),
                            _tools(note(answers=[answer(q, (a, 'x'), (b, 'λ'))])),
                            _final(self.f.report)])
        book = state['review_book']
        self.assertIn('protocol_error', book)
        self.assertEqual(book['recheck_ranges'], {a: [[0, 1]]})
        self.assertEqual(book['missing_for_first_question'], [a])
        self.assertEqual(self.f.judge(*self.result)['verdict'], 'insufficient')

    def test_can_end_with_an_explicit_gap_while_the_question_is_still_open(self):
        q = question('Dispatch?', 'candidate/a')
        report = dict(self.f.report, verdict='insufficient', summary='Dispatch not observable in a')
        state = self.drive([_tools(read('a'), read('b')), _tools(note(questions=[q])), _final(report)])
        self.assertEqual(state['review_book']['questions'], [q])
        self.assertEqual(state['model_stop_reason'], 'end_turn')
        row = self.f.judge(*self.result)
        self.assertEqual(row['verdict'], 'insufficient')
        self.assertEqual(row['report'], report)

    def test_hints_distinguish_an_incomplete_batch_from_a_possible_answer(self):
        q = question('Compare?', 'candidate/a', 'candidate/b')
        state = self.drive([_tools(read('a'), read('b')), _tools(note(questions=[q]), read('a')),
                            _tools(note(), read('a'), read('b')),
                            _final(dict(self.f.report, verdict='insufficient'))])
        def guidance(index):
            request = json.loads(runtime.read_payload_full(self.f.unit, state['review_steps'][index]['input']))
            return json.loads(request['messages'][2]['content'][0]['content'])['next']
        self.assertIn('missing paths', guidance(2))
        self.assertIn('answer now', guidance(3))

    def test_productive_rechecks_do_not_raise_the_iteration_limit(self):
        state = self.drive([_tools(read('a'), read('b')),
                            _tools(note(questions=[question('why?', 'candidate/a')]), read('a')),
                            _tools(note())], limit=3)
        self.assertEqual(state['review_book']['no_progress'], 0)
        self.assertEqual(state['model_stop_reason'], 'review_iteration_limit')
        self.assertFalse(state['stopped_himself'])

    def test_navigation_returns_only_actual_unicode_slices_and_stays_in_scope(self):
        text = '😀λ[a]β[a]'
        self.f.freeze({'a': text})
        src = w.Source(self.f.root, self.f.subject, self.f.expected)
        def page(needle, pos=0, size=4, path='a'):
            return src.page(find(path, needle, pos)[1], size, protocol=w.PACKED)
        first = page('[a]')
        self.assertEqual((first['match_offset'], first['next_match_offset']), (2, 6))
        self.assertEqual(first['text'], text[2:6])
        second = page('[a]', first['next_match_offset'], 1)
        self.assertEqual((second['text'], second['next_offset'], second['next_match_offset']), ('[', 7, None))
        self.assertNotIn('text', page('.*'))
        with self.assertRaisesRegex(ValueError, 'not in the frozen subject'):
            page('λ', path='outside.py')
        with self.assertRaisesRegex(ValueError, 'nonempty literal'):
            page('')
        (self.f.root / 'candidate/a').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'frozen source changed'):
            page('λ')

    def test_hit_or_miss_never_credits_unseen_source(self):
        self.f.freeze({'a': 'x' * 12000 + 'target', 'b': 'something else'})
        state = self.drive([_tools(find('a', 'target', limit=6), find('b', 'target')),
                            _tools(note()), _final(self.f.report)])
        book = state['review_book']
        self.assertEqual(set(book['reads']), {'candidate/a'})
        self.assertEqual(book['reads']['candidate/a']['ranges'], [[12000, 12006]])
        self.assertTrue(book['awaiting_note'])  # Remaining pages offered, not assessed.
        self.assertEqual(self.f.judge(*self.result)['verdict'], 'insufficient')

    def test_sealing_the_last_batch_can_still_reach_the_independent_verdict(self):
        turns = [_tools(read('a'), read('b')), _tools(note(), read('a'))]
        turns.extend(_tools(note(), read('a')) for _ in range(w.NO_PROGRESS - 1))
        state = self.drive([*turns, _tools(note()), _final(self.f.report)])
        self.assertEqual(w.offered(state['messages']), [])
        self.assertEqual(self.f.judge(*self.result)['verdict'], 'clear')

    def test_nested_excerpts_and_two_batches_of_citations_replay(self):
        f = self.f
        f.freeze({'a': '0123456789', 'b': 'second'})
        q = question('Compare?', 'candidate/a', 'candidate/b')
        turns = [_tools(read('a'), read('b')), _tools(note(questions=[q]), read('a'))]
        turns.extend(_tools(note(), read('a', i, 1)) for i in range(10))
        turns.append(_tools(note(), read('b')))
        reply = answer('Compare?', ('candidate/a', '23'), ('candidate/b', 'second'))
        reply['citations'][0]['offset'] = 2
        state = self.drive([*turns, _tools(note(answers=[reply])), _final(f.report)], protocol=w.CURRENT)
        self.assertEqual(state['review_book']['answers'][0]['evidence'][0]['start'], 2)
        self.assertEqual(f.judge(*self.result)['verdict'], 'clear')

    def test_identical_quotes_bind_independent_offsets_not_each_other(self):
        f = self.f
        f.freeze({'a': 'ab---ab'})
        src = w.Source(f.root, f.subject, f.expected)
        book = {'reads': {'candidate/a': {'ranges': [[0, 7]]}}}
        refs = [dict(path='candidate/a', quote='ab', offset=i) for i in (0, 5)]
        got = w._cited_evidence(book, ['candidate/a'], refs, [], src)
        self.assertEqual([r['start'] for r in got], [0, 5])
        refs[1].pop('offset')
        with self.assertRaisesRegex(ValueError, 'this batch'):
            w._cited_evidence(book, ['candidate/a'], refs, [], src)

    def test_wrong_earlier_offset_does_not_close_a_question(self):
        q = question('Earlier?', 'candidate/a')
        reply = answer('Earlier?', ('candidate/a', 'x'))
        reply['citations'][0]['offset'] = 1
        state = self.drive([_tools(read('a')), _tools(note(questions=[q]), read('b')),
                            _tools(note(answers=[reply])), _final(self.f.report)], protocol=w.CURRENT)
        self.assertEqual(state['review_book']['questions'], [q])
        self.assertEqual(self.f.judge(*self.result)['verdict'], 'insufficient')

    def test_repeat_loop_still_stops_and_keeps_memo(self):
        q = question('Earlier?', 'candidate/a')
        turns = [_tools(read('a'), read('b')), _tools(note(questions=[q]), read('a'))]
        turns.extend(_tools(note(memo='still unresolved'), read('a')) for _ in range(9))
        state = self.drive(turns, protocol=w.CURRENT)
        self.assertEqual(state['model_stop_reason'], 'review_no_progress')
        self.assertEqual(w.stamp(state)['partial_review']['questions'], [q])

    def test_loop_longer_than_stall_threshold_is_still_a_repeat(self):
        self.f.freeze({'a': '0123456789', 'b': 'second'})
        q = question('Compare?', 'candidate/a', 'candidate/b')
        turns = [_tools(read('a'), read('b')), _tools(note(questions=[q]), read('a'))]
        turns.extend(_tools(note(), read('a', i % 9, 1)) for i in range(20))
        state = self.drive(turns, protocol=w.CURRENT)
        self.assertEqual(state['model_stop_reason'], 'review_no_progress')

    def test_old_packed_windows_keep_original_prompt_tools_and_stall_rule(self):
        req = dict(task_id='code-1', id='agent-1', self_review={'subject_sha256': 'a' * 64})
        sub = dict(criteria='trial', scope='selected paths', manifests={})
        previous = w.initial(req, sub, {}, w.PACKED_V3, language="en")
        self.assertEqual(w.sha(w.dump(previous).encode()),
                         '20aecbac99d7ab9ad21cf0841e844a89fc112bbcd98967636ac5869e33f47c93')
        self.assertNotIn('find', w.offered(previous['messages'])[0]['input_schema']['properties'])
        q = question('why?', 'candidate/b')
        turns = [_tools(read('a'), read('b')), _tools(note(questions=[q]), read('b'))]
        turns.extend(_tools(note(), read('b')) for _ in range(w.NO_PROGRESS))
        state = self.drive(turns, protocol=w.PACKED_V3)
        self.assertEqual(state['model_stop_reason'], 'review_no_progress')
        self.assertNotIn('recheck_ranges', state['review_book'])
