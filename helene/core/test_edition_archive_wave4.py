"""The decoder reuses bytes, not permission to present an event in a new frame."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import edition_archive as archive


def mirror(mid=10, **extra):
    row = dict(source='botapi', telegram_account='99', source_message_id=str(mid),
               text='café 水', sender_name='Alice', outgoing=False)
    return json.dumps(dict(row, **extra), ensure_ascii=False).encode() + b'\n'


def event(peer='-123', *, dm=False, account='99', text='Alice: café 水'):
    return dict(kind='conversation_message', chat_id=peer, source='botapi', source_id='10',
                dedupe_key=f'botapi:{peer}:10:in:{account}', direction='in', text=text,
                meta=dict(is_dm=dm, telegram_account=account))


class MirrorDecoder(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / 'groups').mkdir()
        self.path = self.root / 'groups/-123__topic__7.jsonl'
        archive._batch.cache_clear()
        self.addCleanup(archive._batch.cache_clear)

    def verified(self, **events):
        return archive.verified_ids(self.root, events, frozenset(events))

    def test_warm_lines_recheck_policy_author_and_peers(self):
        self.path.write_bytes(mirror())
        self.assertEqual(self.verified(group=event()), {'group'})
        with patch.object(archive, '_decode', side_effect=AssertionError('decoded twice')):
            self.assertEqual(self.verified(group=event(), dm=event(dm=True), wrong=event(text='other'),
                                           private=event(dm=True, text='café 水')), {'group', 'private'})
            # Identical raw lines in a different peer must be joined to that peer.
            self.path.rename(self.path.with_name('-456.jsonl'))
            self.assertEqual(self.verified(a=event(text='other'), b=event('-456', text='other')), {'a'})
        self.assertGreaterEqual(archive._batch.cache_info().hits, 2)

    def test_replacement_same_size_same_mtime_and_malformed_tail(self):
        self.path.write_bytes(mirror())
        self.assertEqual(self.verified(ok=event()), {'ok'})
        stamp = self.path.stat()
        self.path.write_bytes(mirror(sender_name='Aline'))
        os.utime(self.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.verified(stale=event(), edited=event(text='Aline: café 水')), {'edited'})
        for damaged in (b'{', b'[]\n', b'\xff\n', mirror(deleted=True)):
            self.path.write_bytes(mirror() + damaged)
            self.assertEqual(self.verified(bad=event(), other=event('-456')), {'other'})
        self.path.write_bytes(mirror())
        self.assertEqual(self.verified(ok=event()), {'ok'})
        with patch.object(Path, 'open', side_effect=OSError('read failed')):
            self.assertFalse(self.verified(stale=event()))

    def test_only_new_tail_decoded_and_bad_sibling_revokes_whole_peer(self):
        self.path.write_bytes(b''.join(mirror(i, metadata='x' * 120) for i in range(1500)))
        self.assertEqual(self.verified(ok=event()), {'ok'})
        with self.path.open('ab') as out:
            out.write(mirror(1501))
        before = archive._batch.cache_info()
        self.assertEqual(self.verified(ok=event()), {'ok'})
        after = archive._batch.cache_info()
        self.assertGreater(after.hits, before.hits)
        self.assertEqual(after.misses - before.misses, 1)
        sibling = self.path.with_name('-123__topic__9.jsonl')
        sibling.write_bytes(mirror(deleted=True, telegram_account='100'))
        self.assertEqual(self.verified(ok=event(), other=event(account='100')), {'ok'})
        sibling.write_bytes(b'broken')
        self.assertFalse(self.verified(ok=event()))

    def test_huge_row_bypasses_cache_without_losing_later_evidence(self):
        self.path.write_bytes(mirror(11, text='x' * 140000) + mirror(10, deleted=True))
        self.assertFalse(self.verified(stale=event()))
        self.assertEqual(archive._batch.cache_info().currsize, 1)
        self.path.write_bytes(b'\r\n' + mirror(text='A\u2028B').rstrip() + b'\r' + mirror(11))
        self.assertEqual(self.verified(ok=event(text='Alice: A\u2028B')), {'ok'})
