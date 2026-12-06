from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

DESK = Path(__file__).resolve().parents[1]
ROOT = DESK.parent
sys.path[:0] = [str(ROOT / "release"), str(DESK), str(DESK / "installer")]

import build
import portable_refresh


class RuntimeDependencies(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        core = self.source / "helene/core/requirements.txt"
        core.parent.mkdir(parents=True)
        core.write_bytes(b"core==1\n")
        self.donor = self.root / "donor.zip"

    def tearDown(self):
        self.tmp.cleanup()

    def make_donor(self, requirements=b"aiohttp\n"):
        with zipfile.ZipFile(self.donor, "w") as archive:
            archive.writestr("Helene/app/requirements-desk.txt", requirements)
            archive.writestr("Helene/requirements.txt",
                             b"core==1\n# H\xc3\xa9l\xc3\xa8ne channel/runtime\n" + requirements)
            archive.writestr("Helene/runtime/python.exe", b"python")
            archive.writestr("Helene/runtime/Lib/site-packages/existing.py", b"existing = True\n")

    def dependencies(self, requirements):
        module = SimpleNamespace(requirements=lambda flavor: requirements)
        return patch.dict(sys.modules, {"deskpkg": module})

    def test_unchanged_dependencies_keep_donor_runtime(self):
        self.make_donor()
        with self.dependencies(["aiohttp"]):
            overlay, identity = build.dependency_overlay(self.donor, self.source, self.root / "work", "windows")
        self.assertIsNone(overlay)
        self.assertEqual(identity, "")
        self.assertFalse((self.root / "work").exists())

    def test_requirement_order_does_not_need_a_runtime_overlay(self):
        self.make_donor(b"aiohttp\nparamiko==5.0.0\n")
        with self.dependencies(["paramiko==5.0.0", "aiohttp"]), \
                patch.object(build, "_unsatisfied_requirements", return_value=[]):
            overlay, identity = build.dependency_overlay(self.donor, self.source, self.root / "work", "windows")
        self.assertIsNone(overlay)
        self.assertEqual(identity, "")
        self.assertFalse((self.root / "work").exists())

    def test_only_new_pinned_dependencies_enter_the_overlay(self):
        self.make_donor()
        calls = []

        def install(argv, **kwargs):
            calls.append((argv, kwargs))
            target = Path(argv[argv.index("--target") + 1])
            package = target / "playwright/__init__.py"
            package.parent.mkdir(parents=True)
            package.write_bytes(b"__version__ = '1.65.2'\n")
            return subprocess.CompletedProcess(argv, 0)

        with self.dependencies(["aiohttp", "playwright==1.65.2"]), \
                patch.object(build, "_unsatisfied_requirements", return_value=["playwright==1.65.2"]), \
                patch.object(subprocess, "run", side_effect=install):
            overlay, identity = build.dependency_overlay(self.donor, self.source, self.root / "work", "windows")
        self.assertEqual(identity, portable_refresh.digest(overlay / "manifest.json"))
        manifest = json.loads((overlay / "manifest.json").read_text(encoding="utf8"))
        self.assertEqual(manifest["inputs"]["requested"], ["playwright==1.65.2"])
        self.assertEqual(manifest["platform"], "windows")
        replacements, _ = portable_refresh._overlay(overlay, identity, "windows")
        self.assertEqual(list(replacements), ["runtime/Lib/site-packages/playwright/__init__.py"])
        argv = calls[0][0]
        self.assertEqual(argv[-1], "playwright==1.65.2")
        self.assertIn("--only-binary=:all:", argv)
        self.assertEqual(calls[0][1]["env"]["PYTHONNOUSERSITE"], "1")

    def test_changed_versions_require_a_new_native_donor(self):
        self.make_donor(b"playwright==1.64.0\n")
        with self.dependencies(["playwright==1.65.2"]), \
                patch.object(build, "_unsatisfied_requirements", return_value=["playwright==1.65.2"]), \
                patch.object(subprocess, "run") as install:
            with self.assertRaisesRegex(ValueError, "new native donor"):
                build.dependency_overlay(self.donor, self.source, self.root / "work", "windows")
        install.assert_not_called()

    def test_changed_core_version_is_not_hidden_by_desk_overlay(self):
        self.make_donor()
        (self.source / "helene/core/requirements.txt").write_bytes(b"core==2\n")
        with self.dependencies(["aiohttp"]), \
                patch.object(build, "_unsatisfied_requirements", return_value=["core==2"]), \
                patch.object(subprocess, "run") as install:
            with self.assertRaisesRegex(ValueError, "new native donor"):
                build.dependency_overlay(self.donor, self.source, self.root / "work", "windows")
        install.assert_not_called()

    def test_already_satisfied_new_core_dependency_needs_no_overlay(self):
        self.make_donor()
        with (self.source / "helene/core/requirements.txt").open("ab") as core:
            core.write(b"urllib3>=2.2,<3\n")
        with self.dependencies(["aiohttp"]), \
                patch.object(build, "_unsatisfied_requirements", return_value=[]), \
                patch.object(subprocess, "run") as install:
            overlay, identity = build.dependency_overlay(self.donor, self.source, self.root / "work", "windows")
        self.assertIsNone(overlay)
        self.assertEqual(identity, "")
        install.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
