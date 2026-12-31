"""Small, explicit backup of irreplaceable agent state, not a program image.

The same inventory is used by manual, periodic and migration backups. Existing
archives are never pruned here. Rebuildable code, models, environments and caches
stay outside; a backup is not a replacement for copying a complete data tree
when that tree itself must move during migration.
"""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import json
import re
import tempfile
import zipfile
if __package__:
    from .windows_paths import Path, walk
    from .desktop_layout import state, program_for
else:
    from windows_paths import Path, walk
    from desktop_layout import state, program_for

ESSENTIAL = ("soul", "memory", "dossiers", "graph", "state", "workspace/inbox")
SKIP = {"__pycache__", "node_modules", ".git", ".venv", ".cache", "cache",
        "backups", "shadow", "phone-access", "tool-results", "tmp"}


def configs(root: Path):
    root = state(root)
    yield root / "helene.json"
    directory = root / "agents"
    if directory.is_dir():
        yield from sorted(directory.glob("*/helene.json"))


def load(path: Path) -> dict:
    raw = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "utf-16"):
        try:
            value = json.loads(raw.decode(encoding))
            if not isinstance(value, dict):
                raise ValueError(f"config is not an object: {path}")
            return value
        except UnicodeError:
            continue
    raise ValueError(f"cannot decode config: {path}")


def tree_path(config: Path, value: dict) -> Path:
    tree = Path(value.get("tree") or "data")
    return (tree if tree.is_absolute() else config.parent / tree).resolve()


def _directory(source):
    def failed(error):
        raise error
    for directory, dirs, files in walk(source, followlinks=False, onerror=failed):
        base = Path(directory)
        dirs[:] = sorted(d for d in dirs if d.lower() not in SKIP and not (base / d).is_symlink())
        if source.name == 'memory' and base == source / '.secrets':
            # Dedicated host IPC (including any in-flight private staging),
            # not a subscription login, Fish key or agent memory.
            dirs[:] = [d for d in dirs if d != 'helene-codex-voice-ipc']
        for filename in sorted(files):
            path = base / filename
            if path.is_symlink() or filename.endswith((".pyc", ".log", ".lock")) or ".log." in filename:
                continue
            yield path


def _life_inputs(memory):
    """Only originals tied to the projection, not unrelated inbox/run activity."""
    if __package__:
        from .life_storage import ENROLLMENT_MARKERS, enrolled
    else:
        from life_storage import ENROLLMENT_MARKERS, enrolled
    state = memory / '.state'
    paths = [state / leaf for leaf in ENROLLMENT_MARKERS if (state / leaf).exists()]
    marker = state / 'forks.mode'
    mode = marker.read_bytes() if marker in paths else None
    epoch = None
    if mode == b'active\n':
        epoch = (state / 'forks.epoch').read_text('ascii').strip()
        if not re.fullmatch('[0-9a-f]{32}', epoch):
            raise ValueError('Invalid Life epoch')
        folder = state / 'epoch' / ('sql-' + epoch)
        if not folder.is_dir() or folder.resolve() != folder:
            raise ValueError('Missing Life epoch directory')
        paths.extend(folder.glob('*.json'))
    elif mode not in (None, b'legacy\n') or (mode is None and enrolled(memory.parent)):
        raise ValueError('Incomplete Life transition')
    for pattern in ('life/events/*.jsonl', 'life/compacts/*/*.md', 'life/places.json', 'groups/*/archive.jsonl'):
        paths.extend(memory.glob(pattern))
    stamps = {}
    for p in paths:
        s = p.stat()
        stamps[p] = s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns
    return epoch, stamps


def _memory(memory, prefix, stopped):
    """Bracket the file copy and online SQL cut, never the running writer."""
    import sqlite3
    epoch, before = _life_inputs(memory)
    db = memory / '.state/forks2.sqlite3'
    skip = {db.with_name(db.name + suffix) for suffix in ('', '-wal', '-shm', '-journal')}
    pending = set(before)
    for source in _directory(memory):
        if source not in skip:
            pending.discard(source)
            yield source, prefix + '/' + source.relative_to(memory).as_posix()
    if pending:
        raise ValueError('Missing Life backup input')

    # A commit on another connection can restart every incremental step.
    # Refuse that attempt rather than indefinitely racing a busy writer.
    last = None
    def progress(status, remaining, total):
        nonlocal last
        if stopped():
            raise InterruptedError('backup stopped')
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or (last is not None and remaining >= last):
            raise ValueError('Life database busy; retry backup')
        last = remaining

    with tempfile.TemporaryDirectory(prefix='helene-life-') as tmp:
        copy = Path(tmp) / db.name
        if db.exists() or epoch:
            if db.resolve(strict=True) != db:
                raise ValueError('Redirected Life database')
            try:
                with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True)) as src, closing(sqlite3.connect(copy)) as dst:
                    src.backup(dst, pages=256, progress=progress)
                    if epoch and dst.execute('SELECT incarnation,status FROM control WHERE id=1').fetchone() != (epoch, 'ready'):
                        raise ValueError('Life projection not ready for backup')
            except sqlite3.Error as exc:
                raise ValueError('Cannot snapshot Life database') from exc
        if (epoch, before) != _life_inputs(memory):
            raise ValueError('Life changed during backup; retry')
        if epoch:
            yield None, prefix + '/.state/epoch/sql-' + epoch + '/'
        if copy.exists():
            yield copy, prefix + '/.state/' + db.name


def inventory(root: Path, *, resolved_trees=None):
    """List physical files only. Snapshot substitutes a consistent Life cut."""
    yield from _entries(root, resolved_trees, snapshot_stop=None)


def _entries(root, resolved_trees, *, snapshot_stop):
    root = state(root)
    for config in configs(root):
        if not config.is_file():
            continue
        relative = config.relative_to(root).as_posix()
        yield config, relative
        tree = (resolved_trees or {}).get(relative) or tree_path(config, load(config))
        prefix = "data" if config.parent == root else "agents/" + config.parent.name + "/data"
        for name in ESSENTIAL:
            source = tree / name
            if not source.exists() or source.is_symlink():
                continue
            if source.is_file():
                yield source, f"{prefix}/{name}"
                continue
            if name == 'memory' and snapshot_stop is not None:
                yield from _memory(source, prefix + '/memory', snapshot_stop)
                continue
            for path in _directory(source):
                yield path, prefix + "/" + path.relative_to(tree).as_posix()
        # Telegram sessions and private environment are state, not runtime code.
        for pattern in ("*.session", "*.session-journal", ".env", "telegram/*.session", "telegram/*.session-journal"):
            for path in sorted(tree.glob(pattern)):
                if path.is_file() and not path.is_symlink():
                    yield path, prefix + "/" + path.relative_to(tree).as_posix()


def _desktop_destination(folder, requested):
    """All agents share this ZIP. Never write it into a transferable profile.

    Old settings can name a retained asset inside data, or even a retired
    installation. Keep those files intact and use the desktop default instead.
    """
    from .first_start import plain
    target = folder / requested
    if target.is_relative_to(folder) and '..' not in target.parts:
        target = plain(target)
        options = target.relative_to(plain(folder)).parts
        if options and options[0].casefold() not in ('agents', 'imports', 'returns'):
            return target
    return plain(folder / 'backups')


def destination(root: Path) -> Path:
    program = program_for(root)
    root = state(program)
    config = root / 'helene.json'
    value = load(config)
    setting = (value.get('backup') or {}).get('dir')
    if root != program:
        return _desktop_destination(root, setting or 'backups')
    if setting:
        return (root / setting).resolve()
    # Keep snapshots outside both programme replacements and profile exports.
    tree = tree_path(config, value)
    if tree.is_relative_to(root.resolve()):  # A legacy home awaiting its first committed launch.
        from .portable_profile import default_data
        tree = default_data()
    return tree.with_name(tree.name + '-backups')


def listing(root: Path):
    folder = destination(root)
    items = [{"name": p.name, "bytes": p.stat().st_size, "when": p.stat().st_mtime}
             for p in folder.glob("*.zip") if p.is_file()]
    return {"dir": str(folder), "items": sorted(items, key=lambda r: r["when"], reverse=True)}


def due(root: Path) -> bool:
    days = float((load(state(root) / "helene.json").get("backup") or {}).get("every_days", 7))
    if days <= 0:
        return False
    import time
    newest = max((r["when"] for r in listing(root)["items"]), default=0)
    return time.time() - newest >= days * 86400


def snapshot(root: Path, destination: Path, reason="manual", stopped=lambda: False, *, resolved_trees=None):
    root = root.resolve()
    program = program_for(root)
    folder = state(program)
    if folder != program:
        destination = _desktop_destination(folder, destination)
    destination.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    label = "".join(c if c.isalnum() or c in "-_" else "-" for c in reason)
    target = destination / f"{stamp}-{label}.zip"
    staged = target.with_suffix(".zip.tmp")
    count = size = 0
    try:
        entries = _entries(root, resolved_trees, snapshot_stop=stopped)
        with closing(entries), zipfile.ZipFile(staged, "x", compression=zipfile.ZIP_DEFLATED) as archive:
            for source, name in entries:
                if stopped():
                    raise InterruptedError("backup stopped")
                if source is None:
                    archive.writestr(name, b'')
                    continue
                with source.open("rb") as reader, archive.open(name, "w", force_zip64=True) as writer:
                    while chunk := reader.read(64 * 1024):
                        if stopped():
                            raise InterruptedError("backup stopped")
                        writer.write(chunk)
                        size += len(chunk)
                count += 1
        staged.replace(target)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return {"ok": True, "path": str(target), "files": count, "bytes": size,
            "scope": "essential", "includes_runtime": False}
