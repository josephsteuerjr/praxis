"""Version preparation must never bump a dependency instead of the app."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'release'))
import kit


class ReleasePrepare(unittest.TestCase):
    def test_only_the_two_npm_roots_change(self):
        dependency = {'version': '4.0.0', 'integrity': 'unchanged'}
        lock = {'version': '4.0.0', 'packages': {
            'node_modules/path-exists': dependency, '': {'version': '4.0.0'}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'package-lock.json'
            path.write_text(json.dumps(lock), encoding='utf8')
            result = json.loads(kit._bump_lockfile(path, '4.0.0', '4.0.1'))
            self.assertEqual(result['version'], '4.0.1')
            self.assertEqual(result['packages']['']['version'], '4.0.1')
            self.assertEqual(result['packages']['node_modules/path-exists'], dependency)
            # There are still two text matches, but one is not a carrier.
            for entry in (lock, lock['packages']['']):
                entry['version'] = '3.10.0'
                path.write_text(json.dumps(lock), encoding='utf8')
                with self.assertRaises(ValueError):
                    kit._bump_lockfile(path, '4.0.0', '4.0.1')
                entry['version'] = '4.0.0'


if __name__ == '__main__':
    unittest.main()
