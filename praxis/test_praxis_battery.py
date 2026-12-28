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


@unittest.skipUnless(os.name == 'posix', 'proposal workers use a POSIX reporting fd')
class Battery(unittest.TestCase):
    def run_snapshot(self, files, jobs=3, *, fd=False):
        runner = Path(__file__).resolve().with_name('praxis_test_parallel.py')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'candidate'
            root.mkdir()
            for name, body in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(textwrap.dedent(body), encoding='utf8')
            target = Path(tmp) / 'result.json'
            argv = [sys.executable, '-I', '-B', str(runner), '--battery']
            if jobs is not None:
                argv.extend(['--jobs', str(jobs)])
            with target.open('wb') as stream:
                args = ['--result-fd', str(stream.fileno())] if fd else ['--result-json', str(target)]
                proc = subprocess.run(argv + args, cwd=root, capture_output=True, timeout=40,
                                      pass_fds=(stream.fileno(),) if fd else (),
                                      text=True, encoding='utf8', errors='replace')
            log = proc.stdout + proc.stderr
            self.assertTrue(target.stat().st_size, log)
            self.assertEqual(len(target.read_bytes().splitlines()), 1, log)
            row = json.loads(target.read_bytes())
            self.assertEqual(row['schema'], 'praxis-battery.v1')
            self.assertEqual(sorted(p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()),
                             sorted(files), log)
            return proc.returncode, row, log

    def test_exact_union_with_real_fixture_parameterization_and_load_tests(self):
        sources = {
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
            'other_test.py': 'def test_suffix(): pass\n',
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
        code, row, log = self.run_snapshot(sources, fd=True)
        self.assertEqual(code, 0, log)
        self.assertEqual(log.count('SELECTED-ONCE'), 1, log)
        self.assertEqual(row['collected'], sorted([
            'unittest:test_mixed.Selected.test_only_once', 'unittest:pkg.testchild.Child.test_child',
            'pytest:test_mixed.py::test_function[1]', 'pytest:test_mixed.py::test_function[2]',
            'pytest:test_mixed.py::TestClass::test_method', 'pytest:test_mixed.py::TestClass::test_skip',
            'pytest:other_test.py::test_suffix', 'pytest:nested/test_plain.py::test_nested',
        ]), log)
        self.assertEqual(row['whole_skips'], ['pytest:test_mixed.py::TestClass::test_skip'])
        self.assertEqual(row['executed'], sorted(set(row['collected']) - set(row['skipped'])))
        self.assertEqual(row['summary']['count'], 8)
        code, serial, log = self.run_snapshot(sources, jobs=1)
        self.assertEqual(code, 0, log)
        self.assertEqual(row.pop('jobs'), 3)
        self.assertEqual(serial.pop('jobs'), 1)
        self.assertEqual(row, serial)

    def test_all_available_jobs_by_default_and_explicitly(self):
        files = {f'test_{i}.py': 'def test_ok(): pass\n' for i in range(3)}
        for jobs in (None, 'all'):
            code, row, log = self.run_snapshot(files, jobs=jobs)
            self.assertEqual(code, 0, log)
            self.assertEqual(row['jobs'], min(3, battery.available_jobs()))
            self.assertEqual(row['summary']['count'], 3)

    def test_unittest_reexport_to_pytest_is_owned_once_across_shards(self):
        files = {
            'test_a.py': '''
                import unittest
                class Real(unittest.TestCase):
                    def test_body(self): print('RUN-ONCE')
            ''',
            'other_test.py': 'from test_a import Real\ndef test_other(): pass\n',
        }
        for jobs in (1, 2):
            code, row, log = self.run_snapshot(files, jobs=jobs)
            self.assertEqual(code, 0, log)
            self.assertEqual(log.count('RUN-ONCE'), 1, log)
            self.assertEqual(row['executed'], ['pytest:other_test.py::test_other',
                                               'unittest:test_a.Real.test_body'])

    def test_testcase_fixtures_and_all_subtests_in_every_layout(self):
        case = '''
            import unittest, pytest
            print('CASE-IMPORTED')
            @pytest.mark.usefixtures('ready')
            class Mixed(unittest.TestCase):
                def test_body(self):
                    self.assertTrue(self.ready)
                    with self.subTest(n=1): self.skipTest('skip first')
                    with self.subTest(n=2): self.fail('then fail')
                    with self.subTest(n=3): 1 / 0
                    with self.subTest(n=4): pass
        '''
        fixtures = '''
            import pytest
            @pytest.fixture
            def ready(request):
                request.instance.ready = True
                yield
                print('FIXTURE-CLOSED')
        '''
        for path in ('test_case.py', 'serverd/test_case.py', 'case_test.py'):
            files = {path: case, 'test_ok.py': 'def test_ok(): pass\n',
                     str(Path(path).with_name('conftest.py')): fixtures}
            code, row, log = self.run_snapshot(files, jobs=2)
            uid = 'unittest:' + path[:-3].replace('/', '.') + '.Mixed.test_body'
            self.assertEqual(code, 1, log)
            self.assertFalse(row['problems'], log)
            self.assertEqual(log.count('CASE-IMPORTED'), 1, log)
            self.assertEqual(log.count('FIXTURE-CLOSED'), 1, log)
            self.assertEqual(row['failures'], [uid + ' (n=2)', uid + ' (n=3)'], log)
            self.assertEqual(row['skipped'], [uid + ' (n=1)'])
            for key in ('skips', 'failures', 'errors', 'successes'):
                self.assertEqual(row['summary']['subtest_' + key], 1, log)

    def test_autouse_setup_failure_blocks_root_testcase_even_with_a_passing_neighbour(self):
        code, row, log = self.run_snapshot({
            'test_unit.py': '''
                import pytest, unittest
                @pytest.fixture(autouse=True)
                def broken(): raise RuntimeError('fixture setup failed')
                class Case(unittest.TestCase):
                    def test_body(self): print('BODY-SHOULD-NOT-RUN')
            ''',
            'test_ok.py': 'def test_ok(): pass\n',
        })
        self.assertEqual(code, 1, log)
        self.assertNotIn('BODY-SHOULD-NOT-RUN', log)
        self.assertEqual(row['fixture_blocked'], ['unittest:test_unit.Case.test_body'])
        self.assertEqual(row['summary']['fixture_errors'], 1)
        self.assertEqual(row['summary']['executed_cases'], 1)

    def test_unittest_module_cleanup_runs_once_after_teardown_and_can_fail(self):
        files = {
            'test_mod.py': '''
                import unittest
                events = []
                def cleanup():
                    print('CLEANUP:', *events)
                    raise RuntimeError('broken module cleanup')
                def setUpModule():
                    unittest.addModuleCleanup(cleanup)
                    unittest.addModuleCleanup(events.append, 'last-in')
                def tearDownModule(): events.append('teardown')
                class Case(unittest.TestCase):
                    def test_a(self): events.append('first')
                    def test_b(self): events.append('second')
            ''',
            'test_ok.py': 'def test_ok(): pass\n',
        }
        for jobs in (1, 2):
            code, row, log = self.run_snapshot(files, jobs)
            self.assertEqual(code, 1, log)
            self.assertEqual(log.count('CLEANUP: first second teardown last-in'), 1, log)
            self.assertEqual(row['summary']['fixture_errors'], 1, log)
            self.assertEqual(row['failures'], ['unittest:test_mod.Case.test_b'])
            self.assertEqual(row['summary']['executed_cases'], 3)

    def test_module_cleanup_survives_skipped_setup(self):
        code, row, log = self.run_snapshot({
            'test_mod.py': '''
                import unittest
                def setUpModule():
                    unittest.addModuleCleanup(lambda: 1 / 0)
                    raise unittest.SkipTest('unavailable')
                class Case(unittest.TestCase):
                    def test_one(self): pass
            ''',
            'test_ok.py': 'def test_ok(): pass\n',
        }, jobs=1)
        self.assertEqual(code, 1, log)
        self.assertEqual(row['fixture_blocked'], ['unittest:test_mod.Case.test_one'])
        self.assertEqual(row['summary']['fixture_skips'], 1, log)
        self.assertEqual(row['summary']['fixture_errors'], 1, log)

    def test_exported_testcase_keeps_its_defining_module_setup(self):
        for jobs in (1, 2):
            rc, row, log = self.run_snapshot({
                'helper.py': 'import unittest\ndef setUpModule(): raise RuntimeError("setup failed")\nclass Case(unittest.TestCase):\n def test_ok(self): pass\n',
                'test_export.py': 'from helper import Case\n',
                'test_other.py': 'def test_green(): pass\n'}, jobs=jobs)
            self.assertEqual(rc, 1, log)
            self.assertEqual(row['fixture_blocked'], ['unittest:helper.Case.test_ok'])
            self.assertEqual(row['summary']['fixture_errors'], 1)

    def test_module_owner_is_not_inferred_from_printable_identity_or_package_discovery(self):
        for path, module, method in [('pkg/__init__.py', 'pkg', ''),
                                     ('helper.py', 'helper', ' def id(self): return super().id()\n')]:
            for jobs in (1, 2):
                rc, row, log = self.run_snapshot({
                    path: 'import unittest\ndef setUpModule(): raise RuntimeError("bad")\nclass Case(unittest.TestCase):\n def test_ok(self): pass\n' + method,
                    'test_export.py': f'from {module} import Case\n',
                    'test_other.py': 'def test_green(): pass\n'}, jobs=jobs)
                self.assertEqual(rc, 1, log)
                self.assertEqual(row['fixture_blocked'], [f'unittest:{module}.Case.test_ok'])
        rc, row, log = self.run_snapshot({
            'z_test.py': 'import unittest, pytest\ndef setUpModule(): pass\n@pytest.fixture(autouse=True)\ndef mark(): print("OWNER-SETUP")\nclass Case(unittest.TestCase):\n def test_ok(self): pass\n',
            'test_export.py': 'from z_test import Case\n'}, jobs=2)
        self.assertEqual(rc, 0, log)
        self.assertEqual(log.count('OWNER-SETUP'), 1)

    def test_no_fixture_owner_from_unrelated_matching_id(self):
        for jobs in (1, 2):
            code, row, log = self.run_snapshot({
                'helper.py': '''
                    import unittest
                    def setUpModule(): raise RuntimeError('missing setup')
                    class Bad(unittest.TestCase):
                        def id(self): return 'test_good.Good.test_x'
                        def test_x(self): pass
                ''',
                'bad_test.py': 'from helper import Bad\n',
                'test_good.py': '''
                    import unittest
                    class Good(unittest.TestCase):
                        def test_x(self): pass
                ''',
            }, jobs=jobs)
            self.assertEqual(code, 2, log)
            self.assertIn('unproven module fixture owner: pytest:bad_test.py::Bad::test_x', row['problems'])

    def test_unittest_package_setup_with_pytest_only_export(self):
        for path in ('export_test.py', 'nested/test_export.py'):
            rc, row, log = self.run_snapshot({
                'pkg/__init__.py': 'import unittest\ndef setUpModule(): raise RuntimeError("bad")\nclass Case(unittest.TestCase):\n def test_ok(self): pass\n',
                path: 'from pkg import Case\n', 'test_other.py': 'def test_green(): pass\n'}, jobs=2)
            self.assertNotEqual(rc, 0, log)
            self.assertNotIn('unittest:pkg.Case.test_ok', row['executed'])

    def test_imported_function_keeps_local_setup_and_late_marks(self):
        for path, body in [('z/conftest.py', 'def pytest_runtest_setup(item): raise RuntimeError("local")\n'),
                           ('z/__init__.py', 'def setup_module(): raise RuntimeError("package")\n')]:
            rc, row, log = self.run_snapshot({'helper.py': 'def test_contract(): pass\n',
                'a_test.py':'from helper import test_contract\n', 'z/test_b.py':'from helper import test_contract\n',
                path:body}, jobs=2)
            self.assertEqual(rc, 1, log)
            self.assertIn('pytest:z/test_b.py::test_contract', row['failures'])
        rc, row, log = self.run_snapshot({'helper.py': 'def test_contract(): assert False\n',
            'test_a.py':'from helper import test_contract\ndef test_green(): pass\n',
            'test_b.py':'from helper import test_contract\n',
            'conftest.py':'import pytest\ndef pytest_collection_modifyitems(items):\n for item in items:\n  if item.nodeid.startswith("test_a.py::test_contract"): item.add_marker(pytest.mark.skip(reason="only a"))\n'})
        self.assertEqual(rc, 1, log)
        self.assertIn('pytest:test_b.py::test_contract', row['failures'])

    def test_generated_values_with_the_same_label_are_not_duplicate_imports(self):
        for jobs in (1, 2):
            code, row, log = self.run_snapshot({
                'helper.py': 'import pytest\n@pytest.mark.parametrize("axis", [1])\ndef test_axis(axis, value): assert value\n',
                **{f'{name}_test.py': 'from helper import test_axis\ndef pytest_generate_tests(metafunc):\n'
                   f'    metafunc.parametrize("value", [{value}], ids=["same"])\n'
                   for name, value in [('a', True), ('b', False)]},
            }, jobs=jobs)
            self.assertEqual(code, 1, log)
            self.assertEqual(len(row['executed']), 2)
            self.assertTrue(row['failures'][0].startswith('pytest:b_test.py::test_axis['))

    def test_imported_function_keeps_both_local_fixture_contexts(self):
        source = '''
            import pytest
            from helpers import test_contract
            @pytest.fixture
            def value(): return VALUE
        '''
        files = {
            'helpers.py': 'def test_contract(value): assert value\n',
            'test_a.py': source.replace('VALUE', 'True'),
            'test_b.py': source.replace('VALUE', 'False'),
        }
        for jobs in (1, 2):
            code, row, log = self.run_snapshot(files, jobs)
            self.assertEqual(code, 1, log)
            self.assertEqual(row['executed'], ['pytest:test_a.py::test_contract', 'pytest:test_b.py::test_contract'])
            self.assertEqual(row['failures'], ['pytest:test_b.py::test_contract'])

    def test_load_tests_cannot_silently_bypass_autouse_fixture(self):
        files = {
            'test_mod.py': '''
                import pytest, unittest
                @pytest.fixture(autouse=True)
                def check(): raise RuntimeError('broken fixture')
                class Case(unittest.TestCase):
                    def test_one(self): print('UNGUARDED-BODY')
                def load_tests(loader, tests, pattern): return tests
            ''',
            'test_ok.py': 'def test_ok(): pass\n',
        }
        for jobs in (1, 2):
            code, row, log = self.run_snapshot(files, jobs)
            self.assertEqual(code, 2, log)
            self.assertIn('cannot preserve pytest context: pytest:test_mod.py::Case::test_one', row['problems'])
            self.assertEqual(row['executed'], ['pytest:test_ok.py::test_ok'])
            self.assertNotIn('UNGUARDED-BODY', log)

    def test_native_hook_and_plain_function_do_not_repeat_module_setup(self):
        code, row, log = self.run_snapshot({'test_mixed.py': '''
            import unittest
            def setUpModule(): print('MODULE-SETUP')
            class Case(unittest.TestCase):
                def test_case(self): pass
            def test_function(): pass
            def load_tests(loader, tests, pattern): return tests
        '''})
        self.assertLessEqual(log.count('MODULE-SETUP'), 1, log)
        self.assertEqual(code, 2, log)
        self.assertTrue(row['problems'])

    def test_hook_in_another_shard_does_not_duplicate_module_setup(self):
        for jobs in (1, 2):
            code, row, log = self.run_snapshot({
                'test_x.py': '''
                    import unittest
                    def setUpModule(): print('MODULE-SETUP')
                    class Case(unittest.TestCase):
                        def test_u(self): pass
                    def test_function(): pass
                ''',
                'test_loader.py': '''
                    import test_x
                    def load_tests(loader, tests, pattern): return loader.loadTestsFromTestCase(test_x.Case)
                '''}, jobs=jobs)
            self.assertLessEqual(log.count('MODULE-SETUP'), 1, log)
            self.assertEqual(code, 2, log)
            self.assertIn('split module fixtures: test_x.py', row['problems'])

    def test_package_setup_belongs_to_child_items_too(self):
        for jobs in (1, 2):
            code, row, log = self.run_snapshot({
                'pkg/__init__.py': '''
                    import unittest
                    def setUpModule(): print('PKG-SETUP')
                    class Case(unittest.TestCase):
                        def test_u(self): pass
                ''',
                'pkg/test_child.py': 'def test_fn(): pass\n',
                'test_loader.py': 'import pkg\ndef load_tests(loader, tests, pattern): return loader.loadTestsFromTestCase(pkg.Case)\n',
            }, jobs=jobs)
            self.assertEqual(code, 2, log)
            self.assertIn('split module fixtures: pkg/__init__.py', row['problems'])
            self.assertNotIn('PKG-SETUP', log)

    def test_load_tests_respects_native_module_fixtures(self):
        code, row, log = self.run_snapshot({'test_mod.py': '''
            import unittest
            def setUpModule(): unittest.addModuleCleanup(print, 'NATIVE-CLEANUP')
            class Case(unittest.TestCase):
                def test_one(self): pass
            def load_tests(loader, tests, pattern): return tests
        '''})
        self.assertEqual(code, 0, log)
        self.assertEqual(log.count('NATIVE-CLEANUP'), 1, log)
        self.assertEqual(row['executed'], ['unittest:test_mod.Case.test_one'])

    def test_conftest_initializes_before_unittest_imports_a_mixed_module(self):
        files = {
            'conftest.py': 'import os; os.environ["BATTERY_CHECK_ACTIVE"] = "1"\n',
            'test_red.py': '''
                import os, unittest
                print('MIXED-IMPORTED')
                if os.getenv('BATTERY_CHECK_ACTIVE'):
                    def test_red(): assert False
                class Case(unittest.TestCase):
                    def test_ok(self): pass
            ''',
            'test_ok.py': 'def test_ok(): pass\n',
        }
        for jobs in (1, 2):
            code, row, log = self.run_snapshot(files, jobs)
            self.assertEqual(code, 1, log)
            self.assertEqual(log.count('MIXED-IMPORTED'), 1, log)
            self.assertEqual(row['failures'], ['pytest:test_red.py::test_red'])
            self.assertEqual(row['summary']['executed_cases'], 3)

    def test_pytest_reexports_choose_defining_module_and_keep_imported_only_cases(self):
        files = {
            'z_test.py': '''
                import unittest, pytest
                @pytest.fixture(autouse=True)
                def must_run(): print('DEFINING-FIXTURE')
                class Case(unittest.TestCase):
                    def test_body(self): print('CASE-BODY')
                @pytest.mark.parametrize('n', [1, 2])
                def test_param(n): print('PARAM-BODY', n)
                class TestPlain:
                    def test_plain(self): print('PLAIN-BODY')
            ''',
            'helper.py': 'def test_only_imported(): print("IMPORTED-ONLY")\n',
            'a_test.py': 'from z_test import Case, TestPlain, test_param\nfrom helper import test_only_imported\n',
            'b_test.py': 'from a_test import Case, test_only_imported\n',
        }
        for jobs in (1, 3):
            code, row, log = self.run_snapshot(files, jobs)
            self.assertEqual(code, 0, log)
            self.assertEqual(row['summary']['count'], 5, row)
            self.assertEqual(log.count('DEFINING-FIXTURE'), 4, log)
            self.assertEqual(log.count('PARAM-BODY'), 2)
            for marker in ('CASE-BODY', 'PLAIN-BODY', 'IMPORTED-ONLY'):
                self.assertEqual(log.count(marker), 1, log)

    def test_configured_masks_are_included_but_partial_addopts_are_not(self):
        files = {
            'pytest.ini': '''
                [pytest]
                python_files = spec_*.py
                python_classes = Check*
                python_functions = check_* test_*
                addopts = -k ok
            ''',
            'serverd/spec_red.py': '''
                class CheckRed:
                    def check_case(self): assert False
            ''',
            'test_ok.py': 'def test_ok(): pass\n',
        }
        code, row, log = self.run_snapshot(files)
        self.assertEqual(code, 1, log)
        self.assertEqual(row['failures'], ['pytest:serverd/spec_red.py::CheckRed::check_case'])
        self.assertEqual(row['summary']['executed_cases'], 2)

    def test_candidate_cannot_shadow_ordinary_harness_imports(self):
        names = ('praxis_test_parallel', '_praxis_battery', 'praxis_test', '_sandbox', '_standenv', '_netwatch')
        files = {name + '.py': 'raise RuntimeError("candidate runner imported")\n' for name in names}
        files['test_bound.py'] = '''
            import importlib, os, pathlib
            def test_bound():
                assert pathlib.Path(os.environ['PRAXIS_SERVERD_STATE']).parent == pathlib.Path(os.environ['PRAXIS_BASE'])
                for name in NAMES:
                    origin = pathlib.Path(importlib.import_module(name).__file__)
                    assert origin.resolve().parent != pathlib.Path.cwd()
        '''.replace('NAMES', repr(names))
        code, row, log = self.run_snapshot(files)
        self.assertEqual(code, 0, log)
        self.assertEqual(row['summary']['executed_cases'], 1)

    def test_returned_suite_keeps_modified_instances_even_with_reexport(self):
        files = {
            'test_hook.py': '''
                import unittest
                class Case(unittest.TestCase):
                    def test_one(self): self.assertFalse(getattr(self, 'bad', False))
                def load_tests(loader, suite, pattern):
                    tests = loader.loadTestsFromTestCase(Case)
                    next(iter(tests)).bad = True
                    return tests
            ''',
            'test_again.py': 'from test_hook import Case\n',
        }
        for jobs in (1, 2):
            code, row, log = self.run_snapshot(files, jobs=jobs)
            self.assertEqual(code, 1, log)
            self.assertEqual(row['failures'], ['unittest:test_hook.Case.test_one'])
            self.assertEqual(row['executed'], row['failures'])

    def test_custom_identity_never_masks_an_unrelated_ordinary_method(self):
        for jobs in (1, 2):
            code, row, log = self.run_snapshot({
                'test_a.py': '''
                    import unittest
                    class Case(unittest.TestCase):
                        def id(self): return 'b_test.Case.test_x'
                        def test_x(self): pass
                ''',
                'b_test.py': '''
                    import unittest
                    class Case(unittest.TestCase):
                        def test_x(self): self.fail()
                ''',
            }, jobs=jobs)
            self.assertEqual(code, 2, log)
            self.assertIn('ambiguous unittest id: unittest:b_test.Case.test_x', row['problems'])

    def test_unittest_only_custom_id_cannot_be_dropped_as_reexport(self):
        code, row, log = self.run_snapshot({'pkg/__init__.py': '''
            import unittest
            class Case(unittest.TestCase):
                def id(self): return super().id()
                def test_x(self): self.fail('package case')
        ''', 'test_ok.py': 'def test_ok(): pass\n'})
        self.assertEqual(code, 1, log)
        self.assertEqual(row['failures'], ['unittest:pkg.Case.test_x'])

    def test_manually_created_canonical_hook_instance_owns_method(self):
        code, row, log = self.run_snapshot({'test_a.py': '''
            import unittest
            class Case(unittest.TestCase):
                def test_x(self): self.assertTrue(self.from_hook)
            def load_tests(loader, suite, pattern):
                case = Case('test_x')
                case.from_hook = True
                return unittest.TestSuite([case])
        '''})
        self.assertEqual(code, 0, log)
        self.assertEqual(row['executed'], ['unittest:test_a.Case.test_x'])

    def test_custom_identity_still_runs_fixture(self):
        code, row, log = self.run_snapshot({'test_a.py': '''
            import unittest, pytest
            @pytest.fixture(autouse=True)
            def setup(): raise RuntimeError('observable setup failure')
            class Case(unittest.TestCase):
                def id(self): return 'custom'
                def test_x(self): pass
        ''', 'test_b.py': 'def test_ok(): pass\n'})
        self.assertEqual(code, 1, log)
        self.assertEqual(row['fixture_blocked'], ['unittest:custom'])

    def test_opaque_id_collision_across_collectors_is_incomplete(self):
        source = '''
            import unittest
            class Case(unittest.TestCase):
                def id(self): return self._testMethodName
                def test_x(self): pass
        '''
        for jobs in (1, 2):
            code, row, log = self.run_snapshot({'test_a.py': source,
                'b_test.py': source.replace('pass', 'self.fail()')}, jobs=jobs)
            self.assertEqual(code, 2, log)
            self.assertIn('ambiguous unittest id: unittest:test_x', row['problems'])

    def test_ambiguous_ids_never_silently_discard_a_case(self):
        hook = '''
            import unittest
            def load_tests(loader, suite, pattern):
                return unittest.TestSuite([CASES])
        '''
        good = 'unittest.FunctionTestCase(lambda: None)'
        bad = 'unittest.FunctionTestCase(lambda: 1/0)'
        for files in ({'test_a.py': hook.replace('CASES', good + ', ' + bad)},
                      {'test_a.py': hook.replace('CASES', good), 'test_b.py': hook.replace('CASES', bad)}):
            for jobs in (1, 2):
                code, row, log = self.run_snapshot(files, jobs=jobs)
                self.assertEqual(code, 2, log)
                self.assertIn('ambiguous unittest id: unittest:<lambda>', row['problems'])

    def test_nested_load_tests_search_is_not_sharded(self):
        files = {
            'test_loader.py': '''
                def load_tests(loader, suite, pattern):
                    return loader.discover('.', pattern='check*.py')
            ''',
            'check_bad.py': '''
                import unittest
                class Bad(unittest.TestCase):
                    def test_red(self): self.fail('found by nested discover')
            ''',
            'test_other.py': 'def test_ok(): pass\n',
        }
        code, row, log = self.run_snapshot(files, jobs=2)
        self.assertEqual(code, 1, log)
        self.assertEqual(row['failures'], ['unittest:check_bad.Bad.test_red'])

    def test_import_skip_requires_module_opt_in(self):
        code, row, log = self.run_snapshot({
            'test_bad.py': 'import pytest; pytest.skip("misconfigured")\n',
            'test_skip.py': 'import pytest; pytest.skip("optional", allow_module_level=True)\n',
            'test_good.py': 'def test_ok(): pass\n',
        })
        self.assertEqual(code, 1, log)
        self.assertEqual(row['summary']['discovery_errors'], 1, log)
        self.assertIn('test_bad', row['collection_errors'][0])
        self.assertEqual(row['summary']['whole_case_skips'], 1, log)

    def test_red_is_complete_and_preserves_distinct_failure_and_skip_kinds(self):
        code, row, log = self.run_snapshot({'test_fail.py': '''
            import unittest
            class Fixture(unittest.TestCase):
                @classmethod
                def setUpClass(cls): raise unittest.SkipTest('unavailable')
                def test_no_body(self): assert False
            class Mixed(unittest.TestCase):
                def test_sub(self):
                    with self.subTest(n=7): self.fail('red')
                    with self.subTest(n=8): self.skipTest('skip')
            def test_pytest(): assert False
        '''})
        self.assertEqual(code, 1, log)
        self.assertEqual(row['problems'], [], log)
        self.assertEqual(row['fixture_blocked'], ['unittest:test_fail.Fixture.test_no_body'])
        self.assertEqual(row['failures'], ['pytest:test_fail.py::test_pytest',
                                           'unittest:test_fail.Mixed.test_sub (n=7)'])
        self.assertEqual(row['summary']['subtest_skips'], 1)
        self.assertEqual(row['summary']['fixture_skips'], 1)
        self.assertEqual(row['summary']['count'], 2)

    def test_package_load_tests_selects_unit_cases_but_never_hides_pytest(self):
        code, row, log = self.run_snapshot({
            'pkg/__init__.py': '''
                import unittest
                class InPackage(unittest.TestCase):
                    def test_package(self): pass
                def load_tests(loader, tests, pattern): return tests
            ''',
            'pkg/test_child.py': '''
                import unittest
                class Omitted(unittest.TestCase):
                    def test_child(self): self.fail('package hook ignored')
                def test_pytest(): pass
            ''',
        })
        self.assertEqual(code, 0, log)
        self.assertEqual(row['executed'], ['pytest:pkg/test_child.py::test_pytest',
                                           'unittest:pkg.InPackage.test_package'])

    def test_an_item_lost_after_collection_is_incomplete(self):
        code, row, log = self.run_snapshot({
            'conftest.py': 'def pytest_collection_modifyitems(items): items.clear()\n',
            'test_missing.py': '''
                import unittest
                class Good(unittest.TestCase):
                    def test_unit(self): pass
                def test_missing(): assert False
            ''',
        })
        self.assertEqual(code, 2, log)
        self.assertIn('pytest selection changed after collection', row['problems'])
        self.assertIn('unittest:test_missing.Good.test_unit', row['executed'])

    def test_both_collectors_report_errors_and_continue(self):
        code, row, log = self.run_snapshot({
            'test_import.py': 'raise ImportError("missing dependency")\n',
            'test_loader.py': 'def load_tests(*args): raise ValueError("bad loader")\n',
            'test_params.py': '''
                import pytest
                @pytest.mark.parametrize('x,y', [(1,)])
                def test_bad(x, y): pass
            ''',
            'test_good.py': 'def test_runs(): pass\n',
        }, jobs=1)
        self.assertEqual(code, 1, log)
        self.assertEqual(row['summary']['discovery_errors'], 3, log)
        self.assertIn('pytest:test_params.py', row['collection_errors'])
        self.assertIn('pytest:test_good.py::test_runs', row['executed'])

    def test_missing_worker_or_case_never_becomes_a_healthy_neighbour(self):
        for bad in ('import os; os._exit(0)', 'def test_exit():\n    import os; os._exit(0)', '''
            import unittest
            class Silent(unittest.TestCase):
                def test_one(self): pass
                def run(self, result): return result
        ''', '''
            import unittest
            class Silent(unittest.TestCase):
                def test_one(self): pass
                def run(self, result):
                    result.startTest(self)
                    result.stopTest(self)
        '''):
            with self.subTest(bad=bad):
                code, row, log = self.run_snapshot({'test_bad.py': bad,
                                                   'test_good.py': 'def test_good(): pass\n'})
                self.assertEqual(code, 2, log)
                self.assertTrue(row['problems'])
                self.assertTrue(row['summary']['stopped_early'])
                self.assertIn('pytest:test_good.py::test_good', row['executed'])

    def test_empty_and_all_skipped_are_incomplete(self):
        for body in ('', 'import pytest\n@pytest.mark.skip\ndef test_skip(): pass\n'):
            code, row, log = self.run_snapshot({'test_none.py': body} if body else {})
            self.assertEqual(code, 2, log)
            self.assertFalse(row['executed'])
            self.assertEqual(row['summary']['count'], int(bool(body)))


class Protocol(unittest.TestCase):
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
