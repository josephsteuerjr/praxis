"""The group compact guide is a view on one wake, not part of its sources."""
import copy
import json
import os
import unittest
from unittest import mock

import dialogue_projection as dialogue
import frame_language as fl
import frame_epoch
import frame_layout
import group_compaction as guide
import memory_life
import test_frame_hot_scope_0112 as forum


def row(mid, *, own=False, batch=None):
    text = f'  текст {mid} \u00a0'
    line = ('Praxis: ' if own else 'Лиза: ') + text
    return dict(self=own, line=line, role_line=text if own else line, logical_send=batch,
                source={'id': f'e{mid}', 'source_id': str(mid)})


def wake(rows):
    return dict(rows=rows, compact_ids={r['source']['source_id']: r['source']['id'] for r in rows})


def flat(rows):
    return '\n'.join(r['line'] for r in dialogue.epoch_rows(rows))


class Guide(unittest.TestCase):
    def setUp(self):
        self.enterContext(fl.use("ru"))
        self.begin = fl.text("group_guide.begin")
        self.end = fl.text("group_guide.end")
        self.enterContext(mock.patch.multiple(memory_life, GROUP_HOT_LO=250,
                                               GROUP_HOT_HI=400, GROUP_HOT_HARD_HI=500))

    def test_numeric_cut_not_line_count_or_distance_and_no_offer_required(self):
        for total in (10, 399, 400, 437, 499, 500, 860):
            with self.subTest(total=total):
                # IDs have gaps, and JSON round trips may sort keys lexically.
                rows = [row(2 * i + 9) for i in range(total)]
                selection = json.loads(json.dumps(wake(rows), sort_keys=True))
                history, tape, notice = guide.project(selection, [], flat(rows))
                self.assertEqual(history, [])
                self.assertIn('#9 Лиза:', tape)
                self.assertIn(f'#{2 * total + 7} Лиза:', tape)
                if total < 400:
                    self.assertEqual(notice, '')
                    self.assertNotIn(self.begin, tape)
                    self.assertNotIn(self.end, tape)
                    self.assertNotIn('▸', tape)
                    continue
                count = total - 250
                last = 2 * count + 7
                self.assertEqual('КРИТИЧЕСКИЙ ПОРОГ' in notice, total >= 500)
                self.assertEqual(tape.count('▸#'), count)
                self.assertTrue(tape.startswith(self.begin + '\n▸#9 '))
                self.assertIn(f'▸#{last} {rows[count - 1]["line"]}\n{self.end}\n#{last + 2} ', tape)
                self.assertEqual(tape.count(self.end), 1)
                for part in (str(total), '250', '400', '500', 'reply', 'end_turn', '3–5',
                             'настроение', 'открытым', 'Не отправляй', 'предыдущую свёртку',
                             f'свернуть {count} ', f'compact_prepare(from_id=9, to_id={last})',
                             'compact_write(snapshot, text)'):
                    self.assertIn(part, notice)

    def test_legacy_terminal_text_does_not_promise_a_post_reply_action(self):
        rows = [row(i) for i in range(1, 401)]
        _, _, notice = guide.project(wake(rows), [], flat(rows), reply_hand=False)
        self.assertIn('ответ текстом завершает ход', notice)
        self.assertNotIn('end_turn', notice)

    def test_both_boundaries_on_her_own_messages_no_forged_reply_or_source_change(self):
        rows = [row(mid, own=mid in (1, 147, 148, 149, 150)) for mid in range(1, 401)]
        for i in range(2):
            rows[148 + i]['logical_send'] = dict(id='transport', index=i, count=2)
        selection = wake(rows)
        previous, current = dialogue.epoch_dialogue(rows)
        frozen = copy.deepcopy((selection, previous, current))
        history, pending, notice = guide.project(selection, previous, current)
        self.assertEqual((selection, previous, current), frozen)
        self.assertTrue(history[0]['content'].startswith(self.begin + '\n[далее твои сообщения: ▸#1]'))
        self.assertIn('▸#147 ▸#148 ▸#149 ▸#150', history[-2]['content'])
        self.assertTrue(pending.startswith(self.end + '\n#151 '))
        self.assertIn('to_id=150', notice)
        self.assertIn(rows[148]['role_line'] + rows[149]['role_line'], history[-1]['content'])
        for hands in ('on', 'off'):
            with mock.patch.dict(os.environ, PRAXIS_FRAME_TAPE_HANDS=hands):
                def assistant(messages):
                    return [m for m in frame_layout.tape(messages) if m['role'] == 'assistant']
                self.assertEqual(assistant(previous), assistant(history))

    def test_media_receipt_and_late_edit_are_not_rewritten_or_counted_twice(self):
        rows = [row(i, own=i == 20) for i in range(1, 401)]
        edit = dict(row(1), source={'id': 'revision', 'source_id': '1:edit:2'},
                    line='Лиза: новая версия', role_line='Лиза: новая версия')
        state_only = dict(row(2), source=dict(row(2)['source'], state_residual=True),
                          line='похожая запись', role_line='похожая запись')
        selection = wake(rows)
        rows.extend([state_only, edit])
        selection['compact_ids']['1'] = 'revision'
        history, current = dialogue.epoch_dialogue(rows)
        image = dict(type='image', path='test')
        audio = '\n\n[Аудио]: дословный текст'
        media = [dict(type='text', text=current + audio), image]
        previous, pending, notice = guide.project(selection, history, media)
        self.assertTrue(previous[0]['content'].startswith(rows[0]['line'] + '\n\n' + self.begin))
        self.assertIn('▸#2 Лиза:', previous[0]['content'])
        self.assertIn('#400 Лиза:', pending[0]['text'])
        self.assertNotIn('▸#2 похожая', pending[0]['text'])
        self.assertTrue(pending[0]['text'].endswith('▸#1 Лиза: новая версия\n' + self.end + audio))
        self.assertEqual(pending[1], image)
        self.assertEqual(media[0]['text'], current + audio)
        self.assertIn('свернуть 150 ', notice)

    def test_never_mark_by_substring_or_claim_unseen_boundaries(self):
        rows = [row(i, own=i == 30) for i in range(1, 401)]
        selection = wake(rows)
        history, current = dialogue.epoch_dialogue(rows)
        different = current.replace('текст 87', 'другое сообщение')
        previous, pending, notice = guide.project(selection, history, different)
        self.assertEqual((previous, pending), (history, different))
        self.assertIn('границы не отмечены', notice)
        self.assertEqual(guide.project({'rows': rows}, history, current), (history, current, ''))
        # An archive-only placeholder can stand in for a late exact life join
        # in a frozen append prefix, but lacks a visible life event identity.
        rows[0].pop('source')
        _, _, notice = guide.project(selection, history, current)
        self.assertIn('149 из 150', notice)


class DesktopGuide(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.multiple(memory_life, GROUP_HOT_LO=2,
                                               GROUP_HOT_HI=4, GROUP_HOT_HARD_HI=5))
        self.enterContext(mock.patch.dict(os.environ, PRAXIS_FRAME_EPOCH='off'))

    def test_frame_language_only_and_no_actor_prefix_needed_for_own_words(self):
        rows = [row(i, own=i == 8) for i in (1, 8, 17, 19, 22)]
        rows[1]['role_line'] = rows[1]['line'] = '  {numbers} Ελληνικά 中文 \n • русский  '
        selection = wake(rows)
        history, current = dialogue.epoch_dialogue(rows)
        media = [dict(type='text', text=current, marker='keep'), dict(type='image', path='abc')]
        before = copy.deepcopy((selection, history, media))
        by_frame = {}
        for ui in fl.LANGUAGES:
            for frame in fl.LANGUAGES:
                settings = {'lang': ui, 'agent': {'frame_language': frame}}
                with mock.patch.object(fl, 'settings', return_value=settings) as read:
                    actual = guide.project(selection, history, media)
                    read.assert_called_once_with()
                self.assertEqual(actual, by_frame.setdefault(frame, actual))
                prev, pending, notice = actual
                labels = fl.catalog(frame)
                self.assertEqual(prev[0]['content'], labels['group_guide.begin'] + '\n▸#1 '
                                 + rows[0]['line'] + '\n\n' + labels['group_guide.own'].format(numbers='▸#8'))
                self.assertEqual(prev[1], history[1])
                self.assertEqual(prev[1]['content'], rows[1]['line'])
                marked = '▸#17 ' + rows[2]['line'] + '\n' + labels['group_guide.end']
                tail = '\n#19 ' + rows[3]['line'] + '\n#22 ' + rows[4]['line']
                self.assertEqual(pending, [dict(media[0], text=marked + tail), media[1]])
                self.assertTrue(notice.startswith(labels['group_guide.hard']))
                self.assertIn('compact_prepare(from_id=1, to_id=17)', notice)
                self.assertIn('compact_write(snapshot, text)', notice)
        self.assertEqual(len({notice for _, _, notice in by_frame.values()}), 4)
        self.assertEqual((selection, history, media), before)

    def test_unmatched_media_or_service_retains_the_original_unmarked_dialogue(self):
        rows = [row(i, own=i == 3) for i in range(1, 5)]
        selection = wake(rows)
        rows.insert(0, dict(row(50), service=True))
        history, current = dialogue.epoch_dialogue(rows)
        for message in (current, [{'type': 'image', 'path': 'p'}], ['unexpected'], None):
            previous, pending, notice = guide.project(selection, history, message)
            self.assertIs(previous, history)
            self.assertIs(pending, message)
            self.assertIn(fl.text('group_guide.unmarked'), notice)


class WakeScope(forum.Base):
    def test_same_read_scope_current_election_and_detached_wake(self):
        self.forum()
        self.life('old', 42, 'Анна: было')
        self.life('self', 60, 'Praxis: отвечаю', own=True)
        self.life('foreign', 44, 'Анна: соседняя тема', topic=forum.NEIGHBOUR)
        self.life('ghost', 43, 'Анна: фантом')['unprovable'] = True
        first = self.prepare()
        self.snapshot['hot'] = [r for r in self.snapshot['hot'] if r['id'] != 'old']
        self.life('new', '42:edit:2', 'Анна: поправка')
        second = self.prepare()
        self.assertEqual(first['compact_ids'], {'42': 'old', '60': 'self'})
        self.assertEqual(second['compact_ids'], {'42': 'new', '60': 'self'})
        self.assertNotIn('compact_ids', frame_epoch.load(forum.key(forum.TOPIC))['tape'])
        self.assertEqual(second['rows'][:len(first['rows'])], first['rows'])
        with mock.patch.object(memory_life, 'epoch_snapshot', side_effect=AssertionError('new read')):
            for snap, text in [(first, 'было'), (second, 'поправка')]:
                _, body, _ = guide.project(snap, [], flat(snap['rows']))
                self.assertIn(f'#42 Анна: {text}', body)
                self.assertEqual(body.count('#42 '), 1)
                self.assertNotIn('#43 ', body)
                self.assertNotIn('соседняя тема', body)
