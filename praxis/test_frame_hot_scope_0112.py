"""Hot rows of an epoch tape follow the scope of the wake (02.12.2026).

A life read covers every key folded into the place, so the snapshot of a forum
room carries the hot rows of neighbouring topics too, and `prepare_tape` emitted
them all: a topic tape showed as much of other topics as of its own. The archive
occurrences of the same tape were always scoped; now the hot rows are.

Display only: the summary (root recaps included), the raw archive, canonical
events, coverage and the fold graph are untouched. Run with praxis_test.py; no
model, network, live base or child process is used.
"""
from __future__ import annotations
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import frame_epoch as fe
import group_context as gc
import memory_life as ml
import telegram_routes as tr

PEER = '-100700000001'
TOPIC, NEIGHBOUR, THIRD = 4101, 4102, 4103      # real forum topics (id = root message)
HOME_BRANCH, TOPIC_BRANCH = 4201, 4202          # our pseudo-branches: of General, of TOPIC
UNSET = object()
SUMMARY = '## Суть\n\nRoom recap, kept whole: the root compact of every topic.\n'


def key(topic):
    return PEER if topic is None else f'{PEER}__topic__{topic}'


def lines(rows):
    return [row['line'] for row in rows]


class ScopeCheck:
    def assertScope(self, selected, *, policy, shown, unresolved=0, out=(), out_chars=None):
        """`hot_scope`: the current hot layer of the place, by scope, on every pass.

        `shown` — rows the tape shows and whose key proves the place of the wake;
        `unresolved` — rows shown because their key proves nothing; `out` takes the
        rows not shown, its chars are the full line plus its newline, the way
        `capacity.chars` counts a row."""
        self.assertEqual(selected['hot_scope'], dict(
            policy=policy, shown_rows=shown, unresolved_rows=unresolved,
            out_rows=len(out),
            out_chars=sum(len(row['line']) + 1 for row in out)
            if out_chars is None else out_chars))


class Base(ScopeCheck, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.enterContext(mock.patch.dict(os.environ, {
            'PRAXIS_FRAME_EPOCH': '1', 'PRAXIS_FRAME_EPOCH_ROOMS': '*',
            'PRAXIS_FRAME_EPOCH_MAX_CHARS': '0', 'PRAXIS_FRAME_TAPE_HANDS': 'off'}))
        for module, name, value in ((fe, 'STORE', self.base / 'epochs'),
                                    (gc, 'GROUPS_DIR', self.base / 'groups'),
                                    (gc, '_KEY_CACHE', {}),
                                    (tr, 'DIR', self.base / 'routes')):
            self.enterContext(mock.patch.object(module, name, value))
        self.snapshot = dict(boundary='boundary-a', hot=[], events=[],
                             covered_event_ids=[], summary=SUMMARY)
        self.enterContext(mock.patch.object(
            ml, 'epoch_snapshot',
            side_effect=lambda _chat, **_kwargs: copy.deepcopy(self.snapshot)))
        self.addCleanup(fe.reset)

    def forum(self):
        """Telegram answered with the topic list: the room is a proven forum."""
        return tr.observe(PEER, kind='get_forum_topics_ok', message_id=1)

    def life(self, eid, source_id, text, *, topic=TOPIC, own=False, chat=UNSET, **extra):
        """One current life row under `topic`'s own conversation key."""
        chat = key(topic) if chat is UNSET else chat
        event = dict(id=eid, source_id=str(source_id), source='telegram', chat_id=chat,
                     kind='conversation_message', text=text,
                     actor='Praxis' if own else 'Anna', direction='out' if own else 'in',
                     meta={'is_dm': False, 'time_quality': 'observed'})
        row = dict(event, line=text, chat=chat, unprovable=False, **extra)
        self.snapshot['events'].append(event)
        self.snapshot['hot'].append(row)
        return row

    def archive(self, mid, text, *, topic=TOPIC, name='Anna'):
        gc.observe_message(peer_id=PEER, topic_id=topic, message_id=mid, sender_id=2,
                           sender_name=name, reply_to_message_id=None,
                           timestamp='2026-12-02T00:00:00Z', text=text, origin='live')

    def prepare(self, topic=TOPIC, **changes):
        """`prepare_tape` with the scope `read_scope` gives this place."""
        args = dict(peer_id=PEER, topic_id=topic, whole_room=False,
                    members=frozenset({topic}))
        args.update(changes)
        return fe.prepare_tape(key(topic), **args)

    @staticmethod
    def text(selected):
        return '\n'.join(lines(selected['rows']))


class HotScope(Base):
    def test_forum_topic_tape_keeps_its_place_and_leaves_the_neighbour_hot_out(self):
        self.forum()
        here = [self.life('here-1', 501, 'Anna: here first'),
                self.life('here-2', 502, 'Praxis: my answer here', own=True),
                self.life('trigger', 503, 'Anna: the message that woke her')]
        out = [self.life('nb-1', 601, 'Mark: neighbour first', topic=NEIGHBOUR),
               self.life('nb-2', 602, 'Praxis: my words in the neighbour',
                         topic=NEIGHBOUR, own=True),
               self.life('nb-3', 603, 'Mark: neighbour last', topic=NEIGHBOUR),
               self.life('gen-1', 701, 'Lena: words of General', topic=None)]
        selected = self.prepare()
        self.assertEqual(lines(selected['rows']), lines(here))
        self.assertEqual([row['self'] for row in selected['rows']], [False, True, False])
        self.assertScope(selected, policy='place_v1', shown=3, out=out)
        # The scope itself, the summary and the room recap are exactly what they were.
        self.assertEqual(selected['scope'], dict(
            peer_id=PEER, topic_id=TOPIC, whole_room=False, members=[TOPIC], thread_word=None))
        self.assertEqual(selected['summary'].encode('utf-8'), SUMMARY.encode('utf-8'))
        self.assertEqual(fe.load(key(TOPIC))['tape']['summary'].encode('utf-8'),
                         SUMMARY.encode('utf-8'))
        self.assertNotIn('neighbour', json.dumps(fe.load(key(TOPIC))['tape'], ensure_ascii=False))
        # The same snapshot read whole: nothing was lost, only not displayed here.
        room = self.prepare(None, whole_room=True, members=None)
        self.assertEqual(lines(room['rows']), lines(here + out))
        self.assertEqual(room['summary'], selected['summary'])
        self.assertEqual(room['boundary'], selected['boundary'])
        self.assertScope(room, policy='whole_room', shown=7)

    def test_whole_room_keeps_the_root_the_topics_and_the_reply_chains(self):
        # An ordinary room is ONE conversation: the root key, answer chains and the
        # split keys of the old August mechanics all stay in her tape.
        tr.observe(PEER, kind='channel_forum_missing', message_id=1)
        rows = [self.life('root-1', 301, 'Anna: root words', topic=None),
                self.life('chain-1', 302, 'Mark: answer in a chain', topic=9001),
                self.life('chain-2', 303, 'Anna: answer to the answer', topic=9001),
                self.life('old-1', 304, 'Lena: old split key', topic=9002)]
        scope = tr.read_scope(PEER, 9001)
        self.assertTrue(scope.whole_room)
        selected = fe.prepare_tape(key(9001), peer_id=PEER, topic_id=9001,
                                   whole_room=scope.whole_room, members=scope.members,
                                   thread_word=scope.thread_word)
        self.assertEqual(lines(selected['rows']), lines(rows))
        self.assertScope(selected, policy='whole_room', shown=4)
        # An explicit whole-room read of a forum room is not narrowed either.
        self.forum()
        room = self.prepare(None, whole_room=True, members=None)
        self.assertEqual(lines(room['rows']), lines(rows))
        self.assertScope(room, policy='whole_room', shown=4)

    def test_members_keep_the_branches_the_registry_allows(self):
        self.forum()
        here = self.life('here', 501, 'Anna: here')
        allowed = self.life('third', 801, 'Ivan: explicitly allowed branch', topic=THIRD)
        neighbour = self.life('nb', 601, 'Mark: neighbour', topic=NEIGHBOUR)
        explicit = self.prepare(members=[TOPIC, THIRD])
        self.assertEqual(lines(explicit['rows']), lines([here, allowed]))
        self.assertScope(explicit, policy='place_v1', shown=2, out=[neighbour])
        # General of a forum is ONE conversation with its own pseudo-branches; the
        # room's real topics are separate places and are not merged into it.
        tr.observe_branches(PEER, {HOME_BRANCH: None, TOPIC_BRANCH: TOPIC})
        general = self.life('general', 301, 'Anna: words of General', topic=None)
        chain = self.life('chain', 302, 'Mark: chain of General', topic=HOME_BRANCH)
        scope = tr.read_scope(PEER, HOME_BRANCH)
        self.assertEqual((scope.whole_room, scope.members), (False, frozenset({None, HOME_BRANCH})))
        selected = fe.prepare_tape(key(HOME_BRANCH), peer_id=PEER, topic_id=HOME_BRANCH,
                                   whole_room=scope.whole_room, members=scope.members,
                                   thread_word=scope.thread_word)
        self.assertEqual(lines(selected['rows']), lines([general, chain]))
        self.assertScope(selected, policy='place_v1', shown=2, out=[here, allowed, neighbour])
        # A pseudo-branch inside a real topic belongs to that topic.
        inner = self.life('inner', 303, 'Lena: chain inside the topic', topic=TOPIC_BRANCH)
        scope = tr.read_scope(PEER, TOPIC)
        self.assertEqual((scope.whole_room, scope.members), (False, frozenset({TOPIC, TOPIC_BRANCH})))
        selected = fe.prepare_tape(key(TOPIC), peer_id=PEER, topic_id=TOPIC,
                                   whole_room=scope.whole_room, members=scope.members,
                                   thread_word=scope.thread_word)
        self.assertEqual(lines(selected['rows']), lines([here, inner]))
        self.assertScope(selected, policy='place_v1', shown=2,
                         out=[allowed, neighbour, general, chain])

    def test_trigger_thread_root_edits_and_unreadable_keys_are_not_lost(self):
        self.forum()
        kept = [self.life('trigger', 5001, 'Anna: the message that woke her'),
                self.life('edit', '5001:edit:2026-12-02T00:00:30Z',
                          'Anna [edited #5001 at 2026-12-02T00:00:30Z]: the edited trigger'),
                # The root post of the wake's thread was recorded under the room key.
                self.life('root', TOPIC, 'Anna: root post of this thread', topic=None),
                # A place nobody can prove from the key is kept, and named as such.
                self.life('legacy', 5002, 'Anna: written without a key', chat=None),
                self.life('blank', 5003, 'Anna: written with an empty key', chat=''),
                self.life('foreign', 5004, 'Anna: key of another room', chat='-100700000009'),
                self.life('malformed', 5005, 'Anna: malformed key', chat=f'{PEER}__topic__oops'),
                self.life('double-minus', 5006, 'Anna: malformed numeric key',
                          chat=f'{PEER}__topic__--1'),
                self.life('long-numeric', 5007, 'Anna: overlong numeric key',
                          chat=f'{PEER}__topic__' + '9' * 5000),
                self.life('remnant', 5008, 'Praxis: state-only remnant', own=True,
                          state_residual=True)]
        out = [self.life('nb-delete', '6001:delete', 'Telegram [deleted #6001]: message removed',
                         topic=NEIGHBOUR)]
        selected = self.prepare()
        self.assertEqual(lines(selected['rows']), lines(kept))
        self.assertEqual(selected['anchor'], 5001)
        self.assertScope(selected, policy='place_v1', shown=4, unresolved=6, out=out)
        self.assertIsNone(tr.topic_of(f'{PEER}__topic__--1'))
        self.assertIsNone(tr.topic_of(f'{PEER}__topic__' + '9' * 5000))

    def test_life_row_joined_by_an_in_scope_occurrence_is_shown_once(self):
        # The archive occurrence is in scope and joins its life row. Dropping that
        # row by its key would drop the occurrence too: the message would vanish.
        self.forum()
        self.prepare()  # bootstrap: the archive row below is the future tail
        self.archive(5101, 'the archive row proves the place')
        self.life('late', 5101, 'Anna: the archive row proves the place', topic=NEIGHBOUR)
        selected = self.prepare()
        self.assertEqual(lines(selected['rows']), ['Anna: the archive row proves the place'])
        self.assertNotIn('[archive', self.text(selected))
        self.assertScope(selected, policy='place_v1', shown=1)
        self.assertEqual([o['row']['message_id']
                          for o in fe.load(key(TOPIC))['tape']['residuals']], [5101])
        fe.flip(key(TOPIC), 'join survives an epoch change')
        flipped = self.prepare()
        self.assertEqual(lines(flipped['rows']), ['Anna: the archive row proves the place'])
        self.assertScope(flipped, policy='place_v1', shown=1)
        self.snapshot['boundary'] = 'boundary-after-cursor-shift'
        shifted = self.prepare()
        self.assertEqual(lines(shifted['rows']), ['Anna: the archive row proves the place'])
        self.assertScope(shifted, policy='place_v1', shown=1)

    def test_archive_join_survives_same_tape_scope_a_b_a(self):
        self.forum()
        self.prepare()  # bootstrap in scope A
        self.archive(5151, 'only the archive proves this belongs to A', topic=TOPIC)
        row = self.life('late-aba', 5151, 'Anna: only the archive proves this belongs to A',
                        topic=NEIGHBOUR)

        def selected(topic):
            return fe.prepare_tape(key(TOPIC), peer_id=PEER, topic_id=topic,
                                   whole_room=False, members=frozenset({topic}))

        first_a = selected(TOPIC)
        self.assertEqual(lines(first_a['rows']), [row['line']])
        self.assertScope(first_a, policy='place_v1', shown=1)
        b = selected(THIRD)
        self.assertNotIn(row['line'], self.text(b))
        self.assertScope(b, policy='place_v1', shown=0, out=[row])
        second_a = selected(TOPIC)
        self.assertEqual(lines(second_a['rows']).count(row['line']), 1)
        self.assertScope(second_a, policy='place_v1', shown=1)
        third_a = selected(TOPIC)
        self.assertEqual(lines(third_a['rows']), [row['line']])
        self.assertScope(third_a, policy='place_v1', shown=1)

    def test_archive_join_survives_same_tape_whole_room_intermediate(self):
        self.forum()
        self.prepare()
        self.archive(5153, 'whole-room intermediary must preserve proof', topic=TOPIC)
        row = self.life('late-wide', 5153, 'Anna: whole-room intermediary must preserve proof',
                        topic=NEIGHBOUR)
        first_a = self.prepare()
        self.assertEqual(lines(first_a['rows']).count(row['line']), 1)
        wide = fe.prepare_tape(key(TOPIC), peer_id=PEER, topic_id=None,
                               whole_room=True, members=None)
        self.assertEqual(lines(wide['rows']).count(row['line']), 1)
        self.assertScope(wide, policy='whole_room', shown=1)
        second_a = self.prepare()
        self.assertEqual(lines(second_a['rows']).count(row['line']), 1)
        self.assertScope(second_a, policy='place_v1', shown=1)
        self.assertEqual([o['row']['message_id']
                          for o in fe.load(key(TOPIC))['tape']['residuals']], [5153])

    def test_archive_join_survives_separate_topic_tapes(self):
        self.forum()
        self.prepare()
        self.archive(5152, 'separate tapes keep their own proof', topic=TOPIC)
        row = self.life('late-separate', 5152, 'Anna: separate tapes keep their own proof',
                        topic=NEIGHBOUR)
        first_a = self.prepare()
        self.assertEqual(lines(first_a['rows']), [row['line']])
        b = fe.prepare_tape(key(THIRD), peer_id=PEER, topic_id=THIRD,
                            whole_room=False, members=frozenset({THIRD}))
        self.assertNotIn(row['line'], self.text(b))
        self.assertScope(b, policy='place_v1', shown=0, out=[row])
        second_a = self.prepare()
        self.assertEqual(lines(second_a['rows']), [row['line']])
        self.assertScope(second_a, policy='place_v1', shown=1)

    def test_new_archive_occurrences_arrive_and_neighbour_receipts_are_kept(self):
        self.forum()
        self.prepare()  # bootstrap
        self.archive(5201, 'here, its life write failed')
        self.archive(6201, 'elsewhere, its life write failed', topic=NEIGHBOUR, name='Mark')
        with mock.patch.dict(os.environ, {fe.ARCHIVE_GRACE_ENV: '0'}):
            selected = self.prepare()
        self.assertIn('here, its life write failed', self.text(selected))
        self.assertNotIn('elsewhere', self.text(selected))
        # Both receipts are retained (a later scope may still need them); only the
        # in-scope one is rendered.
        residuals = fe.load(key(TOPIC))['tape']['residuals']
        self.assertEqual([o['row']['message_id'] for o in residuals], [5201, 6201])
        rendered = {tuple(r['archive_occurrence'].values()) for r in selected['rows']
                    if r.get('archive_occurrence')}
        self.assertEqual([o['offset'] in {v[0] for v in rendered} for o in residuals],
                         [True, False])
        self.assertIn('elsewhere, its life write failed',
                      gc.archive_path(PEER).read_text(encoding='utf-8'))
        self.assertScope(selected, policy='place_v1', shown=0)

    def test_life_row_of_another_place_stays_out_after_its_receipt_was_retained(self):
        # Its archive occurrence was retained as an out-of-scope receipt and the life
        # write lands later: neither copy is shown, and the row is counted as out.
        self.forum()
        self.prepare()  # bootstrap
        self.archive(6301, 'elsewhere, its life write is pending', topic=NEIGHBOUR, name='Mark')
        with mock.patch.dict(os.environ, {fe.ARCHIVE_GRACE_ENV: '0'}):
            retained = self.prepare()
        self.assertNotIn('elsewhere', self.text(retained))
        row = self.life('late-nb', 6301, 'Mark: elsewhere, its life write is pending',
                        topic=NEIGHBOUR)
        after = self.prepare()
        self.assertEqual(after['rows'], retained['rows'])
        self.assertNotIn('elsewhere', self.text(after))
        self.assertScope(after, policy='place_v1', shown=0, out=[row])

    def test_capacity_falls_by_the_rows_left_out_and_the_canonical_inputs_stay(self):
        self.forum()
        here = [self.life('here-1', 501, 'Anna: ' + 'x' * 300),
                self.life('here-2', 502, 'Anna: ' + 'y' * 200)]
        out = [self.life('nb-1', 601, 'Mark: ' + 'z' * 900, topic=NEIGHBOUR),
               self.life('nb-2', 602, 'Mark: ' + 'w' * 700, topic=NEIGHBOUR),
               self.life('gen-1', 701, 'Lena: ' + 'v' * 500, topic=None)]
        before = copy.deepcopy(self.snapshot)
        room = self.prepare(None, whole_room=True, members=None)
        scoped = self.prepare()
        self.assertEqual(lines(room['rows']), lines(here + out))
        self.assertEqual(lines(scoped['rows']), lines(here))
        self.assertScope(scoped, policy='place_v1', shown=2, out=out)
        self.assertEqual(room['capacity']['chars'] - scoped['capacity']['chars'],
                         scoped['hot_scope']['out_chars'])
        self.assertTrue(scoped['capacity']['within'])
        # Primary events, coverage, the boundary and the summary are the same read.
        self.assertEqual(self.snapshot, before)
        for field in ('summary', 'boundary', 'summary_policy'):
            self.assertEqual(scoped[field], room[field], field)
        stored = fe.load(key(TOPIC))['tape']
        self.assertEqual((stored['summary'], stored['boundary']), (SUMMARY, 'boundary-a'))
        self.assertEqual(fe.load(PEER)['tape']['summary'], SUMMARY)
        # Under a cap between the two sizes the room tape is not servable and the
        # tape of the place is: the same rows, nothing shortened.
        with mock.patch.object(fe, 'max_chars', return_value=scoped['capacity']['chars'] + 10):
            tight_room = self.prepare(None, whole_room=True, members=None)
            tight_scoped = self.prepare()
        self.assertFalse(tight_room['capacity']['within'])
        self.assertTrue(tight_scoped['capacity']['within'])
        with self.assertRaisesRegex(fe.EpochUnavailable, 'no sliding fallback'):
            fe.require_servable(tight_room)
        fe.require_servable(tight_scoped)
        # A later own row of the neighbour is measured by its full line too.
        later = self.life('nb-3', 603, 'Praxis: my words elsewhere', topic=NEIGHBOUR, own=True)
        again = self.prepare()
        self.assertEqual(lines(again['rows']), lines(here))
        self.assertScope(again, policy='place_v1', shown=2, out=out + [later])

    def test_same_tape_flip_and_scope_change_never_revive_the_neighbour_rows(self):
        self.forum()
        here = [self.life('here-1', 501, 'Anna: here first'),
                self.life('here-2', 502, 'Anna: here second')]
        out = [self.life('nb-1', 601, 'Mark: neighbour first', topic=NEIGHBOUR),
               self.life('nb-2', 602, 'Mark: neighbour second', topic=NEIGHBOUR)]
        first = self.prepare()
        again = self.prepare()
        self.assertEqual((again['n'], again['rows']), (first['n'], first['rows']))
        self.assertScope(again, policy='place_v1', shown=2, out=out)
        # Life writes that land after the freeze follow the same rule.
        out.append(self.life('nb-3', 603, 'Mark: neighbour arrived later', topic=NEIGHBOUR))
        here.append(self.life('here-3', 503, 'Anna: here arrived later'))
        third = self.prepare()
        self.assertEqual(third['n'], first['n'])
        self.assertEqual(third['rows'][:len(first['rows'])], first['rows'])
        self.assertEqual(lines(third['rows']), lines(here))
        self.assertScope(third, policy='place_v1', shown=3, out=out)
        self.assertNotIn('neighbour', json.dumps(fe.load(key(TOPIC))['tape'], ensure_ascii=False))
        # A new tape under the same scope (flip) is assembled by the same rule.
        fe.flip(key(TOPIC), 'test')
        flipped = self.prepare()
        self.assertEqual(flipped['n'], third['n'] + 1)
        self.assertEqual(lines(flipped['rows']), lines(here))
        # The scope widens and narrows again: the allowed branch comes and goes,
        # the neighbour never does.
        allowed = self.life('third', 801, 'Ivan: allowed branch', topic=THIRD)
        wide = self.prepare(members=[TOPIC, THIRD])
        self.assertNotEqual(wide['n'], flipped['n'])
        self.assertEqual(lines(wide['rows']), lines(here + [allowed]))
        self.assertScope(wide, policy='place_v1', shown=len(here) + 1, out=out)
        narrow = self.prepare()
        self.assertEqual(lines(narrow['rows']), lines(here))
        self.assertScope(narrow, policy='place_v1', shown=len(here), out=out + [allowed])
        # The stored scope replays into the same tape (deferred epoch repair does).
        replay = fe.prepare_tape(key(TOPIC), **json.loads(json.dumps(narrow['scope'])))
        self.assertEqual((replay['n'], replay['rows']), (narrow['n'], narrow['rows']))

    def test_narrow_scope_on_an_unproven_room_filters_nothing(self):
        # Only Telegram's direct `true` splits a room. A narrow scope asked for a
        # room that is not a proven forum must not cost her the room's own rows.
        rows = [self.life('root-1', 301, 'Anna: root words', topic=None),
                self.life('here', 501, 'Anna: here'),
                self.life('nb', 601, 'Mark: neighbour', topic=NEIGHBOUR)]
        silent = self.prepare()
        self.assertScope(silent, policy='unproven_room', shown=3)
        tr.observe(PEER, kind='channel_forum_missing', message_id=1)
        ordinary = self.prepare()
        self.assertScope(ordinary, policy='unproven_room', shown=3)
        for line in lines(rows):
            self.assertIn(line, self.text(ordinary))
        # An unreadable registry proves nothing either.
        route_file = next((self.base / 'routes').glob('*.route.json'))
        route_file.write_text('{', encoding='utf-8')
        broken = self.prepare()
        self.assertScope(broken, policy='unproven_room', shown=3)
        self.assertEqual(lines(broken['rows']), lines(rows))

    def test_a_tape_frozen_before_the_room_was_proven_is_not_cut_and_grows_clean(self):
        # A tape frozen while the registry was silent keeps the rows it was frozen
        # with: a frozen tape is never cut under her. What arrives later is scoped,
        # and the next tape does not carry the old neighbour rows back.
        here = self.life('here', 501, 'Anna: here')
        out = [self.life('nb-1', 601, 'Mark: neighbour first', topic=NEIGHBOUR),
               self.life('nb-2', 602, 'Mark: neighbour second', topic=NEIGHBOUR)]
        old = self.prepare()
        self.assertScope(old, policy='unproven_room', shown=3)
        self.forum()
        out.append(self.life('nb-3', 603, 'Mark: neighbour after the proof', topic=NEIGHBOUR))
        here2 = self.life('here-2', 502, 'Anna: here after the proof')
        # Rows already frozen into a tape are never taken out of it...
        same = self.prepare()
        self.assertEqual((same['n'], same['scope']), (old['n'], old['scope']))
        self.assertEqual(lines(same['rows']), lines([here, out[0], out[1], here2]))
        self.assertScope(same, policy='place_v1', shown=4, out=[out[2]])
        import frame_layout
        note = ' '.join(map(str, frame_layout._dialogue(dict(
            tape_scope=same['hot_scope'], tape_available=0, tape_delivered=0))))
        self.assertIn('в отборе: 4', note)
        self.assertNotIn('по теме', note)
        # ...and the next tape does not carry them back.
        fe.flip(key(TOPIC), 'test')
        fresh = self.prepare()
        self.assertEqual(fresh['n'], old['n'] + 1)
        self.assertEqual(lines(fresh['rows']), lines([here, here2]))
        self.assertScope(fresh, policy='place_v1', shown=2, out=out)

    def test_role_blocks_are_not_hot_records_in_general(self):
        import agent
        import mtproto_runner as runner
        self.forum()
        for i in range(171):
            self.life(f'n{i}', 2000+i, 'Other: foreign-mark', topic=NEIGHBOUR)
        roles = [own for n in range(23) for own in [False]*(4 if n < 17 else 3)+[True]] + [False]
        for i, own in enumerate(roles):
            self.life(f'h{i}', 100+i, ('Praxis: ' if own else 'Anna: ') + f'mark-{i:03d}!',
                      topic=None, own=own)
        sink = {}
        _, turns = runner._group_context_frozen(PEER, {'context_hot': 1}, epoch_sink=sink)
        history, current = runner._group_dialogue(turns, exact=True)
        self.assertEqual(len(history), 46)
        captured = {}
        with mock.patch.object(agent, '_terminal_tool_loop', side_effect=lambda **kw: captured.update(kw) or 'ok'), \
             mock.patch.object(agent, 'HISTORY_TURNS', 2), fe.bind(PEER, sink['anchor'], tape=sink):
            agent._voice_impl(current, history, 'Anna', extra_evidence='test context',
                              ctx=agent.ChannelContext(chat_id=PEER, room_id=PEER, is_dm=False,
                                                       principal_id=2, owner=False))
        messages = captured['messages']
        zone = messages[-1]['content'].split('<CURRENT_SITUATION>')[1].split('</CURRENT_SITUATION>')[0]
        self.assertNotIn('полный текущий непокрытый', str(messages))
        self.assertNotIn('foreign-mark', str(messages))
        for i in range(110):
            self.assertIn(f'mark-{i:03d}!', str(messages))
        for fact in ('горячих записей Life: 281', 'в отборе: 110', 'вне отбора: 171',
                     'ролевых блоков истории: 46 из 46', 'без среза по числу блоков'):
            self.assertIn(fact, zone)
        self.assertNotIn('весь сохранённый разговор', zone)
        self.assertNotIn('предел выборки 0', zone)

    def test_runner_freezes_only_the_current_topic_through_read_scope(self):
        import mtproto_runner as runner
        self.forum()
        here = [self.life('here-1', 501, 'Anna: here first'),
                self.life('here-2', 502, 'Praxis: my answer here', own=True)]
        out = [self.life('nb-1', 601, 'Mark: neighbour', topic=NEIGHBOUR),
               self.life('gen-1', 701, 'Lena: words of General', topic=None)]
        sink = {}
        text, turns = runner._group_context_frozen(key(TOPIC), {'context_hot': 1}, epoch_sink=sink)
        self.assertEqual(text, '\n'.join(lines(here)))
        self.assertEqual([row[0] for row in turns], [False, True])
        self.assertEqual(sink['hot_scope']['policy'], 'place_v1')
        self.assertEqual(sink['hot_scope']['out_rows'], 2)
        # General of the same room: its own words only, by the same registry.
        text, _turns = runner._group_context_frozen(PEER, {'context_hot': 1})
        self.assertEqual(text, out[1]['line'])


class RealLifeHotScope(ScopeCheck, unittest.TestCase):
    """The real `memory_life` writers: the filter sees the keys the runner leaves."""

    def setUp(self):
        from test_coverage_vs_current import Base as Life
        fixture = Life()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.fixture = fixture
        self.enterContext(mock.patch.dict(os.environ, {
            'PRAXIS_FRAME_EPOCH': '1', 'PRAXIS_FRAME_EPOCH_ROOMS': '*',
            'PRAXIS_FRAME_EPOCH_MAX_CHARS': '0'}))
        for module, name, value in ((fe, 'STORE', fixture.tmp / 'epochs'),
                                    (gc, 'GROUPS_DIR', fixture.tmp / 'groups'),
                                    (gc, '_KEY_CACHE', {})):
            self.enterContext(mock.patch.object(module, name, value))
        self.addCleanup(fe.reset)
        tr.observe(PEER, kind='get_forum_topics_ok', message_id=1)
        # The journal of folds: both topics were folded together with the root, so
        # one life read covers all three keys (as on a long-lived forum room).
        self.assertEqual(ml.bind_place(PEER, [key(TOPIC), key(NEIGHBOUR)]), 2)

    def say(self, chat, mid, text, *, own=False):
        return ml.record_message(
            chat, ('Praxis: ' if own else 'Anna: ') + text, actor='Praxis' if own else 'Anna',
            direction='out' if own else 'in', source_id=str(mid), is_dm=False,
            ts=1_760_000_000 + mid, dedupe_key=f'telegram:{chat}:{mid}:{"out" if own else "in"}')

    def test_real_rows_carry_their_key_and_the_canon_is_untouched(self):
        folded = [self.say(key(NEIGHBOUR), 11, 'neighbour, folded with the root'),
                  self.say(PEER, 12, 'general, folded with the root')]
        self.say(key(TOPIC), 21, 'here first')
        self.say(key(TOPIC), 22, 'my answer here', own=True)
        self.say(key(NEIGHBOUR), 31, 'neighbour words')
        # Her own fold of the root place, the real path: two older events of two
        # keys become one root recap; everything said later stays hot.
        recap = 'Room recap of every topic, kept whole.'
        for _ in folded:
            plan = ml.prepare_authored_fold(PEER, limit=1)
            self.assertTrue(plan['sources'], plan)
            receipt = ml.apply_authored_fold(PEER, plan['selection'], recap)
            self.assertTrue(receipt['ok'], receipt)
        self.assertEqual(ml.place_key(key(TOPIC)), PEER)
        read = ml.epoch_snapshot(key(TOPIC))
        self.assertEqual(sorted(row['chat'] for row in read['hot']),
                         sorted([key(TOPIC), key(TOPIC), key(NEIGHBOUR)]))
        self.assertIn(recap, read['summary'])
        before = ml.epoch_snapshot(key(TOPIC))
        events = {path: path.read_bytes() for path in sorted(ml.EVENTS_DIR.glob('*.jsonl'))}
        selected = fe.prepare_tape(key(TOPIC), peer_id=PEER, topic_id=TOPIC,
                                   whole_room=False, members=frozenset({TOPIC}))
        self.assertEqual(lines(selected['rows']), ['Anna: here first', 'Praxis: my answer here'])
        self.assertScope(selected, policy='place_v1', shown=2,
                         out=[row for row in before['hot'] if row['chat'] == key(NEIGHBOUR)])
        # The root recap is in the topic tape byte for byte, the boundary is the same.
        self.assertIn(recap, selected['summary'])
        self.assertEqual(selected['summary'].encode('utf-8'), before['summary'].encode('utf-8'))
        self.assertEqual(selected['boundary'], before['boundary'])
        room = fe.prepare_tape(key(NEIGHBOUR), peer_id=PEER, whole_room=True)
        self.assertEqual((room['summary'], room['boundary']), (selected['summary'], selected['boundary']))
        self.assertEqual(len(room['rows']), 3)
        # Canonical events and the life read are exactly what they were.
        self.assertEqual({path: path.read_bytes() for path in events}, events)
        self.assertEqual(ml.epoch_snapshot(key(TOPIC)), before)
        self.assertEqual(len(ml.iter_events(chat_id=PEER, kinds={'conversation_message'})), 5)


if __name__ == '__main__':
    unittest.main()
