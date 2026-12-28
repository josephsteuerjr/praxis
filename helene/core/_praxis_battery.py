"""Pinned selfdev mode of praxis_test_parallel (cwd = integrated snapshot).

Each top-level file/package belongs to one worker. Discovery and execution share
its imports, fixtures and disposable base. Workers announce the actual items
before execution so the coordinator can give re-exported TestCases one owner
and check the final inventory even if a worker disappears. No log parsing or
candidate-written result files. As with the serial gate, this is a report from
the candidate interpreter, not an independent attestation of test behavior.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import traceback
import unittest

_SCHEMA = 'praxis-battery.v1'
_LIMIT = 8 * 1024 * 1024
_COUNTS = (
    'count', 'skips', 'whole_case_skips', 'whole_case_skip_records', 'executed_cases',
    'discovery_errors', 'fixture_skips', 'fixture_errors', 'subtest_skips',
    'subtest_failures', 'subtest_errors', 'subtest_successes', 'failures', 'errors',
    'expected_failures', 'unexpected_successes',
)
_LISTS = ('collected', 'executed', 'whole_skips', 'fixture_blocked', 'skipped',
          'failures', 'collection_errors', 'problems')


def _empty():
    return {'schema': _SCHEMA, 'summary': dict.fromkeys(_COUNTS, 0), **{k: [] for k in _LISTS}}


def _finish(row, *, combined=False):
    s = row['summary']
    s.update(executed_cases=len(row['executed']), whole_case_skips=len(row['whole_skips']),
             skips=len(row['skipped']), discovery_errors=len(row['collection_errors']),
             ok=not row['failures'])
    s['count'] = s['executed_cases'] + s['whole_case_skips']
    if combined and not s['executed_cases']:
        row['problems'].append('no non-skipped cases')
    accounted = row['executed'] + row['whole_skips'] + row['fixture_blocked']
    if sorted(accounted) != sorted(row['collected']) or len(set(accounted)) != len(accounted):
        row['problems'].append('collected and accounted cases differ')
    s['stopped_early'] = bool(row['problems'])
    for key in _LISTS:
        row[key].sort()
    return 2 if s['stopped_early'] else int(not s['ok'] or bool(s['discovery_errors']))


def _send(stream, value):
    line = json.dumps(value, separators=(',', ':'), sort_keys=True).encode() + b'\n'
    if len(line) > _LIMIT:
        raise ValueError('battery report exceeds 8 MiB')
    stream.write(line)
    stream.flush()


def _read(stream):
    line = stream.readline(_LIMIT + 1)
    if len(line) > _LIMIT or not line.endswith(b'\n'):
        raise ValueError('missing or oversized worker record')
    return json.loads(line)


def _raise(error):
    raise error


def available_jobs():
    try:
        affinity = os.sched_getaffinity(0)
    except (AttributeError, OSError, NotImplementedError):
        affinity = None
    if affinity:
        return len(affinity)
    if os.name == 'nt':
        # process_cpu_count() on Windows need not reflect an affinity mask.
        import psutil
        try:
            affinity = psutil.Process().cpu_affinity()
        except (psutil.Error, OSError, NotImplementedError):
            affinity = None
        if affinity:
            return len(affinity)
    process_count = getattr(os, 'process_cpu_count', None)
    return (process_count and process_count()) or os.cpu_count() or 1


def _pytest_config(root):
    # Read only files in the snapshot, never an enclosing project's ini.
    # Use the same parser and config precedence as the runtime's pytest. Do
    # not initialize a pytest session (or import a conftest) to plan shards.
    import pytest
    from _pytest.config.findpaths import load_config_dict_from_file

    names = ('pytest.ini', '.pytest.ini', 'pyproject.toml', 'tox.ini', 'setup.cfg')
    if pytest.version_tuple[0] >= 9:
        names = ('pytest.toml', '.pytest.toml', *names)
    for name in names:
        path = root / name
        if path.is_file():
            try:
                config = load_config_dict_from_file(path)
            except (pytest.UsageError, pytest.fail.Exception) as exc:
                raise ValueError(f'{path}: {exc}') from exc
            if config is not None:
                patterns = config.get('python_files', [])
                # Pytest 9 wraps file values in ConfigValue(value, origin, mode).
                patterns = getattr(patterns, 'value', patterns)
                return str(path), shlex.split(patterns) if isinstance(patterns, str) else patterns
    return None, []


def _plan(jobs, patterns=()):
    # Directory traversal or a broken input must not silently narrow the gate.
    root = Path.cwd()
    if patterns:
        from _pytest.python import path_matches_patterns
    groups = {}
    sizes = {}
    for folder, dirs, files in os.walk(root, onerror=_raise, followlinks=False):
        here = Path(folder)
        if here == root and '.git' in dirs:
            dirs.remove('.git')
        if not os.access(here, os.R_OK | os.X_OK):
            raise PermissionError(f'candidate input directory not searchable: {here}')
        for name in dirs:
            path = here / name
            if path.is_symlink():
                path.stat()
                if not os.access(path, os.R_OK | os.X_OK):
                    raise PermissionError(f'candidate link target not searchable: {path}')
            if here == root and (path / '__init__.py').is_file():
                groups.setdefault(name, [])  # package load_tests, even without test files
        for name in files:
            path = here / name
            with path.open('rb') as source:
                source.read(1)
            # The full run is a union. Extra project masks may add files,
            # but cannot remove the stock unittest or pytest input set.
            if not name.endswith('.py') or not (name.startswith('test') or name.endswith('_test.py')
                                               or (patterns and path_matches_patterns(path, patterns))):
                continue
            rel = path.relative_to(root)
            if rel == Path('praxis_test.py') or any(
                    d.startswith('.') or d in {'__pycache__', 'node_modules', 'venv'} for d in rel.parts[:-1]):
                continue
            group = rel.parts[0]
            groups.setdefault(group, [])
            sizes[group] = sizes.get(group, 0) + path.stat().st_size
            groups[group].append(rel.as_posix())
    # Byte size is a deterministic first-run weight; never trust a candidate
    # timing cache or write a new one into its snapshot.
    buckets = [{} for _ in range(min(jobs, len(groups)))]
    weights = [0] * len(buckets)
    for name in sorted(groups, key=lambda n: (-sizes.get(n, 0), n)):
        i = weights.index(min(weights))
        buckets[i][name] = sorted(groups[name])
        weights[i] += max(1, sizes.get(name, 0))
    return buckets


class _Loader(unittest.TestLoader):
    """Keep stock discover (including package load_tests), partition only its root."""
    def __init__(self, plan, pytest):
        super().__init__()
        self.plan = plan
        self.pytest = pytest
        self.owned = set()
        self.package_hooks = set()
        self.hook_cases = set()
        self.bad_imports = set()
        self.sources = {}
        self.module = None
        self.depth = 0

    def discover(self, *args, **kwargs):
        # A load_tests hook chooses its own search, even if it starts at '.'.
        self.depth += 1
        try:
            return super().discover(*args, **kwargs)
        finally:
            self.depth -= 1

    def _find_test_path(self, full_path, pattern, *args, **kwargs):
        path = Path(full_path)
        if self.depth == 1 and path.parent == Path.cwd() and path.name not in self.plan:
            return None, False
        return super()._find_test_path(full_path, pattern, *args, **kwargs)

    def _get_module_from_name(self, name):
        try:
            return super()._get_module_from_name(name)
        except BaseException as exc:
            self.bad_imports.add(name)
            if isinstance(exc, self.pytest.skip.Exception):
                if not getattr(exc, 'allow_module_level', False):
                    raise ImportError('pytest.skip at import requires allow_module_level=True') from exc
                raise unittest.SkipTest(str(exc)) from exc
            raise

    def loadTestsFromModule(self, module, *args, **kwargs):
        self.owned.add(module.__name__)
        if hasattr(module, '__path__') and getattr(module, 'load_tests', None) is not None:
            self.package_hooks.add(module.__name__ + '.')
        previous, self.module = self.module, module
        try:
            suite = super().loadTestsFromModule(module, *args, **kwargs)
            if getattr(module, 'load_tests', None) is not None:
                # The hook can customize even a stock instance or its enclosing
                # suite. A new pytest instance would discard those changes.
                for case in _leaves(suite):
                    # A hook may instantiate a TestCase directly rather than
                    # through loadTestsFromTestCase. Bind it to that hook too.
                    self.hook_cases.add(id(case))
                    if isinstance(case, unittest.TestCase):
                        self.sources.setdefault(id(case), (case, module.__name__))
            return suite
        finally:
            self.module = previous

    def loadTestsFromTestCase(self, testCaseClass):
        # Track the stock loader's instances, not arbitrary objects returned
        # by a hook. Keep a reference: a hook may discard the original suite.
        suite = super().loadTestsFromTestCase(testCaseClass)
        if self.module is not None and any(v is testCaseClass for v in vars(self.module).values()):
            for case in suite:
                self.sources[id(case)] = (case, self.module.__name__)
        return suite


def _leaves(suite):
    for case in suite:
        if isinstance(case, unittest.BaseTestSuite):
            yield from _leaves(case)
        else:
            yield case


def _select(suite, wanted, preferred):
    # Retain suite objects (including custom run methods) and fixture order.
    kept = []
    for case in suite:
        if isinstance(case, unittest.BaseTestSuite):
            _select(case, wanted, preferred)
        elif _uid(case) in wanted and preferred.get(_uid(case), case) is case:
            wanted.remove(_uid(case))
        else:
            continue
        kept.append(case)
    suite._tests = kept


def _uid(test):
    return 'unittest:' + test.id()


def _canonical(cls, method):
    # A printable id alone is not identity (e.g. FunctionTestCase lambdas,
    # parameterized instances, local classes, custom id methods).
    module = sys.modules.get(cls.__module__)
    if (cls.id is unittest.TestCase.id and module is not None
            and vars(module).get(cls.__qualname__) is cls):
        return f'unittest:{unittest.util.strclass(cls)}.{method}'
    return ''


def _claims(suite, loader):
    for case in _leaves(suite):
        uid = _uid(case)
        _, source = loader.sources.get(id(case), (None, ''))
        native_fixture = _module_fixture(type(case))
        if source and _canonical(type(case), case._testMethodName) != uid:
            # A custom id does not encode the fixture owner. As with a hook,
            # keep this concrete suite, declining ambiguous duplicate ids.
            native_only = native_fixture and type(case).__module__ != source
            source = '' if native_only or id(case) in loader.hook_cases else 'custom:' + source
        elif source and id(case) in loader.hook_cases:
            source = 'hook:' + source
        elif source and native_fixture:
            # unittest fixtures live in the defining module. pytest sees
            # only the re-exporting module; retain the native suite instead.
            source = 'native:' + source
        yield [uid, source]


class _Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.active = []
        self.executed = []
        self.whole_skips = []
        self.outcomes = set()
        self.blocked_by = set()
        self.discovery = []
        self.counts = dict.fromkeys(_COUNTS, 0)

    def startTest(self, test):
        super().startTest(test)
        self.active.append([test, False])

    def stopTest(self, test):
        super().stopTest(test)
        if self.active and self.active[-1][0] is test:
            _, skipped = self.active.pop()
            (self.whole_skips if skipped else self.executed).append(_uid(test))

    def addSuccess(self, test):
        super().addSuccess(test)
        self.outcomes.add(_uid(test))

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.outcomes.add(_uid(test))

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self.outcomes.add(_uid(test))

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self.outcomes.add(_uid(test))

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        if self.active and self.active[-1][0] is test:
            self.active[-1][1] = True
            self.counts['whole_case_skip_records'] += 1
        elif isinstance(test, unittest.case._SubTest):
            self.outcomes.add(_uid(test.test_case))
            self.counts['subtest_skips'] += 1
        else:
            self.blocked_by.add(test.id())
            self.counts['fixture_skips'] += 1

    def addError(self, test, err):
        # TestCase.run catches BaseException, including pytest's explicit
        # outcomes. Don't turn a pytest.skip in a method into a test error.
        pytest = sys.modules.get('pytest')
        if pytest and isinstance(err[1], pytest.skip.Exception):
            return self.addSkip(test, str(err[1]))
        if pytest and isinstance(err[1], pytest.xfail.Exception):
            return self.addExpectedFailure(test, err)
        super().addError(test, err)
        self.outcomes.add(_uid(test))
        if isinstance(test, unittest.loader._FailedTest):
            self.discovery.append(_uid(test))
        elif not self.active or self.active[-1][0] is not test:
            self.blocked_by.add(test.id())
            self.counts['fixture_errors'] += 1

    def addSubTest(self, test, subtest, err):
        self.outcomes.add(_uid(test))
        failures, errors = len(self.failures), len(self.errors)
        super().addSubTest(test, subtest, err)
        self.counts['subtest_failures'] += len(self.failures) - failures
        self.counts['subtest_errors'] += len(self.errors) - errors
        self.counts['subtest_successes'] += err is None


def _run_unit(suite, wanted, diagnostics, row, hooks):
    if not wanted and not diagnostics:
        return
    # A re-export can appear before the defining hook in the SAME worker.
    # The coordinator selects the worker; select the concrete hook object here.
    preferred = {_uid(case): case for case in _leaves(suite) if id(case) in hooks}
    _select(suite, set(wanted), preferred)
    cases = list(_leaves(suite))
    result = unittest.TextTestRunner(resultclass=_Result, verbosity=0).run(suite)
    _record_unit(result, cases, diagnostics, row)


def _record_unit(result, cases, diagnostics, row):
    if result.shouldStop or result.active or result.testsRun != len(result.executed) + len(result.whole_skips):
        row['problems'].append('unittest stopped early')
    for missing in set(result.executed) - result.outcomes:
        row['problems'].append('unittest case without outcome: ' + missing)
    started = set(result.executed + result.whole_skips)
    for test in cases:
        cls = type(test)
        if _uid(test) not in started and result.blocked_by.intersection({
                f'setUpModule ({cls.__module__})', f'setUpClass ({unittest.util.strclass(cls)})'}):
            row['fixture_blocked'].append(_uid(test))
    row['executed'].extend(result.executed)
    row['whole_skips'].extend(result.whole_skips)
    row['skipped'].extend(_uid(test) for test, _ in result.skipped)
    row['failures'].extend(_uid(test) for test, _ in result.errors + result.failures)
    row['failures'].extend(map(_uid, result.unexpectedSuccesses))
    row['collection_errors'].extend(result.discovery)
    # A nested loader may contribute synthetic errors the outer loader never
    # saw; conversely load_tests can discard its own failed cases.
    for i in range(len(result.discovery), len(diagnostics)):
        row['collection_errors'].append('unittest:' + diagnostics[i].splitlines()[0])
    result.counts.update(errors=len(result.errors), failures=len(result.failures),
                         unexpected_successes=len(result.unexpectedSuccesses),
                         expected_failures=len(result.expectedFailures))
    for key, value in result.counts.items():
        row['summary'][key] += value


def _module_fixture(cls):
    module = sys.modules.get(cls.__module__)
    return any(hasattr(module, name) for name in ('setUpModule', 'tearDownModule'))


def _needs_pytest(item):
    # Inspect the roots of pytest's resolved fixture graph, not the transitive
    # 'request' of its built-in unittest adapter. Direct @parametrize values
    # already have separate identities below. Never infer that two local
    # fixtures are equivalent from their name or their printable parameter ID.
    # A package setup or local pytest hook can distinguish two plain imports
    # even with identical argument lists. Preserve their collection contexts.
    if (item.path.parent != item.config.rootpath or hasattr(item.module, 'pytest_generate_tests')
            or hasattr(getattr(item, 'cls', None), 'pytest_generate_tests') or any(
            any(name.startswith('pytest_') for name in vars(plugin))
            for plugin in item.config.pluginmanager._getconftestmodules(item.path))):
        return True
    if any(owner is not item or mark.name != 'parametrize' for owner, mark in item.iter_markers_with_node()):
        return True
    info = getattr(item, '_fixtureinfo', None)
    if info is None:
        return True
    for name in info.initialnames:
        defs = info.name2fixturedefs.get(name)
        func = defs[-1].func if defs else None
        module = getattr(func, '__module__', '')
        if module == '_pytest.unittest' and name.startswith('_unittest_setUpClass_fixture_'):
            continue  # unittest.TestSuite already handles setUpClass/tearDownClass
        if (module == '_pytest.python' and name.startswith('_xunit_setup_module_fixture_')
                and getattr(item.cls, '__module__', None) == item.module.__name__
                and not any(hasattr(item.module, n) for n in ('setup_module', 'teardown_module'))):
            continue  # likewise for native setUpModule/tearDownModule, not pytest's lowercase hooks
        if (module == '_pytest.python' and getattr(func, '__name__', '') == 'get_direct_param_fixture_func'
                and item.get_closest_marker('parametrize') is not None):
            continue
        return True
    return False


def _python_origin(item):
    # Only deduplicate a re-export of an actual module-level object. A
    # derived class inherits the function but is a distinct test context.
    cls = getattr(item, 'cls', None)
    if isinstance(cls, type) and issubclass(cls, unittest.TestCase):
        # Opaque IDs are never proof of a re-export. Keep the concrete
        # pytest item unless unittest owns the actual instance instead.
        return _canonical(cls, item.name) or 'opaque:' + _uid(item.instance)
    obj = cls if cls is not None else getattr(item, 'obj', None)
    module = sys.modules.get(getattr(obj, '__module__', None))
    name = getattr(obj, '__qualname__', '')
    if not name or module is None or vars(module).get(name) is not obj:
        return ''
    if module is not item.module and _needs_pytest(item):
        return ''  # this import has its own fixture/marker context; keep its nodeid
    method = getattr(item, 'originalname', item.name) if cls is not None else ''
    param = getattr(getattr(item, 'callspec', None), 'id', None)
    return 'python:' + json.dumps([module.__name__, name, method, param])


def _public_id(node, aliases):
    # Worker selection uses exact pytest nodeids (including the collector
    # path); the durable inventory keeps stable unittest identities.
    _, canonical = aliases.get(node, ('', ''))
    canonical = canonical.removeprefix('opaque:')
    return canonical if canonical.startswith('unittest:') else node


class _Pytest:
    def __init__(self, row, announce):
        self.row = row
        self.announce = announce
        self.items = None
        self.expected = set()
        self.aliases = {}
        self.reports = {}
        self.results = {}
        self.marked = set()

    def pytest_itemcollected(self, item):
        self.expected.add(item.nodeid)

    def classify(self, item):
        origin = _python_origin(item)
        if origin:
            source = item.module.__name__
            if origin.startswith(('unittest:', 'opaque:')):
                if item.cls.__module__ != source and _module_fixture(item.cls):
                    source = 'missing-module:' + source
                if _needs_pytest(item):
                    source = 'context:' + source
            self.aliases['pytest:' + item.nodeid] = [source, origin]

    def pytest_deselected(self, items):
        if items:
            self.row['problems'].append('pytest deselected cases')

    def pytest_collectreport(self, report):
        uid = 'pytest:' + (report.nodeid or '.')
        if report.failed:
            self.row['collection_errors'].append(uid)
            self.row['failures'].append(uid)
            self.row['summary']['errors'] += 1
        elif report.skipped:
            self.row['skipped'].append(uid)
            self.row['summary']['fixture_skips'] += 1

    def pytest_collection_finish(self, session):
        for item in session.items:
            self.classify(item)  # after collection_modifyitems has applied marks
        self.items = ['pytest:' + item.nodeid for item in session.items]
        if {item.nodeid for item in session.items} != self.expected:
            self.row['problems'].append('pytest selection changed after collection')
        selected = self.announce(self.items, self.aliases)
        session.items[:] = [item for item in session.items if 'pytest:' + item.nodeid in selected]
        self.items = ['pytest:' + item.nodeid for item in session.items]
        for item, node in zip(session.items, self.items):
            if item.get_closest_marker('skip') or item.get_closest_marker('skipif'):
                self.marked.add(node)
            if _public_id(node, self.aliases).startswith('unittest:'):
                # Let pytest manage its actual item (autouse, usefixtures,
                # xunit class/module fixtures and teardown), but supply the
                # TestResult. pytest 8's adapter doesn't implement addSubTest.
                item.runtest = lambda item=item, node=node: self._call_unit(item, node)

    def _call_unit(self, item, node):
        import pytest

        result = self.results[node] = _Result(sys.stderr, True, 0)
        item.instance(result=result)
        if not result.wasSuccessful():
            pytest.fail('\n'.join(text for _, text in result.failures + result.errors)
                        or 'unexpected unittest success', pytrace=False)
        if result.whole_skips:
            pytest.skip(result.skipped[-1][1])
        if result.expectedFailures:
            pytest.xfail('unittest expected failure')

    def pytest_runtest_logreport(self, report):
        self.reports.setdefault('pytest:' + report.nodeid, []).append(report)

    def finish(self, code):
        row = self.row
        counts = row['summary']
        if self.items is None:
            row['problems'].append('pytest did not finish collection')
            self.announce([])
        for node, reports in self.reports.items():
            uid = _public_id(node, self.aliases)
            phases = [report.when for report in reports]
            if phases != ['setup', 'call', 'teardown'] and not (
                    phases == ['setup', 'teardown'] and not reports[0].passed):
                row['problems'].append('incomplete pytest phases: ' + uid)
            skipped = False
            blocked = False
            result = self.results.get(node)
            for report in reports:
                if report.when == 'call' and result is not None:
                    # Preserve every subtest event, including multiple errors
                    # and skips; the pytest failure above is not a second one.
                    if not result.testsRun:
                        row['problems'].append('unittest case did not start: ' + uid)
                    if hasattr(report, 'wasxfail') and report.skipped and not result.expectedFailures:
                        counts['expected_failures'] += 1
                        row['executed'].append(uid)
                    else:
                        _record_unit(result, [], [], row)
                    if not report.failed or not result.wasSuccessful():
                        continue
                if report.failed:
                    row['failures'].append(uid)
                    if report.when == 'call':
                        counts['failures'] += 1
                    else:
                        counts['errors'] += 1
                        counts['fixture_errors'] += 1
                        blocked |= report.when == 'setup'
                elif report.skipped:
                    if report.when == 'call' and hasattr(report, 'wasxfail'):
                        counts['expected_failures'] += 1
                    elif report.when == 'teardown' or (report.when == 'setup' and node not in self.marked):
                        blocked |= report.when == 'setup'
                        row['skipped'].append(uid)
                        counts['fixture_skips'] += 1
                    else:
                        skipped = True
                        row['skipped'].append(uid)
                        counts['whole_case_skip_records'] += 1
            if result is None:
                if uid.startswith('unittest:') and 'call' in phases and not skipped:
                    row['problems'].append('missing unittest result: ' + uid)
                row['fixture_blocked' if blocked else 'whole_skips' if skipped else 'executed'].append(uid)
        expected = 1 if row['failures'] else (0 if self.items else 5)
        if code != expected:
            row['problems'].append(f'pytest exit {code}, expected {expected}')


def _worker(channel):
    plan, config_path = _read(channel)
    root = Path.cwd()
    for key in ('PRAXIS_BASE', 'PRAXIS_TEST_BASE', 'PRAXIS_TEST', 'PYTEST_ADDOPTS', 'PYTEST_PLUGINS'):
        os.environ.pop(key, None)
    os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
    # -I and the pinned runner directory are still in force. Only after the
    # stand is armed and pytest imported do we expose the candidate modules.
    import _sandbox
    _sandbox._REPO = root
    import praxis_test
    import _netwatch
    _netwatch.install()
    import pytest
    if not config_path:
        # os.devnull is a device name on Windows, not a pytest config path.
        ini = Path(praxis_test.TEST_BASE) / 'pytest.ini'
        ini.write_text('[pytest]\n', encoding='utf8')
        config_path = str(ini)
    # Match praxis_test even when the pinned directory isn't the checkout.
    hands = root / 'pyhands'
    imports = [root] + ([hands] if hands.is_dir() else [])
    app = os.environ.get('HELENE_TEST_APP')
    if not app and (root.parent / 'app' / 'localharness').is_dir():
        app = os.environ['HELENE_TEST_APP'] = str(root.parent / 'app')
    if app:
        imports.extend([Path(app), Path(app) / 'localharness'])
    os.environ['PYTHONPATH'] = os.pathsep.join(map(str, imports))
    sys.path[:1] = list(map(str, imports))  # only the already-loaded six pins stay
    sys.argv[:] = [str(Path(praxis_test.__file__)), 'discover', '-q']
    loader = _Loader(plan, pytest)
    suite = unittest.TestSuite()
    row = _empty()
    wanted = []

    fixtures = {}

    def announce(py_ids, aliases=None):
        claims = list(_claims(suite, loader))
        for case in _leaves(suite):
            if _module_fixture(type(case)):
                module = sys.modules[type(case).__module__]
                fixtures[_uid(case)] = [str(Path(module.__file__).resolve())]
        loader.sources.clear()
        _send(channel, [claims, sorted(loader.owned | loader.package_hooks), py_ids, aliases or {}, fixtures])
        selected = _read(channel)
        row['collected'] = [_public_id(k, aliases or {}) for k in selected]
        wanted.extend(k for k in selected if k.startswith('unittest:'))
        return set(selected)

    class Plugin(_Pytest):
        def classify(self, item):
            super().classify(item)
            node = 'pytest:' + item.nodeid
            # Package.setup also calls setUpModule in each parent __init__.
            # Use paths, not import aliases; collect without importing a
            # package before pytest itself would. Native owners declare only
            # actual fixtures, so ordinary package parents add no conflict.
            owners = [str((p.path / '__init__.py').resolve()) for p in item.listchain()
                      if isinstance(p, pytest.Package)]
            module = getattr(item, 'module', None)
            if hasattr(module, 'setUpModule') or hasattr(module, 'tearDownModule'):
                owners.append(str(Path(module.__file__).resolve()))
            if owners:
                fixtures[node] = owners
            source, origin = self.aliases.get(node, ('', ''))
            if source.removeprefix('context:').startswith('missing-module:') and origin.startswith('opaque:'):
                # The id may belong to a completely unrelated class. Only
                # the concrete native suite can establish this identity.
                if not any(type(case) is item.cls and case._testMethodName == item.name
                           and _uid(case) == origin.removeprefix('opaque:') for case in _leaves(suite)):
                    row['problems'].append('unproven module fixture owner: ' + node)

        @pytest.hookimpl(trylast=True)
        def pytest_sessionstart(self, session):
            # Let pytest initialize the snapshot's conftests BEFORE unittest
            # populates sys.modules. Don't re-import a broken module in pytest.
            nonlocal suite
            suite = loader.discover(str(root))
            bad = tuple(name + '.' for name in loader.bad_imports)
            session.config.args[:] = [
                path for path in paths
                if not ('.'.join(Path(path).with_suffix('').parts) + '.').startswith(bad)
            ]

        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_runtest_teardown(self, item, nextitem):
            # pytest runs setUpModule and tearDownModule but not unittest's
            # cleanup stack. Drain it *after* teardown, also on setup failure.
            try:
                return (yield)
            finally:
                if nextitem is None or item.getparent(pytest.Module) is not nextitem.getparent(pytest.Module):
                    unittest.doModuleCleanups()

    paths = [path for group in plan.values() for path in group]
    if paths:
        plugin = Plugin(row, announce)
        code = pytest.main(['-q', '-s', '--assert=plain', '--continue-on-collection-errors',
                            '--import-mode=importlib', '-c', config_path, '--rootdir', str(root),
                            '-o', 'addopts=',  # no project-supplied partial run or extra argv
                            '--confcutdir', str(root), '-o', 'cache_dir=' + str(Path(praxis_test.TEST_BASE) / 'cache'),
                            '--', *paths], plugins=[plugin])
        plugin.finish(code)
    else:
        suite = loader.discover(str(root))  # package-only shard, no pytest inputs
        announce([])
    _run_unit(suite, wanted, loader.errors, row, loader.hook_cases)
    code = _finish(row)
    _send(channel, row)
    return code


def _strings(value):
    return isinstance(value, list) and all(type(item) is str and item for item in value)


def _inventory(value):
    def pair(item):
        return (isinstance(item, list) and len(item) == 2 and type(item[0]) is str
                and bool(item[0]) and type(item[1]) is str)

    if not isinstance(value, list) or len(value) != 5:
        raise ValueError('bad collection inventory')
    claims, owned, nodes, aliases, fixtures = value
    if not isinstance(fixtures, dict) or not all(isinstance(k, str) and _strings(v)
                                                 for k, v in fixtures.items()):
        raise ValueError('bad fixture inventory')
    if (not isinstance(claims, list) or not all(pair(c) and c[0].startswith('unittest:') for c in claims)
            or not _strings(owned) or not _strings(nodes) or len(set(nodes)) != len(nodes)
            or not all(k.startswith('pytest:') for k in nodes) or not isinstance(aliases, dict)
            or not all(pair(a) for a in aliases.values())):
        raise ValueError('bad collection inventory')
    return value[:4], fixtures


def _check_fixture_owners(selections, fixtures, problems):
    # A hook in another shard may claim a case defined alongside a pytest
    # function. One module must have just one worker AND one lifecycle.
    owners = {}
    for i, selected in selections.items():
        for key in selected:
            for module in fixtures[i].get(key, ()):
                owners.setdefault(module, set()).add((i, key.partition(':')[0]))
    split = {name for name, lanes in owners.items() if len(lanes) > 1}
    if split:
        problems.extend('split module fixtures: ' + Path(os.path.relpath(name)).as_posix() for name in sorted(split))
        for i, selected in selections.items():
            selected.difference_update(k for k, names in fixtures[i].items() if split.intersection(names))


def _assign(inventories, problems):
    # Resolve only after all shards have declared ownership. Neither shard
    # order nor the order of imports should decide whether a case runs twice.
    selections = {i: set() for i in inventories}
    modules = set()
    units = {}
    for i, (claims, owned, _, _) in inventories.items():
        modules.update(owned)
        for uid, source in claims:
            units.setdefault(uid, []).append((source, i))
    hooks = tuple(name for name in modules if name.endswith('.'))
    candidates = {}
    opaque = {}
    contexts = {}
    missing_modules = set()
    seen = set()
    for i, (_, _, nodes, aliases) in inventories.items():
        for node in nodes:
            if node in seen:
                problems.append('repeated pytest node: ' + node)
                continue
            seen.add(node)
            if node not in aliases:
                selections[i].add(node)
                continue
            source, origin = aliases[node]
            if source.startswith('context:'):
                source = source.removeprefix('context:')
                contexts[node] = (i, _public_id(node, aliases))
            if source.startswith('missing-module:'):
                # Never run the imported pytest item in place of its native
                # module. Require an actual owner, not a matching printed id.
                missing_modules.add(origin)
                continue
            if origin.startswith('opaque:'):
                uid = origin.removeprefix('opaque:')
                if (('custom:' + source, i) in units.get(uid, ())
                        or (source not in modules and not source.startswith(hooks))):
                    opaque.setdefault(uid, []).append((source, node, i))
                continue
            if origin.startswith('unittest:'):
                defining = origin.removeprefix('unittest:').rsplit('.', 2)[0]
                if origin not in units and (defining in modules or defining.startswith(hooks)
                                            or source in modules or source.startswith(hooks)):
                    continue  # omitted by a load_tests hook, including on another shard
            else:
                defining = json.loads(origin.removeprefix('python:'))[0]
            candidates.setdefault(origin, []).append((source != defining, node, i))
    # A custom id can identify a pytest counterpart only when both
    # collectors agree on its one source in the same worker. Never use
    # such an id to discard an unrelated, canonically identified case.
    for uid, choices in opaque.items():
        source, node, owner = choices[0]
        if (len(choices) != 1 or uid in candidates or
                (uid in units and units[uid] != [('custom:' + source, owner)])):
            problems.append('ambiguous unittest id: ' + uid)
        else:
            selections[owner].add(node)
            units.pop(uid, None)
    for uid, origins in units.items():
        claimed = [(source[5:], i) for source, i in origins if source.startswith('hook:')]
        sources = {source.removeprefix('hook:').removeprefix('native:') for source, _ in origins}
        native = any(source.startswith('native:') for source, _ in origins)
        defining = uid.removeprefix('unittest:').rsplit('.', 2)[0]
        custom = any(s.startswith('custom:') for s in sources)
        if ((len(origins) > 1 and (custom or '' in sources or len(sources) != len(origins) or len(claimed) > 1))
                or ((custom or '' in sources) and uid in candidates)):
            problems.append('ambiguous unittest id: ' + uid)
            candidates.pop(uid, None)
        elif claimed:
            candidates.pop(uid, None)
            selections[claimed[0][1]].add(uid)
        elif not custom and '' not in sources and defining not in sources and (defining in modules or defining.startswith(hooks)):
            candidates.pop(uid, None)  # an import must not undo the defining load_tests
        elif (uid not in candidates or '' in sources or
              (native and all(imported for imported, _, _ in candidates[uid]))):
            # Synthetic discovery cases and explicitly constructed instances
            # retain their original suite and object, never a lookalike.
            candidates.pop(uid, None)
            _, owner = min(origins, key=lambda x: (x[0] != defining, x))
            selections[owner].add(uid)
    for choices in candidates.values():
        _, node, owner = min(choices)
        selections[owner].add(node)
    # A load_tests suite can change instances, order and execution. Replacing
    # it with pytest loses the hook; running just the suite loses fixtures.
    # Reject that overlap (also across shards), not deliberate hook omissions.
    assigned = {_public_id(node, inventories[i][3]): i for i, nodes in selections.items() for node in nodes}
    for origin in sorted(missing_modules):
        uid = origin.removeprefix('opaque:')
        if uid not in assigned or (origin == uid and (uid in opaque or any(
                not source or source.startswith('custom:') for source, _ in units.get(uid, ())))):
            problems.append('no runner for defining module fixture: ' + uid)
    for node, (i, uid) in contexts.items():
        if uid in assigned and node not in selections[i]:
            problems.append('cannot preserve pytest context: ' + node)
            selections[assigned[uid]].discard(uid)  # don't call the raw case without its fixtures
    return selections


def _check_worker(row, expected, code):
    if (not isinstance(row, dict) or row.get('schema') != _SCHEMA
            or not all(_strings(row.get(key)) for key in _LISTS)
            or row['collected'] != sorted(expected)):
        raise ValueError('worker report does not match collection')
    counts = row.get('summary')
    if (not isinstance(counts, dict) or any(type(counts.get(k)) is not int or counts[k] < 0 for k in _COUNTS)
            or type(counts.get('ok')) is not bool or type(counts.get('stopped_early')) is not bool
            or counts['whole_case_skips'] > counts['whole_case_skip_records']
            or bool(counts['whole_case_skips']) != bool(counts['whole_case_skip_records'])
            or counts['subtest_failures'] > counts['failures']
            or counts['fixture_errors'] + counts['subtest_errors'] > counts['errors']
            or (row['fixture_blocked'] and not (counts['fixture_errors'] or counts['fixture_skips']))
            or len(row['failures']) != counts['failures'] + counts['errors'] + counts['unexpected_successes']
            or len(row['skipped']) != counts['whole_case_skip_records'] + counts['fixture_skips'] + counts['subtest_skips']):
        raise ValueError('inconsistent worker summary')
    checked = {**row, 'summary': counts.copy(), **{key: list(row[key]) for key in _LISTS}}
    if type(code) is not int or code != _finish(checked) or counts != checked['summary']:
        raise ValueError('worker status or counts disagree with recorded outcomes')


def verdict(report, code):
    """Reconcile the durable inventory, not log text or an exit code alone."""
    if (not isinstance(report, dict) or type(report.get('jobs')) is not int
            or report['jobs'] < 1 or not _strings(report.get('collected'))):
        return 'incomplete'
    try:
        _check_worker(report, report['collected'], code)
    except ValueError:
        return 'incomplete'
    if report['problems'] or report['collection_errors'] or not report['executed'] or code == 2:
        return 'incomplete'
    return 'failed' if code else 'passed'


def _coordinate(runner, jobs):
    row = _empty()
    config_path, patterns = _pytest_config(Path.cwd())
    plans = _plan(jobs, patterns)
    row['jobs'] = len(plans)
    workers = []
    with contextlib.ExitStack() as stack:
        # Every child has its own channel. Collect and assign in plan order,
        # never in order of completion. Closing the channel on protocol error
        # releases a child waiting for its selection, before we wait for exit.
        for i, plan in enumerate(plans):
            proc = stack.enter_context(subprocess.Popen(
                [sys.executable, '-I', '-B', '-X', 'utf8', str(runner), '--battery-worker'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0))
            channel = stack.enter_context(io.BufferedRWPair(proc.stdout, proc.stdin))
            _send(channel, [plan, config_path])
            workers.append((i, proc, channel))
        inventories, fixtures = {}, {}
        for i, proc, channel in workers:
            try:
                inventories[i], fixtures[i] = _inventory(_read(channel))
            except (OSError, ValueError, RecursionError) as exc:
                channel.close()
                row['problems'].append(f'shard {i} collection (exit {proc.wait()}): {exc}')
        selections = _assign(inventories, row['problems'])
        _check_fixture_owners(selections, fixtures, row['problems'])
        pending = []
        for i, proc, channel in workers:
            if i not in selections:
                continue
            try:
                selected = selections[i]
                expected = [_public_id(node, inventories[i][3]) for node in selected]
                row['collected'].extend(expected)
                _send(channel, sorted(selected))
                pending.append((i, proc, channel, expected))
            except (OSError, ValueError, RecursionError) as exc:
                channel.close()
                row['problems'].append(f'shard {i} collection (exit {proc.wait()}): {exc}')
        for i, proc, channel, expected in pending:
            try:
                part = _read(channel)
                _check_worker(part, expected, proc.wait())
            except (OSError, ValueError, RecursionError) as exc:
                channel.close()
                row['problems'].append(f'shard {i} execution (exit {proc.wait()}): {exc}')
                continue
            for key in _COUNTS:
                row['summary'][key] += part['summary'][key]
            for key in _LISTS:
                if key != 'collected':
                    row[key].extend(part[key])
    return row


def main(runner):
    if sys.argv[1] == '--battery-worker':
        # Anonymous pipes work on Windows too (no pass_fds, no loopback).
        # Move the protocol off stdio before importing any test: even raw
        # os.write(1, ...) is log output, never a worker result.
        with io.BufferedRWPair(io.FileIO(os.dup(0), 'r'), io.FileIO(os.dup(1), 'w')) as channel:
            with open(os.devnull, 'rb') as null:
                os.dup2(null.fileno(), 0)
            os.dup2(2, 1)
            return _worker(channel)
    ap = argparse.ArgumentParser()
    ap.add_argument('--battery', action='store_true', required=True)
    ap.add_argument('--jobs', type=lambda n: available_jobs() if n == 'all' else int(n), default='all')
    ap.add_argument('--result-json', type=Path, required=True)
    args = ap.parse_args()
    if args.jobs < 1:
        ap.error('--jobs must be positive')
    if args.result_json.resolve().is_relative_to(Path.cwd()):
        ap.error('result must be outside the snapshot')
    try:
        row = _coordinate(runner, args.jobs)
    except (OSError, ValueError, RecursionError) as exc:
        traceback.print_exc()
        row = _empty()
        row['jobs'] = 0
        row['problems'].append(f'{type(exc).__name__}: {exc}')
    code = _finish(row, combined=True)
    print('praxis battery:', row['summary'], row['problems'], file=sys.stderr)
    with args.result_json.open('xb') as target:
        _send(target, row)
    return code
