"""Synthetic boundaries of SQL-era turns: read evidence, do not replay it as speech."""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import dialogue_projection as dialogue
import frame_language as fl
import group_compaction
import interface_language
import keat_live
import notification_text
import tasks
import turns
from core import notices


RAW = '  sample {body} 中文 тест  '


def row(mid, body, own=False, **extra):
    return dict(self=own, line=body, role_line=body, source={'id': f'ev{mid}',
                'source_id': str(mid), 'chat': '-22'}, **extra)


class Projection(unittest.TestCase):
    def test_archive_is_part_of_receipt_not_an_extra_speaker_or_compaction_target(self):
        rows = [row(1, 'question'), row(2, 'answer', True), row(3, RAW)]
        selection = {'rows': rows + [row(4, 'OLD', True, deleted_later=True),
                                     row(5, 'SIDE', other_topic=True),
                                     row(6, 'RECOVERED', archive_residual=True)],
                     'compact_ids': {str(i): f'ev{i}' for i in [1, 2, 3]}}
        frozen = deepcopy(selection)
        for lang in fl.LANGUAGES:
            with fl.use(lang), self.subTest(lang=lang):
                full, active = dialogue.epoch_snapshot(selection)
                self.assertEqual([r[2] for r in active], ['question', 'answer', RAW])
                for token in ('OLD', 'SIDE', 'RECOVERED', '-22', '5'):
                    self.assertIn(token, full)
                history, current = dialogue.epoch_dialogue(selection['rows'])
                self.assertEqual(history, [{'role': 'user', 'content': 'question'},
                                           {'role': 'assistant', 'content': 'answer'}])
                self.assertEqual(current, RAW)
                _, annotated, _ = group_compaction.project(selection, history, current)
                self.assertEqual(annotated, '#3 ' + RAW)
        self.assertEqual(frozen, selection)

    def test_late_join_alias_and_removed_parent_cannot_turn_into_new_speech(self):
        ref = {'offset': 42, 'sha256': 'c' * 64}
        placeholder = dict(archive_occurrence=ref, archive_residual=True,
                           line='placeholder', role_line='placeholder', self=False)
        joined = row(7, 'confirmed')
        selection = dict(rows=[joined, placeholder], late_joins={'42': joined},
                         residuals=[dict(ref, row={'message_id': 7})])
        full, active = dialogue.epoch_snapshot(selection)
        self.assertIn('42', full)
        self.assertIn(ref['sha256'], full)
        self.assertEqual(full.count('confirmed'), 1)
        self.assertEqual(len(active), 1)
        full, active = dialogue.epoch_snapshot({'rows': [row(8, RAW, True)], 'removed_mids': [8]})
        self.assertIn(RAW, full)
        self.assertEqual(active, ())

    def test_trigger_requires_an_unambiguous_live_inbound(self):
        ref = {'offset': 44, 'sha256': 'a' * 64}
        raw = dict(message_id=7, sender_id=8, origin='live', kind='message',
                   outgoing=False, sender_name='Person', text=RAW)
        receipt = dict(ref, row=raw)
        source = dict(rows=[dict(archive_occurrence=ref, archive_view=True, archive_residual=True,
                                 self=False, line='archived', role_line='archived')],
                      residuals=[receipt])
        with patch('group_context.epoch_life_signature', return_value=('7', 'in')):
            selected = dialogue.bind_trigger(source, 7, 8, '7')
            self.assertEqual(selected['archive_trigger'], ref)
            self.assertNotIn('archive_trigger', source)
            self.assertEqual(dialogue.epoch_snapshot(selected)[1][0][2], '#7 Person: ' + RAW)
            for candidates in ([receipt, receipt], [dict(receipt, archive_only=True)],
                               [dict(receipt, row=dict(raw, outgoing=True))],
                               [dict(receipt, row=dict(raw, origin='backfill'))]):
                self.assertNotIn('archive_trigger', dialogue.bind_trigger(
                    dict(source, residuals=candidates), 7, 8, '7'))


class Handoff(unittest.TestCase):
    def test_only_exact_prefix_and_same_scope_can_supply_a_quoted_handoff(self):
        tape = {'chat': '-22', 'complete': True, 'scope': ['-22'], 'boundary': 'b',
                'summary': 's', 'store_cut': ['botapi', 'account', 4], 'rows': [row(1, RAW)]}
        stamp = turns.tape_stamp(tape)
        self.assertTrue(stamp)
        last = dict(kind='chat', chat_id='-22', scope='group', ts=1700000000, note=RAW,
                    tools=['sensitive'], delivery='accepted', tape_stamp=stamp)
        self.assertEqual(turns._clip(last)['tape_stamp'], stamp)
        appended = dict(tape, rows=tape['rows'] + [row(2, 'next')])
        with patch.object(turns, '_load_ring', return_value=[last]), patch.object(turns, 'unclaimed_line', return_value=''):
            self.assertEqual(turns.recent_work_note('-22', 'group', tape=appended)['authored_note'], RAW)
            for bad in ({}, dict(tape, rows=[row(1, 'edited')]), dict(tape, scope=['elsewhere']),
                        dict(tape, store_cut=['botapi', 'other', 4]), dict(tape, complete=False)):
                self.assertIsNone(turns.recent_work_note('-22', 'group', tape=bad))
                for text in (turns.state_line(tape=bad), turns.chat_catchup_line('-22', 1800000000, tape=bad)):
                    self.assertNotIn('sensitive', text)
                    self.assertNotIn(RAW.strip(), text)
                    self.assertIn('accepted', text)
            for audience in (('-22', 'owner'), ('-23', 'group'), (None, 'owner')):
                self.assertNotIn('sensitive', turns.state_line(conversation=audience))
            last.update(chat_id='42', scope='owner')
            self.assertIsNone(turns.recent_work_note('42', 'owner', tape={}))
            self.assertNotIn('sensitive', turns.state_line(conversation=('42', 'owner'), tape={}))
            self.assertNotIn('sensitive', turns.chat_catchup_line('42', 1800000000, tape={}))


class DeferredNotice(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.file = Path(tmp) / 'notices.json'
        self.enterContext(patch.object(notices, 'STATE_FILE', self.file))
        self.enterContext(patch.dict(os.environ, PRAXIS_NOTICES='on'))
        self.enterContext(patch('authored_notes.for_notice', return_value='PRIVATE'))

    @staticmethod
    def show(run, *, owner=True, **kw):
        return notices.block_for_input(run_id=run, run_kind='chat', chat_id='other',
                                       owner_context=owner, **kw)

    def test_skipped_preview_and_redacted_projection_do_not_acknowledge_private_results(self):
        notices.note_node(task_id='task1', unit_id='unit1', status='done', goal='secret')
        callbacks = []
        original = self.file.read_bytes()
        self.assertIn('PRIVATE', self.show('preview', defer_marks=callbacks))
        self.assertEqual(self.file.read_bytes(), original)
        self.assertNotIn('PRIVATE', self.show('public', owner=False))
        self.assertNotIn('shown_detail_at', notices.pending()[0])
        self.assertIn('PRIVATE', self.show('private'))
        self.assertNotIn('preview', notices.pending()[0]['shown_runs'])
        self.assertEqual(self.show('private', mid_turn=True), '')
        again = self.show('other')
        self.assertNotIn('secret', again)
        self.assertNotIn('PRIVATE', again)
        self.assertIn('memory/.state/notices.json', again)
        self.assertNotIn('notices.json', self.show('paired', owner=False))

    def test_selection_reloads_without_resurrecting_cleared_rows_or_losing_newcomers(self):
        def add(chat):
            notices.note_incoming(kind='mention', chat_id=chat, chat_title=chat, who='sender',
                                  message_id=1, gist='text', private=False)
        add('cleared'); add('kept')
        callbacks = []
        self.show('preview', defer_marks=callbacks)
        notices.clear_chat('cleared')
        add('new')
        callbacks[0]()
        rows = {r['chat_id']: r['shown_runs'] for r in notices.pending()}
        self.assertEqual(rows, {'kept': {'preview': 1}, 'new': {}})
        self.file.write_bytes(b'broken')
        with self.assertRaises(ValueError):
            callbacks[0]()
        self.assertEqual(self.file.read_bytes(), b'broken')


class Provenance(unittest.TestCase):
    def test_receipt_and_fallback_preserve_source_not_a_fabricated_request(self):
        forms = []
        for lang in fl.LANGUAGES:
            with fl.use(lang):
                task = dict(kind='message', target='{target}', goal=RAW, created='test-date')
                prompt = tasks.message_reassessment_prompt(task)
                stable = keat_live._scheduled_wake_payload(task, 'now')['content']
                self.assertEqual(stable, tasks.wake_seed(prompt, task))
                for token in ('{target}', 'test-date', RAW, 'unknown', 'send_message'):
                    self.assertIn(token, stable)
                forms.append(stable)
                owner = dict(kind='wake', goal='literal', author='owner')
                self.assertIn('author=owner', tasks.wake_seed('literal', owner))
                self.assertNotIn('author=', tasks.wake_seed('different', owner))
                self.assertNotIn('author=', tasks.wake_seed('literal', None))
        self.assertEqual(len(set(forms)), 4)

    def test_unknown_and_incomplete_checks_are_not_failures_or_confirmed_restarts(self):
        for ui in fl.LANGUAGES:
            with patch.object(interface_language, 'language', return_value=ui):
                outcomes = {}
                for state in ('passed', 'failed', 'skipped', 'incomplete', 'running', 'not_run',
                              'not_started', 'timed_out', 'stale', 'new_status'):
                    item = dict(title=RAW, tests={'status': state, 'summary': 'check\nother'})
                    proposal = notification_text.proposal_card(item)
                    merged = notification_text.self_merged_card(item)
                    self.assertIn(RAW, proposal)
                    self.assertIn(fl.catalog(ui)['notify.proposal.merged'], merged)
                    self.assertNotIn('other', merged)
                    outcomes[state] = merged
                self.assertEqual(len(set(outcomes.values())), len(outcomes))
                self.assertIn(fl.catalog(ui)['notify.tests.unknown'], outcomes['new_status'])


if __name__ == '__main__':
    unittest.main()
