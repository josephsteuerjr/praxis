"""The real proposal entrypoint, against throwaway snapshots only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import _praxis_battery as battery


class Battery(unittest.TestCase):
    def run_snapshot(self, files, jobs=3):
        runner = Path(__file__).resolve().with_name('praxis_test_parallel.py')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'candidate'
            root.mkdir()
            for name, body in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(textwrap.dedent(body), encoding='utf8')
            target = Path(tmp) / 'result.json'
            argv = [sys.executable, '-I', '-B', '-X', 'utf8', str(runner), '--battery']
            if jobs is not None:
                argv.extend(['--jobs', str(jobs)])
            proc = subprocess.run(argv + ['--result-json', str(target)], cwd=root, capture_output=True,
                                  timeout=150, text=True, encoding='utf8', errors='replace')
            log = proc.stdout + proc.stderr
            self.assertTrue(target.stat().st_size, log)
            self.assertEqual(len(target.read_bytes().splitlines()), 1, log)
            row = json.loads(target.read_bytes())
            self.assertEqual(row['schema'], 'praxis-battery.v1')
            expected = ('incomplete' if proc.returncode == 2 or row['collection_errors'] else
                        'failed' if proc.returncode == 1 else 'passed')
            self.assertEqual(battery.verdict(row, proc.returncode), expected, log)
            self.assertEqual(sorted(p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()),
                             sorted(files), log)
            return proc.returncode, row, log

    def test_exact_union_with_real_fixture_parameterization_and_load_tests(self):
        sources = {
            'pytest.ini': '[pytest]\npython_files = spec_*.py\naddopts = -k nonexistent\n',
            'spec_feature.py': 'def test_configured_mask(): pass\n',
            'test_mixed.py': '''
                import unittest, pytest
                class Selected(unittest.TestCase):
                    def test_only_once(self): print('SELECTED-ONCE')
                class Omitted(unittest.TestCase):
                    def test_not_selected(self): self.fail('load_tests ignored')
                def load_tests(loader, suite, pattern):
                    assert pattern == 'test*.py'
                    return loader.loadTestsFromTestCase(Selected)
                @pytest.fixture
                def two(): return 2
                @pytest.mark.parametrize('n', [1, 2])
                def test_function(n, two): assert n <= two
                class TestClass:
                    def test_method(self, tmp_path): assert tmp_path.is_dir()
                    @pytest.mark.skip(reason='example')
                    def test_skip(self): assert False
            ''',
            'test_reexport.py': 'from test_mixed import Selected\n',
            'other_test.py': '''
                import os, sys
                from pathlib import Path
                from test_mixed import Selected
                def test_suffix():
                    os.write(1, b'not-json')
                    import praxis_test, _praxis_battery, _standenv, _netwatch, _sandbox, praxis_test_parallel
                    for m in (praxis_test, _praxis_battery, _standenv, _netwatch, _sandbox, praxis_test_parallel):
                        assert Path(m.__file__).resolve().parent != Path.cwd()
                    assert Path(os.environ['PRAXIS_SERVERD_STATE']).parent == Path(os.environ['PRAXIS_BASE'])
                    assert Path(sys.executable).resolve().parent.parent / 'tree' not in map(Path, sys.path)
            ''',
            'nested/test_plain.py': 'def test_nested(): pass\n',
            'pkg/__init__.py': '',
            'pkg/testchild.py': '''
                import unittest
                class Child(unittest.TestCase):
                    def test_child(self): pass
            ''',
            'praxis_test.py': 'raise RuntimeError("candidate runner imported")\n',
            '_praxis_battery.py': 'raise RuntimeError("candidate harness imported")\n',
        }
        code, row, log = self.run_snapshot(sources)
        self.assertEqual(code, 0, log)
        self.assertEqual(log.count('SELECTED-ONCE'), 1, log)
        self.assertEqual(row['collected'], sorted([
            'unittest:test_mixed.Selected.test_only_once', 'unittest:pkg.testchild.Child.test_child',
            'pytest:test_mixed.py::test_function[1]', 'pytest:test_mixed.py::test_function[2]',
            'pytest:test_mixed.py::TestClass::test_method', 'pytest:test_mixed.py::TestClass::test_skip',
            'pytest:other_test.py::test_suffix', 'pytest:nested/test_plain.py::test_nested',
            'pytest:spec_feature.py::test_configured_mask',
        ]), log)
        self.assertEqual(row['whole_skips'], ['pytest:test_mixed.py::TestClass::test_skip'])
        self.assertEqual(row['executed'], sorted(set(row['collected']) - set(row['skipped'])))
        self.assertEqual(row['summary']['count'], 9)
        self.assertIn('not-json', log)
        self.assertEqual(row['jobs'], 3)

    def test_autouse_fixtures_subtests_and_xpass_are_visible(self):
        code, row, log = self.run_snapshot({
            'test_unit.py': '''
                import pytest, unittest
                @pytest.fixture(autouse=True)
                def ready(request): request.instance.ready = True
                class Case(unittest.TestCase):
                    def test_body(self):
                        self.assertTrue(self.ready)
                        with self.subTest(n=1): self.skipTest('sub')
                        with self.subTest(n=2): self.fail('then fail')
                        with self.subTest(n=3): 1 / 0
                    @unittest.expectedFailure
                    def test_unexpected(self): pass
            ''',
            'test_py.py': '''
                import pytest
                @pytest.fixture
                def unavailable(): pytest.skip('offline')
                def test_omitted(unavailable): pass
                def test_red(): assert False
            ''',
        }, jobs=None)
        self.assertEqual(code, 1, log)
        self.assertEqual(row['jobs'], min(2, battery.available_jobs()))
        self.assertEqual(row['fixture_blocked'], ['pytest:test_py.py::test_omitted'])
        self.assertEqual(row['failures'], ['pytest:test_py.py::test_red',
            'unittest:test_unit.Case.test_body (n=2)', 'unittest:test_unit.Case.test_body (n=3)',
            'unittest:test_unit.Case.test_unexpected'])
        for kind in ('subtest_failures', 'subtest_errors', 'subtest_skips', 'fixture_skips', 'unexpected_successes'):
            self.assertEqual(row['summary'][kind], 1, log)

    def test_lost_worker_and_bad_import_cannot_hide_behind_green_neighbour(self):
        code, row, log = self.run_snapshot({
            'test_good.py': 'def test_green(): pass\n',
            'test_import.py': 'raise ImportError("missing dependency")\n',
            'test_lost.py': 'def test_exit():\n    import os; os._exit(0)\n',
        })
        self.assertEqual(code, 2, log)
        self.assertIn('pytest:test_good.py::test_green', row['executed'])
        self.assertEqual(row['summary']['discovery_errors'], 1, log)
        self.assertTrue(row['problems'])
        self.assertTrue(row['summary']['stopped_early'])


class Protocol(unittest.TestCase):
    def test_empty_skipped_and_tampered_inventories_never_grant_a_pass(self):
        row = dict(battery._empty(), jobs=1)
        self.assertEqual(battery.verdict(row, battery._finish(row)), 'incomplete')
        uid = 'pytest:test_a.py::test_a'
        row.update(collected=[uid], skipped=[uid], whole_skips=[uid])
        row['summary']['whole_case_skip_records'] = 1
        self.assertEqual(battery.verdict(row, battery._finish(row)), 'incomplete')
        row['executed'].append('pytest:test_b.py::test_b')
        row['collected'].extend(row['executed'])
        self.assertEqual(battery.verdict(row, battery._finish(row)), 'passed')
        self.assertEqual(battery.verdict(row, False), 'incomplete')
        self.assertEqual(battery.verdict({**row, 'collected': [uid, uid]}, 0), 'incomplete')
        row['collection_errors'] = ['pytest:test_c.py']
        self.assertEqual(battery.verdict(row, battery._finish(row)), 'incomplete')

    def test_explicit_duplicate_instances_are_not_reexports(self):
        uid = 'unittest:test_a.Real.test_body'
        node = 'pytest:other_test.py::Real::test_body'
        defining = 'pytest:test_a.py::Real::test_body'
        inventories = {
            0: [[[uid, 'test_alias']], ['test_alias'], [], {}],
            1: [[[uid, 'test_a']], ['test_a'], [defining], {defining: ['test_a', uid]}],
            2: [[], [], [node], {node: ['other_test', uid]}],
        }
        problems = []
        self.assertEqual(battery._assign(inventories, problems), {0: set(), 1: {defining}, 2: set()})
        self.assertEqual(problems, [])
        for source in ('', 'test_a'):
            inventories[0][0][0][1] = source
            problems = []
            self.assertFalse(any(battery._assign(inventories, problems).values()))
            self.assertEqual(problems, ['ambiguous unittest id: ' + uid])

    def test_available_jobs_observes_affinity_then_process_then_machine(self):
        with (mock.patch.object(os, 'sched_getaffinity', create=True, return_value={1, 4}) as affinity,
              mock.patch.object(os, 'process_cpu_count', create=True, return_value=3) as process,
              mock.patch.object(os, 'cpu_count', return_value=8) as machine):
            self.assertEqual(battery.available_jobs(), 2)
            affinity.side_effect = OSError('unsupported')
            if os.name == 'nt':
                import psutil
                cpu = self.enterContext(mock.patch.object(psutil.Process, 'cpu_affinity', return_value=[2]))
                self.assertEqual(battery.available_jobs(), 1)
                cpu.side_effect = OSError('unsupported')
            self.assertEqual(battery.available_jobs(), 3)
            process.return_value = None
            self.assertEqual(battery.available_jobs(), 8)
            machine.return_value = None
            self.assertEqual(battery.available_jobs(), 1)

    def test_forged_count_different_worker_exit_and_incomplete_selection(self):
        uid = 'pytest:test.py::test_body'
        row = battery._empty()
        row['collected'].append(uid)
        row['executed'].append(uid)
        battery._finish(row)
        battery._check_worker(row, {uid}, 0)
        with self.assertRaises(ValueError):
            battery._check_worker(row, {uid}, 1)
        with self.assertRaises(ValueError):
            battery._check_worker(row, {uid, 'pytest:other.py::test_body'}, 0)
        row['summary']['count'] = 999
        with self.assertRaises(ValueError):
            battery._check_worker(row, {uid}, 0)
