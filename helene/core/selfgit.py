"""
Praxis — git-рельсы для её само-изменений.

Любая правка её файлов (soul/skills, код) авто-коммитится плоским сообщением. Это
даёт обратимость и аудит — фундамент безопасности «полного» шелла: не «уровни
доверия» и песочницы, а git + лог + owner-gate.

Робастно: если репо/идентичности нет или git недоступен — тихо ничего не делаем.
"""

from __future__ import annotations

import hashlib
import os
import stat

import logging
import subprocess
import tempfile
import time
from pathlib import Path

log = logging.getLogger("praxis-git")

BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
TIMEOUT = 30
SNAPSHOT_REF_NS = "refs/praxis-snapshots"
SNAPSHOT_KEEP = 40


def _git(*args: str):
    return subprocess.run(["git", "-C", str(BASE), *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=TIMEOUT)


#: Никогда не класть в её историю файл больше этого. 16.11: бэкап владельца на 4,8 ГБ
#: оказался в рабочем дереве, и `add -A` перед каждой командой хэшировал его до таймаута
#: (у агента команды ждали по пять минут), а история выросла до 21 ГБ.
MAX_FILE_BYTES = max(1, int(os.environ.get("PRAXIS_SELFGIT_MAX_FILE_MB", "50") or 50)) * 1024 * 1024
#: Сколько путей страхует один снимок: огромный неотслеживаемый каталог — не её работа.
SNAPSHOT_MAX_PATHS = 2000


def _status_entries() -> list[tuple[str, str]]:
    """(XY, путь) из `git status --porcelain -z --untracked-files=all`.

    Статус идёт по кэшу настоящего индекса (stat), поэтому неизменённые файлы не
    хэшируются; для переименования берётся новый путь.
    """
    r = _git("status", "--porcelain=v1", "-z", "--untracked-files=all")
    items = r.stdout.split("\0")
    out, k = [], 0
    while k < len(items):
        entry = items[k]
        k += 1
        if len(entry) < 4:
            continue
        xy, path = entry[:2], entry[3:]
        if xy[0] in "RC":
            k += 1  # следом идёт прежний путь
        out.append((xy, path))
    return out


def _admissible(paths: list[str]) -> tuple[list[str], list[str]]:
    """Какие пути можно класть в историю: не под .gitignore (даже если когда-то попали
    в учёт) и не больше MAX_FILE_BYTES. -> (годные, пропущенные)."""
    if not paths:
        return [], []
    r = subprocess.run(["git", "-C", str(BASE), "check-ignore", "--no-index", "-z", "--stdin"],
                       input="\0".join(paths) + "\0", capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=TIMEOUT)
    ignored = {x for x in r.stdout.split("\0") if x}
    keep, skipped = [], []
    for path in paths:
        if path in ignored:
            skipped.append(path)
            continue
        try:
            target = BASE / path
            if target.is_file() and target.stat().st_size > MAX_FILE_BYTES:
                skipped.append(path)
                continue
        except OSError:
            pass
        keep.append(path)
    if skipped:
        log.info("в историю не кладём (игнор или больше %d МБ): %s", MAX_FILE_BYTES // (1024 * 1024),
                 ", ".join(skipped[:5]) + (" …" if len(skipped) > 5 else ""))
    return keep, skipped


def _stage(paths: list[str], env: dict | None = None) -> bool:
    """`add -A` ровно по этим путям (буквально, без глобов): правки, новые и удаления."""
    if not paths:
        return True
    r = subprocess.run(["git", "--literal-pathspecs", "-C", str(BASE), "add", "-A",
                        "--pathspec-from-file=-", "--pathspec-file-nul"],
                       input="\0".join(paths) + "\0", capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=TIMEOUT, env=env)
    if r.returncode != 0:
        log.warning("add по списку не удался: %s", (r.stderr or "")[:200])
        return False
    return True


def repo_ready() -> bool:
    return (BASE / ".git").exists()


def changed_paths() -> list[str]:
    """Пути изменённых/новых файлов (git status --porcelain), без gitignored."""
    if not repo_ready():
        return []
    try:
        r = _git("status", "--porcelain")
    except Exception:
        return []
    out = []
    for line in r.stdout.splitlines():
        p = line[3:].strip().strip('"')
        if p:
            out.append(p)
    return out


def tracked_paths(paths: list[str]) -> set[str]:
    if not paths or not repo_ready():
        return set()
    result = _git("ls-files", "-z", "--", *paths)
    if result.returncode != 0:
        return set()
    return set(filter(None, result.stdout.split("\0")))


def recent(n: int = 3) -> list[str]:
    """PASS 5: последние коммиты одной строкой (для STATE) — «sha дата: сообщение»."""
    if not repo_ready():
        return []
    try:
        r = _git("log", f"-{max(1, int(n))}", "--pretty=format:%h %ad: %s",
                 "--date=format:%d.%m %H:%M")
        return [l.strip() for l in r.stdout.splitlines() if l.strip()]
    except Exception:
        return []


def _prune_snapshot_refs(keep: int = SNAPSHOT_KEEP) -> None:
    try:
        r = _git("for-each-ref", "--format=%(refname)", "--sort=refname", SNAPSHOT_REF_NS + "/")
        refs = [l.strip() for l in r.stdout.splitlines() if l.strip()]
        for ref in (refs[:-keep] if keep > 0 else refs):
            _git("update-ref", "-d", ref)
    except Exception:
        log.debug("prune снапшот-рефов не удался", exc_info=True)


def list_safety_points(n: int = 10) -> list[str]:
    """Последние страховочные снапшоты: «ref sha» (для глаз/восстановления)."""
    if not repo_ready():
        return []
    try:
        r = _git("for-each-ref", "--format=%(refname:short) %(objectname:short)",
                 "--sort=-refname", SNAPSHOT_REF_NS + "/")
        return [l.strip() for l in r.stdout.splitlines() if l.strip()][:max(1, int(n))]
    except Exception:
        return []


def safety_point(message: str) -> str | None:
    """PASS 30 Этап 1: страховочный снапшот ВНЕ ветки — master не получает коммит.

    Состояние рабочего дерева (включая untracked, минус gitignored) сохраняется
    commit-объектом под refs/praxis-snapshots/<ts>-<sha> через ВРЕМЕННЫЙ индекс:
    настоящий индекс и рабочее дерево не меняются (её незакоммиченная работа и её
    staged-выбор остаются ровно как были — она коммитит в прод сама, осмысленно).
    Восстановление: `git checkout <sha> -- <путь>`; список — list_safety_points().
    Хранится последних SNAPSHOT_KEEP, старые рефы прунятся. -> короткий sha | None."""
    if not repo_ready():
        return None
    try:
        folder = _git("rev-parse", "--absolute-git-dir")
        if folder.returncode or not folder.stdout.strip():
            return None
        # A PID may recur after a container restart. Every call owns a fresh
        # namespace even when two shell invocations share a process.
        with tempfile.TemporaryDirectory(prefix="praxis-snapshot-", dir=folder.stdout.strip()) as tmp:
            return _snapshot_to(Path(tmp) / "index", message)
    except Exception:
        log.warning("safety_point упал", exc_info=True)
        return None


# Private, bounded, stat-only hint. No index file or lock is shared. Git's
# one-tree merge resets the entry set to the exact HEAD, retaining stat data
# only for identical entries. A new add -A always owns the final inventory.
_snapshot_hint = None


_INDEX_LIMIT = 4 * 1024 * 1024


def _seed_from_head_index(tmp_index, head, giti):
    """Cold POSIX start only. Inspect a detached copy, never refresh the real index."""
    if os.name != "posix" or os.environ.get("GIT_INDEX_FILE"):
        return False
    source = tmp_index.parent.parent / "index"
    try:
        # A regular, bounded, checksummed v2 index. Other layouts take the
        # original full read-tree path, as do missing or concurrent writes.
        if not stat.S_ISREG(source.lstat().st_mode):
            return False
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(source, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _INDEX_LIMIT:
                return False
            data = stream.read(_INDEX_LIMIT + 1)
        if (len(data) != info.st_size or not data.startswith(b"DIRC" + (2).to_bytes(4, "big"))
                or hashlib.sha1(data[:-20], usedforsecurity=False).digest() != data[-20:]):
            return False
        tmp_index.write_bytes(data)
        os.utime(tmp_index, ns=(info.st_mtime_ns,) * 2)
        # Reject assume-unchanged, skip-worktree, fsmonitor-valid and unmerged
        # entries. Staged content must never become the snapshot's baseline.
        entries = giti("ls-files", "-v", "-f", "--cached", "-z")
        if (entries.returncode or not entries.stdout.endswith("\0")
                or any(not row.startswith("H ") for row in entries.stdout[:-1].split("\0"))):
            return False
        if giti("diff-index", "--cached", "--quiet", "--no-ext-diff",
                "--ignore-submodules=none", head, "--").returncode:
            return False
        return giti("read-tree", "-m", head).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _snapshot_to(tmp_index: Path, message: str) -> str | None:
    global _snapshot_hint
    started = time.monotonic()
    head = _git("rev-parse", "HEAD").stdout.strip()
    if not head:
        return None  # репо без коммитов — не к чему цеплять родителя
    env = dict(os.environ, GIT_INDEX_FILE=str(tmp_index))

    def _giti(*args: str):
        return subprocess.run(["git", "-C", str(BASE), "-c", "core.fsmonitor=false",
                               "-c", "core.untrackedCache=false", *args],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=TIMEOUT, env=env)

    # Коды возврата проверяются: усечённый снапшот, молча притворяющийся полной
    # страховкой, хуже честного отсутствия снапшота.
    key = str(BASE), str(tmp_index.parent.parent), head
    hint = _snapshot_hint
    restored = False
    if os.name == "posix" and hint is not None and hint[0] == key:
        try:
            tmp_index.write_bytes(hint[1])
            # Keep the original racy-clean boundary even when restoring from RAM.
            os.utime(tmp_index, ns=(hint[2], hint[2]))
            restored = not _giti("read-tree", "-m", head).returncode
        except OSError:
            pass
    seed = "warm" if restored else "full"
    if not restored:
        tmp_index.unlink(missing_ok=True)
        if _seed_from_head_index(tmp_index, head, _giti):
            restored, seed = True, "head"
        else:
            tmp_index.unlink(missing_ok=True)
    if not restored and _giti("read-tree", head).returncode != 0:
        log.warning("safety_point: read-tree не удался")
        return None
    adding = time.monotonic()
    # Enumerate against the private index. Neither the staged selection nor a
    # stale flag on the user's index may conceal a change from the snapshot.
    dirty = _giti("status", "--porcelain=v1", "--no-renames", "-z", "--untracked-files=all")
    if dirty.returncode:
        return None
    changed, _ = _admissible([line[3:] for line in dirty.stdout.split("\0") if line])
    if not changed or len(changed) > SNAPSHOT_MAX_PATHS:
        return None
    if not _stage(changed, env=env):
        return None
    added = time.monotonic()
    tree = _giti("write-tree").stdout.strip()
    if tree and os.name == "posix":
        try:
            info = tmp_index.stat()
            if info.st_size <= _INDEX_LIMIT:
                _snapshot_hint = (key, tmp_index.read_bytes(), info.st_mtime_ns)
        except OSError:
            pass
    head_tree = _git("rev-parse", head + "^{tree}").stdout.strip()
    if not tree or tree == head_tree:
        return None  # дерево чистое — страховать нечего
    c = subprocess.run(
        ["git", "-C", str(BASE),
         "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
         "commit-tree", tree, "-p", head, "-m", message],
        capture_output=True, text=True, timeout=TIMEOUT, env=env)
    sha = (c.stdout or "").strip()
    if c.returncode != 0 or not sha:
        log.warning("safety_point commit-tree не удался: %s", (c.stderr or "")[:200])
        return None
    ref = f"{SNAPSHOT_REF_NS}/{time.strftime('%Y%m%dT%H%M%S')}-{sha[:8]}"
    if _git("update-ref", ref, sha).returncode:
        log.warning("safety_point: update-ref не удался")
        return None
    _prune_snapshot_refs()
    log.info("safety-point %s: %s", sha[:8], message)
    log.info("snapshot_timing seed=%s prepare_ms=%.1f add_ms=%.1f finish_ms=%.1f",
             seed, (adding - started) * 1000, (added - adding) * 1000,
             (time.monotonic() - added) * 1000)
    return sha[:8]


def snapshot_paths(paths: list[str], message: str) -> str | None:
    """Закоммитить ТОЛЬКО названные пути (pathspec-коммит): чужая пред-существующая
    грязь и её staged-выбор по другим путям остаются нетронутыми. -> sha | None."""
    paths = [p for p in (paths or []) if p]
    if not repo_ready() or not paths:
        return None
    try:
        # Каталог из статуса (`?? dir/`) раскрывается в файлы, чтобы большой файл внутри
        # не проскочил проверку размера; игнорируемое не коммитится никогда — иначе
        # `commit -- путь` вернул бы в учёт уже снятый служебный файл.
        wanted = [p.rstrip("/") for p in paths]
        files = [path for _, path in _status_entries()
                 if any(path == w or path.startswith(w + "/") for w in wanted)]
        files, _ = _admissible(files or paths)
        files = files[:200]
        if not files or not _stage(files):
            return None
        c = subprocess.run(
            ["git", "--literal-pathspecs", "-C", str(BASE),
             "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
             "commit", "-q", "-m", message, "--", *files],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT,
        )
        if c.returncode != 0:
            log.warning("pathspec-коммит не удался: %s", (c.stderr or "")[:200])
            return None
        sha = _git("rev-parse", "--short", "HEAD").stdout.strip()
        log.info("self-commit %s: %s", sha, message)
        return sha
    except Exception:
        log.warning("snapshot_paths упал", exc_info=True)
        return None


def snapshot(message: str) -> str | None:
    """Закоммитить текущие изменения плоским сообщением. -> sha или None, если коммитить нечего."""
    if not repo_ready():
        return None
    try:
        files, _ = _admissible([path for _, path in _status_entries()])
        if not files or not _stage(files[:SNAPSHOT_MAX_PATHS]):
            return None
        if _git("diff", "--cached", "--quiet").returncode == 0:
            return None  # нечего коммитить
        c = subprocess.run(
            ["git", "-C", str(BASE),
             "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
             "commit", "-q", "-m", message],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT,
        )
        if c.returncode != 0:
            log.warning("self-commit не удался: %s", (c.stderr or "")[:200])
            return None
        sha = _git("rev-parse", "--short", "HEAD").stdout.strip()
        log.info("self-commit %s: %s", sha, message)
        return sha
    except Exception:
        log.warning("snapshot упал", exc_info=True)
        return None
