"""Small, durable Matrix text transport for the private Praxis pilot.

The first release deliberately serves one invite-only, unencrypted room.  Matrix owns
transport and transaction ids; the ordinary agent voice still owns what to say.  This
module owns routing, durable ingress/egress and restart recovery, never model decisions.
Secrets come only from runtime configuration and are never included in receipts.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
from contextlib import asynccontextmanager
import hashlib
import ipaddress
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

import agent
import matrix_markdown
import run_manager
import run_resume

log = logging.getLogger(__name__)
CHAT_PREFIX = "matrix:"
STATE_SCHEMA = 1
_HISTORY_LIMIT = 60
_TYPING_TIMEOUT_MS = 30_000
_TYPING_REFRESH_SECONDS = 20.0
_TYPING_CLEAR_TIMEOUT_SECONDS = 5.0


class _RoomPolicyError(RuntimeError):
    """A failed delivery-time policy check invalidates the whole ingress pass."""


class _CleanupTimeout(TimeoutError):
    """A Matrix cleanup task remained pending at its settlement deadline."""


def _log_late_cleanup_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and (exc := task.exception()) is not None:
        # Record the type only: transport exceptions may contain request data.
        log.error("Matrix cleanup task %r failed after its deadline: %s",
                  task.get_name(), type(exc).__name__)


async def _drain_task_preserving_cancellation(
        task: asyncio.Task, *, timeout: float, grace: float | None = None,
        extra_cancels: int = 2, expect_child_cancel: bool = True,
        caller_cancelled: asyncio.CancelledError | None = None) -> asyncio.CancelledError | None:
    """Wait through the last cancellation; fail explicitly if the child is still pending.

    Each cancellation gets its own bounded settlement wait. ``asyncio.wait`` does
    not cancel the child or raise its exception, so caller cancellation is distinct
    and cannot restart a phase's deadline.
    """
    loop = asyncio.get_running_loop()
    for phase in range(extra_cancels + 1):
        if phase:
            task.cancel()
        deadline = loop.time() + (grace if phase == 0 and grace is not None else timeout)
        while not task.done() and (remaining := deadline - loop.time()) > 0:
            try:
                await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError as exc:
                caller_cancelled = exc
        if task.done():
            break

    try:
        if not task.done():
            task.add_done_callback(_log_late_cleanup_failure)
            raise _CleanupTimeout(f"Matrix cleanup task {task.get_name()!r} did not settle")
        try:
            task.result()
        except asyncio.CancelledError as exc:
            if not expect_child_cancel:
                raise RuntimeError(f"Matrix cleanup task {task.get_name()!r} was cancelled") from exc
            # A cancelled sync child can carry an indicator timeout. Preserve
            # it even if that indicator happened to finish before stop checks it.
            if isinstance(exc.__cause__, _CleanupTimeout):
                raise exc.__cause__ from None
    except Exception as exc:
        if caller_cancelled is not None:
            raise caller_cancelled from exc
        raise
    return caller_cancelled


def is_matrix_chat(chat_id: str | int) -> bool:
    return type(chat_id) is str and chat_id.startswith(CHAT_PREFIX)


def room_from_chat(chat_id: str) -> str:
    if not is_matrix_chat(chat_id) or len(chat_id) <= len(CHAT_PREFIX):
        raise ValueError("not a Matrix conversation id")
    return chat_id[len(CHAT_PREFIX):]


def chat_from_room(room_id: str) -> str:
    # Current Matrix room ids are opaque and need not carry a :server suffix.
    if not room_id.startswith("!") or len(room_id) < 2 or any(ch.isspace() for ch in room_id):
        raise ValueError("invalid Matrix room id")
    return CHAT_PREFIX + room_id


@dataclass(frozen=True)
class MatrixConfig:
    homeserver: str
    user_id: str
    access_token: str = field(repr=False)
    room_id: str
    allowed_senders: frozenset[str]
    state_dir: Path
    sync_timeout_ms: int = 30_000
    legacy_cursor_room_id: str = ""

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "MatrixConfig | None":
        source = os.environ if env is None else env
        if source.get("PRAXIS_MATRIX_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on"):
            return None
        homeserver = source.get("PRAXIS_MATRIX_HOMESERVER", "").strip().rstrip("/")
        user_id = source.get("PRAXIS_MATRIX_USER_ID", "").strip()
        token = source.get("PRAXIS_MATRIX_ACCESS_TOKEN", "").strip()
        room_id = source.get("PRAXIS_MATRIX_ROOM_ID", "").strip()
        senders = frozenset(
            item.strip() for item in source.get("PRAXIS_MATRIX_ALLOWED_SENDERS", "").split(",")
            if item.strip()
        )
        try:
            parsed = urlsplit(homeserver)
            hostname = parsed.hostname
            parsed.port  # validate an explicitly supplied port now, not inside httpx
        except ValueError as exc:
            raise ValueError("PRAXIS_MATRIX_HOMESERVER must be a valid HTTP(S) URL") from exc
        if parsed.scheme not in ("https", "http") or not hostname:
            raise ValueError("PRAXIS_MATRIX_HOMESERVER must be an HTTP(S) URL")
        if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
            raise ValueError("PRAXIS_MATRIX_HOMESERVER must not contain credentials, query or fragment")
        try:
            loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            loopback = hostname.lower() == "localhost"
        if parsed.scheme == "http" and not loopback:
            raise ValueError("PRAXIS_MATRIX_HOMESERVER requires HTTPS except on a loopback address")
        if not user_id.startswith("@") or ":" not in user_id:
            raise ValueError("PRAXIS_MATRIX_USER_ID is invalid")
        if not token:
            raise ValueError("PRAXIS_MATRIX_ACCESS_TOKEN is required when Matrix is enabled")
        chat_from_room(room_id)  # validate
        if not senders:
            raise ValueError("PRAXIS_MATRIX_ALLOWED_SENDERS must name the pilot participants")
        state_dir = Path(source.get("PRAXIS_MATRIX_STATE_DIR") or (Path(agent.MEM_DIR) / ".state" / "matrix"))
        sync_timeout_ms = int(source.get("PRAXIS_MATRIX_SYNC_TIMEOUT_MS", "30000"))
        if not 0 <= sync_timeout_ms <= 120000:
            raise ValueError("PRAXIS_MATRIX_SYNC_TIMEOUT_MS must be between 0 and 120000")
        legacy_room = source.get("PRAXIS_MATRIX_LEGACY_CURSOR_ROOM_ID", "").strip()
        if legacy_room:
            chat_from_room(legacy_room)
        return cls(homeserver, user_id, token, room_id, senders, state_dir, sync_timeout_ms, legacy_room)


def _valid_event_id(value: object) -> bool:
    return (isinstance(value, str) and value.startswith("$") and len(value) > 1
            and not any(ch.isspace() for ch in value))


def _receipt_event_id(row: dict) -> str | None:
    receipt = row.get("receipt")
    event_id = receipt.get("event_id") if isinstance(receipt, dict) else None
    return event_id if _valid_event_id(event_id) else None


def _conversation(sender: str, event_id: str, body: str) -> str:
    return f"[Matrix · {sender} · {event_id}]\n{body}"


def _legacy_hold(row: dict) -> bool:
    return (row.get("status") == "blocked" and "held_run" not in row and bool(row.get("run_id"))
            and row.get("error") == "prior Matrix run requires explicit reconciliation before ingress can resume")


def _txn_id(key: str) -> str:
    return "praxis-" + hashlib.sha256(key.encode()).hexdigest()[:32]


def _outbox_identity(key: str, row: dict) -> bool:
    rid, cid = row.get("run_id"), row.get("call_id")
    return (isinstance(rid, str) and bool(rid.strip())
            and isinstance(cid, str) and bool(cid.strip())
            and key == row.get("key") == f"matrix-outbox:{rid}:tool:{cid}"
            and row.get("txn_id") == _txn_id(key))


def _safe_attempts(row: dict) -> bool:
    # Only a contiguous prefix of proven rejections is safe. Starting the next
    # attempt immediately invalidates the proof, even across a crash.
    return row.get("attempts", 0) == row.get("rate_limited_attempts", 0)


def _cancelled(manifest: dict) -> bool:
    return (manifest["status"] == "cancelled"
            or (manifest.get("control") or {}).get("action") == "cancel")


def _confirmed_target(row: dict, *, historical: bool) -> bool:
    # Reopening a proven done turn cannot invalidate a receipt or prevent
    # cancellation. This is never permission to send another message.
    return (row.get("status") == "done" or
            (historical and row.get("status") in ("processing", "retry", "blocked")
             and row.get("history_recorded") is True and bool(row.get("run_id"))))


class MatrixStore:
    """Atomic JSON state.  No access token is ever stored here."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = self.root / "state.json"
        self._lock = threading.RLock()
        self.root.mkdir(parents=True, exist_ok=True)
        self._state = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema": STATE_SCHEMA, "next_batch": "", "inbound": {}, "outbound": {}, "history": []}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if raw.get("schema") != STATE_SCHEMA:
            raise ValueError("unsupported Matrix state schema")
        for key, default in (("next_batch", ""), ("history", [])):
            raw.setdefault(key, default)
        for key in ("inbound", "outbound"):
            raw.setdefault(key, {})
            if not isinstance(raw[key], dict):
                raise ValueError(f"invalid Matrix state: {key}")
        cursors = raw.setdefault("room_cursors", {})
        if raw.get("next_batch_room_id") and raw["next_batch"]:
            cursors[raw["next_batch_room_id"]] = raw["next_batch"]
        return raw

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        data = json.dumps(self._state, ensure_ascii=False, indent=2, sort_keys=True)
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)
        with contextlib.suppress(OSError):
            fd = os.open(str(self.root), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    @property
    def next_batch(self) -> str:
        with self._lock:
            return str(self._state.get("next_batch") or "")

    def cursor_for_room(self, room_id: str) -> str:
        with self._lock:
            if self.next_batch and not self._state.get("next_batch_room_id"):
                raise ValueError("Set PRAXIS_MATRIX_LEGACY_CURSOR_ROOM_ID to the original room before syncing")
            return self._state.get("room_cursors", {}).get(room_id, "")

    def migrate_cursor(self, original_room: str) -> None:
        # An account-wide sync token alone cannot prove which room was served.
        with self._lock:
            if self.next_batch and not self._state.get("next_batch_room_id"):
                if not original_room:
                    raise ValueError("Set PRAXIS_MATRIX_LEGACY_CURSOR_ROOM_ID to the original room before syncing")
                self.set_next_batch(self.next_batch, room_id=original_room)

    def anchor_for_room(self, room_id: str) -> str:
        with self._lock:
            return self._state.get("room_anchors", {}).get(room_id, "")

    def set_next_batch(self, token: str, *, room_id: str = "", anchor: str = "") -> None:
        with self._lock:
            if room_id:
                self._state.setdefault("room_anchors", {})[room_id] = anchor
                self._state.setdefault("room_cursors", {})[room_id] = str(token or "")
            self._state["next_batch_room_id"] = room_id
            self._state["next_batch"] = str(token or "")
            self._save()

    def history(self, *, room_id: str = "") -> list[dict[str, str]]:
        with self._lock:
            result = []
            for row in self._state.get("history", [])[-40:]:
                if room_id and row.get("room_id") != room_id:
                    continue
                content = row["content"]
                if room_id and row.get("event_id"):
                    content = f"[Matrix · {row['event_id']}]\n{content}"
                result.append({"role": row["role"], "content": content})
            return result

    def _history_add(self, role: str, content: str) -> None:
        self._state.setdefault("history", []).append({"role": role, "content": str(content)})
        self._state["history"] = self._state["history"][-_HISTORY_LIMIT:]

    def inbound(self, event_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._state["inbound"].get(event_id)
            return dict(row) if isinstance(row, dict) else None

    def outbound_for_event(self, event_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self._state["outbound"].values()
                    if row.get("source_event_id") == event_id]

    def needs_reconciliation(self, eid: str) -> bool:
        # Check the storage key too: a corrupt embedded key must never direct
        # recovery to another event's otherwise valid transaction.
        with self._lock:
            return any(not _outbox_identity(key, row)
                       or (row.get("status") == "accepted" and not _receipt_event_id(row))
                       for key, row in self._state["outbound"].items()
                       if row.get("source_event_id") == eid)

    def _recover_run_id(self, event_id: str, *, legacy_room: str = "") -> str | None:
        """Recover the tiny crash window between run creation and on_run.

        Return '' only for a complete scan with no match, None for uncertainty.
        History, runtime text and other rooms can all mention this event. Only
        the verified launch conversation of a matching Matrix turn counts.
        """
        row = self.inbound(event_id) or {}
        room = row.get("room_id") or legacy_room
        if not room or not row.get("sender") or not isinstance(row.get("body"), str) or not row["body"].strip():
            return None
        chat = chat_from_room(room)
        expected = _conversation(row["sender"], event_id, row["body"].strip())
        manager = agent._runs()
        match = ""
        bound = row.get("run_id")
        for run_id in ([bound] if bound else manager.run_ids()):
            try:
                context = manager.context(run_id)
                if (context.kind != "chat_turn" or context.origin_chat_id != chat
                        or context.delivery_chat_id != chat):
                    continue
                if context.run_id != run_id:
                    return None
                channel, snapshot = agent._load_exact_run_channel(manager, context)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                # An unreadable candidate cannot establish uniqueness.
                return None
            if (channel.room_id == chat and channel.address_kind == "matrix_room_message"
                    # Matrix principals were serialized as 'unknown'; sender is
                    # proved by the complete launch header, never by history.
                    and channel.principal_id in ("unknown", row["sender"])
                    and channel.origin_text == row["body"].strip()
                    and snapshot["conversation"] == expected):
                if match:
                    return None
                match = run_id
        return match

    def recover_claim(self, event_id: str) -> bool:
        with self._lock:
            row = self._state["inbound"][event_id]
            if row.get("status") not in ("processing", "retry") or row.get("run_id"):
                return False
            recovered = self._recover_run_id(event_id)
            if recovered:
                self.bind_run(event_id, recovered)
                return True
            # The built-in voice cannot execute a tool before creating and
            # binding its run. Only a complete negative scan allows relaunch.
            if (recovered == "" and not self.outbound_for_event(event_id)
                    and (row.get("awaiting_voice") is True or row.get("awaiting_run") is True)):
                if row.pop("awaiting_run", False):
                    row["awaiting_voice"] = True
                    self._save()
                return True
            self.block(event_id, "unbound durable run could not be recovered uniquely")
            return False

    def legacy_events(self) -> list[str]:
        """Order by reply dependencies. Cycles and their dependants stay untrusted."""
        with self._lock:
            dependencies = {eid: set() for eid, row in self._state["inbound"].items()
                            if not row.get("room_id")}
            children = {}
            for item in self._state["outbound"].values():
                source, target = item.get("source_event_id"), item.get("reply_to")
                if (isinstance(source, str) and isinstance(target, str) and source != target
                        and source in dependencies and target in dependencies):
                    dependencies[source].add(target)
                    children.setdefault(target, set()).add(source)
            ordered = [eid for eid, targets in dependencies.items() if not targets]
            for eid in ordered:
                for child in children.get(eid, ()):
                    dependencies[child].remove(eid)
                    if not dependencies[child]:
                        ordered.append(child)
            return ordered

    def recover_paused(self, config: MatrixConfig) -> None:
        """An old done marker may describe delivery alone, not run completion."""
        with self._lock:
            candidates = [eid for eid, row in self._state["inbound"].items()
                          if row.get("status") == "done" and row.get("room_id") == config.room_id
                          and row.get("run_id")]
            if not candidates:
                return
            manager = agent._runs()
            live = set(manager.live_run_ids())
            for eid in candidates:
                row = self._state["inbound"][eid]
                rid = row["run_id"]
                if rid in live and manager.manifest(rid)["status"] == "paused":
                    self.restore_legacy(eid, config, reopen=True)

    def restore_legacy(self, event_id: str, config: MatrixConfig, *, reopen: bool = False) -> None:
        """Backfill only the proven inbound binding; never infer history or cursor."""
        with self._lock:
            row = self._state["inbound"].get(event_id)
            if not row:
                return
            held = _legacy_hold(row) and not reopen
            expected_rooms = (config.room_id,) if reopen else (None, "")
            if held:
                expected_rooms += (config.room_id,)
            if (row.get("room_id") not in expected_rooms
                    or (not held and row.get("status") not in ("processing", "retry", "done"))
                    or row.get("sender") == config.user_id or row.get("sender") not in config.allowed_senders
                    or not event_id.startswith("$") or any(c.isspace() for c in event_id)):
                return
            rid = self._recover_run_id(event_id, legacy_room=config.room_id)
            if not rid or any(eid != event_id and other.get("run_id") == rid
                              for eid, other in self._state["inbound"].items()):
                return
            for key, item in self._state["outbound"].items():
                if item.get("source_event_id") != event_id and item.get("run_id") != rid:
                    continue
                if (item.get("source_event_id") != event_id or item.get("run_id") != rid
                        or item.get("room_id") != config.room_id or not _outbox_identity(key, item)
                        or not isinstance(item.get("reply_to"), str)):
                    return
                target = item.get("reply_to")
                if target and target != event_id:
                    earlier = self.inbound(target) or {}
                    status = item.get("status")
                    historical = status in ("accepted", "cancelled", "in_doubt") or (
                        status in ("pending", "retry") and _cancelled(agent._runs().manifest(rid)))
                    if (not _confirmed_target(earlier, historical=historical)
                            or earlier.get("room_id") != config.room_id
                            or earlier.get("sender") == config.user_id
                            or earlier.get("sender") not in config.allowed_senders):
                        return
            if held:
                manifest = agent._runs().manifest(rid)
                if manifest["status"] == "paused" and not _cancelled(manifest):
                    # No pre-migration grant proves permission after this hold.
                    row["held_seq"] = int(manifest["event_seq"])
                elif manifest["status"] != "done" and not _cancelled(manifest):
                    return
                row["held_run"] = rid
            row.update(room_id=config.room_id, run_id=rid)
            if reopen:
                # Snapshot only receipts already represented by the old done marker.
                row.update(status="processing", history_recorded=True,
                           recorded_reply_keys=[item["key"] for item in self.outbound_for_event(event_id)
                                                if item.get("status") == "accepted"])
            self._save()

    def claim(self, event: dict[str, Any]) -> bool:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            return False
        with self._lock:
            prior = self._state["inbound"].get(event_id)
            if isinstance(prior, dict) and (prior.get("status") in ("done", "blocked")
                    or prior.get("sender") != event.get("sender")
                    or prior.get("room_id", "") != event.get("room_id", "")):
                return False
            # A receipt suppresses a second send, not recovery of the bound run.
            now = time.time()
            if isinstance(prior, dict) and float(prior.get("retry_after") or 0) > now:
                return False
            if isinstance(prior, dict) and not prior.get("run_id"):
                return (prior.get("body") == (event.get("content") or {}).get("body")
                        and self.recover_claim(event_id))
            self._state["inbound"][event_id] = {
                "room_id": event.get("room_id", "") if prior is None else prior.get("room_id", ""),
                "status": "processing", "sender": str(event.get("sender") or ""),
                "body": str((event.get("content") or {}).get("body") or ""),
                "run_id": str((prior or {}).get("run_id") or ""),
                "awaiting_voice": prior is None,
                "history_recorded": bool((prior or {}).get("history_recorded")),
                "recorded_reply_keys": (prior or {}).get("recorded_reply_keys", []),
                "first_seen": float((prior or {}).get("first_seen") or now),
                "read_receipt_at": float((prior or {}).get("read_receipt_at") or 0),
            }
            self._save()
            return True

    def begin_voice(self, event: dict[str, Any], *, requires_run: bool = False) -> bool:
        """Consume a fresh claim durably before dispatching possibly effectful work."""
        with self._lock:
            event_id = event["event_id"]
            row = self._state["inbound"][event_id]
            if (row.get("awaiting_voice") is not True or row.get("run_id")
                    or row.get("status") not in ("processing", "retry")
                    or row.get("sender") != event.get("sender")
                    or row.get("room_id") != event.get("room_id")
                    or row.get("body") != (event.get("content") or {}).get("body")
                    or self.outbound_for_event(event_id)):
                return False
            row.pop("awaiting_voice")
            if requires_run:
                row["awaiting_run"] = True
            self._save()
            return True

    def held_events(self) -> list[str]:
        with self._lock:
            return [eid for eid, row in self._state["inbound"].items()
                    if row.get("status") == "blocked" and (row.get("held_run") or _legacy_hold(row))]

    def establish_hold_boundary(self, eid: str, rid: str) -> None:
        """A missing cursor cannot prove that any existing grant postdates the hold."""
        with self._lock:
            row = self._state["inbound"][eid]
            if (row.get("status") != "blocked" or "held_seq" in row
                    or row.get("held_run") != rid or row.get("run_id") != rid
                    or self.source_event_for_run(rid) != eid or self._recover_run_id(eid) != rid):
                return
            row["held_seq"] = int(agent._runs().manifest(rid)["event_seq"])
            try:
                self._save()
            except Exception:
                row.pop("held_seq")
                raise

    def release_claimed_hold(self, eid: str, rid: str, held_seq: int) -> None:
        with self._lock:
            row = self._state["inbound"][eid]
            if (row.get("status") != "blocked" or row.get("held_run") != rid
                    or row.get("run_id") != rid or row.get("held_seq") != held_seq):
                raise ValueError("Matrix hold changed during resume")
            held = dict(row)
            row.update(status="processing")
            row.pop("held_run")
            row.pop("retry_after", None)
            row.pop("held_seq", None)
            row.pop("error", None)
            try:
                self._save()
            except BaseException:
                self._state["inbound"][eid] = held
                raise

    def block(self, event_id: str, error: str, *, held_run: str = "") -> None:
        with self._lock:
            row = dict(self._state["inbound"].get(event_id) or {})
            row.pop("held_run", None)
            row.pop("held_seq", None)
            if held_run and row.get("run_id") == held_run:
                row["held_run"] = held_run
                try:
                    row["held_seq"] = int(agent._runs().manifest(held_run)["event_seq"])
                except Exception:
                    pass  # establish a fresh boundary when the journal is readable
            row.update(status="blocked", error=str(error)[:300])
            self._state["inbound"][event_id] = row
            self._save()

    def mark_read_receipt(self, event_id: str) -> None:
        with self._lock:
            row = dict(self._state["inbound"].get(event_id) or {})
            if not row:
                raise KeyError(event_id)
            row["read_receipt_at"] = time.time()
            self._state["inbound"][event_id] = row
            self._save()

    def bind_run(self, event_id: str, run_id: str) -> None:
        with self._lock:
            row = dict(self._state["inbound"].get(event_id) or {})
            row.pop("awaiting_voice", None)
            row.pop("awaiting_run", None)
            row.update(status="processing", run_id=str(run_id))
            self._state["inbound"][event_id] = row
            self._save()

    def finish(self, event_id: str, *, error: str = "") -> None:
        with self._lock:
            row = dict(self._state["inbound"].get(event_id) or {})
            if error:
                row.update(status="retry", error=error[:300], retry_after=time.time() + 30)
            else:
                transitioning_to_done = row.get("status") != "done"
                row.update(status="done")
                row.pop("held_run", None)
                row.pop("held_seq", None)
                row.pop("error", None)
                row.pop("retry_after", None)
                if transitioning_to_done:
                    if not row.pop("history_recorded", False):
                        self._history_add("user", str(row.get("body") or ""))
                        if row.get("room_id"):
                            self._state["history"][-1].update(room_id=row["room_id"], event_id=event_id)
                    recorded = set(row.pop("recorded_reply_keys", []))
                    accepted = [item for item in self.outbound_for_event(event_id)
                                if item.get("status") == "accepted" and item["key"] not in recorded]
                    accepted.sort(key=lambda item: float(item.get("accepted_at") or 0))
                    for item in accepted:
                        self._history_add("assistant", str(item.get("text") or ""))
                        self._state["history"][-1]["room_id"] = item["room_id"]
            self._state["inbound"][event_id] = row
            self._save()

    def prepare_outbound(self, *, key: str, room_id: str, text: str, reply_to: str,
                         run_id: str, call_id: str, source_event_id: str) -> dict[str, Any]:
        txn_id = _txn_id(key)
        expected = {
            "key": key, "room_id": room_id, "text": text, "reply_to": reply_to,
            "run_id": run_id, "call_id": call_id, "source_event_id": source_event_id,
            "txn_id": txn_id,
        }
        with self._lock:
            prior = self._state["outbound"].get(key)
            if prior is not None:
                for field, value in expected.items():
                    if prior.get(field) != value:
                        raise run_manager.RunConflict(f"Matrix outbox {key} changed {field}")
                return dict(prior)
            row = {**expected, "status": "pending", "attempts": 0, "receipt": {}}
            self._state["outbound"][key] = row
            self._save()
            return dict(row)

    def outbound(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._state["outbound"].get(key)
            return dict(row) if isinstance(row, dict) else None

    def pending_outbound(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for key, row in self._state["outbound"].items()
                    if row.get("status") in ("pending", "retry") and _outbox_identity(key, row)]

    def retry_inbound(self) -> list[dict[str, Any]]:
        with self._lock:
            now = time.time()
            result = []
            for event_id, row in self._state["inbound"].items():
                if row.get("status") not in ("processing", "retry"):
                    continue
                if float(row.get("retry_after") or 0) > now:
                    continue
                result.append({"event_id": event_id, "room_id": row.get("room_id"), "sender": row.get("sender"),
                               "content": {"body": row.get("body") or "", "msgtype": "m.text"},
                               "type": "m.room.message"})
            return result

    def source_event_for_run(self, run_id: str) -> str:
        with self._lock:
            matches = [event_id for event_id, row in self._state["inbound"].items()
                       if row.get("run_id") == run_id]
        if len(matches) != 1:
            raise ValueError("Matrix reply has no unique source event for this run")
        return matches[0]

    def mark_attempt(self, key: str, error: str = "", *, rejected_attempt: int = 0, delivery_scope: str = "") -> dict[str, Any]:
        with self._lock:
            row = dict(self._state["outbound"][key])
            if row["status"] not in ("pending", "retry"):
                return row
            if not _outbox_identity(key, row):
                raise ValueError("Matrix outbox transaction identity mismatch")
            if rejected_attempt and rejected_attempt == row.get("attempts"):
                if rejected_attempt == row.get("rate_limited_attempts", 0) + 1:
                    # Legacy counter includes all proven non-sends.
                    row["rate_limited_attempts"] = rejected_attempt
                if error == "HTTP 429":
                    row["retry_after"] = time.time() + 30
            if not _safe_attempts(row):
                # No guaranteed deduplication horizon, even in the same session.
                row.update(status="in_doubt", last_error=error or "verify prior Matrix send")
                source = self._state["inbound"][row["source_event_id"]]
                if source.get("status") in ("retry", "processing"):
                    source.update(status="blocked", error=row["last_error"])
            else:
                if not error:
                    row["delivery_scope"] = delivery_scope
                    row["attempts"] = int(row.get("attempts") or 0) + 1
                    row.pop("retry_after", None)
                row.update(status="retry", last_error=str(error)[:300])
            self._state["outbound"][key] = row
            self._save()
            return dict(row)

    def suppress_cancelled(self, key: str) -> dict[str, Any]:
        with self._lock:
            row = self._state["outbound"][key]
            if row["status"] in ("pending", "retry"):
                uncertain = not _safe_attempts(row)
                row.update(status="in_doubt" if uncertain else "cancelled",
                           last_error="cancelled; verify send outcome" if uncertain else "cancelled before send")
                self._save()
            return dict(row)

    def mark_dead(self, key: str, error: str) -> dict[str, Any]:
        with self._lock:
            row = dict(self._state["outbound"][key])
            row.update(status="dead_letter", last_error=str(error)[:300])
            self._state["outbound"][key] = row
            self._save()
            return dict(row)

    def accept(self, key: str, event_id: str) -> dict[str, Any]:
        if not _valid_event_id(event_id):
            raise ValueError("Invalid Matrix receipt event_id")
        with self._lock:
            row = dict(self._state["outbound"][key])
            if row.get("status") == "accepted":
                prior_id = (row.get("receipt") or {}).get("event_id")
                if prior_id != event_id:
                    raise run_manager.RunConflict(f"Matrix outbox {key} accepted a different event")
                return dict(row)
            row.update(status="accepted", accepted_at=time.time(), receipt={"event_id": event_id})
            row.pop("last_error", None)
            self._state["outbound"][key] = row
            self._save()
            return dict(row)


class MatrixApi:
    def __init__(self, config: MatrixConfig):
        self.config = config
        self._client = httpx.AsyncClient(
            base_url=config.homeserver,
            headers={"Authorization": f"Bearer {config.access_token}"},
            timeout=httpx.Timeout(20.0, read=config.sync_timeout_ms / 1000 + 15),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def sync(self, since: str, timeout_ms: int) -> dict[str, Any]:
        params: dict[str, Any] = {"timeout": timeout_ms}
        if since:
            params["since"] = since
        response = await self._client.get("/_matrix/client/v3/sync", params=params)
        response.raise_for_status()
        return response.json()

    async def messages(self, room_id: str, start: str, stop: str) -> dict[str, Any]:
        path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/messages"
        response = await self._client.get(path, params={"dir": "b", "from": start, "to": stop, "limit": 100})
        response.raise_for_status()
        return response.json()

    async def room_state(self, room_id: str) -> list[dict[str, Any]]:
        path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/state"
        response = await self._client.get(path)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise ValueError("Matrix room state response is not a list")
        return payload

    async def send_text(self, room_id: str, txn_id: str, text: str, reply_to: str = "") -> str:
        body, formatted_body = matrix_markdown.render(text)
        content: dict[str, Any] = {"msgtype": "m.text", "body": body}
        if formatted_body is not None:
            content.update(format="org.matrix.custom.html", formatted_body=formatted_body)
        if reply_to:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
        path = (f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/send/m.room.message/"
                f"{quote(txn_id, safe='')}")
        response = await self._client.put(path, json=content)
        response.raise_for_status()
        payload = response.json()
        event_id = payload.get("event_id") if isinstance(payload, dict) else None
        if not _valid_event_id(event_id):
            raise ValueError("Matrix send response has no valid event_id")
        return event_id

    async def set_typing(self, room_id: str, typing: bool,
                         timeout_ms: int = _TYPING_TIMEOUT_MS) -> None:
        """Publish ephemeral typing state; never persist it or retry it as a reply."""
        if room_id != self.config.room_id:
            raise ValueError("Matrix typing room differs from the configured pilot room")
        if typing and not 1 <= timeout_ms <= 120_000:
            raise ValueError("Matrix typing timeout must be between 1 and 120000 ms")
        content: dict[str, Any] = {"typing": bool(typing)}
        if typing:
            content["timeout"] = timeout_ms
        path = (f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/typing/"
                f"{quote(self.config.user_id, safe='')}")
        response = await self._client.put(path, json=content)
        response.raise_for_status()

    async def send_read_receipt(self, room_id: str, event_id: str) -> None:
        """Mark exactly one admitted event as read; never advance beyond it."""
        if room_id != self.config.room_id:
            raise ValueError("Matrix read receipt room differs from the configured pilot room")
        if (not event_id.startswith("$") or len(event_id) < 2
                or any(ch.isspace() for ch in event_id)):
            raise ValueError("Matrix read receipt target is not a valid event id")
        path = (f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/receipt/m.read/"
                f"{quote(event_id, safe='')}")
        response = await self._client.post(path, json={})
        response.raise_for_status()


@dataclass
class _ReplyScope:
    # Tool executors copy the voice context and can outlive the voice itself.
    closed: threading.Event = field(default_factory=threading.Event)
    deliveries: set[asyncio.Future] = field(default_factory=set)  # loop-owned


_reply_scope = contextvars.ContextVar("matrix_reply_scope", default=None)


async def _wait_for_work(work, cancelled=None):
    # Never forward repeated caller cancellation to the executor or PUT.
    while active := {item for item in work if not item.done()}:
        try:
            await asyncio.wait(active)
        except asyncio.CancelledError as exc:
            cancelled = exc
    return cancelled


class MatrixService:
    def __init__(self, config: MatrixConfig, *, mind: Any, api: Any = None,
                 voice=None, store: MatrixStore = None):
        self.config = config
        self.mind = mind
        self.api = api or MatrixApi(config)
        self.store = store or MatrixStore(config.state_dir)
        self.voice = voice or agent.voice_turn_envelope
        self.loop: asyncio.AbstractEventLoop | None = None
        self.task: asyncio.Task | None = None
        self._typing_tasks: set[asyncio.Task] = set()
        self._workers: set[asyncio.Future] = set()
        self._deliveries: set[asyncio.Future] = set()
        self._close_task: asyncio.Task | None = None
        self._policy_failures = 0
        self.stopping = False

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.stopping = False
        # Privacy and encryption are observed room properties, not configuration wishes.
        # Fail closed before replaying old replies or admitting any new Matrix ingress.
        await self.validate_room_policy()
        self.store.migrate_cursor(self.config.legacy_cursor_room_id)
        for event_id in self.store.legacy_events():
            self.store.restore_legacy(event_id, self.config)
        self.store.recover_paused(self.config)
        # A crash may have left only the write-ahead attempt, even for
        # a held run. Classify it before planning or any replay.
        for row in self.store.pending_outbound():
            try:
                if not _safe_attempts(row):
                    eid = row["source_event_id"]
                    if (row["room_id"] == self.config.room_id and row.get("run_id")
                            and self.store.source_event_for_run(row["run_id"]) == eid
                            and self._target_allowed(eid, row["reply_to"], historical=True)):
                        self.store.mark_attempt(row["key"], "verify interrupted Matrix send")
                    continue
                if (self.store.inbound(row["source_event_id"]) or {}).get("status") == "blocked":
                    continue  # handled separately, once per pass
                await self._deliver(str(row["key"]))
            except _RoomPolicyError:
                raise
            except Exception as exc:
                log.warning("Matrix outbox %s remains pending: %s", row["key"], type(exc).__name__)

        await self._reconcile_held()

    async def _reconcile_held(self) -> None:
        # Receipt persistence and ingress completion are separate commits. Also
        # recover a crash between them, when nothing is pending for delivery.
        for eid in self.store.held_events():
            try:
                if not _valid_event_id(eid) or self.store.needs_reconciliation(eid):
                    continue
                inbound = self.store.inbound(eid)
                if _legacy_hold(inbound):
                    self.store.restore_legacy(eid, self.config)
                    inbound = self.store.inbound(eid)
                if not inbound.get("held_run") or not self._inbound_allowed(inbound):
                    continue
                rid = inbound["run_id"]
                if inbound["held_run"] != rid or self.store.source_event_for_run(rid) != eid:
                    continue
                manifest = agent._runs().manifest(rid)
                if _cancelled(manifest):
                    rows = self.store.outbound_for_event(eid)
                    if any(row["run_id"] != rid or row["room_id"] != self.config.room_id
                           or not self._target_allowed(eid, row["reply_to"], historical=True)
                           for row in rows):
                        continue
                    rows = [self.store.suppress_cancelled(row["key"]) for row in rows]
                    if rows and manifest["status"] == "paused":
                        self._settle_replies(rid, rows)
                    self._finish_cancel(eid, rid, manifest, rows)
                    continue
                if "held_seq" not in inbound and manifest["status"] != "done":
                    self.store.establish_hold_boundary(eid, rid)
                    continue
                # start_service publishes the reply bridge only after start().
                # Defer leased execution to a sync pass until the bridge is live.
                if _SERVICE is self and manifest["status"] == "paused" and not _cancelled(manifest):
                    await self._resume_authorized_hold(eid, inbound)
                    manifest = agent._runs().manifest(rid)
                    current = self.store.inbound(eid) or {}
                    if current.get("status") == "processing" and current.get("run_id") == rid:
                        if manifest["status"] == "done" and not _cancelled(manifest):
                            if not self.store.outbound_for_event(eid):
                                self.store.finish(eid)
                            else:
                                self._complete_receipted(eid)
                        continue
                if (manifest["status"] == "done" and not _cancelled(manifest)
                        and self.store.source_event_for_run(rid) == eid
                        and not self._run_held(eid, rid, manifest)):
                    rows = self.store.outbound_for_event(eid)
                    if rows:
                        for row in rows:
                            if row["status"] in ("pending", "retry") and row.get("retry_after", 0) <= time.time():
                                await self._deliver(row["key"])
                        manifest = agent._runs().manifest(rid)
                        if (_cancelled(manifest) or self._run_held(eid, rid, manifest)
                                or (self.store.inbound(eid) or {}).get("held_run") != rid):
                            continue
                        self._complete_receipted(eid)
                    else:
                        self.store.finish(eid)
            except _RoomPolicyError:
                raise
            except Exception as exc:
                log.warning("Matrix event %s remains held: %s", eid, type(exc).__name__)

    async def _mind_worker(self, fn, *args, **kwargs):
        # A cancelled asyncio wrapper cannot stop a running thread. Wait on the
        # executor future without forwarding even repeated caller cancellations.
        if self.stopping:
            raise asyncio.CancelledError
        scope = _ReplyScope()
        context = contextvars.copy_context()
        context.run(_reply_scope.set, scope)

        def invoke():
            try:
                return context.run(fn, *args, **kwargs)
            finally:
                scope.closed.set()

        worker = asyncio.get_running_loop().run_in_executor(None, invoke)
        self._workers.add(worker)
        try:
            cancelled = await _wait_for_work({worker})
            cancelled = await _wait_for_work(scope.deliveries, cancelled)
            if cancelled is not None:
                raise cancelled from worker.exception()
            return worker.result()
        finally:
            self._workers.discard(worker)

    async def _resume_authorized_hold(self, eid: str, inbound: dict) -> None:
        rid = inbound["run_id"]
        if (inbound.get("held_run") != rid or "held_seq" not in inbound
                or self.store.source_event_for_run(rid) != eid):
            return
        manager = agent._runs()
        plan = await asyncio.to_thread(agent.run_resume.plan_resume, manager, rid,
                                       outbound_roots=[agent._media_spool().root])
        if not plan.auto_resume or plan.status != "paused":
            return
        # A recovery pause alone is not permission. Require an owner grant
        # newer than both the hold and the most recent status transition.
        for event in manager.iter_events(rid, reverse=True, strict=True):
            if event["seq"] <= inbound["held_seq"] or event["kind"] == "status_changed":
                return
            if (event["kind"] == "resume_authorized" and event.get("requested_by")
                    and event["seq"] <= plan.event_seq):
                break
        else:
            return
        if self.store.needs_reconciliation(eid):
            return
        replay = {call.call_id for call in plan.tool_calls if call.name == "reply" and call.replayable}
        for row in self.store.outbound_for_event(eid):
            if (row["run_id"] != rid or row["room_id"] != self.config.room_id
                    or not self._target_allowed(eid, row["reply_to"], historical=True)
                    or (row["status"] != "accepted" and not (
                        row["status"] in ("pending", "retry") and _safe_attempts(row)
                        and row["call_id"] in replay))):
                return
        async with self.mind:
            policy_epoch = self._policy_failures
            await self._mind_worker(agent.resume_durable_run, rid,
                                    authorized_cursor=(plan.revision, plan.event_seq),
                                    on_claim=lambda: self.store.release_claimed_hold(
                                        eid, rid, inbound["held_seq"]))
            if self._policy_failures != policy_epoch:
                raise _RoomPolicyError("Matrix policy failed during authorized resume")
            self._settle_recovered_reply(eid, str(inbound.get("sender") or ""), rid)

    async def validate_room_policy(self) -> None:
        events = await self.api.room_state(self.config.room_id)
        current: dict[str, dict[str, Any]] = {}
        for item in events:
            if not isinstance(item, dict) or str(item.get("state_key") or "") != "":
                continue
            content = item.get("content")
            if isinstance(content, dict):
                current[str(item.get("type") or "")] = content
        join_rule = str((current.get("m.room.join_rules") or {}).get("join_rule") or "")
        if join_rule != "invite":
            raise RuntimeError("Matrix pilot room must have join_rule=invite")
        if "m.room.encryption" in current:
            raise RuntimeError("Matrix pilot room must be unencrypted in this release")
        # Matrix defaults absent history visibility to shared; only world_readable
        # breaks the private-room boundary even when join_rule itself is invite.
        history = str((current.get("m.room.history_visibility") or {}).get(
            "history_visibility") or "shared")
        if history == "world_readable":
            raise RuntimeError("Matrix pilot room history must not be world_readable")

    async def start_sync(self) -> None:
        if self.task is None:
            if self.loop is None:
                self.loop = asyncio.get_running_loop()
            self.task = asyncio.create_task(self._sync_loop(), name="praxis-matrix-sync")

    async def stop(self) -> None:
        global _SERVICE
        if _SERVICE is self:
            _SERVICE = None
        self.stopping = True
        timeout = _TYPING_CLEAR_TIMEOUT_SECONDS
        if self.task is not None:
            self.task.cancel()
        # No new work admitted once stopping. The 45s reply deadline and
        # executor lifetime are independent of the typing cleanup budget.
        caller_cancelled = await _wait_for_work(self._workers | self._deliveries)
        if self.task is not None:
            # Typing cleanup can spend two phases on refresh and three on clear.
            caller_cancelled = await _drain_task_preserving_cancellation(
                self.task, timeout=timeout, grace=6 * timeout, extra_cancels=1,
                caller_cancelled=caller_cancelled)
        # A child that ignored all cancellations may outlive even a settled sync
        # task. It can still use the API, so fail closed until it actually exits.
        if pending := sorted(task.get_name() for task in self._typing_tasks if not task.done()):
            error = _CleanupTimeout(f"Matrix typing cleanup did not settle: {', '.join(pending)}")
            if caller_cancelled is not None:
                raise caller_cancelled from error
            raise error
        close = getattr(self.api, "close", None)
        if close is not None:
            if self._close_task is None:
                self._close_task = asyncio.create_task(close(), name="praxis-matrix-close")
            caller_cancelled = await _drain_task_preserving_cancellation(
                self._close_task, timeout=timeout, expect_child_cancel=False,
                caller_cancelled=caller_cancelled)
        if caller_cancelled is not None:
            raise caller_cancelled

    async def _gap(self, start: str, since: str, anchor: str) -> list[dict]:
        """Collect newest first, publishing nothing until the previous cut is proven."""
        room = self.config.room_id
        seen = set()
        events = []
        foreign_event = False
        while start != since:
            if not isinstance(start, str) or not start or start in seen:
                raise ValueError("Matrix gap has no advancing page token")
            seen.add(start)
            page = await self.api.messages(room, start, since)
            if not isinstance(page, dict) or page.get("start") != start or not isinstance(page.get("chunk"), list):
                raise ValueError("invalid Matrix history page")
            for item in page["chunk"]:
                if (not isinstance(item, dict)
                        or not all(isinstance(item.get(k), str) and item[k]
                                   for k in ("event_id", "type", "sender"))
                        or not item["event_id"].startswith("$") or len(item["event_id"]) < 2
                        or any(c.isspace() for c in item["event_id"])):
                    raise ValueError("invalid Matrix history event")
                if item.get("room_id", room) != room:
                    # A matching anchor still proves the cut, but don't trust
                    # range exhaustion alone on a cross-room response.
                    foreign_event = True
                    continue
                if anchor and item.get("event_id") == anchor:
                    return events[::-1]
                events.append(item)
            # /messages is scoped to this room and bounded by to=since. A
            # missing end (not JSON null) means that range is exhausted.
            # The anchor can lie outside that range (exclusive boundary).
            if "end" not in page and since:
                break
            start = page.get("end")
        if foreign_event:
            raise ValueError("foreign event in bounded Matrix history")
        return events[::-1]

    async def _sync_loop(self) -> None:
        self.store.migrate_cursor(self.config.legacy_cursor_room_id)
        backoff = 1.0
        while not self.stopping:
            try:
                since = self.store.cursor_for_room(self.config.room_id)
                payload = await self.api.sync(since, self.config.sync_timeout_ms if since else 0)
                # Room privacy is live server state, not a one-time startup fact.
                # Revalidate after every long poll and before advancing the cursor;
                # a policy failure leaves all events retryable for a later safe pass.
                await self.validate_room_policy()
                token = payload.get("next_batch")
                if not isinstance(token, str) or not token:
                    raise ValueError("Matrix sync has no next_batch")
                timeline = self._timeline(payload)
                window = timeline.get("events") or []
                if not isinstance(window, list):
                    raise ValueError("invalid Matrix timeline")
                policy_epoch = self._policy_failures

                def check_batch():
                    # reply_sync can turn a delivery refusal into a deferred voice
                    # result. Keep the refusal visible to this poll on the loop.
                    if self._policy_failures != policy_epoch:
                        raise _RoomPolicyError("Matrix policy failed during sync")

                await self._reconcile_held()
                check_batch()
                anchor = self.store.anchor_for_room(self.config.room_id)
                if not since:
                    anchor = self._last_event(window, "")
                    self.store.set_next_batch(token, room_id=self.config.room_id, anchor=anchor)
                    backoff = 1.0
                    continue
                for event in self.store.retry_inbound():
                    await self._process(event, recovery=True)
                    check_batch()
                if timeline.get("limited"):
                    if token == since:
                        raise ValueError("limited Matrix sync did not advance")
                    for index, item in enumerate(window):
                        if (anchor and isinstance(item, dict) and item.get("event_id") == anchor
                                and item.get("room_id", self.config.room_id) == self.config.room_id):
                            window = window[index + 1:]
                            break
                    else:
                        window = await self._gap(timeline.get("prev_batch"), since, anchor) + window
                        await self.validate_room_policy()
                check_batch()
                for event in self._allowed_events(window):
                    if self.store.claim(event):
                        await self._process(event)
                        check_batch()
                self.store.set_next_batch(token, room_id=self.config.room_id,
                                          anchor=self._last_event(window, anchor))
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Matrix sync retry in %.0fs: %s", backoff, type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    def _timeline(self, payload: dict[str, Any]) -> dict:
        rooms = payload.get("rooms") or {}
        joined = rooms.get("join") or {}
        room = joined.get(self.config.room_id) or {}
        return room.get("timeline") or {}

    def _events(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        return self._allowed_events(self._timeline(payload).get("events") or [])

    def _last_event(self, timeline: list, default: str) -> str:
        for event in reversed(timeline):
            if (isinstance(event, dict) and event.get("room_id", self.config.room_id) == self.config.room_id
                    and _valid_event_id(event.get("event_id"))):
                return event["event_id"]
        return default

    def _allowed_events(self, timeline: list) -> list[dict[str, Any]]:
        result = []
        for event in timeline:
            if not isinstance(event, dict) or event.get("type") != "m.room.message":
                continue
            content = event.get("content")
            if not isinstance(content, dict) or content.get("msgtype") != "m.text":
                continue
            relates = content.get("m.relates_to", {})
            if not isinstance(relates, dict) or relates.get("rel_type") == "m.replace":
                continue
            sender = event.get("sender")
            if not isinstance(sender, str) or sender == self.config.user_id or sender not in self.config.allowed_senders:
                continue
            body = content.get("body")
            if not _valid_event_id(event.get("event_id")) or not isinstance(body, str) or not body.strip():
                continue
            if event.get("room_id", self.config.room_id) != self.config.room_id:
                continue
            result.append(dict(event, room_id=self.config.room_id))
        return result

    def _complete_receipted(self, event_id: str) -> bool:
        """Finish only when every authored Matrix reply has an event-id receipt."""
        rows = self.store.outbound_for_event(event_id)
        if not rows:
            return False
        if any(row.get("status") in ("pending", "retry") for row in rows):
            return False
        if any(row.get("status") != "accepted"
               or not _receipt_event_id(row) for row in rows):
            raise RuntimeError("Matrix outbound has no complete event-id receipt")
        self.store.finish(event_id)
        return True

    async def _read_receipt_best_effort(self, event_id: str) -> None:
        inbound = self.store.inbound(event_id) or {}
        if not inbound or float(inbound.get("read_receipt_at") or 0) > 0:
            return
        try:
            await self.api.send_read_receipt(self.config.room_id, event_id)
        except Exception as exc:
            # A receipt is helpful presence metadata, not permission to retry the voice.
            log.debug("Matrix read receipt unavailable: %s", type(exc).__name__)
            return
        self.store.mark_read_receipt(event_id)

    async def _set_typing_best_effort(self, typing: bool) -> None:
        try:
            await self.api.set_typing(
                self.config.room_id, typing, timeout_ms=_TYPING_TIMEOUT_MS,
            )
        except Exception as exc:
            # Presence is useful metadata, not a reason to delay or retry an answer.
            log.debug("Matrix typing=%s unavailable: %s", typing, type(exc).__name__)

    @asynccontextmanager
    async def _typing_indicator(self):
        """Refresh m.typing during voice work, then attempt a bounded clear."""
        stopped = asyncio.Event()

        async def refresh() -> None:
            while not stopped.is_set():
                await self._set_typing_best_effort(True)
                try:
                    await asyncio.wait_for(stopped.wait(), timeout=_TYPING_REFRESH_SECONDS)
                except TimeoutError:
                    continue

        def start_typing_task(coro, name: str) -> asyncio.Task:
            child = asyncio.create_task(coro, name=name)
            self._typing_tasks.add(child)
            child.add_done_callback(self._typing_tasks.discard)
            return child

        task = start_typing_task(refresh(), "praxis-matrix-typing")
        caller_cancelled = None
        try:
            # Let the immediate typing=true request start before offloaded voice work.
            # Cancellation here must still pass through the cleanup below.
            await asyncio.sleep(0)
            yield
        except asyncio.CancelledError as exc:
            caller_cancelled = exc
        finally:
            timeout = _TYPING_CLEAR_TIMEOUT_SECONDS
            stopped.set()
            task.cancel()
            caller_cancelled = await _drain_task_preserving_cancellation(
                task, timeout=timeout, extra_cancels=1, caller_cancelled=caller_cancelled)
            clear = start_typing_task(
                self._set_typing_best_effort(False), "praxis-matrix-typing-clear")
            caller_cancelled = await _drain_task_preserving_cancellation(
                clear, timeout=timeout, caller_cancelled=caller_cancelled)
            if caller_cancelled is not None:
                raise caller_cancelled

    def _finish_cancel(self, event_id: str, prior_run: str, manifest: dict, rows: list[dict]) -> None:
        manager = agent._runs()
        status = manifest["status"]
        if status != "cancelled":
            control = manifest["control"]
            manager.request_cancel(prior_run, actor=control.get("requested_by") or "matrix",
                                   reason=control.get("reason") or "cancellation requested")
        if any(row["status"] == "in_doubt" for row in rows):
            self.store.block(event_id, "cancelled; Matrix send outcome requires reconciliation")
        elif manager.manifest(prior_run)["status"] != "cancelled":
            raise RuntimeError("Matrix cancellation not yet settled")
        else:
            self.store.finish(event_id)

    def _settle_replies(self, run_id: str, rows: list[dict]) -> None:
        """Close only the matching paused tool calls, never the whole run."""
        manager = agent._runs()
        outstanding = manager.outstanding_tools(run_id)
        for row in rows:
            call_id = row["call_id"]
            started = outstanding.get(call_id)
            if not started or row["status"] not in ("accepted", "cancelled"):
                continue
            args = started.get("args") or {}
            # The shared reply hand historically recorded a Telegram-prefixed
            # tool key even for Matrix. The transport ledger is Matrix-only.
            key = f"matrix-outbox:{run_id}:tool:{call_id}"
            if (started.get("tool") != "reply" or row["run_id"] != run_id or row["key"] != key
                    or started.get("idempotency_key") not in (key, f"telegram-outbox:{run_id}:tool:{call_id}")
                    or started.get("side_effect") is not True or started.get("idempotent") is not True
                    or row["txn_id"] != "praxis-" + hashlib.sha256(key.encode()).hexdigest()[:32]
                    or self.store.source_event_for_run(run_id) != row["source_event_id"]
                    or row["room_id"] != self.config.room_id
                    or (row["status"] == "cancelled" and not _safe_attempts(row))
                    or not self._target_allowed(row["source_event_id"], row["reply_to"], historical=True)
                    or str(args.get("reply_to") or "").strip() != row["reply_to"]):
                raise ValueError("Matrix receipt does not match durable reply")
            if row["status"] == "accepted":
                event_id = _receipt_event_id(row)
                if not event_id:
                    raise ValueError("Matrix reply receipt requires reconciliation")
                result = self._reply_receipt(event_id)
            else:
                result = "Matrix reply cancelled before send"
            manager.store_result(run_id, result, call_id=call_id, name="reply", idempotent=True)

    async def _process(self, event: dict[str, Any], *, recovery: bool = False) -> None:
        event_id = event.get("event_id")
        if not _valid_event_id(event_id):
            return
        if recovery:
            self.store.restore_legacy(event_id, self.config)
        inbound = self.store.inbound(event_id) or {}
        # Leave unverified or revoked records untouched, even their receipt state.
        if not self._inbound_allowed(inbound):
            return
        if self.store.needs_reconciliation(event_id):
            if inbound.get("status") != "blocked":
                self.store.block(event_id, "Matrix reply receipt requires explicit reconciliation")
            return
        try:
            await self._read_receipt_best_effort(event_id)
            if inbound.get("status") == "blocked" and not inbound.get("held_run"):
                return
            prior_run = str(inbound.get("run_id") or "")
            if recovery and not prior_run:
                if not self.store.recover_claim(event_id):
                    return
                prior_run = self.store.inbound(event_id)["run_id"]
            if prior_run:
                # Delivery and durable execution have independent crash boundaries.
                resumed = None
                while True:
                    for row in self.store.outbound_for_event(event_id):
                        if row["status"] in ("pending", "retry"):
                            await self._deliver(row["key"])
                    rows = self.store.outbound_for_event(event_id)
                    manager = agent._runs()
                    manifest = manager.manifest(prior_run)
                    status = manifest["status"]
                    if not _cancelled(manifest) and self._run_held(event_id, prior_run, manifest):
                        return
                    if rows and status == "paused":
                        self._settle_replies(prior_run, rows)
                    if _cancelled(manifest):
                        self._finish_cancel(event_id, prior_run, manifest, rows)
                        return
                    if any(row["status"] in ("in_doubt", "cancelled", "dead_letter") for row in rows):
                        self.store.block(event_id, "Matrix reply requires explicit reconciliation")
                        return
                    if status == "done":
                        if not rows:
                            self.store.finish(event_id)
                        elif not self._complete_receipted(event_id):
                            raise RuntimeError("terminal Matrix run lacks a complete delivery receipt")
                        return
                    if resumed is not None:
                        raise RuntimeError(f"prior Matrix run is not settled: {resumed!r}")
                    async with self._typing_indicator():
                        async with self.mind:
                            policy_epoch = self._policy_failures
                            resumed = await self._mind_worker(agent.resume_durable_run, prior_run) or {}
                            if isinstance(resumed, dict) and resumed.get("plan_kind") == "in_doubt":
                                # Persist before typing cleanup or another outbox pass.
                                # An already-done manifest contradicts the plan; it
                                # cannot prove a subsequent reconciliation.
                                held_run = ""
                                try:
                                    manifest = agent._runs().manifest(prior_run)
                                    if manifest["status"] in ("running", "paused", "blocked", "in_doubt"):
                                        held_run = prior_run
                                finally:
                                    self.store.block(event_id, "prior Matrix run requires explicit reconciliation",
                                                     held_run=held_run)
                                return
                            # A deferred reply must not re-enter the outbox in this poll.
                            if self._policy_failures != policy_epoch:
                                raise _RoomPolicyError("Matrix policy failed during resume")
                            self._settle_recovered_reply(
                                event_id, str(inbound.get("sender") or ""), prior_run)
            async with self._typing_indicator():
                async with self.mind:
                    if not self.store.begin_voice(event, requires_run=self.voice is agent.voice_turn_envelope):
                        return
                    envelope = await self._mind_worker(self._voice, event)
            bound = (self.store.inbound(event_id) or {}).get("run_id")
            if bound and agent._runs().manifest(bound)["status"] != "done":
                raise RuntimeError("Matrix run not yet settled")
            if self._complete_receipted(event_id):
                return
            if getattr(envelope, "failed", False):
                raise RuntimeError("Matrix voice turn failed")
            if getattr(envelope, "deferred", False):
                raise RuntimeError("Matrix voice run deferred before a complete delivery receipt")
            if self.store.outbound_for_event(event_id):
                raise RuntimeError("Matrix voice ended without a complete delivery receipt")
            # No outbound row is a valid explicit-silence/unspoken result.  Text is
            # delivered only by the ordinary reply hand; media and implicit Telegram
            # finalization are not part of this first transport release.
            self.store.finish(event_id)
        except _RoomPolicyError:
            raise
        except Exception as exc:
            if (self.store.inbound(event_id) or {}).get("status") == "blocked":
                log.warning("Matrix event %s remains blocked: %s", event_id, type(exc).__name__)
                return
            log.warning("Matrix event %s will retry: %s", event_id, type(exc).__name__)
            self.store.finish(event_id, error=f"{type(exc).__name__}: {exc}")

    def _voice(self, event: dict[str, Any]):
        event_id = str(event["event_id"])
        sender = str(event["sender"])
        body = str((event.get("content") or {}).get("body") or "").strip()
        chat_id = chat_from_room(self.config.room_id)
        ctx = agent.ChannelContext(
            chat_id=chat_id, room_id=chat_id, principal_id=sender,
            is_dm=False, owner=False, known=False, addressed=True,
            address_kind="matrix_room_message", title="Matrix pilot", origin_text=body,
        )
        conversation = _conversation(sender, event_id, body)
        envelope = self.voice(
            chat_id, conversation, speaker=sender, is_owner=False, known=True,
            is_dm=False, ctx=ctx, history=self.store.history(room_id=self.config.room_id), current_text=body,
            on_run=lambda run_id: self.store.bind_run(event_id, run_id),
        )
        # The Matrix hand already delivered the reply. A successful fresh voice
        # can close its own run while the caller still owns the single-flight lock.
        # This is separate from deduplicating ingress after a crash or interruption.
        try:
            self._finish_fresh_reply(event_id, chat_id, sender, envelope)
        except Exception as exc:
            # A local settlement failure cannot undo an accepted delivery.
            log.warning("Matrix run settlement failed (%s)", type(exc).__name__)
        return envelope

    def _inbound_allowed(self, row: dict[str, Any]) -> bool:
        return (row.get("room_id") == self.config.room_id
                and row.get("sender") != self.config.user_id
                and row.get("sender") in self.config.allowed_senders)

    def _target_allowed(self, source: str, target: str, *, historical: bool = False) -> bool:
        if not self._inbound_allowed(self.store.inbound(source) or {}):
            return False
        if not target:
            return True
        if not _valid_event_id(target):
            return False
        if target == source:
            return True
        earlier = self.store.inbound(target) or {}
        return _confirmed_target(earlier, historical=historical) and self._inbound_allowed(earlier)

    def _run_held(self, eid: str, rid: str, manifest: dict) -> bool:
        inbound = self.store.inbound(eid) or {}
        if inbound.get("status") == "blocked":
            if inbound.get("held_run") != rid or manifest["status"] != "done":
                return True
            # Run completion alone cannot establish the outcome of an attempted
            # delivery. Require its actual receipt, not another send.
            return any(row.get("run_id") != rid or row.get("room_id") != self.config.room_id
                       or not self._target_allowed(eid, row["reply_to"], historical=True)
                       or (row["status"] != "accepted" and
                           (row["status"] not in ("pending", "retry") or not _safe_attempts(row)))
                       for row in self.store.outbound_for_event(eid))
        if manifest["status"] in ("failed", "blocked", "in_doubt"):
            if inbound.get("status") in ("processing", "retry"):
                self.store.block(eid, "prior Matrix run requires explicit reconciliation", held_run=rid)
            return True
        return False

    @contextlib.contextmanager
    def _delivery(self):
        # Admission and registration happen together on the loop, before
        # outbox creation or any await. Only the voice can close its scope.
        scope = _reply_scope.get()
        if self.stopping or (scope and scope.closed.is_set()):
            yield False
            return
        done = asyncio.get_running_loop().create_future()
        self._deliveries.add(done)
        if scope:
            scope.deliveries.add(done)
        try:
            yield True
        finally:
            done.set_result(None)
            self._deliveries.discard(done)
            if scope:
                scope.deliveries.discard(done)

    def _settle_recovered_reply(self, event_id: str, sender: str, run_id: str) -> None:
        if agent._runs().manifest(run_id)["status"] != "running":
            return
        self._finish_accepted_replies(
            event_id, chat_from_room(self.config.room_id), sender, run_id, recovery=True)
        if not self.store.outbound_for_event(event_id):
            # A genuinely empty recovered turn has no Matrix receipt to settle;
            # retain the existing silent terminal path for that case only.
            agent.run_delivery_completed(run_id, silent=True)

    def _finish_fresh_reply(self, event_id: str, chat_id: str, sender: str, envelope) -> None:
        run_id = getattr(envelope, "run_id", "")
        if (not run_id or envelope.failed or envelope.deferred or envelope.retry_media
                or envelope.text or envelope.outbound):
            return
        self._finish_accepted_replies(event_id, chat_id, sender, run_id)

    def _finish_accepted_replies(self, event_id: str, chat_id: str, sender: str,
                                 run_id: str, *, recovery: bool = False) -> None:
        inbound = self.store.inbound(event_id) or {}
        if (inbound.get("run_id") != run_id
                or inbound.get("status") not in ({"processing", "retry"} if recovery else {"processing"})
                or inbound.get("sender") != sender or self.store.source_event_for_run(run_id) != event_id):
            return
        rows = self.store.outbound_for_event(event_id)
        if not rows:
            return
        ids, calls = set(), {}
        for row in rows:
            call = row.get("call_id")
            target = (row.get("receipt") or {}).get("event_id")
            key = f"matrix-outbox:{run_id}:tool:{call}"
            if (not call or call in calls or row.get("run_id") != run_id
                    or row.get("room_id") != self.config.room_id or row.get("key") != key
                    or row.get("txn_id") != "praxis-" + hashlib.sha256(key.encode()).hexdigest()[:32]
                    or row.get("status") != "accepted" or not isinstance(target, str)
                    or not target.startswith("$") or len(target) < 2 or target == event_id
                    or any(ch.isspace() or not ch.isprintable() for ch in target) or target in ids):
                return
            ids.add(target)
            calls[call] = target
        manager = agent._runs()
        manifest = manager.manifest(run_id)
        context = manifest.get("context") or {}
        if (manifest.get("status") != "running" or context.get("kind") != "chat_turn"
                or context.get("origin_chat_id") != chat_id or context.get("delivery_chat_id") != chat_id
                or not manager.status(run_id).get("terminalizable")):
            return
        events = manager.events(run_id, strict=True)
        started = {e.get("call_id") for e in events
                   if e.get("kind") == "tool_started" and e.get("tool") == "reply"}
        recorded = [e for e in events if e.get("kind") == "tool_result" and e.get("name") == "reply"]
        if (set(calls) != started or len(recorded) != len(calls)
                or set(calls) != {e.get("call_id") for e in recorded} or not events
                or (not recovery and events[-1].get("kind") != "outbound_guard_input")):
            return
        guard = agent._outbound_guard_input(run_id, draft=None)
        # The final model text is an unsent note under the reply-hand contract.
        # Validate its exact snapshot without requiring that note to be empty.
        if not guard or guard["media_queue_ids"]:
            return
        for row in recorded:
            target = calls[row["call_id"]]
            result = run_resume.read_full_result_bytes(manager, run_id, row["result"], max_bytes=65536)
            if result.decode("utf-8").partition("\n")[0].rstrip("\r") != self._reply_receipt(target):
                return
        agent._finish_durable_run(
            run_id, "done", reason="Matrix accepted all reply calls",
            details={"matrix_accepted_count": len(ids)}, respect_controls=True, strict=True)

    async def _deliver(self, key: str) -> dict[str, Any]:
        with self._delivery() as admitted:
            if not admitted:
                raise RuntimeError("Matrix delivery context closed")
            return await self._deliver_registered(key)

    async def _deliver_registered(self, key: str) -> dict[str, Any]:
        row = self.store.outbound(key)
        if row is None:
            raise KeyError(key)
        if row.get("status") not in ("pending", "retry"):
            return row
        # Keep the transaction intact until reconciliation. Recheck after the
        # await: cancellation or uncertainty may have arrived during validation.
        for after_policy in (False, True):
            if after_policy:
                try:
                    await self.validate_room_policy()
                except Exception as exc:
                    # Unavailable room state is as unsafe as an explicit refusal.
                    self._policy_failures += 1
                    raise _RoomPolicyError("Matrix room policy not verified") from exc
                row = self.store.outbound(key)
                if row["status"] not in ("pending", "retry"):
                    return row
            if not _outbox_identity(key, row):
                raise ValueError("Matrix outbox transaction identity mismatch")
            eid = row["source_event_id"]
            if (row["room_id"] != self.config.room_id
                    or self.store.source_event_for_run(row["run_id"]) != eid
                    or not self._target_allowed(eid, row["reply_to"], historical=True)):
                raise ValueError("Matrix outbox room or reply target not verified")
            if not _valid_event_id(eid) or self.store.needs_reconciliation(eid):
                raise ValueError("Matrix source or reply receipt requires reconciliation")
            manifest = agent._runs().manifest(row["run_id"])
            if _cancelled(manifest):
                return self.store.suppress_cancelled(key)
            if self._run_held(row["source_event_id"], row["run_id"], manifest):
                return row
            if after_policy and manifest["status"] == "paused":
                # A paused manifest can hide a non-replayable outstanding
                # sibling. Keyed Matrix replies themselves remain replayable.
                plan = agent.run_resume.plan_resume(agent._runs(), row["run_id"],
                                                    outbound_roots=[agent._media_spool().root])
                # Planning reads the journal; control can change meanwhile.
                current = agent._runs().manifest(row["run_id"])
                if _cancelled(current):
                    return self.store.suppress_cancelled(key)
                if self._run_held(row["source_event_id"], row["run_id"], current):
                    return row
                if (current["revision"], current["event_seq"]) != (manifest["revision"], manifest["event_seq"]):
                    raise agent.DurableSideEffectPending(key, "Matrix run changed during planning")
                if plan.kind in ("in_doubt", "blocked"):
                    self.store.block(row["source_event_id"], "prior Matrix run requires explicit reconciliation",
                                     held_run=row["run_id"])
                    return row
        if not self._target_allowed(row["source_event_id"], row["reply_to"]):
            raise ValueError("Matrix reply target not ready for delivery")
        if row.get("retry_after", 0) > time.time():
            raise agent.DurableSideEffectPending(key, "Matrix rate limit; same transaction retained")
        # Record scope for reconciliation only, never as proof of deduplication.
        import hmac
        scope = hmac.new(self.config.access_token.encode(),
                         repr((self.config.homeserver, self.config.user_id, key)).encode(),
                         hashlib.sha256).hexdigest()
        # A valid in-room event need not be the intended target. Completed
        # calls are no longer outstanding, so consult the journal itself.
        for event in agent._runs().iter_events(row["run_id"], reverse=True, strict=True):
            if event.get("kind") != "tool_started" or event.get("call_id") != row["call_id"]:
                continue
            args = event.get("args")
            legacy_key = f"telegram-outbox:{row['run_id']}:tool:{row['call_id']}"
            if (event.get("tool") != "reply" or not isinstance(args, dict)
                    or event.get("idempotency_key") not in (key, legacy_key)
                    or str(args.get("reply_to") or "").strip() != row["reply_to"]):
                raise ValueError("Matrix target does not match durable reply")
            break
        else:
            raise agent.DurableSideEffectPending(key, "Matrix durable reply intent not found")
        started = self.store.mark_attempt(key, delivery_scope=scope)
        if started["status"] != "retry":
            return started
        attempt = started["attempts"]
        try:
            event_id = await self.api.send_text(
                str(row["room_id"]), str(row["txn_id"]), str(row["text"]), str(row.get("reply_to") or ""),
            )
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status == 429 or status >= 500:
                self.store.mark_attempt(key, f"HTTP {status}", rejected_attempt=attempt if status == 429 else 0)
                raise agent.DurableSideEffectPending(key, f"Matrix HTTP {status}; same transaction retained") from exc
            self.store.mark_dead(key, f"HTTP {status}")
            return self.store.outbound(key) or row
        except asyncio.CancelledError:
            self.store.mark_attempt(key, "Matrix send interrupted")
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            self.store.mark_attempt(key, type(exc).__name__, rejected_attempt=attempt)
            raise agent.DurableSideEffectPending(key, "Matrix connection unavailable before send") from exc
        except Exception as exc:
            self.store.mark_attempt(key, type(exc).__name__)
            raise agent.DurableSideEffectPending(key, f"Matrix send outcome unknown; same transaction retained") from exc
        try:
            return self.store.accept(key, event_id)
        except ValueError as exc:
            self.store.mark_attempt(key, "Invalid Matrix receipt")
            raise agent.DurableSideEffectPending(key, "Matrix send outcome unknown") from exc

    def reply_sync(self, chat_id: str, text: str, reply_to: str = "") -> str:
        scope = _reply_scope.get()
        if self.loop is None or self.stopping or (scope and scope.closed.is_set()):
            return agent.DirectSendRefusal("Matrix adapter is not running")
        reply_to = str(reply_to or "")
        for outbound_part in (str(text), reply_to):
            if self.config.access_token and self.config.access_token in outbound_part:
                return agent.DirectSendRefusal("Matrix reply contains the access token")
            from core import secrets as _secrets
            floor = _secrets.credential_floor(outbound_part)
            if floor:
                return agent.DirectSendRefusal(f"Matrix reply held by credential floor: {floor}")
        if reply_to and (not reply_to.startswith("$") or len(reply_to) < 2
                         or any(ch.isspace() for ch in reply_to)):
            return agent.DirectSendRefusal("Matrix reply target is not a valid event id")
        room_id = room_from_chat(chat_id)
        if room_id != self.config.room_id:
            return agent.DirectSendRefusal("Matrix reply room differs from the configured pilot room")
        execution = agent.current_tool_execution() or {}
        run_id = str(execution.get("run_id") or "")
        call_id = str(execution.get("call_id") or "")
        if not run_id or not call_id:
            return agent.DirectSendRefusal("Matrix reply requires durable tool execution")
        try:
            source_event = self.store.source_event_for_run(run_id)
        except ValueError as exc:
            return agent.DirectSendRefusal(str(exc))
        if not self._target_allowed(source_event, reply_to):
            return agent.DirectSendRefusal("Matrix reply target not verified in this room")
        key = f"matrix-outbox:{run_id}:tool:{call_id}"

        async def deliver():
            with self._delivery() as admitted:
                if not admitted:
                    return None
                row = self.store.prepare_outbound(
                    key=key, room_id=room_id, text=str(text), reply_to=reply_to,
                    run_id=run_id, call_id=call_id, source_event_id=source_event,
                )
                if row.get("status") == "dead_letter":
                    return row
                # Cancelling a concurrent future would release the caller before
                # PUT cancellation cleanup ends. Time out on the loop instead.
                async with asyncio.timeout(45):
                    return await self._deliver_registered(key)

        future = asyncio.run_coroutine_threadsafe(deliver(), self.loop)
        try:
            result = future.result()
        except agent.DurableSideEffectPending:
            raise
        except Exception as exc:
            raise agent.DurableSideEffectPending(key, f"Matrix delivery wait: {type(exc).__name__}") from exc
        if result is None:
            return agent.DirectSendRefusal("Matrix delivery context closed")
        if result.get("status") == "dead_letter":
            return agent.DirectSendRefusal(f"Matrix rejected this reply: {result.get('last_error') or 'unknown'}")
        if result.get("status") == "in_doubt":
            raise agent.DurableSideEffectPending(key, "Matrix send outcome requires reconciliation")
        if result.get("status") != "accepted":
            return agent.DirectSendRefusal(f"Matrix reply was not accepted: {result.get('last_error') or 'unknown'}")
        event_id = _receipt_event_id(result)
        if not event_id:
            raise agent.DurableSideEffectPending(key, "Matrix reply receipt requires reconciliation")
        return self._reply_receipt(event_id)

    def _reply_receipt(self, event_id: str) -> str:
        return f"Отправила → Matrix {self.config.user_id} (room={self.config.room_id}, event_id={event_id})"


_SERVICE: MatrixService | None = None


async def start_service(*, mind: Any) -> MatrixService | None:
    global _SERVICE
    config = MatrixConfig.from_env()
    if config is None:
        return None
    import work_loop
    if not work_loop.reply_hand_enabled():
        raise RuntimeError("Matrix pilot requires PRAXIS_CHAT_REPLY_HAND=on; implicit final text is not a fallback")
    if _SERVICE is not None:
        raise RuntimeError("Matrix service already started")
    service = MatrixService(config, mind=mind)
    try:
        await service.start()
        log.info("Matrix adapter started for %s in one private room", config.user_id)
    except BaseException:
        try:
            await service.stop()
        except BaseException as exc:
            log.error("Matrix startup cleanup failed: %s", type(exc).__name__)
        raise
    _SERVICE = service
    return service


async def stop_service() -> None:
    global _SERVICE
    service, _SERVICE = _SERVICE, None
    if service is not None:
        await service.stop()


def sync_reply(chat_id: str, text: str, reply_to: str = "") -> str:
    service = _SERVICE
    if service is None:
        return agent.DirectSendRefusal("Matrix adapter is not configured")
    return service.reply_sync(chat_id, text, reply_to)
