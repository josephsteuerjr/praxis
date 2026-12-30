"""Synthetic transport → speaker and accumulator → first model-input receipt."""
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import agent
import frame_dossiers
import frame_epoch
import frame_layout
import frame_trace
import people
import run_context
from test_frame_trace import ReceiptBase


class PresentDossiers(ReceiptBase):
    MODE = 'strict'

    def setUp(self):
        participant = agent._participant_memory_block
        super().setUp()
        self._patch('_participant_memory_block', participant)
        self._patch('_room_window', lambda room: [])
        self.enterContext(patch.object(people, 'PEOPLE_DIR', self.mem / 'people'))
        self.enterContext(patch.object(frame_epoch, 'STORE', self.mem / 'epochs'))
        self.addCleanup(frame_epoch.reset)
        self.addCleanup(frame_layout.reset)

    def card(self, slug, tg, body=''):
        people.path_for(slug).write_text(
            f'# {slug}\ntelegram_id: {tg}\n\n## Факты\n{body}\n', encoding='utf-8')

    def test_shared_alias_is_ambiguous_even_if_one_file_is_already_selected(self):
        people.path_for('first').write_text('# Alpha\nАлиасы: Сашок, Старший, Старший\n', encoding='utf-8')
        people.path_for('second').write_text('# Bravo\nАлиасы: САШОК, Второй; Младший\n', encoding='utf-8')
        ctx = replace(self.known_group(), origin_text='Сашок')
        for excluded in (set(), {'first'}, {'second'}):
            with self.subTest(excluded=excluded):
                self.assertEqual(agent._mentioned_slugs(ctx, excluded), [])
        ctx = replace(ctx, origin_text='Сашок, Старший, Alpha, Младший')
        self.assertEqual(agent._mentioned_slugs(ctx, set()), ['first', 'second'])
        self.assertEqual(agent._mentioned_slugs(ctx, {'first'}), ['second'])

    def epoch_input(self, history=(), *, archive=False, hands=True, budget=0):
        ctx = self.known_group()
        selected = dict(chat=ctx.chat_id, n=1, boundary='first', scope={}, flip_id=None,
                        summary_policy={}, rows=[dict(line='WITNESS', archive_only=archive)],
                        summary='', complete=True, capacity={'within': True})
        saved = frame_epoch.load(ctx.chat_id) or {}
        frame_epoch._write_atomic(frame_epoch.path_for(ctx.chat_id), json.dumps(dict(saved, tape=selected)))
        receipt = dict(n=1, anchor=1, frozen_at='2026-10-28', chars=6, reason='reused', drift={})
        frozen = ([('BASE', 'json', 'FROZEN')], receipt)
        with patch.dict(os.environ, PRAXIS_FRAME_EPOCH='1', PRAXIS_FRAME_EPOCH_ROOMS='*',
                        PRAXIS_FRAME_HEAD_STABLE='1', PRAXIS_CONTEXT_BUDGET=str(budget),
                        PRAXIS_FRAME_TAPE_HANDS='on' if hands else 'off'), \
                frame_epoch.bind(ctx.chat_id, 1, tape=selected), \
                patch.object(frame_epoch, 'serve', return_value=frozen), frame_trace.capture():
            _, messages = agent._voice_impl('CURRENT', list(history), 'Guest', ctx=ctx,
                                             no_tools=True, refresh_only=True, by_hand=hands)
            frame_trace.assert_honest()
            return messages

    def entries(self):
        saved = frame_epoch.load(self.known_group().chat_id)
        return saved.get('dossier_accumulator', {}).get('entries', [])

    def test_archive_prefix_never_shifts_dossier_into_reply_receipt_pair(self):
        history = [dict(role='user', content='ASK'), dict(role='assistant', content='ANSWER')]
        self.card('bound', 9, 'SNAPSHOT')
        first = self.epoch_input(history)
        self.assertEqual(self.entries()[0]['at'], 3)
        self.assertEqual(first[2]['content'][0]['type'], 'tool_use')
        self.assertEqual(first[3]['content'][0]['type'], 'tool_result')
        self.assertIn('SNAPSHOT', first[4]['content'])
        later = self.epoch_input(history, archive=True)
        self.assertIn('WITNESS', later[1]['content'])
        self.assertEqual(later[2:-1], first[1:-1])
        self.assertIn('CURRENT', later[-1]['content'])
        self.assertEqual(self.epoch_input(history)[1:-1], first[1:-1])

    def test_first_admission_with_archive_is_at_zero_and_keeps_both_prefix_messages(self):
        self.card('bound', 9, 'SNAPSHOT')
        first = self.epoch_input(archive=True)
        self.assertEqual(self.entries()[0]['at'], 0)
        self.assertIn('WITNESS', first[1]['content'])
        self.assertIn('SNAPSHOT', first[2]['content'])
        self.assertEqual(self.epoch_input([dict(role='user', content='NEXT')])[1], first[2])
        self.assertEqual(self.epoch_input(archive=True)[:-1], first[:-1])

    def test_old_offset_inside_new_tool_pair_is_projected_after_receipt_without_rewrite(self):
        history = [dict(role='user', content='ASK'), dict(role='assistant', content='ANSWER')]
        self.card('bound', 9, 'SNAPSHOT')
        first = self.epoch_input(history, hands=False)
        before = self.entries()
        self.assertEqual(before[0]['at'], 2)
        later = self.epoch_input(history)
        self.assertIsInstance(later[3]['content'], list)
        self.assertEqual(later[3]['content'][0]['type'], 'tool_result')
        self.assertEqual(later[4], first[3])
        self.assertEqual(self.entries(), before)

    def test_dropped_dossier_tier_forbids_new_admissions_not_existing_snapshots(self):
        self.card('bound', 9, 'FIRST-CARD')
        dropped = self.epoch_input(budget=1)
        self.assertNotIn('FIRST-CARD', str(dropped))
        self.assertEqual(self.entries(), [])
        self.assertIn('передо мной: bound', dropped[-1]['content'])
        self.assertEqual(str(self.epoch_input()).count('FIRST-CARD'), 1)
        before = self.entries()
        self.card('bound', 9, 'NEW-CARD')
        dropped = self.epoch_input(budget=1)
        self.assertIn('omitted_by_context_budget', dropped[-1]['content'])
        self.assertIn('новые досье', dropped[-1]['content'])
        self.assertNotIn('NEW-CARD', str(dropped))
        self.assertEqual(str(dropped).count('FIRST-CARD'), 1)
        self.assertEqual(self.entries(), before)

    def test_loops_belong_to_cards_not_to_the_current_question(self):
        self.card('neighbour', 101, 'NEIGHBOUR\n\n## Открытые нити\n- [ ] LONG-LOOP ' + 'я' * 250 + ' END')
        self.card('speaker', 9, 'SPEAKER\n\n## Открытые нити\n- [ ] OTHER-LOOP')
        self._patch('_room_window', lambda room: [{'sender_id': 101}, {'sender_id': 9}])
        for turn in range(2):
            messages = self.epoch_input([dict(role='user', content='PAST')] * turn)
            cards = [m['content'] for m in messages if m['content'].startswith(frame_dossiers.OPEN)]
            self.assertEqual(len(cards), 2)
            self.assertIn('LONG-LOOP ' + 'я' * 250 + ' END', ''.join(cards))
            self.assertIn('OTHER-LOOP', ''.join(cards))
            tail = messages[-1]['content']
            self.assertIn('<CURRENT_SITUATION>', tail)
            self.assertIn('CURRENT', tail.split('<current_user_message', 1)[1])
            self.assertNotIn('LONG-LOOP', tail)
            self.assertNotIn('OTHER-LOOP', tail)
        ctx = replace(self.known_group(), origin_text='LONG-LOOP')
        tail = self.run_turn(ctx=ctx, user='LONG-LOOP')['messages'][-1]['content']
        self.assertIn('спрошено: «LONG-LOOP»', tail)
        self.assertIn('LONG-LOOP', tail.split('<current_user_message', 1)[1])

    def test_nonempty_tier_is_not_a_speaker_binding(self):
        ctx = self.known_group()
        self.card('other', 101, 'NEIGHBOUR')
        self._patch('_room_window', lambda room: [{'sender_id': 101}])
        for expected in (False, True, False):
            if expected:
                self.card('bound', 9)
            elif people.path_for('bound').exists():
                self.card('duplicate', 9)
            with patch.object(people, 'slug_for_principal', wraps=people.slug_for_principal) as resolve:
                tail = self.run_turn(ctx=ctx)['messages'][-1]['content']
            self.assertEqual(resolve.call_count, 1)
            self.assertIn('NEIGHBOUR', tail)
            self.assertEqual('досье привязано по tg id' in tail, expected)
            self.assertEqual('передо мной: bound' in tail, expected)
            self.assertEqual('досье по tg id не привязано' in tail, not expected)

    def test_scheduled_target_is_not_a_speaker(self):
        self.card('target', 42)
        frame_layout.begin()
        text = agent._participant_memory_block(None, replace(self.own_run(), scheduled_target_id=42))
        self.assertIn('цель scheduled-намерения: target', text)
        self.assertFalse(frame_layout.snapshot()['dossier'])

    def test_one_dm_origin_with_twelve_old_reply_addresses(self):
        targets = tuple((n, 'same name', '') for n in range(1, 13))
        ctx = replace(self.owner_dm(), origin_message_id=73, reply_targets=targets)
        feed = str(frame_layout._feed(ctx, {})[0])
        self.assertIn('основной повод хода: #73', feed)
        self.assertIn('карта ответов, записей: 12', feed)
        self.assertNotIn('человек', feed)
        self.assertNotIn('повод', str(frame_layout._feed(replace(ctx, origin_message_id=None), {})[0]))
        self.assertIn('#73', str(frame_layout._feed(replace(ctx, reply_targets=()), {})[0]))

    def test_sql_bot_dm_cannot_replay_an_unversioned_turn(self):
        import forks_runtime
        with patch.object(agent.memory_life, 'botapi_archive_guard', object()):
            self.assertIsNone(agent._turn_tape(self.owner_dm()))
            with patch.object(forks_runtime, 'active', return_value=object()):
                self.assertEqual(agent._turn_tape(self.owner_dm()), {})
                self.assertIsNone(agent._turn_tape(replace(self.owner_dm(), chat_id='window')))
                with patch.object(agent.turns, 'recent_work_note', return_value=None) as recent:
                    agent._presence_evidence(self.owner_dm())
                    self.assertEqual(recent.call_args.kwargs['tape'], {})

    def test_mail_keywords_are_not_an_authority_and_sql_never_replays_a_stale_index(self):
        import forks_runtime
        ctx = replace(self.owner_dm(), origin_text='письмо email inbox', mailbox_index_override='MAIL-CANARY')
        with patch.dict(os.environ, PRAXIS_DOSSIER_ALL='off', PRAXIS_FRAME_INDEX_BODY='on'):
            packet = self.run_turn(ctx=ctx)['messages'][-1]['content']
            self.assertNotIn('MAIL-CANARY', packet)
            self.assertIn("mail_read(hash='#index')", packet)
            agent.INDEX_MD.write_text('STALE-INDEX-CANARY', encoding='utf-8')
            with patch.object(forks_runtime, 'active', return_value=object()):
                self.assertNotIn('STALE-INDEX-CANARY', agent._memory_navigation_hint())

    def test_old_restart_request_is_not_a_current_instruction(self):
        self._patch('STATE_DIR', self.tmp)
        path = self.tmp / 'restart_reason.txt'
        path.write_text('2026-01-02 12:45 — OLD-REASON', encoding='utf-8')
        os.utime(path, (1, 1))
        historical = agent._restart_request_history()
        self.assertEqual(historical['record_label'], '2026-01-02 12:45')
        self.assertNotIn('OLD-REASON', str(historical))

    def test_seven_large_cards_count_only_in_their_physical_container(self):
        ctx = self.known_group()
        for i in range(7):
            self.card(f'person{i}', i + 101, f'CANARY-{i} ' + 'я' * 18000)
        present = [{'sender_id': i + 101} for i in range(7)]
        self._patch('_room_window', lambda room: present)
        self._patch('dossier_frame_chars', lambda: 0)
        selected = dict(chat=ctx.chat_id, n=1, boundary='first', scope={}, flip_id=None,
                        summary_policy={}, rows=[{'line': 'x'}], summary='', complete=True,
                        capacity={'within': True})
        frame_epoch._write_atomic(frame_epoch.path_for(ctx.chat_id), json.dumps({'tape': selected}))
        receipt = dict(n=1, anchor=1, frozen_at='2026-10-28', chars=6, reason='reused', drift={})
        frozen = ([('BASE', 'json', 'FROZEN')], receipt)
        response = SimpleNamespace(stop_reason='end_turn', text='ok', blocks=[])
        with patch.dict(os.environ, PRAXIS_FRAME_EPOCH='1', PRAXIS_FRAME_EPOCH_ROOMS='*',
                        PRAXIS_FRAME_HEAD_STABLE='1'), frame_epoch.bind(ctx.chat_id, 1, tape=selected), \
                patch.object(frame_epoch, 'serve', return_value=frozen), \
                patch.object(agent.llm, 'chat', return_value=response) as chat:
            for candidates in (7, 0):
                run = self.durable_run()
                with frame_trace.capture(), run_context.bind_run(run):
                    agent._voice_impl('x', [], 'Guest', ctx=ctx, no_tools=True)
                    frame_trace.assert_honest()
                messages = chat.call_args.kwargs['messages']
                meta = self.model_input_events(run.run_id)[0]['metadata']
                counts = meta['counts']
                self.assertEqual(counts['tiers_included'] + counts['tiers_dropped'], counts['tiers_offered'])
                self.assertEqual(counts['tiers_live'], sum(r['name'] == 'evidence.tier' and r['included']
                                                          for r in meta['sections']))
                self.assertEqual(counts['dossier_candidates'], candidates)
                cards = [m['content'] for m in messages if 'CANARY-' in m['content']]
                self.assertEqual(len(cards), 7)
                self.assertNotIn('CANARY-', messages[-1]['content'])
                self.assertNotIn('CANARY-', json.dumps(meta))
                total = ''.join(cards)
                self.assertGreater(len(total), 126000)
                self.assertEqual(counts['dossier_candidate_chars'], len(total) if candidates else 0)
                self.assertEqual(meta['dossier_accumulator'], dict(messages=7, chars=len(total),
                                                                 bytes=len(total.encode('utf-8'))))
                present.clear()

    def test_quotes_are_not_envelopes_and_repeated_physical_messages_cost_twice(self):
        text = frame_dossiers.OPEN + 'x' + frame_dossiers.CLOSE
        msg = dict(role='user', content=text)
        messages = [msg, dict(msg, content='> ' + text), dict(msg, role='assistant'), msg]
        self.assertEqual(frame_dossiers.accumulator_sizes(messages)['messages'], 2)
