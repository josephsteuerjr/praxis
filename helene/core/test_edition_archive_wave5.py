"""Archive work that must not repeat, and checks that must always repeat."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import edition_archive
import memory_life as life
import memory_provenance as proof


ROOM = '-123__topic__7'
ACCOUNT = '99'
SCOPE = f'botapi:{ACCOUNT}:-123'


def message(day, number, *, room=ROOM, account=ACCOUNT, native=None, revision=''):
    mid = str(native or number)
    return dict(schema='praxis.life.event.v1', kind='conversation_message', actor='Alice',
                chat_id=room, stream=room, source='botapi', direction='in', text=f'Alice: v{number}',
                source_id=mid + revision, dedupe_key=f'botapi:{room}:{mid}:in:{account}',
                ts=f'2024-01-{day:02d}T00:00:00.000Z', id=f'evt-202401{day:02d}T000000000000Z-{number:08x}',
                salience=1, refs=[], meta=dict(is_dm=False, telegram_account=account))


def mirror(**changes):
    row = dict(source='botapi', source_message_id='10', telegram_account=ACCOUNT,
               sender_name='Alice', outgoing=False, text='v10',
               source_audience=dict(owner_id='11', chat=ROOM, owner=False, is_dm=False))
    return json.dumps(dict(row, **changes)) + '\n'


class ArchiveJoin(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'memory'
        self.events = self.root / 'life/events'
        self.events.mkdir(parents=True)
        self.flat = self.root / 'groups' / f'{ROOM}.jsonl'
        self.flat.parent.mkdir()
        for attr in ('_EVIDENCE_CACHE', '_EVIDENCE_FILE_CACHE', '_CURRENT_PREFIX_CACHE', '_SIGNATURE_CACHE'):
            self.enterContext(patch.object(proof, attr, {}))
        self.enterContext(patch.object(life, 'MEM_DIR', self.root))
        self.enterContext(patch.object(life, 'place_key', side_effect=str))
        self.enterContext(patch.object(life, '_publication_belongs', return_value=lambda p: p == ROOM))
        self.addCleanup(edition_archive._batch.cache_clear)

    def append(self, row, *, day=None):
        path = self.events / ((day or row['ts'][:10]) + '.jsonl')
        with path.open('a', encoding='utf-8') as out:
            out.write(json.dumps(row) + '\n')
        return row['id']

    def scoped(self, evidence, **revisions):
        return life._botapi_ids(ROOM, ACCOUNT, dict({'blocked': set(), 'owner_id': '11'}, **revisions),
                                evidence, lambda room, mid: room == ROOM)

    def test_only_one_peer_rejoined_but_no_rights_cached(self):
        local = self.append(message(1, 10))
        self.append(message(1, 11, account='100', native=10))
        for i in range(20, 120):
            self.append(message(1, i, room=f'-{i}', native=10))
        self.flat.write_text(mirror(), encoding='utf-8')
        index = proof.claim_evidence_index(self.root)
        self.assertEqual(len(index['current_event_ids']), 102)
        with patch.object(proof, 'telegram_message_key', wraps=proof.telegram_message_key) as keys:
            self.assertEqual(self.scoped(index), {local})
            self.assertEqual(keys.call_count, 1)
        # Publication has no shortlist and must make exactly the same decision.
        full = proof.publication_evidence_index(self.root)[0]
        self.assertNotIn('_botapi_by_peer', full)
        self.assertEqual(self.scoped(full), {local})
        self.assertFalse(self.scoped(index, owner_id='12'))
        self.assertFalse(self.scoped(index, blocked={ROOM}))
        self.assertFalse(self.scoped(index, **{'10': (0, 1)}))
        for changed in (mirror(text='v11'), mirror(sender_name='Aline'), mirror(deleted=True),
                        mirror(telegram_account='100'), mirror(outgoing=True), mirror(edited=True)):
            self.flat.write_text(changed, encoding='utf-8')
            self.assertFalse(self.scoped(index))
            self.assertEqual(self.scoped(full), self.scoped(index))
        self.flat.write_text(mirror(), encoding='utf-8')
        sibling = self.flat.with_name('-123__topic__8.jsonl')
        sibling.write_text(mirror(), encoding='utf-8')
        self.assertFalse(self.scoped(index))  # duplicate number in another topic
        sibling.unlink()
        self.assertEqual(self.scoped(index), {local})

    def test_shortlist_cannot_revive_a_revoked_event_or_cross_accounts(self):
        local = self.append(message(1, 10))
        other = self.append(message(1, 11, account='100', native=10))
        self.flat.write_text(mirror(deleted=True), encoding='utf-8')
        revoked = proof.claim_evidence_index(self.root)
        self.assertEqual(revoked['current_event_ids'], {other})
        self.assertEqual(revoked['_botapi_by_peer'][SCOPE], [local])
        self.flat.write_text(mirror(), encoding='utf-8')
        self.assertFalse(self.scoped(revoked))
        current = proof.claim_evidence_index(self.root)
        self.assertEqual(self.scoped(current), {local})
        self.assertFalse(self.scoped(revoked))
        self.append(message(2, 12, native=10, revision=':edit:1'))
        self.flat.write_text(mirror(edited=True, revision=1, text='v12'), encoding='utf-8')
        updated = proof.claim_evidence_index(self.root)
        self.assertEqual(self.scoped(updated, **{'10': (1, 0)}), {message(2, 12)['id']})
        self.assertNotIn(local, updated['current_event_ids'])

    def test_two_active_days_reuse_only_the_proven_prefix(self):
        original = message(1, 1)
        prefix = self.append(original)
        second = message(1, 99)
        second_id = self.append(second)
        self.append(message(2, 2))
        self.append(message(3, 3))
        proof.claim_evidence_index(self.root)
        for i in (4, 6, 8):
            winner = self.append(message(2, i, native=1, revision=f':edit:{i}'))
            self.append(message(3, i+1))
            with patch.object(proof, '_revision_rank', wraps=proof._revision_rank) as rank:
                index = proof.claim_evidence_index(self.root)
                if i > 4:
                    self.assertNotIn(prefix, [call.args[0]['id'] for call in rank.call_args_list])
            self.assertNotIn(prefix, index['current_event_ids'])
            self.assertIn(winner, index['current_event_ids'])
            self.assertEqual(index['current_event_ids'], proof.current_conversation_event_ids(index['events'].values()))
        # A malformed cross-day duplicate can still invalidate a past source.
        self.assertIn(second_id, index['current_event_ids'])
        self.append(second, day='2024-01-02')
        self.append(message(3, 10))
        updated = proof.claim_evidence_index(self.root)
        self.assertEqual(updated['duplicate_events'], {second_id})
        self.assertNotIn(second_id, updated['events'])
        self.assertNotIn(second_id, updated['current_event_ids'])
        self.assertEqual(updated['current_event_ids'], proof.current_conversation_event_ids(updated['events'].values()))

    def test_alternating_two_days_and_one_does_not_oscillate_or_pin_an_old_rewrite(self):
        old = self.append(message(1, 1))
        self.append(message(2, 2))
        self.append(message(3, 3))
        proof.claim_evidence_index(self.root)
        for i, days in enumerate([(2, 3), (3,), (2, 3), (3,), (1,), (3,), (3,), (3,)]):
            for day in days:
                self.append(message(day, 100 + i*10 + day))
            with patch.object(proof, '_revision_rank', wraps=proof._revision_rank) as rank:
                index = proof.claim_evidence_index(self.root)
            if i in (1, 2, 3, 7):
                self.assertNotIn(old, [call.args[0]['id'] for call in rank.call_args_list])
            if i == 4:
                self.assertIn(old, [call.args[0]['id'] for call in rank.call_args_list])
            self.assertEqual(index['current_event_ids'], proof.current_conversation_event_ids(index['events'].values()))
