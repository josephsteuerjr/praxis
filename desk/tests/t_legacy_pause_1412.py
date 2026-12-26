import unittest, tempfile, time, os, json
from pathlib import Path
from unittest.mock import patch
from deskd import autonomy
import owner_stop
class Migration(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree=Path(tmp.name)
        self.enterContext(patch.object(owner_stop,'_tree',self.tree))
        self.ctl=self.tree/'memory/.control'
        self.ctl.mkdir(parents=True)
        autonomy._write(self.ctl/'desk_inbox/.reader.json',{'pid':os.getpid(),'at':time.time(),'started':'fixture','autonomy':{'protocol':1,'stopped':False}})
    def test_idle_unchanged(self):
        autonomy.preserve_previous_pause(self.tree)
        self.assertFalse(autonomy.is_paused(self.tree))
        self.assertFalse(autonomy.state(self.tree)['previous'])
    def test_pending_owner_pause(self):
        autonomy.request(self.tree,'pause')
        autonomy.preserve_previous_pause(self.tree)
        self.assertTrue(autonomy.state(self.tree)['previous'])
        self.assertTrue(autonomy.is_paused(self.tree))
    def test_legacy_and_late_resume(self):
        owner_stop.change_pause(self.tree,True)
        autonomy.preserve_previous_pause(self.tree)
        self.assertTrue(autonomy.state(self.tree)['previous'])
        with patch.object(owner_stop,'stopped',return_value=False):
            autonomy.request(self.tree,'resume','telegram-owner')
            self.assertFalse(autonomy.consume(self.tree,None,[],'fixture')['done'])
            self.assertTrue(autonomy.is_paused(self.tree))
            autonomy.request(self.tree,'resume','local-upgrade')
            self.assertTrue(autonomy.consume(self.tree,None,[],'fixture')['done'])
        self.assertFalse(autonomy.is_paused(self.tree))
        self.assertTrue((self.ctl/'previous-pause.resolved.json').is_file())
    def test_emergency_unchanged(self):
        owner_stop.change_pause(self.tree,True)
        autonomy.preserve_previous_pause(self.tree)
        with patch.object(owner_stop,'stopped',return_value=True):
            autonomy.request(self.tree,'resume','local-upgrade')
            self.assertFalse(autonomy.consume(self.tree,None,[],'fixture')['done'])
            self.assertTrue(autonomy.is_paused(self.tree))
