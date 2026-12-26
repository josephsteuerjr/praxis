"""Synthetic, offline regressions for the local AbstractDL edit advisory."""
import asyncio
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
from threading import Event
import unittest
from unittest.mock import AsyncMock, Mock, patch

from core import events as core_events
import keat_live
import moderation_edit_advisory as advisory
from test_deep_group_context import TempGroupMemory, _EditedMessage, _LiveEvent, runner

SPAM = "Предлагаю заработать 5000 ₽, пишите в личку."


class AdvisoryShutdownTests(unittest.TestCase):
    def test_normal_exit_is_bounded_while_receipt_write_is_blocked(self):
        # Exercise submit -> detector -> real receipt staging, not a fake worker.
        # No os._exit, release signal, explicit shutdown, or join in the child:
        # returning from __main__ must suffice even with a write still wedged.
        script = textwrap.dedent('''\
            from pathlib import Path
            import sys
            from threading import Event
            import moderation_edit_advisory as advisory

            entered = Event()
            never_release = Event()
            original = advisory.tempfile.NamedTemporaryFile

            class BlockedWrite:
                def __enter__(self):
                    self.stream = original(mode="wb", dir=advisory.RECEIPT_DIR,
                                           prefix=".receipt-", suffix=".tmp", delete=False)
                    self.name = self.stream.name
                    return self

                def write(self, payload):
                    assert payload and len(payload) <= advisory._MAX_RECEIPT_BYTES
                    print("WRITE_BLOCKED", flush=True)
                    entered.set()
                    never_release.wait()
                    raise AssertionError("blocked write unexpectedly released")

                def __exit__(self, *args):
                    self.stream.close()

            advisory.RECEIPT_DIR = Path(sys.argv[1])
            advisory.tempfile.NamedTemporaryFile = lambda **kwargs: BlockedWrite()
            advisory.submit(message_id=1, sender_id=10, source_id="shutdown:edit",
                            text="Предлагаю заработать 5000 ₽, пишите в личку.")
            if not entered.wait(2):
                raise AssertionError("receipt write was not reached")
            assert not never_release.is_set()
            print("MAIN_RETURNING", flush=True)
        ''')
        with tempfile.TemporaryDirectory() as directory:
            receipts = Path(directory) / "receipts"
            child = subprocess.Popen(
                [sys.executable, "-c", script, str(receipts)],
                cwd=Path(advisory.__file__).resolve().parent,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                stdout, stderr = child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                stdout, stderr = child.communicate(timeout=5)
                self.fail(f"normal exit exceeded 5s with blocked receipt write: {stdout!r} {stderr!r}")
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0, stderr)
            self.assertEqual(stdout.splitlines(), ["WRITE_BLOCKED", "MAIN_RETURNING"])
            # Abrupt daemon termination can leave an owned stage, never a
            # partially published receipt. The existing cap counts this orphan.
            self.assertEqual(list(receipts.glob("*.json")), [])
            self.assertEqual(len(list(receipts.glob(".receipt-*.tmp"))), 1)


class EditAdvisoryTests(TempGroupMemory, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.receipts = self.base / "edit-advisories"
        self.worker = advisory._AdvisoryWorker()
        self.life = Mock(wraps=runner.memory_life.record_message)
        self.hot = Mock(wraps=runner.memory_life.note_message_revision)
        self.revise_recent = Mock(wraps=runner._revise_recent_message)
        self.refresh = AsyncMock(return_value=False)
        self.arm = Mock()
        self.emit = Mock(side_effect=AssertionError("advisory must not emit a core event"))
        for obj, attr, value in (
            (advisory, "RECEIPT_DIR", self.receipts),
            (advisory, "_WORKER", self.worker),
            (keat_live, "invalidate_native", Mock()),
            (runner, "_group_archive_enabled", Mock(return_value=True)),
            (runner, "_known_forum", Mock(return_value=False)),
            (runner.rooms, "is_allowed", Mock(return_value=True)),
            (runner.rooms, "effective_mode", Mock(return_value="normal")),
            (runner.memory_life, "record_message", self.life),
            (runner.memory_life, "note_message_revision", self.hot),
            (runner.telegram_followups.LEDGER, "revise_response", Mock(return_value=None)),
            (runner, "_refresh_group_wake_context_offloop", self.refresh),
            (runner, "_revise_recent_message", self.revise_recent),
            (runner, "_arm", self.arm),
            (core_events, "emit", self.emit),
        ):
            self.enterContext(patch.object(obj, attr, value))
        self.addCleanup(self.join_worker)

    @staticmethod
    def event(mid, text, peer=advisory.TARGET_PEER_ID):
        message = _EditedMessage(mid, text)
        message.reply_to = message.reply_to_msg_id = None
        event = _LiveEvent(message)
        event.chat_id = peer
        return event

    def join_worker(self):
        with self.worker.lock:
            thread = self.worker.thread
        if thread is not None:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

    async def drain(self):
        await asyncio.to_thread(self.join_worker)

    def rows(self):
        return [json.loads(p.read_text(encoding="utf-8")) for p in self.receipts.glob("*.json")]

    async def test_admitted_edits_keep_projection_and_signal_once_per_revision(self):
        first = self.event(41, SPAM)
        second = self.event(41, SPAM + " Сегодня.")  # distinct payload, same edit timestamp
        benign = self.event(41, "Поправил опечатку в документации.")
        for event in (first, first, second, second, benign, benign):
            await runner.on_edited(event)
        await self.drain()

        peer = str(advisory.TARGET_PEER_ID)
        self.assertEqual([r["text"] for r in runner.group_context.iter_records(peer)],
                         [first.message.message, second.message.message, benign.message.message])
        self.assertIn(benign.message.message, runner._buf[peer][-1])
        self.assertEqual(self.life.call_count, 3)
        self.assertEqual(self.hot.call_count, 3)
        self.assertEqual(self.refresh.await_count, 3)
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["revision_source_id"] for r in rows},
                         {call.kwargs["source_id"] for call in self.life.call_args_list[:2]})
        for row in rows:
            self.assertEqual(set(row), {"peer_id", "message_id", "sender_id", "revision_source_id",
                                        "verdict", "matched_features"})
            self.assertEqual(row["message_id"], 41)
            self.assertEqual(row["verdict"], "review")
            self.assertIn("commercial_offer", row["matched_features"])
        self.emit.assert_not_called()
        self.arm.assert_not_called()

    async def test_advisory_storage_cannot_delay_edit_completion_or_normal_rearm(self):
        entered = Event()
        release = Event()

        def failed_write(*args):
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError("test did not release the advisory worker")
            raise OSError("synthetic storage failure")

        self.refresh.return_value = True  # existing pending wake was refreshed
        with patch.object(advisory, "_write_receipt", side_effect=failed_write):
            with self.assertLogs(advisory.__name__, level="WARNING") as logged:
                try:
                    await asyncio.wait_for(runner.on_edited(self.event(42, SPAM)), timeout=2)
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    peer = str(advisory.TARGET_PEER_ID)
                    self.assertIn(SPAM, runner._buf[peer][-1])
                    self.assertEqual(list(runner.group_context.iter_records(peer))[0]["text"], SPAM)
                    self.life.assert_called_once()
                    self.hot.assert_called_once()
                    self.refresh.assert_awaited_once()
                    self.arm.assert_called_once_with(peer)
                    self.emit.assert_not_called()
                finally:
                    release.set()
                    await self.drain()
            self.assertEqual(logged.output, [
                "WARNING:moderation_edit_advisory:local edit advisory failed for message=42"])
        self.assertEqual(self.rows(), [])

    async def test_non_target_and_outgoing_edits_do_not_submit(self):
        outgoing = self.event(43, SPAM)
        outgoing.message.out = True
        with patch.object(advisory, "submit", wraps=advisory.submit) as submit:
            await runner.on_edited(outgoing)
            await runner.on_edited(self.event(44, SPAM, peer=-1001))
        submit.assert_not_called()
        self.assertEqual(self.life.call_count, 2)
        self.assertEqual(self.rows(), [])

    async def test_archive_failure_leaves_live_projection_unchanged_without_advisory(self):
        with (patch.object(runner.group_context, "observe_message", side_effect=OSError),
              patch.object(advisory, "submit", wraps=advisory.submit) as submit,
              self.assertLogs(runner.log, level="ERROR")):
            await runner.on_edited(self.event(46, SPAM))
        submit.assert_not_called()
        self.life.assert_called_once()
        self.hot.assert_called_once()
        self.refresh.assert_awaited_once()
        self.assertEqual(self.rows(), [])

    async def test_hot_projection_exception_keeps_stock_path_without_advisory(self):
        self.refresh.return_value = True
        for mid, failed_step in enumerate(("note_message_revision", "_sync_buffer_from_hot"), 50):
            with self.subTest(step=failed_step):
                for mock in (self.life, self.hot, self.revise_recent, self.refresh, self.arm):
                    mock.reset_mock()
                target = runner.memory_life if failed_step == "note_message_revision" else runner
                sync = runner._sync_buffer_from_hot
                with (patch.object(runner, "_sync_buffer_from_hot", wraps=sync) as mirror,
                      patch.object(target, failed_step, side_effect=OSError("projection failure")) as failed,
                      patch.object(advisory, "submit", wraps=advisory.submit) as submit,
                      self.assertLogs(runner.log, level="ERROR") as logged):
                    await runner.on_edited(self.event(mid, SPAM))
                peer = str(advisory.TARGET_PEER_ID)
                failed.assert_called_once()
                self.assertIn("edit hot projection failed", logged.output[0])
                if target is runner.memory_life:
                    mirror.assert_not_called()
                else:
                    self.hot.assert_called_once()
                submit.assert_not_called()
                self.life.assert_called_once()
                self.revise_recent.assert_called_once()
                self.refresh.assert_awaited_once()
                self.arm.assert_called_once_with(peer)
                self.assertIn(SPAM, runner._buf[peer][-1])
                self.assertEqual(list(runner.group_context.iter_records(peer))[-1]["text"], SPAM)
        self.emit.assert_not_called()
        self.assertEqual(self.rows(), [])

    async def test_hot_mirror_internal_read_failure_prevents_advisory(self):
        with (patch.object(runner.memory_life, "hot_records", side_effect=OSError),
              patch.object(advisory, "submit", wraps=advisory.submit) as submit):
            await runner.on_edited(self.event(52, SPAM))
        self.hot.assert_called_once()
        self.refresh.assert_awaited_once()
        submit.assert_not_called()

    async def test_unmatched_hot_revision_does_not_submit_even_if_mirror_syncs(self):
        self.hot.return_value = {"matched": False}
        with (patch.object(runner, "_sync_buffer_from_hot", wraps=runner._sync_buffer_from_hot) as mirror,
              patch.object(advisory, "submit", wraps=advisory.submit) as submit):
            await runner.on_edited(self.event(59, SPAM))
        mirror.assert_called_once()
        self.refresh.assert_awaited_once()
        submit.assert_not_called()

    async def test_handoff_exception_cannot_escape_the_edit_handler(self):
        self.refresh.return_value = True
        with (patch.object(advisory, "submit", side_effect=RuntimeError) as submit,
              self.assertLogs(runner.log, level="WARNING")):
            await runner.on_edited(self.event(53, SPAM))
        submit.assert_called_once()
        self.refresh.assert_awaited_once()
        self.arm.assert_called_once_with(str(advisory.TARGET_PEER_ID))
        self.emit.assert_not_called()

    async def test_atomic_publish_failure_leaves_no_final_or_stage_and_can_retry(self):
        real_link = advisory.os.link
        attempts = []

        def failed_link(stage, final):
            staged = stage.read_bytes()
            final_exists = final.exists()
            # Force a genuine ENOENT at the link syscall, after the real writer
            # has closed the staging file and before publication can occur.
            try:
                real_link(stage, final / "missing-parent")
            except OSError as exc:
                attempts.append((staged, final_exists, exc.errno))
                raise

        kwargs = dict(message_id=54, sender_id=10, source_id="54:edit:synthetic", text=SPAM)
        with (patch.object(advisory.os, "link", side_effect=failed_link) as link,
              self.assertLogs(advisory.__name__, level="WARNING")):
            advisory.submit(**kwargs)
            await self.drain()
        link.assert_called_once()
        (staged, final_exists, error), = attempts
        self.assertEqual(json.loads(staged)["verdict"], "review")
        self.assertFalse(final_exists)
        self.assertEqual(error, errno.ENOENT)
        self.assertEqual(list(self.receipts.iterdir()), [])
        advisory.submit(**kwargs)
        await self.drain()
        self.assertEqual([r["revision_source_id"] for r in self.rows()], [kwargs["source_id"]])
        self.assertEqual(len(list(self.receipts.iterdir())), 1)

    async def test_saturates_32_slots_drops_immediately_and_recovers(self):
        entered = Event()
        release = Event()
        write = advisory._write_receipt

        def hold_worker(*args):
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError("test did not release the advisory worker")
            write(*args)

        with patch.object(advisory, "_write_receipt", side_effect=hold_worker):
            try:
                for mid in range(100, 132):
                    advisory.submit(message_id=mid, sender_id=10, source_id=str(mid), text=SPAM)
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                self.assertEqual(self.worker.pending, 32)
                self.assertEqual(len(self.worker.jobs), 31)
                self.refresh.return_value = True
                # Slot 33 drops through the real edit handler while the worker is held.
                with patch.object(advisory, "submit", wraps=advisory.submit) as handoff:
                    await asyncio.wait_for(runner.on_edited(self.event(132, SPAM)), timeout=2)
                handoff.assert_called_once()
                self.assertFalse(release.is_set())
                self.assertEqual(self.worker.pending, 32)
                self.assertEqual(len(self.worker.jobs), 31)
                peer = str(advisory.TARGET_PEER_ID)
                self.refresh.assert_awaited_once()
                self.arm.assert_called_once_with(peer)
                self.assertIn(SPAM, runner._buf[peer][-1])
            finally:
                release.set()
                await self.drain()
        self.assertEqual({r["message_id"] for r in self.rows()}, set(range(100, 132)))
        await runner.on_edited(self.event(133, SPAM))
        await self.drain()
        self.assertEqual({r["message_id"] for r in self.rows()}, set(range(100, 132)) | {133})

    async def test_storage_limit_drops_new_without_eviction_or_touching_other_data(self):
        def submit(mid):
            advisory.submit(message_id=mid, sender_id=10, source_id=str(mid), text=SPAM)

        unrelated = self.base / "unrelated.json"
        unrelated.write_bytes(b"do not touch")
        for mid in range(advisory._MAX_RECEIPTS):
            submit(mid)
            await self.drain()
        before = {p.name: (p.stat().st_ino, p.read_bytes()) for p in self.receipts.iterdir()}
        self.assertEqual(len(before), 128)
        submit(advisory._MAX_RECEIPTS)
        submit(0)
        await self.drain()
        self.assertEqual({p.name: (p.stat().st_ino, p.read_bytes()) for p in self.receipts.iterdir()},
                         before)
        self.assertEqual(unrelated.read_bytes(), b"do not touch")

    async def test_contended_store_drops_without_waiting_or_reserving_key(self):
        import fcntl

        self.receipts.mkdir()
        fd = os.open(self.receipts, os.O_RDONLY | os.O_DIRECTORY)
        kwargs = dict(message_id=58, sender_id=10, source_id="58", text=SPAM)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            advisory.submit(**kwargs)
            await asyncio.wait_for(self.drain(), timeout=2)
            self.assertEqual(list(self.receipts.iterdir()), [])
        finally:
            os.close(fd)
        advisory.submit(**kwargs)
        await self.drain()
        self.assertEqual([r["message_id"] for r in self.rows()], [58])

    async def test_oversized_receipt_does_not_consume_capacity(self):
        advisory.submit(message_id=55, sender_id=10, source_id="x" * 1024, text=SPAM)
        await self.drain()
        self.assertFalse(self.receipts.exists())

    async def test_startup_failure_never_enqueues_and_worker_recovers(self):
        kwargs = dict(message_id=56, sender_id=10, source_id="56", text=SPAM)
        with (patch.object(advisory.Thread, "start", side_effect=RuntimeError("no thread")),
              self.assertLogs(advisory.__name__, level="WARNING") as logged):
            for _ in range(40):
                advisory.submit(**kwargs)
        self.assertEqual(len(logged.output), 40)
        self.assertIsNone(self.worker.thread)
        self.assertEqual(self.worker.pending, 0)
        self.assertFalse(self.worker.jobs)
        self.assertFalse(self.receipts.exists())
        advisory.submit(**kwargs)
        await self.drain()
        self.assertEqual([r["message_id"] for r in self.rows()], [56])

    async def test_preexisting_stage_names_are_not_removed(self):
        self.receipts.mkdir()
        old_stage = self.receipts / ".pending-receipt"
        orphan = self.receipts / ".receipt-old.tmp"
        for path in (old_stage, orphan):
            path.write_bytes(b"do not touch")
        advisory.submit(message_id=57, sender_id=10, source_id="57", text=SPAM)
        await self.drain()
        for path in (old_stage, orphan):
            self.assertEqual(path.read_bytes(), b"do not touch")
        self.assertEqual(len(list(self.receipts.iterdir())), 3)
        self.assertEqual([r["message_id"] for r in self.rows()], [57])

    async def test_receipt_store_dedupes_even_if_handed_the_same_revision_twice(self):
        kwargs = dict(message_id=45, sender_id=10, source_id="45:edit:synthetic", text=SPAM)
        advisory.submit(**kwargs)
        await self.drain()
        receipt, = self.receipts.glob("*.json")
        inode = receipt.stat().st_ino
        advisory.submit(**kwargs)
        await self.drain()
        self.assertEqual(list(self.receipts.iterdir()), [receipt])
        self.assertEqual(receipt.stat().st_ino, inode)
