"""Publish the authored skill files together, with persistent rollback information."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import hands
import resident_skills
from self_model import FileLock


_ACL = "system.posix_acl_access"
_NO_ACL = {getattr(errno, name, -1) for name in ("ENODATA", "ENOTSUP", "EOPNOTSUPP")}


class RecoveryRequired(RuntimeError):
    """Some transaction files need reconciliation before another write."""


def _paths(skills: Path, slug: str) -> dict[str, Path]:
    if not re.fullmatch(r"[\w-]+", slug) or slug.casefold() == "index":
        raise ValueError("name")
    folder = skills / slug
    for location in (skills.parent, skills, folder):
        if location.is_symlink() or (location.exists() and not location.is_dir()):
            raise ValueError(f"{location.name}: ожидалась обычная папка")
    return {
        "body": skills / f"{slug}.md",
        "metadata": folder / resident_skills.METADATA_NAME,
        "resident": folder / resident_skills.RESIDENT_NAME,
        "index": skills / "INDEX.md",
    }


def _version(path: Path) -> dict | None:
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        if path.is_symlink():
            raise ValueError(f"{path.name}: ожидался обычный файл")
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{path.name}: ожидался обычный файл")
        result = {
            "bytes": base64.b64encode(stream.read()).decode("ascii"),
            "mode": stat.S_IMODE(info.st_mode),
        }
        if hasattr(os, "getxattr"):
            try:
                acl = os.getxattr(stream.fileno(), _ACL)
            except OSError as exc:
                if exc.errno not in _NO_ACL:
                    raise
                acl = None
            result["acl"] = None if acl is None else base64.b64encode(acl).decode("ascii")
    if os.name == "posix":
        result.update(uid=info.st_uid, gid=info.st_gid)
    return result


def _bytes(version: dict | None) -> bytes | None:
    return None if version is None else base64.b64decode(version["bytes"], validate=True)


def _updated(value: bytes | None, old: dict | None) -> dict | None:
    if value is None:
        return None
    return {**(old if old is not None else {"mode": None}),
            "bytes": base64.b64encode(value).decode("ascii")}


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _publish(path: Path, version: dict | None) -> None:
    data = _bytes(version)
    if data is None:
        path.unlink()
    else:
        missing_parent = not path.parent.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        if missing_parent:
            _sync_directory(path.parent.parent)
        fresh = version["mode"] is None
        fd, scratch = hands._open_temp(path.parent, fresh=fresh)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                if "uid" in version:
                    old = os.fstat(stream.fileno())
                    owner = (version["uid"], version["gid"])
                    if (old.st_uid, old.st_gid) != owner:
                        os.fchown(stream.fileno(), *owner)
                if not fresh:
                    os.chmod(scratch, version["mode"])
                if "acl" in version:
                    if version["acl"] is not None:
                        os.setxattr(stream.fileno(), _ACL,
                                    base64.b64decode(version["acl"], validate=True))
                    else:
                        try:
                            os.removexattr(stream.fileno(), _ACL)
                        except OSError as exc:
                            if exc.errno not in _NO_ACL:
                                raise
                os.fsync(stream.fileno())
            if fresh:
                os.link(scratch, path)
            else:
                os.replace(scratch, path)
        finally:
            Path(scratch).unlink(missing_ok=True)
    _sync_directory(path.parent)


def _recover(skills: Path, journal: Path, transaction: dict) -> None:
    paths = _paths(skills, transaction["slug"])
    changes = transaction["files"]
    if not isinstance(changes, dict) or set(changes) - paths.keys():
        raise ValueError("неизвестные пути в квитанции")
    applied, pending = transaction["applied"], transaction["pending"]
    if (not isinstance(applied, list) or set(applied) - changes.keys()
            or len(applied) != len(set(applied)) or pending in applied
            or (pending is not None and pending not in changes)):
        raise ValueError("невалидная граница записи в квитанции")
    conflicts = []
    if pending is not None and _version(paths[pending]) != changes[pending][0]:
        conflicts.append(f"{paths[pending].name} (публикация не подтверждена)")
    for key in reversed(applied):
        before, after = changes[key]
        current = _version(paths[key])
        if current == before:
            continue
        if current != after:
            conflicts.append(paths[key].name)
            continue
        _publish(paths[key], before)
    if conflicts:
        raise RecoveryRequired("после начала записи изменились файлы: " + ", ".join(conflicts))
    _publish(journal, None)


def _index(raw: bytes | None, slug: str, name: str) -> bytes:
    text = (raw or b"").decode("utf-8")
    if re.search(r"\]\((?:[^)\n]*/)?" + re.escape(slug) + r"\.md\)", text):
        return raw
    marker = "## Записаны Praxis"
    if marker not in text:
        text = f"{text}\n\n{marker}\n" if text else f"# Praxis Skills Index\n\n{marker}\n"
    label = name.replace("[", "\\[").replace("]", "\\]")
    separator = "" if text.endswith("\n") else "\n"
    return (text + separator + f"- [{label}]({slug}.md)\n").encode("utf-8")


def _plan(paths: dict[str, Path], old: dict, slug: str, name: str, content: str | None,
          purpose: str | None, trigger: str | None, domains: list | None,
          resident: str | None) -> tuple[dict, list[str]]:
    if not isinstance(name, str) or not name.strip() or name.splitlines() != [name]:
        raise ValueError("name")
    if content is None and old["body"] is None:
        raise ValueError("content")
    desired = dict(old)
    if content is not None:
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content")
        body = content.strip()
        if not body.startswith("#"):
            body = f"# {name}\n\n{body}"
        desired["body"] = _updated((body + "\n").encode(), old["body"])
    current = resident_skills.metadata(paths["metadata"].parent)
    current_domains = current["domains"]
    selected = current_domains
    if current.get("legacy") and not (_bytes(old["resident"]) or b"").strip():
        selected = []
    if any(field is not None for field in (purpose, trigger, domains, resident)):
        if current.get("error"):
            raise ValueError(current["error"])
        if resident is not None and not isinstance(resident, str):
            raise ValueError("resident")
        if domains is not None:
            selected = domains
        if resident is not None:
            body = resident.rstrip()
            desired["resident"] = _updated((body + "\n").encode() if body else None, old["resident"])
            if not body and domains is None:
                selected = []
        if domains == [] and resident is None:
            desired["resident"] = None
        has_resident = bool((_bytes(desired["resident"]) or b"").strip())
        if (domains is not None or resident is not None) and has_resident != bool(selected):
            raise ValueError("для постоянного фрагмента нужны домены, для снятия — пустой фрагмент или []")
        legacy_off = current.get("legacy") and purpose is None and trigger is None and selected == []
        if not legacy_off:
            meta = resident_skills.validate_metadata({
                "schema": resident_skills.METADATA_SCHEMA,
                "purpose": current.get("purpose") if purpose is None else purpose,
                "trigger": current.get("trigger") if trigger is None else trigger,
                "domains": selected,
            })
            desired["metadata"] = _updated(
                (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode(), old["metadata"])
    desired["index"] = _updated(_index(_bytes(old["index"]), slug, name), old["index"])
    return desired, selected


def _json_version(value: dict) -> dict:
    return _updated((json.dumps(value, ensure_ascii=False) + "\n").encode(), {"mode": 0o600})


@contextmanager
def _writing_lock(state: Path):
    # workshop.mutation_lock and Forge use this same lock for home-file edits.
    shared = FileLock(state / "workshop-mutations.lock", timeout=10.0)
    own = FileLock(state / "skill-write.lock")
    finished = False
    try:
        with shared, own:
            yield
            finished = True
    except OSError as exc:
        if finished:
            raise RecoveryRequired("не подтверждено освобождение замка после записи") from exc
        raise
    if shared.lost_to_takeover or own.lost_to_takeover:
        raise RecoveryRequired("в ходе записи сменился владелец замка")


def write(skills: Path, state: Path, slug: str, name: str, content: str | None, *,
          purpose: str | None, trigger: str | None, domains: list | None,
          resident: str | None, on_written) -> dict:
    journal = state / "skill-write.pending.json"
    with _writing_lock(state):
        try:
            pending = _bytes(_version(journal))
            if pending is not None:
                _recover(skills, journal, json.loads(pending))
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
            raise RecoveryRequired("неразрешённая запись в skill-write.pending.json") from exc
        paths = _paths(skills, slug)
        before = {key: _version(path) for key, path in paths.items()}
        desired, selected = _plan(paths, before, slug, name, content, purpose, trigger, domains, resident)
        changes = {key: (before[key], desired[key]) for key in paths if before[key] != desired[key]}
        receipt = {"domains": selected, "files": []}
        if not changes:
            return receipt
        transaction = {"slug": slug, "files": changes, "applied": [], "pending": None}
        began = False
        try:
            _sync_directory(state.parent.parent)
            _sync_directory(state.parent)
            _publish(journal, _json_version(transaction))
            began = True
            for key, (old, new) in changes.items():
                path = _paths(skills, slug)[key]
                if _version(path) != old:
                    raise ValueError(f"конфликт записи {path.name}")
                transaction["pending"] = key
                _publish(journal, _json_version(transaction))
                if _version(path) != old:
                    transaction["pending"] = None
                    raise ValueError(f"конфликт записи {path.name}")
                _publish(path, new)
                if new is not None and new["mode"] is None:
                    published = _version(path)
                    if _bytes(published) != _bytes(new):
                        raise ValueError(f"конфликт записи {path.name}")
                    changes[key] = (old, published)
                    desired[key] = published
                transaction["applied"].append(key)
                transaction["pending"] = None
                _publish(journal, _json_version(transaction))
            for key, path in _paths(skills, slug).items():
                if _version(path) != desired[key]:
                    raise ValueError(f"конфликт записи {path.name}")
            _publish(journal, None)
        except (OSError, ValueError) as exc:
            if not journal.exists():
                if began:
                    raise RecoveryRequired("не подтверждена фиксация операции") from exc
                raise
            try:
                _recover(skills, journal, transaction)
            except (OSError, ValueError, RecoveryRequired) as recovery:
                raise RecoveryRequired(f"skill-write.pending.json: {recovery}") from exc
            raise
        for key, (old, new) in changes.items():
            path = paths[key].relative_to(skills.parent.parent).as_posix()
            receipt["files"].append({
                "path": path,
                "before_sha256": None if old is None else hashlib.sha256(_bytes(old)).hexdigest(),
                "after_sha256": None if new is None else hashlib.sha256(_bytes(new)).hexdigest(),
            })
        receipt["snapshot"] = on_written(receipt["files"])
        return receipt


@dataclass(frozen=True)
class ReadState:
    slug: str | None = ""
    notice: str = ""


@contextmanager
def reading(state: Path):
    """Keep the prompt catalog and resident text on one side of a write."""
    lock = FileLock(state / "skill-write.lock", timeout=1.0)
    try:
        lock.__enter__()
    except OSError:
        yield ReadState(None, "Снимок навыков занят или недоступен.")
        return
    try:
        journal = state / "skill-write.pending.json"
        try:
            pending = _bytes(_version(journal))
            slug = None if pending is None else json.loads(pending)["slug"]
            snapshot = ReadState() if pending is None else ReadState(
                slug if isinstance(slug, str) and re.fullmatch(r"[\w-]+", slug) else None,
                "Прерванная запись навыка. Следующий вызов write_skill проверит восстановление.",
            )
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            snapshot = ReadState(None, "Квитанция прерванной записи навыка не прочитана.")
        yield snapshot
    finally:
        lock.__exit__(None, None, None)
