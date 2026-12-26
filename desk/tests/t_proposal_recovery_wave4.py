"""A real failed import and a requested import of a detached recovery, with no live runner."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from localharness import proposal_recovery as recovery, runner_startup


_APP = Path(recovery.__file__).resolve().parents[1]
_START = '''
import sys
from pathlib import Path
app, code, tree = sys.argv[1:]
sys.path.insert(0, app)
from localharness import runner_startup
runner_startup.phase(tree, 'code', selected_code=code)
sys.path.insert(0, code)
import logsink, agent, memory_life
runner_startup.phase(tree, 'ready', selected_code=code)
'''


class Recovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.config = self.root / 'helene.json'
        self.config.write_text(json.dumps({'tree': 'profile', 'code': 'core'}), encoding='utf8')
        self.code = self.root / 'core'
        self.tree = self.root / 'profile'
        self.state = self.tree / 'memory/.state'
        self.dest = self.root / 'Копия 1'
        self.tree.mkdir()
        self.code.mkdir()
        self.enterContext(patch.dict(os.environ, {'HELENE_CONFIG': str(self.config),
                                                  'PRAXIS_BASE': str(self.tree), 'SAMPLE_TOKEN': 'fixture'}))
        self.git('init', '-q')

    def git(self, *args):
        return recovery._git(self.code, '-c', 'user.name=fixture', '-c', 'user.email=f@local', *args)

    def start(self):
        proc = subprocess.Popen([sys.executable, '-I', '-B', '-c', _START, str(_APP), str(self.code), str(self.tree)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=self.root)
        try:
            _, err = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        return proc.pid, proc.returncode, err

    def break_after_ready(self, agent):
        (self.code / 'logsink.py').write_text('VALUE = 1\n', encoding='utf8')
        (self.code / 'memory_life.py').write_text('from logsink import VALUE\n', encoding='utf8')
        (self.code / 'agent.py').write_text(agent, encoding='utf8')
        self.git('add', '.')
        self.git('commit', '-qm', 'healthy')
        self.good = self.git('rev-parse', 'HEAD')
        _, result, err = self.start()
        self.assertEqual(result, 0, err)
        self.assertEqual(recovery.read(self.state / 'proposal-code-ready.json')['head'], self.good)
        (self.code / 'agent.py').write_text('import absent_wave4_fixture\n', encoding='utf8')
        self.git('commit', '-qam', 'broken import')
        self.bad = self.git('rev-parse', 'HEAD')
        pid, result, err = self.start()
        self.assertNotEqual(result, 0)
        self.assertIn(b'ModuleNotFoundError', err)
        event = recovery.record_exit(self.tree, self.config, pid, result)
        self.assertEqual((event['head'], event['previous_ready']), (self.bad, self.good))

    def cli(self, *args, status=0):
        proc = subprocess.run([sys.executable, '-I', '-B', str(_APP / 'recover_core.py'),
                               '--config', str(self.config), '--tree', str(self.tree), *map(str, args)],
                              capture_output=True, timeout=60, cwd=_APP)
        self.assertEqual(proc.returncode, status, (proc.stdout, proc.stderr))
        return json.loads(proc.stdout)

    def snapshot(self):
        return (self.config.read_bytes(), {p.relative_to(self.tree): p.read_bytes()
                                           for p in self.tree.rglob('*') if p.is_file()})

    def test_opt_in_checks_the_recovered_imports_not_the_broken_or_edited_original(self):
        self.break_after_ready('''
import os, sys
from pathlib import Path
if 'HELENE_CONFIG' not in os.environ:
    assert os.environ['PRAXIS_TEST'] == '1'
    assert sys.flags.isolated and sys.dont_write_bytecode
    assert 'SAMPLE_TOKEN' not in os.environ
    assert Path.cwd() == Path.home() == Path(os.environ['PRAXIS_TEST_BASE']) == Path(os.environ['PRAXIS_BASE'])
    (Path(os.environ['PRAXIS_WORKDIR']) / 'scratch').write_text('synthetic')
    print('not a CLI receipt')
''')
        self.assertEqual(self.cli()['previous_ready'], self.good)
        edit = b'# owner draft\n'
        (self.code / 'agent.py').write_bytes(edit)
        before = self.snapshot()
        result = self.cli('--prepare', self.good, '--destination', self.dest, '--check-imports')
        self.assertEqual(result['state'], 'imports_passed')
        self.assertEqual(result['modules'], ['logsink', 'agent', 'memory_life'])
        self.assertEqual((result['profile_changed'], result['head']), (False, self.good))
        self.assertEqual(recovery._git(self.dest, 'rev-parse', '--abbrev-ref', 'HEAD'), 'HEAD')
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.bad)
        self.assertEqual((self.code / 'agent.py').read_bytes(), edit)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(list(self.root.glob('helene-import-*')))

    def test_default_is_only_checkout_and_unavailable_dependency_is_not_a_pass(self):
        self.break_after_ready('''
import os
if 'HELENE_CONFIG' not in os.environ:
    raise ImportError('private diagnostic, not a CLI receipt')
''')
        before = self.snapshot()
        result = self.cli('--prepare', self.good, '--destination', self.dest)
        self.assertEqual(result['state'], 'prepared')
        self.assertNotIn('modules', result)
        other = self.root / 'second'
        result = self.cli('--prepare', self.good, '--destination', other, '--check-imports', status=1)
        self.assertEqual((result['state'], result['error'], result['module']), ('import_failed', 'ImportError', 'agent'))
        self.assertNotIn('private diagnostic', str(result))
        self.assertEqual(recovery._clean_head(other), self.good)
        self.assertEqual(before, self.snapshot())

    def test_clean_exit_without_import_receipt_and_missing_module_are_not_proof(self):
        (self.code / 'logsink.py').write_text('raise SystemExit(0)\n', encoding='utf8')
        result = recovery._check_imports(self.code)
        self.assertEqual(result, {'state': 'imports_unconfirmed', 'exit': 0})
        (self.code / 'logsink.py').write_text('', encoding='utf8')
        (self.code / 'agent.py').write_text('import sys, types\nsys.modules["memory_life"] = types.ModuleType("fallback")\n', encoding='utf8')
        result = recovery._check_imports(self.code)
        self.assertEqual((result['state'], result['module']), ('import_failed', 'memory_life'))

    def test_wrong_commit_and_superseded_startup_do_not_prepare(self):
        self.break_after_ready('VALUE = 10\n')
        result = self.cli('--prepare', self.bad, '--destination', self.dest, '--check-imports', status=1)
        self.assertEqual(result['reason'], 'no_matching_ready_revision')
        runner_startup.phase(self.tree, 'layout')
        self.assertEqual(self.cli()['state'], 'unavailable')
        with self.assertRaises(ValueError):
            recovery.prepare(self.tree, self.config, self.good, self.dest, check_imports=True)
        self.assertFalse(self.dest.exists())

    def test_an_ignored_import_write_is_not_a_clean_recovery(self):
        (self.code / '.gitignore').write_text('imported.tmp\n', encoding='utf8')
        self.break_after_ready('''
import os
from pathlib import Path
if 'HELENE_CONFIG' not in os.environ:
    Path(__file__).with_name('imported.tmp').write_text('fixture')
''')
        result = self.cli('--prepare', self.good, '--destination', self.dest, '--check-imports', status=1)
        self.assertEqual((result['state'], result['reason']), ('imports_unconfirmed', 'recovery_changed'))
        self.assertTrue((self.dest / 'imported.tmp').exists())
        self.assertFalse((self.code / 'imported.tmp').exists())

    def test_profile_repointed_during_layout_cannot_credit_the_new_path(self):
        selected = self.root / 'previous-core'
        selected.mkdir()
        with self.assertLogs(runner_startup.__name__, level='WARNING'):
            runner_startup.phase(self.tree, 'code', selected_code=selected)
        self.assertIsNone(recovery.record_exit(self.tree, self.config, os.getpid(), 1))
        self.assertFalse((self.state / 'proposal-code-start.json').exists())
        self.assertFalse((self.state / 'proposal-code-ready.json').exists())
