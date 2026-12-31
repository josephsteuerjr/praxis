"""The only copy of a removed 3.9 peer must outlive every folder switch."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import t_clean_switch_0511 as clean_fixture
import t_portable_retirement_3110 as trial_fixture
from localharness import clean_update as clean, clean_startup, first_start, first_start_assets, portable_profile
from localharness.package_notice import read


HISTORY = 'mira-20261231T000000Z/data/memory/groups/history.jsonl'
BYTES = b'only archived memory\x00\xff\n'


def archive(path):
    entry = path/HISTORY
    entry.parent.mkdir(parents=True)
    entry.write_bytes(BYTES)
    (entry.parents[3]/'helene.json').write_bytes(b'{"tree":"data"}\n')
    (entry.parents[3]/'empty').mkdir()
    return first_start_assets.snapshot(path)


class CleanAttic(unittest.TestCase):
    def setUp(self):
        self.fx = clean_fixture.CleanSwitch()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.old, self.new = self.fx.old, self.fx.new
        self.source = self.old/'agents-attic'
        self.removed = portable_profile.peer_root()/'removed'
        self.assertTrue(self.removed.is_relative_to(self.fx.base))

    def test_old_sidecar_and_refresh_do_not_need_new_moves(self):
        value = self.fx.prepare()
        binding = clean.relocation_binding(value)
        self.assertEqual(value['moves'], [])
        expected = archive(self.source)  # Not selected by 3.9 preparation.
        value = clean_startup._refresh_settings(self.old, self.new, value)
        self.assertEqual(binding, clean.relocation_binding(value))
        clean.relocate(self.old, self.new, value)
        note = clean.finish(self.old, self.new, self.fx.acknowledge(value))
        self.assertFalse(self.old.exists())
        saved = Path(note['retained_attics'][str(self.source)])
        self.assertEqual(saved.parent, self.removed)
        self.assertEqual(first_start_assets.snapshot(saved), expected)

    def test_copy_interruption_and_retry_after_startup(self):
        value = self.fx.prepare()
        clean.relocate(self.old, self.new, value)
        expected = archive(self.source)  # Covers a resumed older relocation too.
        note = self.fx.acknowledge(value)
        def interrupt(source, staged, snapshot):
            staged.mkdir()
            (staged/'partial').write_bytes(b'incomplete')
            raise InterruptedError('during copy')
        with patch.object(first_start_assets, 'copy_asset', side_effect=interrupt):
            with self.assertRaisesRegex(InterruptedError, 'during copy'):
                clean.finish(self.old, self.new, note)
        self.assertEqual(first_start_assets.snapshot(self.source), expected)
        self.assertFalse(list(self.removed.iterdir()))
        # A second interruption after successful publication but before deletion.
        with self.assertRaises(InterruptedError):
            clean.finish(self.old, self.new, read(self.new/'python-migration.json'),
                         stopped=lambda: any(self.removed.iterdir()))
        self.assertEqual(first_start_assets.snapshot(self.source), expected)
        [saved] = self.removed.iterdir()
        self.assertEqual(first_start_assets.snapshot(saved), expected)
        clean.finish(self.old, self.new, read(self.new/'python-migration.json'))
        self.assertFalse(self.old.exists())
        self.assertEqual(list(self.removed.iterdir()), [saved])
        self.assertEqual(first_start_assets.snapshot(saved), expected)

    def test_seed_copy_is_independent_and_launch_rollback_keeps_original(self):
        expected = archive(self.source)
        value = clean.prepare(self.old, self.new, seed_adoption=True)
        clean.relocate(self.old, self.new, value)
        clean.restore(value)
        [saved] = self.removed.iterdir()
        self.assertEqual(first_start_assets.snapshot(self.source), expected)
        (self.source/HISTORY).write_bytes(b'changed later')
        self.assertEqual(first_start_assets.snapshot(saved), expected)

    def test_seed_primary_never_falls_back_to_copy_on_failed_rename(self):
        source = self.old/'data'
        target = self.fx.base/'permanent/data'
        source.mkdir(); (source/'memory').write_bytes(BYTES)
        value = {'note': {'seed_adoption': True, 'old_data_paths': [str(source)]}}
        with patch.object(clean.os, 'rename', side_effect=PermissionError('locked')), \
             patch.object(clean.shutil, 'move', side_effect=AssertionError('copy fallback')):
            with self.assertRaises(PermissionError):
                clean._move_retained(value, source, target)
        self.assertEqual((source/'memory').read_bytes(), BYTES)
        self.assertFalse(target.exists())

    def test_conflicting_copy_never_overwrites_or_authorizes_deletion(self):
        expected = archive(self.source)
        value = self.fx.prepare()
        clean.relocate(self.old, self.new, value)
        [saved] = self.removed.iterdir()
        (saved/HISTORY).write_bytes(b'user edited this copy')
        with self.assertRaisesRegex(ValueError, 'archive differs'):
            clean.finish(self.old, self.new, self.fx.acknowledge(value))
        self.assertEqual((saved/HISTORY).read_bytes(), b'user edited this copy')
        self.assertEqual(first_start_assets.snapshot(self.source), expected)


class TrialAttic(unittest.TestCase):
    def test_unreceipted_archive_is_not_a_primary_or_unclaimed_deletion(self):
        fixture = trial_fixture.fixture.FirstStart()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        old, active = fixture.old()
        attic = old/'agents-attic'
        expected = archive(attic)
        configs = first_start.configurations([old], fixture.places)
        sources = first_start.data_sources([old], configs, fixture.places)
        self.assertEqual(sources, [active])
        with self.assertRaises(ValueError):
            first_start.guard_cleanup_data([old], fixture.places, sources)
        self.assertEqual(first_start_assets.snapshot(attic), expected)
        # Also protect configuration and birth seed without a data directory.
        sibling = old/'_state/attic'
        sibling.mkdir(parents=True)
        (sibling/'soul-seed.md').write_bytes(b'unstarted')
        with self.assertRaises(ValueError):
            first_start.guard_cleanup_data([old], fixture.places, [active, attic])

    def test_batch_keeps_wrapped_program_and_wrapper_archives(self):
        fixture = trial_fixture.PortableRetirement()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        scenario = fixture._scenario()
        member = scenario.programs[-1]
        attic = member/'agents-attic'
        sibling = member.parent/'_state/attic'
        expected = {str(p): archive(p) for p in (attic, sibling)}
        result = fixture._commit(scenario.value)
        self.assertFalse(member.parent.exists())
        for source, contents in expected.items():
            saved = Path(result['retained_attics'][source])
            self.assertEqual(saved.parent, portable_profile.peer_root(fixture.data)/'removed')
            self.assertEqual(first_start_assets.snapshot(saved), contents)


if __name__ == '__main__':
    unittest.main()
