"""Durable ownership ledger for autonomous scheduled email occurrences.

SMTP has no provider idempotency key here.  The durable boundary is therefore an
immutable intent before the call, an attempt before the ambiguous network phase,
and a terminal accepted/unknown receipt afterwards.  Only an explicit pre-wire
refusal returns an occurrence to ``pending``; an interrupted attempt becomes
``unknown`` and is never retried blindly.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from core.file_state import locked, replace_text, sync_directory

_SCHEMA = "praxis.scheduled-email.v1"
_LOCAL_LOCK = threading.RLock()
_TERMINAL = {"accepted", "unknown"}


def _mkdir_durable(path: Path) -> None:
    """Confirm the ledger's directory names even after an interrupted opening."""
    path.mkdir(parents=True, exist_ok=True)
    # mkdir may have succeeded on a previous open whose fsync failed. Existence
    # alone cannot prove durability of a name; confirm the complete parent chain.
    for parent in path.resolve().parents:
        sync_directory(parent)


class ScheduledEmailError(RuntimeError):
    pass


class ScheduledEmailConflict(ScheduledEmailError):
    pass


def occurrence_key(task: dict[str, Any]) -> str:
    """Stable across retries/restarts and distinct for each recur occurrence."""
    identity = {"task_id": str(task.get("id") or ""), "when": str(task.get("when") or "")}
    if not identity["task_id"]:
        raise ScheduledEmailError("scheduled email task id is empty")
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return "scheduled-email:" + hashlib.sha256(encoded).hexdigest()


def _intent(task: dict[str, Any]) -> dict[str, str]:
    goal = str(task.get("goal") or "")
    return {
        "task_id": str(task.get("id") or ""),
        "when": str(task.get("when") or ""),
        "to": str(task.get("target") or ""),
        "subject": goal[:80],
        "body": goal,
    }


class ScheduledEmailLedger:
    """One atomically replaced, fsynced document per immutable occurrence."""

    def __init__(self, root: str | os.PathLike[str] | None = None, *,
                 clock: Callable[[], float] = time.time) -> None:
        if root is None:
            base = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
            root = base / "memory" / ".state" / "scheduled_email"
        self.root = Path(root)
        _mkdir_durable(self.root)
        self.clock = clock
        self._lock_path = self.root / ".lock"

    def _path(self, key: str) -> Path:
        if not key.startswith("scheduled-email:") or len(key) != 80:
            raise ScheduledEmailError("invalid scheduled email key")
        digest = key.removeprefix("scheduled-email:")
        try:
            int(digest, 16)
        except ValueError as exc:
            raise ScheduledEmailError("invalid scheduled email key") from exc
        return self.root / f"{digest}.json"

    def _read(self, key: str) -> dict[str, Any] | None:
        try:
            raw = self._path(key).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        state = json.loads(raw)
        if (not isinstance(state, dict) or state.get("schema") != _SCHEMA
                or state.get("key") != key or state.get("state") not in
                {"pending", "in_flight", *_TERMINAL}
                or not isinstance(state.get("intent"), dict)
                or not isinstance(state.get("events"), list)
                or not state["events"]):
            raise ScheduledEmailError(f"invalid scheduled email ledger: {key}")
        return state

    def _write(self, state: dict[str, Any]) -> None:
        replace_text(self._path(state["key"]),
                     json.dumps(state, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":"), allow_nan=False) + "\n")

    def _event(self, state: dict[str, Any], kind: str, **data: Any) -> None:
        now = float(self.clock())
        event = {"id": uuid.uuid4().hex, "kind": kind,
                 "at": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(),
                 **data}
        state["events"].append(event)
        state["updated_at"] = event["at"]

    @staticmethod
    def _public(state: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy(state)

    def prepare(self, task: dict[str, Any]) -> dict[str, Any]:
        key, intent = occurrence_key(task), _intent(task)
        with _LOCAL_LOCK, locked(self._lock_path):
            state = self._read(key)
            if state is not None:
                if state["intent"] != intent:
                    raise ScheduledEmailConflict("scheduled email occurrence intent is immutable")
                return self._public(state)
            now = float(self.clock())
            state = {
                "schema": _SCHEMA, "key": key, "intent": intent,
                "state": "pending", "attempts": 0, "attempt_id": None,
                "receipt": None, "created_at": dt.datetime.fromtimestamp(
                    now, dt.timezone.utc).isoformat(), "updated_at": "",
                "events": [],
            }
            self._event(state, "intent")
            self._write(state)
            return self._public(state)

    def get(self, key: str) -> dict[str, Any] | None:
        with _LOCAL_LOCK, locked(self._lock_path):
            state = self._read(key)
            return self._public(state) if state is not None else None

    def begin_attempt(self, key: str) -> dict[str, Any]:
        with _LOCAL_LOCK, locked(self._lock_path):
            state = self._read(key)
            if state is None:
                raise KeyError(key)
            if state["state"] in _TERMINAL:
                return self._public(state)
            if state["state"] == "in_flight":
                # A competing/restored caller never adopts an existing attempt as
                # its own transport authority.
                attempt_id = str(state.get("attempt_id") or "")
                state["state"] = "unknown"
                state["attempt_id"] = None
                detail = "existing scheduled email attempt has unknown SMTP outcome"
                state["receipt"] = {"outcome": "unknown", "detail": detail}
                self._event(state, "unknown", attempt_id=attempt_id, detail=detail)
                self._write(state)
                return self._public(state)
            state["attempts"] += 1
            attempt_id = uuid.uuid4().hex
            state["attempt_id"] = attempt_id
            state["state"] = "in_flight"
            self._event(state, "attempt", attempt_id=attempt_id,
                        attempt=state["attempts"])
            self._write(state)
            return self._public(state)

    def pre_wire_failure(self, key: str, attempt_id: str, outcome: object) -> dict[str, Any]:
        """Only mailer outcomes that prove no SMTP effect may use this transition."""
        return self._finish(key, attempt_id, "pending", "pre_wire", outcome)

    def finish(self, key: str, attempt_id: str, outcome: str,
               detail: object) -> dict[str, Any]:
        if outcome not in _TERMINAL:
            raise ScheduledEmailError("invalid scheduled email outcome")
        return self._finish(key, attempt_id, outcome, outcome, detail)

    def _finish(self, key: str, attempt_id: str, new_state: str,
                event_kind: str, detail: object) -> dict[str, Any]:
        with _LOCAL_LOCK, locked(self._lock_path):
            state = self._read(key)
            if state is None:
                raise KeyError(key)
            if (state["state"] != "in_flight" or state.get("attempt_id") != attempt_id):
                return self._public(state)
            state["state"] = new_state
            state["attempt_id"] = None
            text = str(detail or "")[:4000]
            if new_state in _TERMINAL:
                state["receipt"] = {"outcome": new_state, "detail": text}
            self._event(state, event_kind, attempt_id=attempt_id, detail=text)
            self._write(state)
            return self._public(state)

    def reconcile(self, key: str, reason: object) -> dict[str, Any]:
        """A persisted attempt with no usable outcome is terminal unknown, never retry."""
        with _LOCAL_LOCK, locked(self._lock_path):
            state = self._read(key)
            if state is None:
                raise KeyError(key)
            if state["state"] != "in_flight":
                return self._public(state)
            attempt_id = str(state.get("attempt_id") or "")
            state["state"] = "unknown"
            state["attempt_id"] = None
            detail = str(reason or "")[:4000]
            state["receipt"] = {"outcome": "unknown", "detail": detail}
            self._event(state, "unknown", attempt_id=attempt_id, detail=detail)
            self._write(state)
            return self._public(state)


__all__ = ["ScheduledEmailConflict", "ScheduledEmailError", "ScheduledEmailLedger",
           "occurrence_key"]
