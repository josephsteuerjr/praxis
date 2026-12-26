"""Offline synthetic Git protocol fixtures. No repository, profile or network required."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_slice as export


COMMIT = 'e' * 40


def record(name, data=b'fixture', mode='100644'):
    return f'{mode} blob {export.blob_id(data)}\t{name}\0'.encode()


def blob(data):
    return f'{export.blob_id(data)} blob {len(data)}\n'.encode() + data + b'\n'


class Slice(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.dest = root / 'private-slice'
        self.source = root / 'fake-monorepo'
        self.source.mkdir()
        swap = patch.object(export, 'ROOT', self.source)
        swap.start()
        self.addCleanup(swap.stop)
        self.base = b''.join(record(n) for n in sorted(export.REQUIRED))
        self.data = blob(b'fixture') * len(export.REQUIRED)

    def run_export(self, extra, payload, *, code=0):
        process = MagicMock()
        process.__enter__.return_value = process
        process.stdin = MagicMock()
        process.stdout = io.BytesIO(self.data + payload)
        process.wait.return_value = code
        with patch.object(export.subprocess, 'check_output', side_effect=[b'commit\n', self.base + extra]) as git, \
             patch.object(export.subprocess, 'Popen', return_value=process):
            total = export.export(COMMIT, self.dest)
        args = git.call_args.args[0]
        self.assertEqual(args[args.index('--') - 1], COMMIT)
        self.assertEqual(set(args[args.index('--') + 1:]), {
            *export.FILES, 'desk', 'praxis', 'helene/core', '.github/workflows', 'release/embedded-relay'})
        return total, [c.args[0].decode().strip() for c in process.stdin.write.call_args_list]

    def test_exact_bytes_modes_and_no_mirror_identity(self):
        factory = 'desk/resources/soul/skills/команда.md'
        data = b'non-text\r\n\0\xff'
        secret = b'not a source'
        total, asked = self.run_export(record(factory, data, '100755') +
                                       record('praxis/soul/VOICE.md', secret) +
                                       record('desk/praxis-window/frontend.py', secret) +
                                       record('praxis/AGENTS.md', secret), blob(data))
        self.assertNotIn(export.blob_id(secret), asked)
        self.assertEqual(len(export.REQUIRED) + 1, total)
        manifest = json.loads((self.dest / 'slice.json').read_bytes())
        self.assertEqual(manifest['input_commit'], COMMIT)
        self.assertEqual(manifest['files'][factory], ['100755', export.blob_id(data)])
        source = self.dest / 'source'
        self.assertEqual((source / factory).read_bytes(), data)
        if os.name != 'nt':
            self.assertEqual((source / factory).stat().st_mode & 0o777, 0o755)
        self.assertEqual({p.relative_to(source).as_posix() for p in source.rglob('*') if p.is_file()},
                         {*export.REQUIRED, factory})
        self.assertFalse((source / '.git').exists())

    def test_name_gate_precedes_all_blob_requests(self):
        for extra in (record('workspace/excluded'), record('AGENTS.md'), record('unrelated/copy.py'),
                      record('desk/localharness/auth.json'), record('desk/workspace/a.py'),
                      record('desk/resources/soul/profiles/x'), record('helene/core/memory/x'),
                      record('praxis/.env'), record('desk/localharness/link', mode='120000'),
                      record('desk/Cafe\u0301/a') + record('desk/Caf\u00e9/b'),
                      record('desk/Lib/x') + record('desk/lib/y'), record('desk/server/../bad'),
                      record('desk/foo?bar'), record('desk/app/package.json')):
            with self.subTest(extra=extra), patch.object(export.subprocess, 'check_output',
                    side_effect=[b'commit\n', self.base + extra]), patch.object(export.subprocess, 'Popen') as batch:
                with self.assertRaises(ValueError):
                    export.export(COMMIT, self.dest)
                batch.assert_not_called()
                self.assertFalse(self.dest.exists())

    def test_release_privacy_and_read_errors_leave_no_slice(self):
        token = b'ghp_' + b'x' * 36
        with self.assertRaisesRegex(ValueError, 'Credential-shaped') as err:
            self.run_export(record('desk/example.py', token), blob(token))
        self.assertNotIn(token.decode(), str(err.exception))
        for payload in (b'', blob(b'fixture')[:-1], blob(b'fixture').replace(b'fixture', b'changed')):
            with self.assertRaises(ValueError):
                self.run_export(record('desk/example.py'), payload)
        with self.assertRaises(RuntimeError):
            self.run_export(b'', b'', code=1)
        self.assertEqual(list(self.dest.parent.iterdir()), [self.source])

    def test_fixed_revision_new_destination_and_kit_closure_required(self):
        with self.assertRaisesRegex(ValueError, 'Missing release inputs'):
            export.select(self.base.replace(record('desk/remote/package-lock.json'), b''))
        self.dest.mkdir()
        with patch.object(export.subprocess, 'check_output') as git:
            for destination in (self.dest, self.source / 'new'):
                with self.assertRaises(ValueError):
                    export.export(COMMIT, destination)
            with self.assertRaises(ValueError):
                export.inventory('HEAD')
            git.assert_not_called()


if __name__ == '__main__':
    unittest.main()
