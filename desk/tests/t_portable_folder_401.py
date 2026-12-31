"""One desktop build, two ZIP roots. Only tiny synthetic inputs; no git/network."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'release'), str(ROOT/'desk')]
import kit
import portable_folder
from localharness import parallel_files, python_updates


class Pipe(io.BytesIO):
    def seekable(self):
        return False

    def seek(self, *args):
        raise io.UnsupportedOperation('write-only pipe')


class PortableFolder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.source = self.base/'Helene-4.0.1.zip'
        self.manual = self.base/('Portable-' + self.source.name)
        self.meta = {'format':'helene-python-app.v1', 'delivery':'portable', 'desktop_profile':'helene-desktop-profile.v1',
                     'target':'windows-x86_64', 'version':'4.0.1'}

    def build(self, *, extra=None, streaming=False):
        output = Pipe() if streaming else io.BytesIO()
        with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr('Helene/python-app.json', json.dumps(self.meta))
            for name, mode, content in [('Helene/', 0o40755, b''), ('Helene/helene.exe', 0o100755, b'program'),
                    ('Helene/runtime/', 0o40755, b''), ('Helene/runtime/я', 0o100644, b'data'*300000)]:
                item = zipfile.ZipInfo(name)
                item.create_system = 3
                item.external_attr = (mode << 16) | (0x12 if name == 'Helene/runtime/' else 0)
                item.compress_type = zipfile.ZIP_STORED if name.endswith('.exe') else zipfile.ZIP_DEFLATED
                with z.open(item, 'w', force_zip64=True) as f:
                    f.write(content)
            if extra:
                z.writestr(extra, b'outside')
        self.source.write_bytes(output.getvalue())

    def test_cli_and_api_change_only_folder_and_keep_legacy_extraction(self):
        self.build(streaming=True)
        original = self.source.read_bytes()
        subprocess.run([sys.executable, '-IB', str(ROOT/'release/portable_folder.py'), self.source],
                       check=True, stdout=subprocess.PIPE)
        with patch.object(zipfile, '_get_compressor', side_effect=AssertionError('unexpected recompression')):
            again = portable_folder.repack(self.source, self.base/'second.zip', '4.0.1')
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(again.read_bytes(), self.manual.read_bytes())
        with zipfile.ZipFile(self.source) as old, zipfile.ZipFile(self.manual) as new:
            self.assertEqual(new.namelist(), [n.replace('Helene/', 'Helene 4.0.1/', 1) for n in old.namelist()])
            for a, b in zip(old.infolist(), new.infolist(), strict=True):
                self.assertEqual((a.external_attr, a.compress_type, old.read(a)), (b.external_attr, b.compress_type, new.read(b)))
            new.extractall(self.base/'manual')
        self.assertEqual((self.base/'manual/Helene 4.0.1/helene.exe').read_bytes(), b'program')
        parallel_files.extract(self.source, self.base/'updater', workers=1)
        self.assertEqual((self.base/'updater/Helene/helene.exe').read_bytes(), b'program')
        with self.assertRaises(FileExistsError):
            portable_folder.repack(self.source, self.manual, '4.0.1')

    def test_wrong_version_server_or_unexpected_member_leaves_no_asset(self):
        self.build()
        with self.assertRaises(ValueError):
            portable_folder.repack(self.source, self.manual, '4.0.2')
        for extra in ('Other/program', 'Helene/../outside', 'Helene//file', None):
            self.meta['server'] = extra is None
            self.build(extra=extra)
            with self.assertRaises(ValueError):
                portable_folder.repack(self.source, self.manual, '4.0.1')
            self.assertFalse(self.manual.exists())

    def test_kit_stage_and_retry_include_one_manual_per_desktop_not_server_or_source(self):
        self.build()
        edition = self.base/'edition'
        (edition/'desk/app').mkdir(parents=True)
        (edition/'desk/app/package.json').write_text('{"version":"4.0.1"}')
        src = self.base/'Helene-4.0.1-source.zip'
        src.write_bytes(b'source')
        server = self.base/'Helene-4.0.1-server-linux-arm64.zip'
        server.write_bytes(b'server')
        targets = {'windows-x86_64':self.source, 'server-linux-arm64':server}
        for target, path in targets.items():
            (self.base/(target+'.json')).write_text(json.dumps({'target':target, 'source_commit':'c'*40,
                'size':path.stat().st_size, 'asset':path.name, 'sha256':kit.digest(path)}))
        with patch.object(kit, 'output_source', return_value=(src, 'c'*40)):
            for _ in range(2):
                kit.publish(edition, self.base, targets, self.base/'stage', None, 'https://example.invalid')
        stage = self.base/'stage/v4.0.1'
        names = {self.source.name, self.manual.name, src.name, server.name}
        feed = json.loads((stage/'release.json').read_bytes())
        self.assertEqual({a['name'] for a in feed['assets']}, names)
        self.assertEqual(set((stage/'SHA256SUMS').read_text().splitlines()), {kit.digest(stage/n)+'  '+n for n in names})
        owner = type('Owner', (), {'root':self.base/'current'})()
        owner.root.mkdir()
        (owner.root/'python-app.json').write_text(json.dumps(dict(self.meta, version='4.0.0')))
        with patch.object(python_updates, 'request_json', return_value=feed):
            chosen = python_updates.update_check(owner, 'https://example.invalid')
        self.assertEqual(chosen['url'], 'https://example.invalid/v4.0.1/Helene-4.0.1.zip')
        self.assertEqual(chosen['sha256'], kit.digest(self.source))


if __name__ == '__main__':
    unittest.main()
