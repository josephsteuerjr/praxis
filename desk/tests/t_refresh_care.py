"""Background compact refresh owns one thread, cooldown and shutdown."""
import contextvars
from pathlib import Path
import sys
import threading
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'localharness'))
from refresh_care import RefreshCare


class CareTests(unittest.TestCase):
    def test_runs_off_requester_and_coalesces_canonical_place(self):
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        seen = []
        value = contextvars.ContextVar('refresh-test', default='missing')
        def debt(place):
            seen.append((place, threading.get_ident(), value.get()))
            entered.set()
            self.assertTrue(release.wait(3))
            return {'unresolved_group_count': 1}
        def refresh(place, **kw):
            seen.append((place, kw))
            done.set()
            return {'ok': True}
        life = SimpleNamespace(place_key=lambda _: 'canonical', refresh_debt=debt, refresh_compacts=refresh)
        care = RefreshCare(life).start()
        try:
            token = value.set('request-context')
            try:
                self.assertTrue(care.request('topic'))
            finally:
                value.reset(token)
            self.assertTrue(entered.wait(3))
            self.assertFalse(care.request('same-place'))
            self.assertNotEqual(seen[0][1], threading.get_ident())
            self.assertEqual(seen[0][2], 'request-context')
            release.set()
            self.assertTrue(done.wait(3))
            self.assertEqual(seen[1], ('canonical', {'max_chunks': 1}))
        finally:
            release.set()
            self.assertTrue(care.stop())
        self.assertFalse(care.request('after-stop'))

    def test_stop_during_debt_prevents_later_model_refresh(self):
        entered, release = threading.Event(), threading.Event()
        called = []
        def debt(place):
            entered.set()
            self.assertTrue(release.wait(3))
            return {'unresolved_group_count': 1}
        life = SimpleNamespace(place_key=str, refresh_debt=debt,
                               refresh_compacts=lambda *a, **kw: called.append(a))
        care = RefreshCare(life).start()
        care.request('a')
        self.assertTrue(entered.wait(3))
        self.assertTrue(care.request('b'))
        self.assertFalse(care.stop(timeout=0))
        release.set()
        self.assertTrue(care.stop())
        self.assertEqual(called, [])

    def test_cooldown_and_disabled_policy(self):
        life = SimpleNamespace(place_key=str)
        clock = [10.0]
        care = RefreshCare(life, cooldown=10, clock=lambda: clock[0])
        self.assertTrue(care.request('a'))
        with care._condition:
            care._pending.clear()
        self.assertFalse(care.request('a'))
        clock[0] = 20
        self.assertTrue(care.request('a'))
        self.assertTrue(care.stop())
        disabled = RefreshCare(life, cooldown=0)
        self.assertFalse(disabled.request('a'))
        self.assertTrue(disabled.stop())


class SavedArchiveTests(unittest.TestCase):
    def test_only_explicitly_enabled_saved_epoch_runs_in_its_own_context(self):
        from unittest.mock import patch
        import os
        import epoch_repair as repair
        import frame_epoch
        import memory_life
        from localharness import runner

        care = RefreshCare(memory_life, cooldown=1)
        tape = dict(v=4, n=5, scope=dict(peer_id="origin"))
        selected = dict(tape, complete=True, capacity=dict(within=True, chars=81, cap=100))
        with (patch.object(runner, "_life", memory_life),
              patch.object(runner, "_refresh_care", care),
              patch.object(memory_life, "compact_if_due", return_value={}),
              patch.object(memory_life, "place_key", return_value="canonical"),
              patch.object(memory_life, "refresh_debt", return_value={}),
              patch.object(repair, "_HINTS", {"other": (3, {})}),
              patch.object(repair, "_COOLDOWN", {}),
              patch.object(repair, "_saved_archive", return_value=selected),
              patch.object(repair, "check_archive") as check,
              patch.object(frame_epoch, "room_enabled", return_value=True),
              patch.object(frame_epoch, "load", return_value=dict(tape=tape)) as loaded,
              patch.dict(os.environ, {repair.LEVER: "0", repair._EARLY: "1", repair.EARLY_REPAIR: "1"})):
            runner._compact("origin")
            context, chat = care._pending["canonical"]
            context.run(care._pay, "canonical", chat)
            loaded.assert_not_called()
            check.assert_not_called()
            os.environ[repair.LEVER] = "1"
            context.run(care._pay, "canonical", chat)
            loaded.assert_called_once_with("origin")
            check.assert_called_once_with(("origin", 5, tape["scope"]))
            self.assertEqual(repair.next_archive_check(), ("other", 3, {}))


if __name__ == '__main__':
    unittest.main()
