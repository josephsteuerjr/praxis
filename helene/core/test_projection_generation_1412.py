from pathlib import Path
import tempfile, sqlite3, unittest
from contextlib import closing
from unittest.mock import patch
import memory_fts as f
class Generation(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.mem=self.root/'memory'
        self.db=self.mem/'.state/recall.sqlite3'
        self.db.parent.mkdir(parents=True)
        self.args=dict(base=self.root,memory_dir=self.mem,db_path=self.db)
    def test_old_index_without_request(self):
        f.rebuild(**self.args)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DELETE FROM meta WHERE key='edition_projection'")
            db.commit()
        self.assertNotIn("edition_projection",f._meta(self.db))
        f.ensure(**self.args)
        self.assertEqual(f._meta(self.db)['edition_projection'],'group.v2-flat.v1')
    def test_new_source_during_build(self):
        f.rebuild(**self.args)
        old=self.db.read_bytes()
        new=self.root/'added.md'
        new.write_text('fixture')
        from types import SimpleNamespace
        addition=SimpleNamespace(kind='doc',path=new,rel='added.md')
        with patch.object(f,'iter_sources',side_effect=[[],[addition]]):
            with self.assertRaises(RuntimeError):f.rebuild(**self.args)
        self.assertEqual(old,self.db.read_bytes())
        self.assertTrue(f.refresh_requested(memory_dir=self.mem))
        self.assertFalse(f.request_refresh(memory_dir=self.mem))
