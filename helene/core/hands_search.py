"""Поиск по файлам отдельным процессом: `python -I -S hands_search.py`, запрос JSON в stdin.

Отдельный файл ради старта: дом обходится десятками частей, и дочернему процессу незачем
поднимать logging/subprocess/tempfile. Только stdlib; вызывают hands.search и hands.walk.
Основной процесс файлов поиска не читает: при сбое здесь ответ «не знаю», а не второй обход.
"""
import fnmatch
import json
import os
import sys
import time
from pathlib import Path, PurePath


def valid_glob(mask):
    # A glob is a selector *within* its root, never a second path resolver.
    return (bool(mask) and not PurePath(mask).is_absolute()
            and ".." not in mask.split("/") and "\\" not in mask)


def private_roots(base):
    """The runner supplies HELENE_CONFIG; contained scripts get only a file policy.

    Only legacy POSIX main shares a home with the desktop and peers. The fixed
    stop latch is under data/ even for the new, split profile.
    """
    config = os.environ.get('HELENE_CONFIG')
    if config:
        home = Path(config).parent.parent
        if Path(config) == home / 'desktop' / 'helene.json':
            latch = home / 'data' / 'owner-stop.json'
            if base.resolve() == home:
                return (home / 'desktop', home / 'agents', home / '.desktop-download.json', latch)
            if base.resolve() == home / 'data':
                return (latch,)
    policy = os.environ.get('PRAXIS_HAND_FILE_POLICY')
    return tuple(map(Path, json.loads(policy).get('private', ()))) if policy else ()


def private_path(path, private):
    """Absolute directory boundaries, not names to suppress in every project."""
    for root in private:
        if path.is_relative_to(root):
            return True
        # On case-insensitive APFS, resolve() preserves the caller's spelling.
        if sys.platform == 'darwin' and len(path.parts) >= len(root.parts):
            prefix = Path(*path.parts[:len(root.parts)])
            if str(prefix).casefold() == str(root).casefold():
                try:
                    if prefix.samefile(root):
                        return True
                except FileNotFoundError:
                    continue
    return False


def public_glob(base, pattern, private):
    """Prune the private top level before glob descends into other profiles."""
    if private_path(base, private):
        return
    if not any(root.parent == base and root.name in ('desktop', 'agents') for root in private):
        yield from base.glob(pattern)
        return
    parts = Path(pattern).parts
    if not parts or pattern.endswith('/'):
        return  # Only files are consumed.
    first, *rest = parts
    while first == '**' and rest and rest[0] == '**':
        rest.pop(0)
    if first == '**' and rest:
        # ** can match zero directories, or consume one visible directory.
        yield from public_glob(base, '/'.join(rest), private)
    for child in base.glob('*' if first == '**' else first):
        if private_path(child, private):
            continue
        if not rest:
            yield child
        if (rest or first == '**') and not child.is_symlink() and child.is_dir():
            yield from child.glob(pattern if first == '**' else '/'.join(rest))


def scoped_file(name, root, private=()):
    """Allow file links only to this resolved root; never traverse directory links.

    Explicit root links were resolved by the caller. Implicit directory links (even
    in-root ones) are excluded to avoid cycles/duplicate subtrees in every route.
    This is a stable-tree scope contract, not a race-proof OS sandbox.
    """
    path, base = Path(name), Path(root).resolve()
    try:
        path.relative_to(base)
        if any(parent.is_symlink() for parent in path.parents if parent != base
               and base in parent.parents):
            return False
        target = path.resolve()
        target.relative_to(base)
        return not private_path(target, private) and path.is_file()
    except (OSError, ValueError, RuntimeError):
        return False


def collect(start, recursive, mask, skip_dirs, budget, deadline, scope_root=None, private=()):
    """Файлы под маску, предсказуемым порядком. -> (пути, упёрлись ли в срок)."""
    found = []
    stack = [start]
    while stack:
        if deadline is not None and time.monotonic() > deadline:
            return found, True
        folder = stack.pop()
        try:
            if private and private_path(Path(folder), private):
                continue
            with os.scandir(folder) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError:
            continue
        nested = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if recursive and entry.name not in skip_dirs:
                        nested.append(entry.path)
                elif scoped_file(entry.path, scope_root or start, private) and fnmatch.fnmatchcase(entry.name, mask):
                    found.append(entry.path)
                    if len(found) >= budget:
                        return found, False
            except OSError:
                continue
        stack.extend(reversed(nested))
    return found, False


def search(request):
    root, literal, cap = request["root"], request["literal"], int(request["cap"])
    seconds, limit = float(request["seconds"]), int(request["max_bytes"])
    deadline = time.monotonic() + seconds if seconds > 0 else None
    glob = request["glob"]
    if not valid_glob(glob):
        return {"ok": False, "msg": "плохая маска: только относительная внутри корня, без .."}
    mask = glob[3:] if glob.startswith("**/") else glob
    if "/" in mask:
        # Direct hands.search also supports composite globs, with literal matching.
        import re
        result = walk(dict(request, pattern=re.escape(literal), scan_cap=request["budget"],
                           skip_runs=False))
        if not result.get("ok"):
            return result
        return {"ok": True, "files_seen": result["files_seen"],
                "capped": result["stop"] in ("cap", "scan"),
                "hits": [f"{p}:{n}: {text}" for p, n, text in result["rows"]],
                "out_of_time": result["stop"] == "time", "too_large": result["too_large"]}
    files, out_of_time = collect(root, glob.startswith("**/"), glob.rsplit("/", 1)[-1],
                                 frozenset(request["skip_dirs"]), int(request["budget"]), deadline,
                                 request.get("scope_root", root), tuple(map(Path, request.get('private', ()))))
    files.sort()
    needle = literal.encode("utf-8")
    hits = []
    too_large = 0
    for name in files:
        if len(hits) >= cap:
            break
        if deadline is not None and time.monotonic() > deadline:
            out_of_time = True
            break
        try:
            if os.stat(name).st_size > limit:
                too_large += 1
                continue
            with open(name, "rb") as fh:
                head = fh.read(8192)
                if b"\0" in head:
                    continue  # бинарный файл
                raw = head + fh.read()
        except OSError:
            continue
        if needle not in raw:
            continue
        rel = os.path.relpath(name, root).replace(os.sep, "/").encode("utf-8", "replace").decode("utf-8")
        for number, line in enumerate(raw.decode("utf-8", "replace").split("\n"), 1):
            if literal in line:
                hits.append(f"{rel}:{number}: {line.strip()[:180]}")
                if len(hits) >= cap:
                    break
    return {"ok": True, "files_seen": len(files), "capped": len(hits) >= cap, "hits": hits,
            "out_of_time": out_of_time, "too_large": too_large}


def walk(request):
    """Регулярка или составная маска: ленивый обход с потолками мастерской и потолком размера.

    `re` подключается только здесь: литерал запускают десятками за один обход дома."""
    import re

    if not valid_glob(request["glob"]):
        return {"ok": False, "msg": "плохая маска: только относительная внутри корня, без .."}
    base = Path(request["root"]).resolve()
    scope = Path(request.get("scope_root", base)).resolve()
    rx = re.compile(request["pattern"])
    cap, scan_cap, limit = int(request["cap"]), int(request["scan_cap"]), int(request["max_bytes"])
    seconds = float(request["seconds"])
    deadline = time.monotonic() + seconds if seconds > 0 else None
    skip_dirs = frozenset(request["skip_dirs"])
    rows, files_seen, scanned, too_large, stop = [], 0, 0, 0, ""
    try:
        private = tuple(map(Path, request.get('private', ())))
        for path in public_glob(base, request["glob"], private):
            scanned += 1
            if scan_cap > 0 and scanned > scan_cap:
                stop = "scan"
                break
            # Часы не на каждом пути: сам вызов дороже проверки маски. После чтения файла — всегда.
            if deadline is not None and not scanned % 256 and time.monotonic() > deadline:
                stop = "time"
                break
            try:
                rel = path.relative_to(base)
                # Exclusions apply within this traversal, not to its ancestors
                # (nor to the filename). Scope can span home budget partitions.
                if not scoped_file(path, scope, private) or skip_dirs.intersection(rel.parts[:-1]):
                    continue
                if request["skip_runs"] and rel.parts[:2] == ("memory", "runs"):
                    continue
                files_seen += 1
                if path.stat().st_size > limit:
                    too_large += 1
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
            except (OSError, ValueError, RuntimeError):
                continue
            name = rel.as_posix().encode("utf-8", "replace").decode("utf-8")
            for number, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    rows.append([name, number, line.strip()[:180]])
                    if len(rows) > cap:
                        break
            if len(rows) >= cap:
                stop = "cap"
                break
            if deadline is not None and time.monotonic() > deadline:
                stop = "time"
                break
    except (ValueError, NotImplementedError) as exc:
        return {"ok": False, "msg": f"плохая маска: {exc}"}
    return {"ok": True, "rows": rows, "files_seen": files_seen, "scanned": scanned, "stop": stop,
            "too_large": too_large}


if __name__ == "__main__":
    query = json.loads(sys.stdin.buffer.read().decode('utf-8'))
    result = walk(query) if query.get("mode") == "walk" else search(query)
    sys.stdout.buffer.write(json.dumps(result).encode("utf-8"))
