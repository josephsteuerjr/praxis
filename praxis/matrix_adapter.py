"""Small, durable Matrix text transport for the private Praxis pilot.

The first release deliberately serves one invite-only, unencrypted room.  Matrix owns
transport and transaction ids; the ordinary agent voice still owns what to say.  This
module owns routing, durable ingress/egress and restart recovery, never model decisions.
Secrets come only from runtime configuration and are never included in receipts.
"""
from __future__ import annotations

import asyncio
import contextlib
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
import run_manager

log = logging.getLogger(__name__)
CHAT_PREFIX = "matrix:"
STATE_SCHEMA = 1
_HISTORY_LIMIT = 60
_TYPING_TIMEOUT_MS = 30_000
_TYPING_REFRESH_SECONDS = 20.0
_TYPING_CLEAR_TIMEOUT_SECONDS = 5.0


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


def is_matrix_chat(chat_id: object) -> bool:
    return str(chat_id or "").startswith(CHAT_PREFIX)


def room_from_chat(chat_id: object) -> str:
    value = str(chat_id or "")
    if not value.startswith(CHAT_PREFIX) or len(value) <= len(CHAT_PREFIX):
        raise ValueError("not a Matrix conversation id")
    return value[len(CHAT_PREFIX):]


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
        return cls(homeserver, user_id, token, room_id, senders, state_dir, sync_timeout_ms)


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

    def set_next_batch(self, token: str) -> None:
        with self._lock:
            self._state["next_batch"] = str(token or "")
            self._save()

    def history(self) -> list[dict[str, str]]:
        with self._lock:
            return [dict(row) for row in self._state.get("history", [])[-40:]]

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

    def _recover_run_id(self, event_id: str) -> str:
        """Recover the tiny crash window between run creation and on_run.

        The Matrix event id is present in the immutable conversation snapshot.  A unique
        match is evidence; zero or multiple matches fail closed instead of re-authoring.
        """
        manager = agent._runs()
        matches = []
        needle = event_id.encode("utf-8")
        for run_id in manager.run_ids():
            try:
                payload = (manager.path(run_id) / "context.md").read_bytes()
            except OSError:
                continue
            if needle in payload:
                matches.append(run_id)
        return matches[0] if len(matches) == 1 else ""

    def claim(self, event: dict[str, Any]) -> bool:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            return False
        with self._lock:
            prior = self._state["inbound"].get(event_id)
            if isinstance(prior, dict) and prior.get("status") == "done":
                return False
            # A crash after Matrix accepted every authored reply but before ingress
            # was marked done must not start another voice turn for the same event.
            # One accepted row is not enough when a later reply is still pending.
            outbound = self.outbound_for_event(event_id)
            if outbound and all(
                    row.get("status") == "accepted"
                    and str((row.get("receipt") or {}).get("event_id") or "")
                    for row in outbound):
                self.finish(event_id)
                return False
            now = time.time()
            if isinstance(prior, dict) and float(prior.get("retry_after") or 0) > now:
                return False
            if isinstance(prior, dict) and not prior.get("run_id"):
                recovered = self._recover_run_id(event_id)
                if not recovered:
                    self.block(event_id, "unbound durable run could not be recovered uniquely")
                    return False
                prior["run_id"] = recovered
            self._state["inbound"][event_id] = {
                "status": "processing", "sender": str(event.get("sender") or ""),
                "body": str((event.get("content") or {}).get("body") or ""),
                "run_id": str((prior or {}).get("run_id") or ""),
                "first_seen": float((prior or {}).get("first_seen") or now),
                "read_receipt_at": float((prior or {}).get("read_receipt_at") or 0),
            }
            self._save()
            return True

    def block(self, event_id: str, error: str) -> None:
        with self._lock:
            row = dict(self._state["inbound"].get(event_id) or {})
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
                row.pop("error", None)
                row.pop("retry_after", None)
                if transitioning_to_done:
                    self._history_add("user", str(row.get("body") or ""))
                    accepted = [item for item in self.outbound_for_event(event_id)
                                if item.get("status") == "accepted"]
                    accepted.sort(key=lambda item: float(item.get("accepted_at") or 0))
                    for item in accepted:
                        self._history_add("assistant", str(item.get("text") or ""))
            self._state["inbound"][event_id] = row
            self._save()

    def prepare_outbound(self, *, key: str, room_id: str, text: str, reply_to: str,
                         run_id: str, call_id: str, source_event_id: str) -> dict[str, Any]:
        txn_id = "praxis-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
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
            return [dict(row) for row in self._state["outbound"].values()
                    if row.get("status") in ("pending", "retry")]

    def retry_inbound(self) -> list[dict[str, Any]]:
        with self._lock:
            now = time.time()
            result = []
            for event_id, row in self._state["inbound"].items():
                if row.get("status") not in ("processing", "retry"):
                    continue
                if float(row.get("retry_after") or 0) > now:
                    continue
                result.append({"event_id": event_id, "sender": row.get("sender"),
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

    def mark_attempt(self, key: str, error: str = "") -> dict[str, Any]:
        with self._lock:
            row = dict(self._state["outbound"][key])
            if not error:
                row["attempts"] = int(row.get("attempts") or 0) + 1
            row["status"] = "retry"
            row["last_error"] = str(error)[:300]
            self._state["outbound"][key] = row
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
        if not event_id:
            raise ValueError("Matrix accepted no event id")
        with self._lock:
            row = dict(self._state["outbound"][key])
            if row.get("status") == "accepted":
                prior_id = str((row.get("receipt") or {}).get("event_id") or "")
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

    async def room_state(self, room_id: str) -> list[dict[str, Any]]:
        path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/state"
        response = await self._client.get(path)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise ValueError("Matrix room state response is not a list")
        return payload

    async def send_text(self, room_id: str, txn_id: str, text: str, reply_to: str = "") -> str:
        content: dict[str, Any] = {"msgtype": "m.text", "body": text}
        if reply_to:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
        path = (f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/send/m.room.message/"
                f"{quote(txn_id, safe='')}")
        response = await self._client.put(path, json=content)
        response.raise_for_status()
        event_id = str(response.json().get("event_id") or "")
        if not event_id:
            raise ValueError("Matrix send response has no event_id")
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
        self._close_task: asyncio.Task | None = None
        self.stopping = False

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.stopping = False
        # Privacy and encryption are observed room properties, not configuration wishes.
        # Fail closed before replaying old replies or admitting any new Matrix ingress.
        await self.validate_room_policy()
        # Finish previously accepted/uncertain sends before admitting any new voice work.
        for row in self.store.pending_outbound():
            try:
                await self._deliver(str(row["key"]))
            except Exception as exc:
                log.warning("Matrix outbox %s remains pending: %s", row["key"], type(exc).__name__)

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
        self.stopping = True
        caller_cancelled = None
        timeout = _TYPING_CLEAR_TIMEOUT_SECONDS
        if self.task is not None:
            self.task.cancel()
            # Typing cleanup can spend two phases on refresh and three on clear.
            # Let those finish, with one phase of margin, before escalating sync.
            caller_cancelled = await _drain_task_preserving_cancellation(
                self.task, timeout=timeout, grace=6 * timeout, extra_cancels=1)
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

    async def _sync_loop(self) -> None:
        # First-ever start advances past history; only events after adapter admission
        # are eligible for an autonomous answer. Existing durable state resumes its cursor.
        initialized = bool(self.store.next_batch)
        backoff = 1.0
        while not self.stopping:
            try:
                payload = await self.api.sync(
                    self.store.next_batch,
                    self.config.sync_timeout_ms if initialized else 0,
                )
                # Room privacy is live server state, not a one-time startup fact.
                # Revalidate after every long poll and before advancing the cursor;
                # a policy failure leaves all events retryable for a later safe pass.
                await self.validate_room_policy()
                token = str(payload.get("next_batch") or "")
                if not initialized:
                    if not token:
                        raise ValueError("initial Matrix sync has no next_batch")
                    self.store.set_next_batch(token)
                    initialized = True
                    backoff = 1.0
                    continue
                for event in self.store.retry_inbound():
                    await self._process(event, recovery=True)
                events = self._events(payload)
                for event in events:
                    if self.store.claim(event):
                        await self._process(event)
                if token:
                    self.store.set_next_batch(token)
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Matrix sync retry in %.0fs: %s", backoff, type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    def _events(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        rooms = payload.get("rooms") or {}
        joined = rooms.get("join") or {}
        room = joined.get(self.config.room_id) or {}
        timeline = (room.get("timeline") or {}).get("events") or []
        result = []
        for event in timeline:
            if not isinstance(event, dict) or event.get("type") != "m.room.message":
                continue
            content = event.get("content") or {}
            if content.get("msgtype") != "m.text":
                continue
            relates = content.get("m.relates_to") or {}
            if relates.get("rel_type") == "m.replace":
                continue
            sender = str(event.get("sender") or "")
            if sender == self.config.user_id or sender not in self.config.allowed_senders:
                continue
            if not event.get("event_id") or not str(content.get("body") or "").strip():
                continue
            result.append(event)
        return result

    def _complete_receipted(self, event_id: str) -> bool:
        """Finish only when every authored Matrix reply has an event-id receipt."""
        rows = self.store.outbound_for_event(event_id)
        if not rows:
            return False
        if any(row.get("status") in ("pending", "retry") for row in rows):
            return False
        if any(row.get("status") != "accepted"
               or not str((row.get("receipt") or {}).get("event_id") or "") for row in rows):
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

    async def _process(self, event: dict[str, Any], *, recovery: bool = False) -> None:
        event_id = str(event["event_id"])
        try:
            await self._read_receipt_best_effort(event_id)
            inbound = self.store.inbound(event_id) or {}
            prior_run = str(inbound.get("run_id") or "")
            if recovery and not prior_run:
                recovered = self.store._recover_run_id(event_id)
                if not recovered:
                    self.store.block(event_id, "unbound durable run could not be recovered uniquely")
                    return
                self.store.bind_run(event_id, recovered)
                prior_run = recovered
            prior = self.store.outbound_for_event(event_id)
            for row in prior:
                if row.get("status") in ("pending", "retry"):
                    await self._deliver(str(row["key"]))
            prior = self.store.outbound_for_event(event_id)
            if self._complete_receipted(event_id):
                return
            if any(row.get("status") == "dead_letter" for row in prior):
                raise RuntimeError("previous Matrix reply was rejected")
            if prior_run:
                # An existing durable run is never re-authored.  Resume exactly that
                # run, then reconcile its Matrix outbox and local ingress receipt.
                try:
                    status = str(agent._runs().manifest(prior_run).get("status") or "")
                except Exception:
                    status = ""
                if status in ("done", "wait", "blocked", "cancelled"):
                    if self.store.outbound_for_event(event_id):
                        raise RuntimeError("terminal Matrix run still lacks a complete delivery receipt")
                    self.store.finish(event_id)
                    return
                if status == "failed":
                    raise RuntimeError("prior Matrix voice run failed before delivery")
                async with self._typing_indicator():
                    async with self.mind:
                        resumed = await asyncio.to_thread(agent.resume_durable_run, prior_run)
                for row in self.store.outbound_for_event(event_id):
                    if row.get("status") in ("pending", "retry"):
                        await self._deliver(str(row["key"]))
                if self._complete_receipted(event_id):
                    return
                try:
                    status = str(agent._runs().manifest(prior_run).get("status") or "")
                except Exception:
                    status = ""
                if status in ("done", "wait", "blocked", "cancelled"):
                    if self.store.outbound_for_event(event_id):
                        raise RuntimeError("terminal Matrix run still lacks a complete delivery receipt")
                    self.store.finish(event_id)
                    return
                raise RuntimeError(f"prior Matrix run is not settled: {resumed!r}")
            async with self._typing_indicator():
                async with self.mind:
                    envelope = await asyncio.to_thread(self._voice, event)
            # A reply accepted before a later model interruption is already delivered.
            # Otherwise a deferred envelope or any pending/dead outbound row keeps the
            # inbound event retryable; the next pass resumes the bound run, never reauthors.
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
        except Exception as exc:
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
        conversation = f"[Matrix · {sender} · {event_id}]\n{body}"
        return self.voice(
            chat_id, conversation, speaker=sender, is_owner=False, known=True,
            is_dm=False, ctx=ctx, history=self.store.history(), current_text=body,
            on_run=lambda run_id: self.store.bind_run(event_id, run_id),
        )

    async def _deliver(self, key: str) -> dict[str, Any]:
        row = self.store.outbound(key)
        if row is None:
            raise KeyError(key)
        if row.get("status") == "accepted":
            return row
        if row.get("status") == "dead_letter":
            return row
        self.store.mark_attempt(key)
        # The room may have changed since the last sync.  A fresh server-state
        # check narrows the remaining change-vs-send race; it is not a distributed lock.
        await self.validate_room_policy()
        try:
            event_id = await self.api.send_text(
                str(row["room_id"]), str(row["txn_id"]), str(row["text"]), str(row.get("reply_to") or ""),
            )
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status == 429 or status >= 500:
                self.store.mark_attempt(key, f"HTTP {status}")
                raise agent.DurableSideEffectPending(key, f"Matrix HTTP {status}; same transaction retained") from exc
            self.store.mark_dead(key, f"HTTP {status}")
            return self.store.outbound(key) or row
        except Exception as exc:
            self.store.mark_attempt(key, type(exc).__name__)
            raise agent.DurableSideEffectPending(key, f"Matrix send outcome unknown; same transaction retained") from exc
        return self.store.accept(key, event_id)

    def reply_sync(self, chat_id: str, text: str, reply_to: str = "") -> str:
        if self.loop is None or self.stopping:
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
        if reply_to and reply_to != source_event:
            return agent.DirectSendRefusal("Matrix pilot replies only to the current source event")
        key = f"matrix-outbox:{run_id}:tool:{call_id}"
        row = self.store.prepare_outbound(
            key=key, room_id=room_id, text=str(text), reply_to=reply_to,
            run_id=run_id, call_id=call_id, source_event_id=source_event,
        )
        if row.get("status") == "dead_letter":
            return agent.DirectSendRefusal(f"Matrix rejected this reply: {row.get('last_error') or 'unknown'}")
        future = asyncio.run_coroutine_threadsafe(self._deliver(key), self.loop)
        try:
            result = future.result(timeout=45)
        except agent.DurableSideEffectPending:
            raise
        except Exception as exc:
            future.cancel()
            raise agent.DurableSideEffectPending(key, f"Matrix delivery wait: {type(exc).__name__}") from exc
        if result.get("status") != "accepted":
            return agent.DirectSendRefusal(f"Matrix reply was not accepted: {result.get('last_error') or 'unknown'}")
        event_id = (result.get("receipt") or {}).get("event_id")
        return f"Отправила → Matrix {self.config.user_id} (room={room_id}, event_id={event_id})"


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
    await service.start()
    _SERVICE = service
    log.info("Matrix adapter started for %s in one private room", config.user_id)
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
