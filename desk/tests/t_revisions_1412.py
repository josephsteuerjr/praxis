from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock
import tempfile
from localharness import botapi
from deskd import telegram_revisions as revisions

class Revisions(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree=Path(tmp.name)
        self.life=Mock()
        self.rooms=self.start()
        self.fields=dict(outgoing=False,source_id='44',sender='Test',ts=1784001600.0)

    def start(self):
        rooms=botapi.Rooms(self.tree,self.life,'Test')
        rooms.account='99'
        return rooms

    def test_edit_before_life_crash(self):
        self.rooms.record('12','original',**self.fields)
        self.life.record_message.side_effect=OSError('crash')
        with self.assertRaises(OSError):
            self.rooms.record('12','fresh',edited=True,edit_ts=88,**self.fields)
        self.assertEqual(len(revisions.pending(self.tree,'99')),1)
        self.life.record_message.side_effect=None
        room=self.start()
        room.recover_revisions()
        self.assertEqual(self.life.record_message.call_args.args[1],'fresh')
        self.assertEqual(self.life.record_message.call_args.kwargs['source_id'],'44:edit:1')
        self.assertFalse(revisions.pending(self.tree,'99'))
        n=self.life.record_message.call_count
        room.recover_revisions()
        room.record('12','stale',edited=True,edit_ts=87,**self.fields)
        room.record('12','late',**self.fields)
        self.assertEqual(self.life.record_message.call_count,n)
        self.assertEqual(room.lines('12'),['Test: fresh'])

    def test_delete_early_across_topic(self):
        self.rooms.delete('-123',[44])
        self.rooms.record('-123__topic__12','old',historical=True,**self.fields)
        self.assertFalse(self.rooms.lines('-123__topic__12'))
        self.rooms.account='98'
        self.rooms.record('-123__topic__12','other',**self.fields)
        self.assertEqual(self.rooms.lines('-123__topic__12'),['Test: other'])

    def test_delete_crash(self):
        self.rooms.record('12','original',**self.fields)
        self.life.record_message.side_effect=OSError('crash')
        with self.assertRaises(OSError):self.rooms.delete('12',[44])
        self.life.record_message.side_effect=None
        self.start().recover_revisions()
        self.assertEqual(self.life.record_message.call_args.kwargs['source_id'],'44:delete')
        self.assertFalse(revisions.pending(self.tree,'99'))

    def test_peerless_delete_ambiguous(self):
        for k in ('12','13'):
            self.rooms.record(k,k,**self.fields)
        self.rooms.delete('',[44])
        for k in ('12','13'):
            self.assertEqual(self.rooms.lines(k),['Test: '+k])

    def test_initial_archive_before_memory_recovered_once(self):
        self.life.record_message.side_effect=OSError("interrupted")
        with self.assertLogs(botapi.log,level="ERROR"):
            self.rooms.record("12","initial",**self.fields)
        self.assertEqual(revisions.pending(self.tree,"99"),[("12","44",0)])
        self.assertEqual(self.rooms.lines("12"),["Test: initial"])
        self.assertFalse(revisions.pending(self.tree,"98"))
        self.life.record_message.side_effect=None
        room=self.start()
        room.recover_revisions()
        k=self.life.record_message.call_args.kwargs
        self.assertEqual((k["source_id"],k["telegram_account"],k["dedupe_key"]),
                         ("44","99","botapi:12:44:in:99"))
        self.assertEqual(self.life.record_message.call_args.args,("12","initial"))
        self.assertFalse(revisions.pending(self.tree,"99"))
        room.recover_revisions()
        room.record("12","initial",**self.fields)
        self.assertEqual(self.life.record_message.call_count,2)

    def test_interrupted_first_append_no_fabricated_projection(self):
        from unittest.mock import patch
        with patch.object(botapi,"_append_jsonl",side_effect=OSError("no bytes")):
            with self.assertRaises(OSError):
                self.rooms.record("12","initial",**self.fields)
        self.rooms.recover_revisions()
        self.life.record_message.assert_not_called()
        self.rooms.record("12","initial",**self.fields)
        self.life.record_message.assert_called_once()
        self.assertFalse(revisions.pending(self.tree,"99"))

    def test_delete_supersedes_pending_original(self):
        self.life.record_message.side_effect=OSError("interrupted")
        with self.assertLogs(botapi.log,level="ERROR"):
            self.rooms.record("12","original",**self.fields)
        self.life.record_message.side_effect=None
        self.rooms.delete("12",[44])
        self.assertFalse(revisions.pending(self.tree,"99"))
        self.rooms.recover_revisions()
        self.assertEqual(self.life.record_message.call_args.kwargs["source_id"],"44:delete")
        self.assertFalse(self.rooms.lines("12"))
