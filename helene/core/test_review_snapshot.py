"""Parity and mutation checks for complete and selected Forge snapshots."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import forge_review as review


class ReviewSnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / 'source'
        self.snap = base / 'review'
        self.roots = {'candidate': self.root}
        (self.root / 'sub').mkdir(parents=True)
        for file in ('main', 'sub/lib'):
            (self.root / file).write_bytes(b'abcdefgh')
            (self.root / file).chmod(0o751)

    def freeze(self, paths=None):
        manifests = review._review_manifests(self.roots, paths)
        review._freeze(self.snap, self.roots, manifests)
        raw = review.encoded({'manifests': manifests})
        (self.snap / 'subject.json').write_bytes(raw)
        self.sha = review.digest(raw)
        self.assertEqual(self.validate(), json.loads(raw))
        return manifests['candidate']

    def validate(self):
        return review.validate_snapshot(self.snap, self.sha)

    def test_scanner_matches_original_on_embedded_credentials_and_dense_prefixes(self):
        header = b'-----BEGIN ' + b'PRIVATE KEY-----'
        examples = [header, header + b'\\n' + b'A'*64, b'sk-' + b'a'*32,
                    b'sk-' + b'b'*31, b'gh'*512, b'\xff\x00\n']
        examples.extend(b'gh' + bytes([kind]) + b'_' + b'B'*32 for kind in b'pousr')
        for prefix in (b'', b'code\n', b'gh'*100, b'sk-'*60):
            for example in examples:
                data = prefix + example
                self.assertEqual(review._contains_secret(data), bool(review.SECRET.search(data)))
        (self.root / 'main').write_bytes(examples[1])
        with self.assertRaisesRegex(ValueError, 'possible credential'):
            review.inventory(self.root)

    def test_selected_missing_and_nested_remain_bound(self):
        rows = self.freeze(['main','sub/lib','absent'])
        self.assertEqual(rows['main'], rows['sub/lib'])
        self.assertFalse(rows['absent']['exists'])
        (self.snap / 'candidate' / 'absent').touch()
        with self.assertRaisesRegex(ValueError, 'absence'):
            self.validate()

    def test_same_size_and_mtime_never_substitute_for_contents(self):
        self.freeze()
        for name in ('main', 'sub/lib'):
            path = self.snap / 'candidate' / name
            times = path.stat()
            path.write_bytes(b'ABCDEFGH')
            os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
            with self.assertRaises(ValueError):
                self.validate()
            path.write_bytes(b'abcdefgh')
            self.validate()

    @unittest.skipUnless(os.name == 'posix', 'POSIX modes')
    def test_mode_drift_between_inventory_and_copy(self):
        manifests = review._review_manifests(self.roots)
        (self.root / 'main').chmod(0o640)
        with self.assertRaisesRegex(ValueError, 'changed during freeze'):
            review._freeze(self.snap, self.roots, manifests)

    @unittest.skipUnless(os.name == 'posix', 'POSIX modes')
    def test_mode_and_symlink_are_checked_even_with_matching_bytes(self):
        self.freeze()
        path = self.snap / 'candidate' / 'main'
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            self.validate()
        path.unlink()
        path.symlink_to(self.root / 'main')
        with self.assertRaises(ValueError):
            self.validate()

    @unittest.skipUnless(os.name == 'posix', 'symlinks')
    def test_new_link_during_freeze_is_refused(self):
        manifests = review._review_manifests(self.roots)
        path = self.root / 'main'
        path.unlink()
        path.symlink_to(self.root / 'sub/lib')
        with self.assertRaises(ValueError):
            review._freeze(self.snap, self.roots, manifests)

    @unittest.skipUnless(os.name == 'posix', 'symlinks')
    def test_nested_link_cannot_escape(self):
        self.freeze()
        sub = self.snap / 'candidate/sub'
        sub.rename(self.snap / 'original')
        sub.symlink_to(self.root / 'sub', target_is_directory=True)
        with self.assertRaises(ValueError):
            self.validate()

    def test_slow_path_and_direct_path_read_identical_manifest(self):
        with patch.object(review, '_direct', return_value=False):
            rows = self.freeze()
        self.assertEqual(self.validate()['manifests']['candidate'], rows)

    @unittest.skipUnless(os.open in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW'),
                         'descriptor-relative access')
    def test_descriptor_does_not_follow_replaced_root_or_overwrite_destination(self):
        with self.assertRaisesRegex(ValueError, 'root changed'):
            with review._snapshot_root(self.root) as fd:
                self.root.rename(self.snap)
                self.root.mkdir()
                (self.root / 'main').write_bytes(b'elsewhere')
                self.assertEqual(review._read_member(self.root, fd, 'main')[0], b'abcdefgh')
                with self.assertRaises(FileExistsError):
                    review._write_member(self.root, fd, 'main', b'bad', 0o600)
        self.assertEqual((self.root / 'main').read_bytes(), b'elsewhere')
        self.assertEqual((self.snap / 'main').read_bytes(), b'abcdefgh')
