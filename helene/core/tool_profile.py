"""Authored tool presentation policy, backed by an append-only JSONL ledger."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from difflib import get_close_matches
import json
import os
from pathlib import Path
import re
import uuid

from self_model import FileLock, atomic_write, utc_now
from tool_offerings import PROFILE_CORE, canonical_json, local_function_names


SCHEMA = "praxis.tool-offerings.v1"
ACTIONS = ("set", "add", "remove", "reset", "rollback")
MODES = ("full", "pointers")
_EVENT_ID = re.compile(r"tool-profile-[0-9a-f]{32}\Z")
_DEPLOY = re.compile(r"deploy:[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_NAME = re.compile(r"[A-Za-z0-9_-]+\Z")
_EVENT_FIELDS = frozenset({
    "schema", "event_id", "ts", "actor", "run_id", "reason", "scope", "room_id", "op",
    "expected_revision", "revision", "supersedes", "rollback_of", "state",
})


class ProfileError(ValueError):
    pass


class RevisionConflict(ProfileError):
    def __init__(self, revision: int):
        self.revision = revision
        super().__init__("Ревизия изменилась. Перечитай tool_profile(action=show).")


class CommitUncertain(RuntimeError):
    pass


def _scope_key(scope: str, room_id: str) -> tuple[str, str]:
    if scope == "global" and room_id == "":
        return scope, room_id
    if (scope == "room" and isinstance(room_id, str) and room_id and room_id == room_id.strip()
            and "__topic__" not in room_id and not any(ord(ch) < 32 for ch in room_id)):
        return scope, room_id
    raise ProfileError("Для scope=room нужен канонический идентификатор текущей комнаты.")


def _names(value: object, *, field: str, known: frozenset[str] | None = None) -> set[str]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or _NAME.fullmatch(item) is None for item in value
    ):
        raise ProfileError(f"{field} должен быть списком имён рук.")
    names = set(value)
    if len(names) != len(value):
        raise ProfileError(f"{field} содержит повторяющиеся имена.")
    if known is not None and (unknown := sorted(names - known)):
        details = []
        for item in unknown:
            similar = get_close_matches(item, sorted(known), n=3)
            details.append(item + (f" (похожие: {', '.join(similar)})" if similar else ""))
        raise ProfileError("Неизвестные руки: " + ", ".join(details))
    return names


def _path(base: Path) -> Path:
    root = base.resolve()
    path = root / "memory" / "tool_offerings" / "events.jsonl"
    if path.resolve() != path or any(
        candidate.is_symlink() for candidate in (path.parent.parent, path.parent, path, path.with_suffix(".lock"))
    ):
        raise ProfileError("Путь журнала tool_profile выходит за пределы домашней памяти.")
    return path


def _unique_pairs(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ProfileError("В записи журнала повторяется поле.")
    return result


def _check_event(event: dict, revision: int, previous: dict | None,
                 by_id: dict, migration: dict | None) -> None:
    if (not isinstance(event, dict) or set(event) != _EVENT_FIELDS or event["schema"] != SCHEMA
            or type(event["revision"]) is not int or event["revision"] != revision
            or type(event["expected_revision"]) is not int or event["expected_revision"] != revision - 1
            or event["op"] not in ACTIONS):
        raise ProfileError("Неверная схема или цепочка ревизий.")
    if any(not isinstance(event[field], str) for field in (
        "event_id", "ts", "actor", "run_id", "reason", "supersedes", "rollback_of",
    )):
        raise ProfileError("Неверный тип поля события.")
    if (_EVENT_ID.fullmatch(event["event_id"]) is None or event["event_id"] in by_id
            or event["supersedes"] != (previous["event_id"] if previous else "")
            or not event["reason"].strip() or not event["ts"].endswith("Z")):
        raise ProfileError("Неверный идентификатор, предшественник или провенанс события.")
    try:
        datetime.fromisoformat(event["ts"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ProfileError("Неверное время события.") from exc
    scope, room = _scope_key(event["scope"], event["room_id"])
    state = event["state"]
    if state is not None:
        if (not isinstance(state, dict) or set(state) != {"mode", "native"}
                or state["mode"] not in MODES
                or state["native"] != sorted(_names(state["native"], field="native"))):
            raise ProfileError("Неверное состояние профиля.")
    elif scope != "room" or event["op"] not in ("reset", "rollback"):
        raise ProfileError("Только комнатный reset или rollback может вернуть наследование.")
    op = event["op"]
    if revision == 1:
        if (scope != "global" or op != "set" or _DEPLOY.fullmatch(event["actor"]) is None
                or state["mode"] != "full" or not state["native"]):
            raise ProfileError("Первое событие должно быть явной full-миграцией.")
    elif event["actor"] != "praxis:self":
        raise ProfileError("Автор правки профиля должен быть Praxis.")
    if op == "rollback":
        target = by_id.get(event["rollback_of"])
        if not target or (target["scope"], target["room_id"], target["state"]) != (scope, room, state):
            raise ProfileError("Rollback отличается от исходной записи того же scope.")
    elif event["rollback_of"]:
        raise ProfileError("rollback_of допустим только в событии rollback.")
    if op == "reset" and state != (migration["state"] if scope == "global" else None):
        raise ProfileError("Reset ссылается на неизвестное исходное состояние.")


@dataclass(frozen=True)
class Ledger:
    active: bool
    raw: bytes
    events: tuple[dict, ...]
    latest: dict[tuple[str, str], dict]
    diagnostic: str = ""

    @property
    def revision(self) -> int:
        return len(self.events)

    def effective(self, room_id: str) -> dict | None:
        room = self.latest.get(("room", room_id))
        return room if room and room["state"] is not None else self.latest.get(("global", ""))

    def select(self, room_id: str, *, forge_run: bool = False) -> dict:
        """Resolve authored policy; the Forge override limits where pointers may apply."""
        event = self.effective(room_id)
        override = os.getenv("PRAXIS_TOOL_PROFILE_OVERRIDE", "").strip().lower()
        pointer_lever = os.getenv("PRAXIS_TOOLS_POINTERS", "").strip().lower()
        diagnostic = self.diagnostic
        mode = event["state"]["mode"] if event else "full"
        scope = event["scope"] if event else "migration_fallback"
        source = ""
        if override and override not in (*MODES, "forge"):
            diagnostic = diagnostic or "Неизвестный PRAXIS_TOOL_PROFILE_OVERRIDE."
        if pointer_lever in {"off", "0", "false", "no"}:
            source, mode, scope = "PRAXIS_TOOLS_POINTERS=off", "full", "run_override"
        elif not diagnostic and override:
            source, scope = f"PRAXIS_TOOL_PROFILE_OVERRIDE={override}", "run_override"
            if override != "forge":
                mode = override
            elif not forge_run:
                mode = "full"
        if diagnostic:
            mode, scope = "full", "migration_fallback"
        return {
            "mode": mode, "scope": scope, "revision": event["revision"] if event else 0,
            "source_event_id": event["event_id"] if event else "",
            "selected_by": event["actor"] if event else "runtime",
            "authored_native": event["state"]["native"] if event else [],
            "env_override": source, "diagnostic": diagnostic,
        }


def _read(path: Path) -> Ledger:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return Ledger(False, b"", (), {})
    if not raw or not raw.endswith(b"\n"):
        raise ProfileError("Журнал пуст или его последняя запись оборвана.")
    events, latest, by_id = [], {}, {}
    for revision, line in enumerate(raw.split(b"\n")[:-1], 1):
        try:
            event = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_pairs)
            key = _scope_key(event.get("scope"), event.get("room_id")) if isinstance(event, dict) else None
            _check_event(event, revision, latest.get(key), by_id, events[0] if events else None)
        except (ValueError, KeyError, TypeError, RecursionError, UnicodeError) as exc:
            raise ProfileError(f"Повреждён журнал tool_profile, запись {revision}: {exc}") from exc
        events.append(event)
        latest[key] = event
        by_id[event["event_id"]] = event
    return Ledger(True, raw, tuple(events), latest)


def load(base: Path) -> Ledger:
    try:
        return _read(_path(base))
    except (OSError, RuntimeError, ProfileError) as exc:
        return Ledger(True, b"", (), {}, str(exc))


def _publish(path: Path, ledger: Ledger, *, key: tuple[str, str], op: str,
             state: dict | None, reason: str, actor: str, run_id: str = "",
             rollback_of: str = "") -> dict:
    previous = ledger.latest.get(key)
    revision = ledger.revision + 1
    event = {
        "schema": SCHEMA, "event_id": f"tool-profile-{uuid.uuid4().hex}",
        "ts": utc_now(), "actor": actor, "run_id": run_id, "reason": reason.strip(),
        "scope": key[0], "room_id": key[1], "op": op, "expected_revision": revision - 1,
        "revision": revision, "supersedes": previous["event_id"] if previous else "",
        "rollback_of": rollback_of, "state": state,
    }
    _check_event(event, revision, previous, {row["event_id"]: row for row in ledger.events},
                 ledger.events[0] if ledger.events else None)
    atomic_write(path, ledger.raw + canonical_json(event).encode("utf-8") + b"\n")
    if os.name == "posix":
        try:
            for directory in (path.parent, path.parent.parent) if not ledger.active else (path.parent,):
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except OSError as exc:
            raise CommitUncertain(f"Проверь commit журнала для {event['event_id']}.") from exc
    return event


def initialize(base: Path, *, deploy_sha: str, catalog: list[dict]) -> dict:
    """Explicit deployment step. An existing journal is returned intact."""
    actor = f"deploy:{deploy_sha}"
    if _DEPLOY.fullmatch(actor) is None:
        raise ProfileError("Нужен точный SHA исходников миграции.")
    path = _path(base)
    with FileLock(path.with_suffix(".lock")):
        ledger = _read(_path(base))
        if ledger.active:
            return ledger.events[0]
        return _publish(
            path, ledger, key=("global", ""), op="set",
            state={"mode": "full", "native": sorted(local_function_names(catalog))},
            reason="Сохранить полную выдачу схем при миграции.", actor=actor,
        )


def change(base: Path, *, action: str, scope: str, room_id: str, expected_revision: int,
           known: frozenset[str], pinned: frozenset[str], reason: str, run_id: str,
           mode: str = "", native: list | None = None, names: list | None = None,
           rollback_of: str = "") -> tuple[dict, Ledger, Ledger]:
    key = _scope_key(scope, room_id)
    if (action not in ACTIONS or type(expected_revision) is not int or expected_revision < 0
            or not isinstance(reason, str) or not reason.strip()):
        raise ProfileError("Для записи нужны операция, ожидаемая ревизия и причина.")
    if (not isinstance(mode, str) or not isinstance(rollback_of, str)
            or (mode and action != "set") or (native is not None and action != "set")
            or (names is not None and action not in ("add", "remove"))
            or (bool(rollback_of) != (action == "rollback"))):
        raise ProfileError("Поля не соответствуют операции tool_profile.")
    path = _path(base)
    with FileLock(path.with_suffix(".lock")):
        ledger = _read(_path(base))
        if not ledger.active:
            raise ProfileError("Сначала нужна явная миграция tool_profile.")
        if expected_revision != ledger.revision:
            raise RevisionConflict(ledger.revision)
        if action == "set":
            if mode not in MODES:
                raise ProfileError("Укажи mode=full или mode=pointers.")
            if native is None and mode == "pointers":
                raise ProfileError("Укажи полный список native для mode=pointers.")
            selected = _names(native if native is not None else [], field="native", known=known)
            state = {"mode": mode, "native": sorted(known if mode == "full" else selected | pinned)}
        elif action in ("add", "remove"):
            delta = _names(names, field="names", known=known)
            if not delta:
                raise ProfileError("Укажи хотя бы одно имя в names.")
            if action == "remove" and (denied := sorted(delta & (pinned | PROFILE_CORE))):
                raise ProfileError("Эти руки обязательны: " + ", ".join(denied))
            current = ledger.effective(room_id)["state"]
            selected = set(current["native"])
            selected = selected | delta if action == "add" else selected - delta
            state = {"mode": current["mode"], "native": sorted(selected | pinned)}
        elif action == "reset":
            state = ledger.events[0]["state"] if scope == "global" else None
        else:
            target = next((row for row in ledger.events if row["event_id"] == rollback_of), None)
            if target is None or (target["scope"], target["room_id"]) != key:
                raise ProfileError("Нужна запись rollback_of из того же scope и комнаты.")
            state = target["state"]
        event = _publish(path, ledger, key=key, op=action, state=state,
                         actor="praxis:self", reason=reason, run_id=run_id, rollback_of=rollback_of)
        return event, ledger, _read(path)


if __name__ == "__main__":
    import argparse
    import subprocess
    import agent

    parser = argparse.ArgumentParser(description="Explicitly initialize the full tool profile")
    parser.add_argument("--deploy-sha", required=True)
    args = parser.parse_args()
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parent, text=True,
    ).strip()
    if args.deploy_sha != head:
        parser.error("--deploy-sha must match the checkout HEAD")
    channel = agent.ChannelContext.from_legacy(
        None, is_dm=True, owner=False, known=True, scope="owner",
    )
    print(canonical_json(initialize(agent.BASE, deploy_sha=args.deploy_sha,
                                    catalog=agent.catalog_tools_for(channel, include_profile=False))))
