"""Explorer's Extract All wrapper must remain disposable after a desktop update."""
import os
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import t_desktop_update400 as desktop
from localharness import desktop_layout, program_state as state, upstream_recovery
from localharness.package_notice import read, write


class ManualParent(unittest.TestCase):
    def test_only_matching_explorer_wrappers_are_skipped(self):
        base = Path(__file__).resolve().parent
        with patch.object(state, 'os', SimpleNamespace(name='nt')):
            for name in ('Portable-Helene-4.0.1', 'Portable-Helene-4.0.1 (1)', 'portable-helene-4.0.1 (12)'):
                old = base/name/'Helene 4.0.1'
                self.assertEqual(state.staging(old, 'test', folder_switch=True), base/'Helene-update-test')
                self.assertFalse(state.temporary_stage(old, old.parent/'Helene-update-test'))
            for name in ('My Helene builds', 'Portable-Helene-4.0.2', 'Portable-Helene-4.0.1 backup',
                         'Portable-Helene-4.0.1 (0)', 'Helene 4.0.1'):
                old = base/name/'Helene 4.0.1'
                self.assertEqual(state.staging(old, 'test', folder_switch=True), old.parent/'Helene-update-test')
            self.assertEqual(state._release_parent(base/'Helene 4.0.1'), base)
            self.assertEqual(state._release_parent(base/'Helene-4.0.0 (1)/Helene'), base)
            self.assertEqual(state._release_parent(base/'Helene 4.0.1 (2)/Helene'), base)

    def fixture(self, version):
        f = desktop.DesktopUpdates('runTest')
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.old = f.downloads/('Helene '+version)
        if os.name == 'nt':
            f.old = f.downloads/('Portable-Helene-'+version+' (1)')/f.old.name
        return f

    def test_install_resume_and_reopen_without_previous_extraction(self):
        f = self.fixture('4.0.0')
        archive = f.fixture('clean')
        args = f.prepare(archive, 'clean')
        with patch.object(desktop.updates, '_extract', side_effect=AssertionError('duplicate extraction')):
            self.assertEqual(f.prepare(archive, 'clean').new, args.new)
        f.finish(args)
        shutil.rmtree(f.old.parent if os.name == 'nt' else f.old)
        desktop_layout.prepare(args.new)
        self.assertEqual(read(f.desktop/'helene.json')['code'], str(args.new/'tree'))
        self.assertEqual((args.new/'tree/agent.py').read_bytes(), b'# test only 4.0.1\n')
        self.assertEqual((f.data/'private').read_bytes(), b'owner memory')

    def test_restore_sealed_upstream_next_to_manual_extraction(self):
        f = self.fixture('4.0.1')
        package = f.package
        def with_setup(root, version):
            (root/'app').mkdir(parents=True)
            (root/'app/helene_setup.py').write_bytes(b'# setup\n')
            package(root, '4.0.1')
        with patch.object(f, 'package', side_effect=with_setup):
            f.fixture('clean')
        job = f.owner.update_job
        job.update(operation='restore_upstream')
        write(desktop.jobs.path(f.data), job)
        self.addCleanup(desktop.updates._update_targets.discard, os.path.normcase(str(f.old)))
        with patch.object(desktop.updates, '_launch_handoff', side_effect=lambda *a:a):
            _, stage, new, _, _ = upstream_recovery.restore_owned(f.owner)
        self.assertEqual(stage, f.downloads/('Helene 4.0.1' if os.name == 'nt' else 'Helene 4.0.1 (2)'))
        self.assertEqual(state.release_operation(f.old, stage), 'recovery-'+job['id'])
        self.assertFalse((new/'tree/author.py').exists())
        self.assertTrue((f.old/'tree/author.py').is_file())

    def test_windows_guide_uses_manual_zip_hint(self):
        root = Path(__file__).resolve().parents[2]
        with patch.object(sys, 'path', [str(root/'desk/installer'), *sys.path]):
            import release_guide
            start = release_guide.desktop_start(root, 'windows', 'windows-x86_64')
        self.assertIn('`Portable-`', start)
        self.assertIn('**helene.exe**', start)


if __name__ == '__main__':
    unittest.main()
