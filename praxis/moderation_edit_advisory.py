"""Best-effort, local-only advisory receipts for admitted AbstractDL edits.

Keep up to 128 directory entries in normal operation, plus one during
publication (or if interrupted after linking). Each new file has at most
1 KiB of payload. Unknown entries and crash orphans count toward the cap;
never evict.
The revision key is deduplicated while its published receipt remains. A full
store, contended lock or failed publish does not reserve a key or schedule a
retry. Ordinary edit admission may itself suppress replay before it reaches us.
"""
from collections import deque
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
from threading import Lock, Thread

from moderation_shadow import BASE, TARGET_PEER_ID, detect_message

RECEIPT_DIR = BASE / "memory" / ".state" / "moderation_edit_advisory"
_MAX_RECEIPTS = 128
_MAX_RECEIPT_BYTES = 1024
_MAX_JOBS = 32
_log = logging.getLogger(__name__)


class _AdvisoryWorker:
    """One burst worker, with at most 32 running + queued jobs combined."""

    def __init__(self):
        self.lock = Lock()
        self.jobs = deque()
        self.pending = 0
        self.thread = None

    def submit(self, args) -> None:
        with self.lock:
            if self.pending >= _MAX_JOBS:
                return
            if self.thread is None:
                # Start before committing any work; Thread.start can fail.
                # Advisory-only: never hold interpreter exit for stuck storage.
                # Shutdown may drop queued jobs or leave a counted stage orphan;
                # publication remains atomic and no shutdown hook joins this worker.
                thread = Thread(target=self._run, name="edit-advisory", daemon=True)
                thread.start()
                self.thread = thread
            self.jobs.append(args)
            self.pending += 1

    def _run(self) -> None:
        while True:
            with self.lock:
                if not self.jobs:
                    self.thread = None
                    return
                args = self.jobs.popleft()
            try:
                _observe(*args)
            finally:
                with self.lock:
                    self.pending -= 1


_WORKER = _AdvisoryWorker()


def _write_receipt(path: Path, row: dict) -> None:
    """Drop new receipts at capacity; dedupe while the original file remains."""
    import fcntl  # Unsupported local filesystems/platforms fail advisory-only.

    payload = (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")
    if len(payload) > _MAX_RECEIPT_BYTES:
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # All cooperating writers share the same cap, including across processes.
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if path.exists():
            return
        with os.scandir(fd) as entries:
            for count, _ in enumerate(entries, 1):
                if count >= _MAX_RECEIPTS:
                    return
        # Only unlink the file created by this attempt. Crash orphans are not
        # reclaimed by the advisory and count against future admission.
        stage = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                             prefix=".receipt-", suffix=".tmp",
                                             delete=False) as stream:
                stage = Path(stream.name)
                stream.write(payload)
            try:
                os.link(stage, path)
            except FileExistsError:
                pass
        finally:
            if stage is not None:
                stage.unlink(missing_ok=True)
    finally:
        os.close(fd)


def _observe(message_id: int, sender_id: int, source_id: str, text: str) -> None:
    try:
        # Reuse the text rules only: edits neither read nor update sender history.
        result = detect_message(peer_id=TARGET_PEER_ID, text=text, first_message=False)
        if result.verdict == "review":
            key = hashlib.sha256(source_id.encode("utf-8")).hexdigest()
            _write_receipt(RECEIPT_DIR / f"{key}.json", {
                "peer_id": TARGET_PEER_ID, "message_id": message_id, "sender_id": sender_id,
                "revision_source_id": source_id, "verdict": result.verdict,
                "matched_features": result.matched_features,
            })
    except Exception:
        # Do not log message content or let failures affect the edit handler.
        _log.warning("local edit advisory failed for message=%s", message_id)


def submit(*, message_id: int, sender_id: int | None, source_id: str, text: str) -> None:
    """Hand off without awaiting or growing a backlog during overload."""
    if not text or type(sender_id) is not int or not sender_id:
        return
    try:
        _WORKER.submit((message_id, sender_id, source_id, text))
    except Exception:
        _log.warning("local edit advisory submission failed for message=%s", message_id)
