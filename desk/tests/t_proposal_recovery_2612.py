"""Recovery is a separately prepared tree, never a checkout over a user edit."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from localharness import proposal_recovery as recovery, runner_startup


class Preparation(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.config, self.code, self.tree, self.dest = (root / name for name in ('agent.json','code','profile','copy'))
        self.config.write_text(json.dumps({'tree':'profile','code':'code'}), encoding='utf8')
        self.tree.mkdir()
        self.code.mkdir()
        self.enterContext(patch.dict(os.environ, {'HELENE_CONFIG':str(self.config)}))
        self.source = self.code/'agent.py'
        self.source.write_text('VALUE = 10\n', encoding='utf8')
        self.git('init','-q')
        self.git('add','agent.py')
        self.git('commit','-qm','start')
        self.start = self.git('rev-parse','HEAD')

    def git(self, *args):
        return recovery._git(self.code, '-c','user.name=fixture','-c','user.email=f@local', *args)

    def phase(self, name):
        runner_startup.phase(self.tree, name)

    def exit(self, code):
        return recovery.record_exit(self.tree, self.config, os.getpid(), code)

    def test_failed_import_can_prepare_but_not_switch_or_erase_changes(self):
        self.phase('code')
        self.phase('ready')
        self.source.write_text('raise ImportError()\n', encoding='utf8')
        self.git('commit','-qam','break')
        self.phase('code')
        child = subprocess.run([sys.executable,'-I','-B',str(self.source)], capture_output=True, timeout=10)
        self.assertIn(b'ImportError', child.stderr)
        self.assertIsNone(self.exit(42))
        self.assertIsNone(self.exit(4))
        event = self.exit(child.returncode)
        self.assertEqual(event['previous_ready'], self.start)
        neighbor = self.tree.parent/'other'
        neighbor.mkdir()
        with self.assertRaises(ValueError):
            recovery.prepare(neighbor, self.config, self.start, self.dest)
        self.source.write_text('local edits\n', encoding='utf8')
        report = recovery.prepare(self.tree, self.config, self.start, self.dest)
        self.assertFalse(report['profile_changed'])
        self.assertEqual((self.dest/'agent.py').read_text(), 'VALUE = 10\n')
        self.assertEqual(self.source.read_text(), 'local edits\n')
        self.assertEqual(list(neighbor.iterdir()), [])
        self.assertEqual(json.loads(self.config.read_text())['code'], 'code')

    def test_first_failure_does_not_invent_a_previous_head(self):
        self.phase('code')
        self.assertEqual(self.exit(1)['state'], 'no_previous_revision')
        with self.assertRaises(ValueError):
            recovery.prepare(self.tree, self.config, self.start, self.dest)
        self.assertFalse(self.dest.exists())
