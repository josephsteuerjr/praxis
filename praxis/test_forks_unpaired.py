"""Private inventory of exact archived edits; no service, activation or replay."""
import hashlib
import json
import sqlite3
import unittest

import forks_archive as archive
import forks_dated as dated
import forks_events as events
import group_context as gc
from bench_forks import _archive
from test_forks_events import GROUP, TOPIC, at


class Inventory(unittest.TestCase):
    def test_receipts_not_keys_or_hot_winners(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        events.init(db)
        archive.init(db)
        other = '-1007'
        events.put(db, TOPIC, at(TOPIC, 1, '11'))  # sibling topic
        events.put(db, GROUP, at(GROUP, 2, '12'))
        db.execute('UPDATE ev SET covered=1 WHERE mid=12')
        events.put(db, other, at(other, 3, '13'))  # different peer, same number
        offsets = {GROUP: 0, other: 0}

        def put(peer, mid, topic, stamp, **changes):
            row = json.loads(_archive(gc, peer, mid, 10, 'не выводить', topic=topic))
            row.pop('life_source')
            row.update(edited_at=gc._iso(stamp), **changes)
            raw = (json.dumps(row, ensure_ascii=False) + '\n').encode()
            start = offsets[peer]
            archive._put(db, peer, start, raw, row, initial=True, historical=True)
            offsets[peer] += len(raw)
            return dict(peer=peer, offset=start, end=offsets[peer], mid=mid, topic=topic,
                        sha256=hashlib.sha256(raw).hexdigest(), edited_at=gc._iso(stamp),
                        reason='no_elected_life', cause='unknown')

        first = put(GROUP, 13, 7, 90)
        put(GROUP, 11, None, 91)
        put(GROUP, 12, None, 92)
        second = put(GROUP, 13, 7, 80)  # physical order, not edit date
        put(GROUP, 14, None, 93, origin='backfill')
        put(GROUP, 15, None, 94, origin='')
        put(GROUP, 16, None, 95, kind='deletion', schema=gc.SCHEMA_DELETION,
            original_known=True, deleted_at=gc._iso(95))
        put(GROUP, 17, None, 96, life_source=dict(source_id='17', direction='in', line='original'))
        # A suspect stamp is still a physical receipt, not an admission grant.
        suspect = put(other, 11, 1, 97, life_source=dict(source_id='11:edit:x', direction='out', line='wrong'))
        expected = [dict(suspect, chat=other), dict(first, chat=GROUP+'__topic__7'),
                    dict(second, chat=GROUP+'__topic__7')]
        db.commit()
        db.execute('PRAGMA query_only=ON')
        before = db.total_changes
        self.assertEqual(dated.review_unpaired(db), expected)
        db.row_factory = sqlite3.Row
        self.assertEqual(dated.review_unpaired(db), expected)
        self.assertEqual(db.total_changes, before)
        self.assertFalse(db.in_transaction)
