"""Regression cases for interrupted snapshots and per-file impact reuse."""
import ast
import concurrent.futures
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import forge_intelligence as fi
import selfgit


class Repo(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(selfgit, 'BASE', self.root))
        self.git('init', '-q')
        self.git('config', 'user.email', 'local@test')
        self.git('config', 'user.name', 'Local')
        self.file = self.root / 'foo.py'
        self.file.write_bytes(b'pass\n')
        self.git('add', 'foo.py')
        self.git('commit', '-qm', 'initial')

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root), *args]).strip()


@unittest.skipUnless(os.name == "posix", "cold stat hint is POSIX only")
class ColdIndex(Repo):
    def cold(self, seed):
        index = self.root / ".git/index"
        before = index.read_bytes()
        with patch.object(selfgit, "_snapshot_hint", None), self.assertLogs("praxis-git", level="INFO") as logs:
            saved = selfgit.safety_point("cold")
        self.assertTrue(saved)
        self.assertIn("seed=" + seed + " ", " ".join(logs.output))
        self.assertEqual(before, index.read_bytes())
        return saved

    def test_plain_head_index_is_only_a_hint(self):
        stamp = self.file.stat()
        path = self.root / "replacement"
        path.write_bytes(b"next\n")
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        path.replace(self.file)
        (self.root / ".gitignore").write_text("skip.me\n")
        (self.root / "skip.me").write_text("ignored")
        (self.root / "include.me").write_text("new")
        saved = self.cold("head")
        self.assertEqual(self.git("show", saved + ":foo.py"), b"next")
        self.assertEqual(self.git("show", saved + ":include.me"), b"new")
        self.assertNotIn(b"skip.me", self.git("ls-tree", "--name-only", saved))
        with patch.object(selfgit, "_snapshot_hint", None), patch.object(
                selfgit, "_seed_from_head_index", return_value=False):
            full = selfgit.safety_point("full")
        self.assertEqual(self.git("rev-parse", saved + "^{tree}"), self.git("rev-parse", full + "^{tree}"))

    def test_staged_changes_fall_back_even_when_file_is_ignored(self):
        self.file.write_bytes(b"stage")
        self.git("add", "foo.py")
        self.file.write_bytes(b"working")
        (self.root / ".gitignore").write_text("foo.py\n")
        saved = self.cold("full")
        # A full seed starts from HEAD, not the owner's index; Hélène never
        # copies a newly ignored file's live contents into the backup.
        self.assertEqual(self.git("show", saved + ":foo.py"), self.git("show", "HEAD:foo.py"))
        self.assertEqual(self.file.read_bytes(), b"working")
        self.assertEqual(self.git("show", ":foo.py"), b"stage")

    def test_flags_never_hide_a_modified_file(self):
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                self.git("update-index", "--" + flag, "foo.py")
                self.file.write_bytes(flag.encode())
                saved = self.cold("full")
                self.assertEqual(self.git("show", saved + ":foo.py"), flag.encode())
                self.git("update-index", "--no-" + flag, "foo.py")

    def test_bad_index_checksum_is_not_imported(self):
        self.file.write_bytes(b"latest")
        index = self.root / ".git/index"
        data = bytearray(index.read_bytes())
        data[-1] ^= 1
        index.write_bytes(data)
        saved = self.cold("full")
        data[-1] ^= 1
        index.write_bytes(data)
        self.assertEqual(self.git("show", saved + ":foo.py"), b"latest")


class Snapshots(Repo):
    def test_seed_does_not_keep_ignored_or_deleted_files(self):
        extra = self.root / 'scratch.txt'
        extra.write_bytes(b'old')
        self.file.unlink()
        first = selfgit.safety_point('delete')
        self.assertEqual(self.git('show', first + ':scratch.txt'), b'old')
        (self.root / '.gitignore').write_text('scratch.txt\nfoo.py\n')
        self.file.write_bytes(b'back\n')
        second = selfgit.safety_point('recreate')
        # Hélène excludes newly ignored paths from backups even when tracked.
        # Keep HEAD for the excluded path and leave the working copy untouched.
        self.assertEqual(self.git('show', second + ':foo.py'), self.git('show', 'HEAD:foo.py'))
        self.assertEqual(self.file.read_bytes(), b'back\n')
        self.assertNotIn(b'scratch.txt', self.git('ls-tree', '--name-only', second))
        self.assertEqual(extra.read_bytes(), b'old')

    @unittest.skipUnless(os.name == 'posix', 'stat hint is POSIX only')
    def test_rereads_same_size_replacement_and_rejects_bad_hint(self):
        self.enterContext(patch.object(selfgit, '_snapshot_hint', None))
        self.assertIsNone(selfgit.safety_point('clean'))
        # Only a written tree leaves a hint. Prime this repo, not a preceding test's.
        extra = self.root / 'prime.txt'
        extra.write_bytes(b'prime')
        self.assertTrue(selfgit.safety_point('prime'))
        extra.unlink()
        self.assertTrue(selfgit._snapshot_hint)
        stamp = self.file.stat()
        replacement = self.root / 'other'
        replacement.write_bytes(b'next\n')
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        replacement.replace(self.file)
        saved = selfgit.safety_point('replacement')
        self.assertEqual(self.git('show', saved + ':foo.py'), b'next')
        key, _, ns = selfgit._snapshot_hint
        self.file.write_bytes(b'fresh\n')
        with patch.object(selfgit, '_snapshot_hint', (key, b'broken', ns)):
            after = selfgit.safety_point('bad hint')
        self.assertEqual(self.git('show', after + ':foo.py'), b'fresh')

    def test_stranded_lock_and_staged_changes(self):
        git = self.root / '.git'
        old = git / f'praxis-snapshot-index-{os.getpid()}.lock'
        old.write_bytes(b'stranger')
        self.file.write_bytes(b'staged\n')
        self.git('add', 'foo.py')
        self.file.write_bytes(b'working\n')
        (self.root / 'new.py').write_bytes(b'new\n')
        index = (git / 'index').read_bytes()
        head = self.git('rev-parse', 'HEAD')
        saved = selfgit.safety_point('save')
        self.assertTrue(saved)
        self.assertEqual(self.git('show', saved + ':foo.py'), b'working')
        self.assertEqual(self.git('show', saved + ':new.py'), b'new')
        self.assertEqual(index, (git / 'index').read_bytes())
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)
        self.assertEqual(self.file.read_bytes(), b'working\n')
        self.assertEqual(old.read_bytes(), b'stranger')
        self.assertEqual(list(git.glob('praxis-snapshot-*')), [old])

    def test_threads_use_distinct_indexes(self):
        self.file.write_bytes(b'working\n')
        normal = selfgit._snapshot_to
        seen = []
        barrier = threading.Barrier(2)
        def snapshot(path, note):
            seen.append(path)
            barrier.wait(timeout=12)
            return normal(path, note)
        with patch.object(selfgit, '_snapshot_to', snapshot), concurrent.futures.ThreadPoolExecutor(2) as pool:
            refs = list(pool.map(selfgit.safety_point, ('save one', 'save two')))
        self.assertEqual(len(set(seen)), 2)
        self.assertTrue(all(refs))
        self.assertFalse(any(path.parent.exists() for path in seen))
        self.assertEqual(len(selfgit.list_safety_points()), 2)

    def test_ref_failure_cannot_report_success(self):
        self.file.write_bytes(b'working\n')
        original = selfgit._git
        def fail(*args):
            if args[0] == 'update-ref':
                return subprocess.CompletedProcess(args, 1)
            return original(*args)
        with patch.object(selfgit, '_git', fail):
            self.assertIsNone(selfgit.safety_point('broken ref'))
        self.assertFalse(selfgit.list_safety_points())
        self.assertFalse(list((self.root / '.git').glob('praxis-snapshot-*')))


class Imports(Repo):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(fi, '_import_memo', fi.OrderedDict()))
        self.test = self.root / 'test_example.py'
        self.test.write_bytes(b'import foo\n')

    def impact(self):
        return fi.impact(self.root, ['foo.py'])

    def test_same_size_and_timestamp(self):
        self.assertEqual(self.impact()['tests'], ['test_example.py'])
        stamp = self.test.stat()
        with patch.object(ast, 'parse', wraps=ast.parse) as parse:
            self.impact()
            self.assertEqual(parse.call_count, 0)
            self.test.write_bytes(b'import bar\n')
            os.utime(self.test, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(self.impact()['tests'], [])
            self.assertEqual(parse.call_count, 1)
        self.test.write_bytes(b'import 4\n')
        self.assertIn(self.test.name, self.impact()['parse_errors'])
        self.test.write_bytes(b'import foo\n')
        self.assertEqual(self.impact()['tests'], [self.test.name])

    def test_rebuild_graph_after_rename_and_delete(self):
        self.git('add', 'test_example.py')
        self.assertEqual(self.impact()['tests'], [self.test.name])
        self.test.rename(self.root / 'test_new.py')
        self.assertEqual(self.impact()['tests'], ['test_new.py'])
        self.assertFalse(fi.impact(self.root, ['foo.py'], budget=fi.Budget(files=1))['complete'])
        (self.root / 'test_new.py').unlink()
        self.assertFalse(self.impact()['tests'])

    @unittest.skipIf(os.name == "nt", "requires POSIX symlinks")
    def test_outside_and_dangling_links(self):
        other = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'test_link.py'
        other.write_bytes(b'import foo\n')
        (self.root / 'test_link.py').symlink_to(other)
        self.assertNotIn(other, fi.source_files(self.root))
        other.unlink()
        self.assertNotIn(other, fi.source_files(self.root))

    def test_import_statements_in_nested_suites(self):
        code = b"""async def f():
    async with x:
        from .a import one
    try:
        for i in seq:
            import b, c
        else:
            import d
    except* ValueError:
        from e import two
    finally:
        match flag:
            case 1:
                class Local:
                    import g
    if x:
        from . import child
    else:
        import h
"""
        self.assertEqual(fi._imports(code, 'sample.py'), set('abcdegh'))

    def test_concurrent_bound(self):
        def read(i):
            name = 'dep' + str(i)
            self.assertEqual(fi._imports(('import ' + name).encode(), 'foo.py'), {name})
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(read, range(2090)))
        self.assertEqual(len(fi._import_memo), 2048)
