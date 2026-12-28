"""An edition skip is not a lane exemption or a way to admit failures."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK.parent / 'release'), str(DESK)]
import build
from localharness import source_update_battery as battery, source_verification_bundle as bundle


class EditionSkips(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src, self.work, self.donor = root/'source', root/'work', root/'donor.zip'
        for path in ('praxis/praxis_test.py', 'praxis/test_mixed.py', 'helene/core/test_mixed.py',
                     'desk/tests/t_example.py', 'desk/app/test/example.mjs'):
            target = self.src/path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b'')
        self.overlay = self.src/'helene/core/test_mixed.py'
        self.overlay.write_bytes(b'import unittest\nclass Case(unittest.TestCase):\n'
                                 b'    @unittest.skip("server only")\n    def test_server(self): pass\n'
                                 b'    def test_local(self): pass\n')
        self.policy = self.src/'desk/qa/update-test-skips.json'
        self.policy.parent.mkdir()
        self.policy.write_text(json.dumps({'live/test_mixed.py': {
            'sha256': build.digest(self.overlay), 'skips': [{'platforms': [sys.platform],
            'reason': 'server only', 'cases': ['Case.test_server']}]}}), encoding='utf8')
        other = 'linux' if sys.platform != 'linux' else 'win32'
        self.other = other
        with zipfile.ZipFile(self.donor, 'w') as archive:
            archive.writestr('Helene/verification/manifest.json', json.dumps({
                'executor_locks': {sys.platform: {}, other: {}}, 'bundled_executors': {},
                'native_lanes': [], 'build_lanes': [], 'script_contracts': {},
                'allowed_test_skips': {sys.platform: {'core::test_old.T.test_old': 'existing'}}}))

    def test_exact_case_only_in_composed_source_and_named_platform(self):
        out, digest = build.verification(self.src, self.donor, self.work, 'test')
        manifest = bundle.load(out, digest, 'test')
        self.assertEqual(manifest['source_declared_edition_test_skips']['source_files'],
                         {'live/test_mixed.py': build.digest(self.overlay)})
        self.assertEqual(manifest['allowed_test_skips'][sys.platform], {
            'core::test_old.T.test_old': 'existing', 'core::test_mixed.Case.test_server': 'server only'})
        self.assertFalse(manifest['allowed_test_skips'].get(self.other))
        cases = [dict(id='test_mixed.Case.test_server', status='skipped', reason='server only'),
                 dict(id='test_mixed.Case.test_local', status='passed')]
        ids = [row['id'] for row in cases]
        observation = dict(outcomes=cases, collected=ids, executed=ids, tests_run=2,
                           complete=True, coverage_complete=True)
        report = dict(lanes=[next(lane for lane in manifest['lanes'] if lane['id'] == 'core')],
                      results=[dict(id='core', status='passed', exit=0, observation=observation)])
        battery._check_results(report, manifest)
        for index, status, reason in [(0, 'skipped', 'other'), (1, 'skipped', 'server only'),
                                      (0, 'failed', 'server only')]:
            with self.subTest(index=index, status=status, reason=reason):
                observation['outcomes'] = [dict(row) for row in cases]
                observation['outcomes'][index].update(status=status, reason=reason)
                with self.assertRaises(ValueError):
                    battery._check_results(report, manifest)

    def test_review_is_required_again_after_source_drift(self):
        self.overlay.write_bytes(self.overlay.read_bytes() + b'# changed\n')
        with self.assertRaisesRegex(ValueError, 'Review changed test declaration'):
            build.verification(self.src, self.donor, self.work, 'test')
