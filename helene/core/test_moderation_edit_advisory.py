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
from unittest.mock import patch

import moderation_edit_advisory as advisory

# Only the server invokes the AbstractDL edit hook from the MTProto handler.
# Retain the shared worker/storage contracts on platforms providing flock.
requires_flock = unittest.skipUnless(os.name == 'posix', 'Advisory publication uses fcntl.flock')

SPAM = "Предлагаю заработать 5000 ₽, пишите в личку."


@requires_flock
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


@requires_flock
class EditAdvisoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.receipts = self.base / 'edit-advisories'
        self.worker = advisory._AdvisoryWorker()
        self.enterContext(patch.object(advisory, 'RECEIPT_DIR', self.receipts))
        self.enterContext(patch.object(advisory, '_WORKER', self.worker))
        self.addCleanup(self.join_worker)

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
                advisory.submit(message_id=132, sender_id=10, source_id='132', text=SPAM)
                self.assertFalse(release.is_set())
                self.assertEqual(self.worker.pending, 32)
                self.assertEqual(len(self.worker.jobs), 31)
            finally:
                release.set()
                await self.drain()
        self.assertEqual({r["message_id"] for r in self.rows()}, set(range(100, 132)))
        advisory.submit(message_id=133, sender_id=10, source_id='133', text=SPAM)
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
