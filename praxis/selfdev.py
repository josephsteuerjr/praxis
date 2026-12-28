"""
Praxis — контур доказуемых изменений собственного кода.

Смелая правка ядра идёт через отдельную рабочую копию, проверку и откат:
  start_proposal → git-worktree на ветке proposal/<id> (живой код не трогается)
  → её правки в этой копии → явный proposal(test) в песочнице
  → submit сверяет квитанцию (или явный skip_tests) → мёрж её собственного решения → карточка Егору постфактум
  → мягкий перезапуск на новом коде (bootguard страхует
  preflight'ом и откатом, как всегда).

Зоны — классификация риска для её ревью и owner receipt, не разрешения:
  * protected: крэш-критичные bootguard/selfgit/selfdev/Docker и host-control;
  * auto: привычная low-risk область из memory/selfdev_policy.json;
  * review: всё остальное требует особенно внимательного собственного review.

Зелёные и красные проверки остаются доказательством для review и rollback, но
не заменяют обязательный независимый CLEAR: после него Praxis мёржит решение сама
во всех зонах и предупреждает Егора постфактум. Таймаут — не доказательство и не пропуск
(24.09, слово Егора: «это уязвимость»). После подтверждённого завершения без вердикта
для отказа от проверки нужно отдельное явное решение skip_tests. Для завершённого красного
результата требуется явное объяснение ``override_reason``. Immune verdict — второе мнение.

Отказ — тоже сигнал: причина отклонения пишется ей в дневник, она её видит.
Stdlib + git, без новых зависимостей. Модель здесь не зовётся вообще.
"""

from __future__ import annotations

import atexit
from contextlib import contextmanager, nullcontext
import datetime as _dt
from functools import wraps
import praxis_time
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import process_liveness

log = logging.getLogger("praxis-selfdev")

# Репозиторий (git) и база памяти (в тестах уводится PRAXIS_BASE-песочницей).
REPO = Path(__file__).resolve().parent
BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
MEM_DIR = BASE / "memory"
LEDGER = MEM_DIR / "proposals.json"
POLICY_FILE = MEM_DIR / "selfdev_policy.json"
CONTROL_DIR = MEM_DIR / ".control"
RESTART_REQ = CONTROL_DIR / "restart_request.txt"
# 12.09: просьба Пульта прервать живой ход. Пишет канал (praxis-desk монтирует
# `memory/.control` на запись), читает раннер на тике `_control_once` (≤ 5–10 с) и
# кооперативно отменяет живые прогоны через run_manager — тул-цикл останавливается на
# ближайшей безопасной границе, черновик ответа не уходит.
INTERRUPT_REQ = CONTROL_DIR / "interrupt.json"
JOURNAL_DIR = MEM_DIR / "journal"

WT_SUBDIR = ".proposals"           # worktree-копии внутри репо (gitignored)
GIT_TIMEOUT = 60
# Последовательный прогон всего набора — около 7 минут на пустой машине (23.09);
# 600 с роняли его под любой нагрузкой. Таймаут держит мёрж, поэтому запас нужен честный.
try:
    TEST_TIMEOUT = int(os.getenv("PRAXIS_PROPOSAL_TEST_TIMEOUT", "1200"))
except ValueError:
    TEST_TIMEOUT = None  # reject admission without disabling unrelated proposal operations
# A proposal verification is content-addressed and survives the voice call/restart.
# forge_process.py remains the only process-tree supervisor; this directory is its
# durable request/result home, not another process manager.
VERIFICATION_DIR = CONTROL_DIR / "proposal-verifications"
TEST_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
# The candidate is the test input, not the source of the gate's control plane.
_TEST_HARNESS_FILES = (
    "selfdev.py", "praxis_time.py", "process_liveness.py", "forge_process.py",
    "command_process.py", "command_child.py", "praxis_test.py", "_sandbox.py",
    "_standenv.py", "_netwatch.py", "praxis_test_parallel.py", "_praxis_battery.py",
)
_TEST_COMMAND = "pinned proposal bootstrap: praxis_test_parallel.py --battery --jobs all"
_PINNED_TEST_IMPORTS = ("_sandbox", "praxis_test", "_standenv", "_netwatch", "praxis_test_parallel", "_praxis_battery")
_TEST_RUNNER_BOOTSTRAP = '''\
import ctypes, json, os, socket, subprocess, sys

# This wrapper owns the supervisor's reporting fd and observes the actual
# worker exit. It never imports candidate code. The separate suite report is
# compatibility evidence, not attestation: it comes from the demoted interpreter
# that runs the candidate. Neither stream is a substitute for custody settlement.
runner, uid, gid = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
result_fd = int(os.environ.pop('PRAXIS_COMMAND_RESULT_FD'))

libc = ctypes.CDLL(None, use_errno=True)


def demote():
    if libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), 'PR_SET_NO_NEW_PRIVS')
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.umask(0o077)


parent, child = socket.socketpair()
with parent, child:
    proc = subprocess.Popen(
        [sys.executable, '-I', '-B', runner, '--battery', '--result-fd', str(child.fileno())],
        stdin=subprocess.DEVNULL, close_fds=True, pass_fds=(child.fileno(),),
        preexec_fn=demote)
    child.close()
    with parent.makefile('rb') as report:
        limit = 8 * 1024 * 1024
        line = report.readline(limit + 1)
        valid = bool(line) and len(line) <= limit and line.endswith(b'\\n') and not report.read(1)
# No candidate imports or interpretation of the report in this privileged wrapper.
# The custodian records it separately from stdout, alongside the actual exit.
code = proc.wait()
if valid and code in (0, 1, 2):
    with os.fdopen(result_fd, 'wb') as channel:
        channel.write(line)
else:
    os.close(result_fd)
raise SystemExit(code if code >= 0 else 128 - code)
'''
_TEST_SUPERVISOR_BOOTSTRAP = """\
from pathlib import Path
import sys
entry = Path(sys.argv[1])
sys.path.append(str(entry.parent))
from selfdev import _supervise_test
raise SystemExit(_supervise_test(entry.with_name('forge_process.py'), Path(sys.argv[2]), sys.argv[3]))
"""

# High-risk classifier.  It affects receipts/review attention, never authority to merge.
PROTECTED_PATTERNS = (
    "bootguard.py", "selfgit.py", "selfdev.py",
    "Dockerfile", "docker-compose*",
    # PASS 17.B/C: реестр сервисов и её сторона правок хоста — рельсы уровня машины;
    # предлагать правки можно, авто-мёржить нельзя (боевой hostagent живёт вне репо).
    "services.py", "hostops.py", "hostagent.py",
)
_DEFAULT_POLICY = {"auto": ["soul/*", "workspace/*"]}


def floor() -> tuple[str, ...]:
    """Effective high-risk patterns; a classifier, not a capability boundary."""
    skip = {p.strip() for p in (os.getenv("PRAXIS_FLOOR_SKIP") or "").replace(";", ",").split(",")
            if p.strip()}
    return tuple(p for p in PROTECTED_PATTERNS if p not in skip)


def merge_mode() -> str:
    """Praxis owns the final merge decision; zones only describe review risk."""
    return "sovereign"


def should_automerge(zone: str) -> bool:
    """Every classified zone may self-merge after review and verification."""
    return zone in {"auto", "review", "protected"}


# --------------------------------------------------------------------------- #
#  Мелкая сантехника
# --------------------------------------------------------------------------- #

def _now() -> str:
    return _dt.datetime.now().isoformat(timespec="minutes")


def _proposal_git_env() -> dict[str, str]:
    """Do not inherit user/system config or caller-provided Git overrides."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH="1")
    return env


# Every privileged invocation carries the same policy, whatever repository it
# addresses: no hooks, fsmonitor, replacement, commit-graph/multi-pack-index
# shortcut files, line-ending conversion, signing or transport. Command-line
# values outrank every configuration file.
_GIT_PINS = (
    "core.hooksPath=" + os.devnull, "core.fsmonitor=false", "core.commitGraph=false",
    "core.useMultiPackIndex=false", "core.autocrlf=false", "core.eol=lf",
    "commit.gpgsign=false", "protocol.allow=never",
)
# Staging and snapshots are literal: an in-tree .gitattributes never selects a
# conversion or a filter. $GIT_DIR/info/attributes outranks every in-tree file.
_LITERAL_ATTRIBUTES = b"* -text -filter -ident -working-tree-encoding\n"


def _pinned(*args: str) -> list[str]:
    argv = ["git", "--no-replace-objects"]
    for pin in _GIT_PINS:
        argv += ["-c", pin]
    return argv + list(args)


def _proposal_git_argv(wt: Path, *args: str) -> list[str]:
    return _pinned("-C", str(wt), *args)


def _git(*args: str, cwd: Path | None = None):
    """Git in the live repository only, through its verified boundary.

    A proposal worktree is never a Git repository for this module: its content is
    staged literally in a separate controlled repository (see _proposal_stage).
    """
    if cwd is not None:
        raise RuntimeError("привилегированный Git в worktree предложения не используется")
    repository = _live_repository()
    # Worktree/branch cleanup must not run past the lifetime of ledger custody.
    handle = getattr(_LEDGER_OWNER, 'handle', None)
    inherit = (handle.fileno(),) if (os.name == 'posix' and handle is not None
                                     and args and args[0] in {'worktree', 'branch'}) else ()
    return subprocess.run(repository.argv(*args), env=_proposal_git_env(), capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT,
                          pass_fds=inherit)


def _main_branch() -> str:
    r = _git("rev-parse", "--abbrev-ref", "HEAD")
    name = (r.stdout or "").strip()
    return name if name and name != "HEAD" else "master"


# --------------------------------------------------------------------------- #
#  Граница живого репозитория
# --------------------------------------------------------------------------- #
# Privileged Git never discovers a repository and never trusts a configuration
# file it did not verify. The live checkout, its Git directory and the common
# directory must be the expected ones, and the repository-local configuration
# must consist of explicitly allowed keys and values. System/global config,
# includes, worktree configuration and alternates are not read at all; hooks,
# fsmonitor, replacement and shortcut object files are disabled on the command
# line, which outranks every file.

class _Boundary(RuntimeError):
    """The repository Git was about to use is not the verified one."""


_GIT_BOOL = frozenset({"", "true", "false", "1", "0", "yes", "no", "on", "off"})
_PINNED_CONFIG = frozenset({"core.hooksPath", "core.fsmonitor"})
_LIVE_CONFIG_VALUES = {
    "core.repositoryformatversion": frozenset({"0", "1"}),
    "core.filemode": _GIT_BOOL, "core.bare": frozenset({"false"}),
    "core.logallrefupdates": _GIT_BOOL, "core.ignorecase": _GIT_BOOL,
    "core.precomposeunicode": _GIT_BOOL, "core.quotepath": _GIT_BOOL,
    "core.symlinks": _GIT_BOOL, "core.protecthfs": _GIT_BOOL, "core.protectntfs": _GIT_BOOL,
    "core.commitgraph": _GIT_BOOL, "core.usemultipackindex": _GIT_BOOL,
    "core.warnambiguousrefs": _GIT_BOOL,
    # The live checkout stays literal: bytes in a tree are bytes on disk.
    "core.autocrlf": frozenset({"false"}), "core.eol": frozenset({"lf"}),
    "core.safecrlf": frozenset({"false", "true", "warn"}),
    "user.name": None, "user.email": None,
    "extensions.refstorage": frozenset({"files"}),
    "extensions.objectformat": frozenset({"sha1", "sha256"}),
}
# Sections consumed only by porcelain or network commands this module never runs
# in the live repository, or neutralized by an explicit option. A leaf named in
# the tuple stays refused.
_INERT_CONFIG_SECTIONS = {
    "advice": (), "alias": (), "branch": (), "checkout": (), "switch": (), "restore": (),
    "color": (), "column": (), "help": (), "web": (), "instaweb": (), "interactive": (),
    "gui": (), "guitool": (), "showbranch": (), "blame": (), "grep": (), "i18n": (),
    "format": (), "mailmap": (), "status": (), "safe": (), "url": (), "worktree": (),
    "remote": ("promisor", "vcs"), "rebase": (), "pull": (), "fetch": (), "push": (),
    "transfer": (), "uploadpack": ("packobjectshook",), "init": (), "clone": (), "add": (),
    "apply": (), "am": (), "log": (), "notes": (), "rerere": (), "sendemail": (),
    "gc": (), "maintenance": (), "pack": (), "repack": (), "clean": (),
    "submodule": ("recurse",), "man": (), "difftool": (), "mergetool": (),
    "tag": ("gpgsign", "forcesignannotated"), "commit": ("gpgsign",),
    # Merge and diff mechanics are computed in the controlled repository.
    "merge": ("driver",), "diff": ("external", "command", "textconv", "cachetextconv", "orderfile"),
}
_LIVE_CONFIG_POLICY = (_LIVE_CONFIG_VALUES, _INERT_CONFIG_SECTIONS)
# A repository this module created: nothing beyond what `git init` writes.
_CONTROLLED_CONFIG_POLICY = ({
    "core.repositoryformatversion": frozenset({"0"}),
    **{key: _LIVE_CONFIG_VALUES[key] for key in (
        "core.filemode", "core.bare", "core.logallrefupdates", "core.ignorecase",
        "core.precomposeunicode", "core.symlinks", "core.quotepath", "extensions.refstorage")},
}, {})


def _config_problem(entries, policy) -> str:
    """'' when every (key, value) is explicitly allowed; otherwise the first offense."""
    values, sections = policy
    for key, value in entries:
        parts = key.split(".")
        section, leaf = parts[0], parts[-1]
        if section in {"include", "includeif"}:
            return f"include в локальной конфигурации ({key})"
        if section == "extensions" and leaf == "worktreeconfig":
            return "extensions.worktreeConfig"
        if key in _PINNED_CONFIG:
            continue  # the command line carries the effective value
        if key in values:
            allowed = values[key]
            if allowed is None:
                if len(value) > 256 or any(ord(char) < 32 or ord(char) == 127 for char in value):
                    return f"некорректное значение {key}"
            elif value.lower() not in allowed:
                return f"значение {key}={value!r} вне политики"
            continue
        refused = sections.get(section)
        if refused is None or leaf in refused:
            return f"ключ вне политики: {key}"
    return ""


def _local_config_entries(config: Path, raw: bytes) -> list[tuple[str, str]]:
    """Exactly what Git itself reads from this one configuration file.

    Git parses; the policy judges. The listing runs without any repository
    context: inside one, Git 2.47 followed ``include.path`` even with
    ``--no-includes``. Here an include directive is only listed, as a key the
    policy refuses; no other file is read.
    """
    if not raw:
        return []
    with tempfile.TemporaryDirectory(prefix="praxis-git-config-") as neutral:
        environment = _proposal_git_env()
        environment["GIT_CEILING_DIRECTORIES"] = os.path.dirname(neutral)
        result = subprocess.run(
            _pinned("config", "--file", str(config), "--list", "--no-includes", "-z"),
            cwd=neutral, env=environment, capture_output=True, timeout=GIT_TIMEOUT)
    if result.returncode:
        raise _Boundary("локальная конфигурация Git не читается")
    entries = []
    for record in result.stdout.split(b"\0"):
        key, separator, value = record.partition(b"\n")
        if not record or not separator:
            if record:
                raise _Boundary("локальная конфигурация Git не разобрана")
            continue
        try:
            entries.append((key.decode("utf-8"), value.decode("utf-8")))
        except UnicodeError:
            raise _Boundary("локальная конфигурация Git не разобрана") from None
    return entries


def _read_config(path: Path) -> bytes:
    try:
        with path.open("rb") as handle:
            data = handle.read(1024 * 1024 + 1)
    except FileNotFoundError:
        return b""
    if len(data) > 1024 * 1024 or not stat.S_ISREG(path.lstat().st_mode):
        raise _Boundary(f"Git-граница: {path.name} не является обычным файлом конфигурации")
    return data


def _config_file_problem(raw: bytes) -> str:
    if re.search(rb"(?im)^\s*\[\s*include", raw):
        return "include в локальной конфигурации"
    return ""


def _same_path(left, right) -> bool:
    return os.path.normcase(os.path.normpath(os.fsdecode(left))) == os.path.normcase(
        os.path.normpath(os.fsdecode(right)))


def _plain_directory(path: Path, what: str) -> os.stat_result:
    try:
        meta = path.lstat()
    except FileNotFoundError:
        raise _Boundary(f"Git-граница: {what} отсутствует ({path})") from None
    except OSError:
        raise _Boundary(f"Git-граница: {what} не читается ({path})") from None
    if not stat.S_ISDIR(meta.st_mode):
        raise _Boundary(f"Git-граница: {what} — не настоящий каталог ({path})")
    if os.name != "nt" and meta.st_uid not in {0, os.geteuid()}:
        raise _Boundary(f"Git-граница: {what} принадлежит другому пользователю ({path})")
    return meta


def _identity(path: Path):
    try:
        meta = path.lstat()
    except OSError:
        return None
    return meta.st_dev, meta.st_ino, stat.S_IFMT(meta.st_mode), meta.st_size, meta.st_mtime_ns


class _LiveRepository:
    """The pinned live checkout: explicit gitdir and work tree, verified local config."""

    def __init__(self, checkout: Path, gitdir: Path, objects: Path, object_format: str, config: Path):
        self.checkout, self.gitdir, self.objects = checkout, gitdir, objects
        self.object_format, self.config = object_format, config
        self.config_digest = hashlib.sha256(_read_config(config)).digest()
        self.watched = tuple((path, _identity(path)) for path in (
            gitdir, objects, config, gitdir / "config.worktree", gitdir / "commondir",
            objects / "info" / "alternates", gitdir / "info" / "attributes"))

    def argv(self, *args: str) -> list[str]:
        return _pinned("--git-dir", str(self.gitdir), "--work-tree", str(self.checkout), *args)

    def unchanged(self) -> bool:
        """The verified linkage and configuration are still the ones on disk."""
        try:
            return (all(_identity(path) == meta for path, meta in self.watched)
                    and hashlib.sha256(_read_config(self.config)).digest() == self.config_digest)
        except (OSError, RuntimeError):
            return False


def _verify_live_repository() -> _LiveRepository:
    checkout = Path(os.path.abspath(REPO))
    gitdir = checkout / ".git"
    _plain_directory(gitdir, "каталог Git живого checkout")
    if _identity(gitdir / "commondir") is not None:
        raise _Boundary("Git-граница: каталог Git живого checkout ссылается на внешний common directory")
    if _identity(gitdir / "config.worktree") is not None:
        raise _Boundary("Git-граница: в живом checkout есть config.worktree")
    raw = _read_config(gitdir / "config")
    problem = _config_file_problem(raw)
    if not problem:
        problem = _config_problem(_local_config_entries(gitdir / "config", raw), _LIVE_CONFIG_POLICY)
    if problem:
        raise _Boundary(f"Git-граница: локальная конфигурация живого репозитория не разрешена: {problem}")
    if _identity(gitdir / "info" / "attributes") is not None:
        # Destination attributes would come from a file the rehearsal does not
        # reproduce and the command line does not override.
        raise _Boundary("Git-граница: в живом репозитории есть info/attributes")
    objects = gitdir / "objects"
    _plain_directory(objects, "хранилище объектов")
    if _identity(objects / "info" / "alternates") is not None:
        raise _Boundary("Git-граница: хранилище объектов живого репозитория объявляет alternates")
    form = subprocess.run(_pinned("--git-dir", str(gitdir), "rev-parse", "--show-object-format"),
                          env=_proposal_git_env(), capture_output=True, timeout=GIT_TIMEOUT)
    object_format = form.stdout.decode("ascii", "replace").strip()
    # Git's own view of the pinned pair must be the expected one.
    view = subprocess.run(
        _pinned("--git-dir", str(gitdir), "--work-tree", str(checkout), "rev-parse",
                "--path-format=absolute", "--git-common-dir", "--show-toplevel",
                "--is-bare-repository"),
        env=_proposal_git_env(), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=GIT_TIMEOUT)
    lines = view.stdout.splitlines()
    if (form.returncode or object_format not in {"sha1", "sha256"} or view.returncode
            or len(lines) != 3 or not _same_path(lines[0], gitdir)
            or not _same_path(lines[1], checkout) or lines[2] != "false"):
        raise _Boundary("Git-граница: checkout, gitdir и commondir не образуют ожидаемую связку")
    return _LiveRepository(checkout, gitdir, objects, object_format, gitdir / "config")


def _live_repository() -> _LiveRepository:
    """Under the ledger lock the verified linkage is kept and re-checked on every use."""
    owner = getattr(_LEDGER_OWNER, "value", None)
    cached = getattr(_LEDGER_OWNER, "repository", None) if owner is not None else None
    if (cached is not None and cached.checkout == Path(os.path.abspath(REPO))
            and cached.unchanged()):
        return cached
    repository = _verify_live_repository()
    if owner is not None:
        _LEDGER_OWNER.repository = repository
    return repository


def _live_bytes(*args: str) -> bytes:
    repository = _live_repository()
    r = subprocess.run(repository.argv(*args), env=_proposal_git_env(),
                       capture_output=True, timeout=GIT_TIMEOUT)
    if r.returncode:
        detail = " ".join(r.stderr.decode("utf-8", "replace").split())[:160]
        raise RuntimeError(f"не удалось прочитать Git-репозиторий: {args[0] if args else '?'}: {detail}")
    return r.stdout


def _worktree_git(link: dict, *args: str):
    """Read-only Git for a registered proposal worktree through its verified admin directory.

    The directory is passed explicitly (never discovered through the editable
    worktree); its common directory and the absence of worktree config were
    verified by _proposal_linkage, so only the allowlisted live config applies.
    """
    return subprocess.run(
        _pinned("--git-dir", str(link["admin"]), "--work-tree", str(link["worktree"]), *args),
        env={**_proposal_git_env(), "GIT_OPTIONAL_LOCKS": "0"}, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT)


@contextmanager
def _file_lock(path: Path, *, blocking: bool = True):
    """Kernel-owned locks: death releases custody, and the inode is never unlinked."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as handle:
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 60
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not blocking or time.monotonic() >= deadline:
                        raise BlockingIOError("proposal transaction busy") from None
                    time.sleep(.05)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        # Closing, not LOCK_UN: a Git integration subprocess may inherit custody.
        yield handle


_LEDGER_OWNER = threading.local()


def _serialized(fn=None, *, blocking=True):
    if fn is None:
        return lambda wrapped: _serialized(wrapped, blocking=blocking)

    @wraps(fn)
    def call(*args, **kwargs):
        lock = LEDGER.parent / ".state" / "proposals.lock"
        owner = (os.getpid(), lock)
        if getattr(_LEDGER_OWNER, "value", None) == owner:
            return fn(*args, **kwargs)
        with _file_lock(lock, blocking=blocking) as lock_handle:
            prior = getattr(_LEDGER_OWNER, "value", None)
            prior_handle = getattr(_LEDGER_OWNER, "handle", None)
            _LEDGER_OWNER.value, _LEDGER_OWNER.handle = owner, lock_handle
            try:
                return fn(*args, **kwargs)
            finally:
                _LEDGER_OWNER.value, _LEDGER_OWNER.handle = prior, prior_handle
    return call


def _load() -> list[dict]:
    try:
        data = json.loads(LEDGER.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(data, list):
        raise ValueError("invalid proposal ledger")
    return data


def _atomic_json(path: Path, value) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(name, path)
        if os.name != "nt":
            dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
    finally:
        Path(name).unlink(missing_ok=True)


def _save(items: list[dict]) -> None:
    _atomic_json(LEDGER, items)


def get(pid: str) -> dict | None:
    for t in _load():
        if t.get("id") == pid:
            return t
    return None


@_serialized
def _update(pid: str, **fields) -> dict | None:
    items = _load()
    for t in items:
        if t.get("id") == pid:
            t.update(fields)
            t["updated"] = _now()
            _save(items)
            return t
    return None


def _deny(rail: str, op: str, detail: str) -> None:
    """PASS 18.2: событие «отказано» — лениво (rails импортирует нас), никогда не роняет."""
    try:
        import rails
        rails.deny(rail, op, detail)
    except Exception:
        log.debug("selfdev._deny не записал", exc_info=True)


def _journal(msg: str) -> None:
    """Строка ей в дневник (как bootguard): она читает его и видит судьбу предложений."""
    try:
        JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
        # ⚠ День и час — ЕЁ: см. praxis_time. Имя файла и штамп строки из одного
        # источника, иначе расхождение переезжает внутрь файла.
        p = JOURNAL_DIR / f"{praxis_time.day_key()}.md"
        if not p.exists():
            p.write_text(f"# {praxis_time.day_key()}\n\n", encoding="utf-8")
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"- {praxis_time.now():%H:%M} (s3) [предложение] {msg}\n")
    except Exception:
        log.debug("journal selfdev не удался", exc_info=True)


def worktree_path(pid: str) -> Path:
    return REPO / WT_SUBDIR / pid


# --------------------------------------------------------------------------- #
#  Зоны автономии
# --------------------------------------------------------------------------- #

def policy() -> dict:
    """{'auto': [паттерны]} — читается из memory/selfdev_policy.json, дефолт пишется при первом чтении."""
    try:
        d = json.loads(POLICY_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("auto"), list):
            return {"auto": [str(x) for x in d["auto"]]}
    except Exception:
        pass
    try:
        POLICY_FILE.parent.mkdir(parents=True, exist_ok=True)
        if not POLICY_FILE.exists():
            POLICY_FILE.write_text(json.dumps(_DEFAULT_POLICY, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
    except Exception:
        log.debug("policy default не записался", exc_info=True)
    return dict(_DEFAULT_POLICY)


def autonomy_change(action: str, pattern: str = "") -> str:
    """Manage low-risk classification globs; all zones retain the same merge authority."""
    action = (action or "").strip().lower()
    pats = list(policy().get("auto") or [])
    if action == "list":
        eff = floor()
        skipped = [p for p in PROTECTED_PATTERNS if p not in eff]
        return "low-risk зона: " + (", ".join(pats) or "—") + \
               f"; authority: {merge_mode()}" + \
               f"; high-risk маркеры: {', '.join(eff) or '—'}" + \
               (f"; снято из классификатора: {', '.join(skipped)}" if skipped else "")
    pattern = (pattern or "").strip().replace("\\", "/")
    if not pattern:
        return "нужен pattern (glob), например workspace/* или test_*.py"
    if action == "add":
        if pattern in pats:
            return f"«{pattern}» уже в low-risk зоне"
        pats.append(pattern)
    elif action == "remove":
        if pattern not in pats:
            return f"«{pattern}» и так нет в low-risk зоне"
        pats.remove(pattern)
    else:
        return "action: add | remove | list"
    try:
        POLICY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = POLICY_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"auto": pats}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(POLICY_FILE)
    except Exception as e:
        return f"не записалось: {e}"
    _journal(f"я изменила low-risk классификацию ({action} {pattern}): теперь [{', '.join(pats) or '—'}]")
    return f"low-risk зона теперь: {', '.join(pats) or '—'} (это классификация, не разрешение)"


def zone_for(files: list[str]) -> str:
    """Зона предложения по затронутым файлам: protected > review > auto (худшее побеждает)."""
    if not files:
        return "review"
    auto_pats = policy().get("auto") or []
    zone = "auto"
    for f in files:
        f = f.replace("\\", "/")
        base = f.rsplit("/", 1)[-1]
        if any(fnmatch.fnmatch(f, p) or fnmatch.fnmatch(base, p) for p in floor()):
            return "protected"
        if not any(fnmatch.fnmatch(f, p) for p in auto_pats):
            zone = "review"
    return zone


# --------------------------------------------------------------------------- #
#  Жизненный цикл предложения
# --------------------------------------------------------------------------- #

@_serialized
def begin(reason: str = "") -> dict:
    """Открыть предложение: ветка proposal/<id> + worktree. Живой код не трогается."""
    if not (REPO / ".git").exists():
        return {"ok": False, "msg": "здесь нет git-репозитория — контур недоступен"}
    pid = uuid.uuid4().hex[:8]
    wt = worktree_path(pid)
    wt.parent.mkdir(parents=True, exist_ok=True)
    try:
        r = _git("worktree", "add", "-b", f"proposal/{pid}", str(wt), "HEAD")
    except RuntimeError as failure:
        return {"ok": False, "msg": f"worktree не создался: {failure}"}
    if r.returncode != 0:
        return {"ok": False, "msg": f"worktree не создался: {(r.stderr or '').strip()[:200]}"}
    try:  # заглушка: чтобы load_dotenv в тестах не дошёл до живого /app/.env (find_dotenv идёт вверх)
        (wt / ".env").write_text("# proposal sandbox: пусто, живой .env не подхватывать\n",
                                 encoding="utf-8")
    except Exception:
        log.debug("decoy .env не записался", exc_info=True)
    items = _load()
    items.append({"id": pid, "title": "", "why": (reason or "").strip(),
                  "branch": f"proposal/{pid}", "status": "building",
                  "zone": None, "files": [], "diffstat": "", "tests": None,
                  "created": _now(), "updated": _now(), "notified": False,
                  "decided_by": "", "reason": ""})
    _save(items)
    log.info("proposal %s открыт: %s", pid, (reason or "")[:80])
    return {"ok": True, "id": pid, "path": str(wt)}


def test_status(tests: dict | None) -> str:
    """Normalize old and new proposal-ledger test records."""
    tests = tests or {}
    status = str(tests.get("status") or "").strip()
    if status:
        return status
    if tests.get("ok") is True:
        return "passed"
    if tests:
        return "failed"
    return "not_run"


_SUITE_COUNT_FIELDS = (
    "count", "skips", "whole_case_skips", "whole_case_skip_records", "executed_cases",
    "discovery_errors", "fixture_skips", "fixture_errors",
    "subtest_skips", "subtest_failures", "subtest_errors",
    "subtest_successes", "failures", "errors", "expected_failures", "unexpected_successes",
)


def _suite_evidence(summary: dict) -> dict:
    """Validate the compatibility report's structure, not candidate behavior."""
    if (type(summary.get("ok")) is not bool or type(summary.get("stopped_early")) is not bool
            or any(type(summary.get(k)) is not int or summary[k] < 0 for k in _SUITE_COUNT_FIELDS)):
        return {}
    c = {k: summary[k] for k in _SUITE_COUNT_FIELDS}
    if (c["count"] != c["whole_case_skips"] + c["executed_cases"]
            or c["whole_case_skips"] > c["whole_case_skip_records"]
            or bool(c["whole_case_skips"]) != bool(c["whole_case_skip_records"])
            or c["skips"] != c["whole_case_skip_records"] + c["fixture_skips"] + c["subtest_skips"]
            or c["subtest_failures"] > c["failures"]
            or c["fixture_errors"] + c["subtest_errors"] > c["errors"]
            or summary["ok"] != (c["failures"] + c["errors"] + c["unexpected_successes"] == 0)):
        return {}
    return {**c, "stopped_early": summary["stopped_early"]}


def _battery_evidence(battery):
    """The demoted runner reports IDs. Neither log text nor counts alone qualify."""
    if (not isinstance(battery, dict) or battery.get("schema") != "praxis-battery.v1"
            or not isinstance(battery.get("summary"), dict)):
        return {}
    counts = _suite_evidence(battery["summary"])
    if not counts:
        return {}
    fields = ("collected", "executed", "whole_skips", "fixture_blocked", "skipped",
              "failures", "collection_errors", "problems")
    for key in fields:
        values = battery.get(key)
        if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
            return {}
    if (len(battery["executed"]) != counts["executed_cases"]
            or len(battery["whole_skips"]) != counts["whole_case_skips"]
            or len(battery["skipped"]) != counts["skips"]
            or len(battery["collection_errors"]) != counts["discovery_errors"]
            or len(battery["failures"]) != counts["failures"] + counts["errors"] + counts["unexpected_successes"]):
        return {}
    items = battery["executed"] + battery["whole_skips"] + battery["fixture_blocked"]
    if (battery["problems"] or len(set(items)) != len(items) or sorted(items) != sorted(battery["collected"])
            or (battery["fixture_blocked"] and not (counts["fixture_errors"] or counts["fixture_skips"]))):
        counts["stopped_early"] = True
    return counts


def _complete_test_receipt(tests: dict) -> bool:
    count, whole_skips, executed = (tests.get(k) for k in ("count", "whole_case_skips", "executed_cases"))
    discovery_errors = tests.get("discovery_errors")
    return (tests.get("incomplete") is False and type(tests.get("exit")) is int
            and type(discovery_errors) is int and discovery_errors == 0
            and all(type(value) is int for value in (count, whole_skips, executed))
            and whole_skips >= 0 and executed > 0 and count == whole_skips + executed)


def tests_block_merge(tests: dict | None) -> bool:
    """No complete discovery/run means no red or green verdict for merge."""
    tests = tests or {}
    return (test_status(tests) != "passed" or tests.get("ok") is not True
            or tests.get("exit") != 0 or not _complete_test_receipt(tests))


def _read_receipt(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


_write_receipt = _atomic_json


def _git_bytes(wt: Path, *args: str) -> bytes:
    r = subprocess.run(_proposal_git_argv(wt, *args), env=_proposal_git_env(),
                       capture_output=True, timeout=GIT_TIMEOUT)
    if r.returncode:
        raise RuntimeError("не удалось прочитать git inputs предложения")
    return r.stdout


def _input_manifest(wt: Path, destination: Path | None = None,
                    tracked: frozenset[bytes] | None = None,
                    gitlinks: frozenset[bytes] | None = None) -> str:
    """Hash the actual test inputs, without exposing names or bytes in receipts.

    Git's tree alone misses decoys, ignored fixtures, and raw bytes normalized by
    Git filters. Copy the same bytes we hash. Omit only known *untracked* caches,
    and keep them out of the test checkout as well (including module bytecode).

    ``tracked`` is the path set of the proposal worktree index, read earlier as a
    data file. Without it, only a repository this module created is queried.
    """
    if tracked is None:
        listing = subprocess.run(_proposal_git_argv(wt, "-c", f"safe.directory={wt.resolve()}",
                                                    "ls-files", "-s", "-z"), env=_proposal_git_env(),
                                 capture_output=True, timeout=GIT_TIMEOUT)
        if listing.returncode:
            raise RuntimeError("не удалось прочитать git inputs предложения")
        rows = [row for row in listing.stdout.split(b"\0") if row]
        tracked = frozenset(row.partition(b"\t")[2] for row in rows)
        gitlinks = frozenset(row.partition(b"\t")[2] for row in rows
                             if row.startswith(b"160000 "))
    elif gitlinks is None:
        gitlinks = frozenset()
    manifest = hashlib.sha256()
    def field(data: bytes) -> None:
        manifest.update(len(data).to_bytes(8, "big"))
        manifest.update(data)

    def visit(directory: Path) -> None:
        for p in sorted(directory.iterdir(), key=lambda p: os.fsencode(p.name)):
            relative = p.relative_to(wt)
            name = os.fsencode(relative.as_posix())
            if p.name == ".git":
                continue
            if p.name in {"__pycache__", ".pytest_cache", ".praxis_test_durations.json"} and not (
                    name in tracked or any(f.startswith(name + b"/") for f in tracked)):
                continue
            target = destination / relative if destination is not None else None
            st = p.lstat()
            mode = st.st_mode
            # A gitlink's commit identity is in the index; never copy or
            # inspect the separate repository's work copy. Anything except a
            # directory would be published as a different Git entry type.
            if name in gitlinks:
                if not stat.S_ISDIR(mode):
                    raise RuntimeError("неподдерживаемый тип gitlink в inputs предложения")
                continue
            if mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
                raise RuntimeError("специальные биты режима не поддерживаются в inputs предложения")
            field(name)
            field(str(mode).encode())
            if stat.S_ISDIR(mode):
                if target is not None:
                    target.mkdir(mode=0o700)
                visit(p)
                if target is not None:
                    target.chmod(stat.S_IMODE(mode) & 0o777)
            elif stat.S_ISLNK(mode):
                link = os.readlink(p)
                # A snapshot must not read input through an external/live alias.
                if (os.path.isabs(link) or not p.resolve().is_relative_to(wt.resolve()) or
                        ".git" in p.resolve().relative_to(wt.resolve()).parts or
                        ".git" in Path(link).parts):
                    raise RuntimeError("небезопасная ссылка в inputs предложения")
                field(os.fsencode(link))
                if target is not None:
                    target.symlink_to(link, target_is_directory=p.is_dir())
            elif stat.S_ISREG(mode):
                digest = hashlib.sha256()
                fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                with os.fdopen(fd, "rb") as src:
                    before = os.fstat(src.fileno())
                    if not stat.S_ISREG(before.st_mode) or not os.path.samestat(st, before):
                        raise RuntimeError("inputs предложения изменились при чтении")
                    with (target.open("xb") if target is not None else nullcontext()) as out:
                        while chunk := src.read(1024 * 1024):
                            digest.update(chunk)
                            if out is not None:
                                out.write(chunk)
                    after = os.fstat(src.fileno())
                    if (st.st_size, st.st_mtime_ns, st.st_ctime_ns, mode) != (
                            after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_mode):
                        raise RuntimeError("inputs предложения изменились при чтении")
                field(digest.digest())
                if target is not None:
                    target.chmod(stat.S_IMODE(mode) & 0o777)
            else:
                raise RuntimeError("необычный тип файла в inputs предложения")
    visit(wt)
    return manifest.hexdigest()


_OID = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
_OBSERVED_KEYS = ("commit", "tree_sha", "proposal_tree_sha", "inputs_sha256", "target_ref", "target_old",
                  "snapshot_composition")
# An operation in progress in the proposal worktree is not a readable proposal.
_LINKAGE_MARKERS = ("config.worktree", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                    "rebase-apply", "rebase-merge", "sequencer", "BISECT_START", "index.lock")
_LINKAGE_PROBLEM = "привязка worktree предложения не подтверждена: "


def _stage_parent() -> Path:
    parent = Path(tempfile.gettempdir())
    # The ownership rules of _checked_runtime_parent are POSIX rules.
    return _checked_runtime_parent(parent) if os.name != "nt" else parent


def _linkage_file(path: Path, what: str) -> str:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError(what)
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise _Boundary(_LINKAGE_PROBLEM + f"{what} отсутствует") from None
    except (OSError, UnicodeError):
        raise _Boundary(_LINKAGE_PROBLEM + f"{what} — не обычный читаемый файл") from None


def _proposal_linkage(pid: str) -> dict:
    """Expected worktree, gitdir, commondir and HEAD of a proposal.

    Read as plain files, never discovered by Git. A replaced pointer refuses
    before any write or publication.
    """
    repository = _live_repository()
    if not re.fullmatch(r"[0-9a-f]{8}", pid):
        raise _Boundary(_LINKAGE_PROBLEM + "некорректный id")
    worktree = worktree_path(pid)
    _plain_directory(worktree, "worktree предложения")
    pointer = _linkage_file(worktree / ".git", ".git worktree").strip()
    if not pointer.startswith("gitdir: "):
        raise _Boundary(_LINKAGE_PROBLEM + ".git worktree не указывает gitdir")
    admin = Path(os.path.normpath(os.path.join(worktree, pointer[len("gitdir: "):])))
    if (not _same_path(admin.parent, repository.gitdir / "worktrees")
            or _identity(repository.gitdir / "commondir") is not None):
        raise _Boundary(_LINKAGE_PROBLEM + "gitdir worktree не внутри живого репозитория")
    _plain_directory(admin, "gitdir worktree предложения")
    if not _same_path(_linkage_file(admin / "gitdir", "регистрация worktree").strip(), worktree / ".git"):
        raise _Boundary(_LINKAGE_PROBLEM + "регистрация worktree указывает на другой каталог")
    common = _linkage_file(admin / "commondir", "commondir").strip()
    if not common or not _same_path(os.path.join(admin, common), repository.gitdir):
        raise _Boundary(_LINKAGE_PROBLEM + "commondir указывает не на живой репозиторий")
    if _linkage_file(admin / "HEAD", "HEAD").strip() != f"ref: refs/heads/proposal/{pid}":
        raise _Boundary(_LINKAGE_PROBLEM + "HEAD worktree не совпадает с веткой предложения")
    for name in _LINKAGE_MARKERS:
        if _identity(admin / name) is not None:
            raise _Boundary(_LINKAGE_PROBLEM + f"в gitdir worktree есть {name}")
    index = admin / "index"
    if not stat.S_ISREG(index.lstat().st_mode):
        raise _Boundary(_LINKAGE_PROBLEM + "индекс worktree — не обычный файл")
    return {"worktree": worktree, "admin": admin, "index": index}


def _create_controlled_repository(path: Path, alternate: Path | None, object_format: str) -> None:
    """A repository this process creates now: known gitdir, no common directory, known config."""
    path.mkdir(mode=0o700, parents=True, exist_ok=False)
    _snapshot_git(path, "init", "-q", "--template=", f"--object-format={object_format}")
    (path / ".git" / "info").mkdir(mode=0o700)
    (path / ".git" / "info" / "attributes").write_bytes(_LITERAL_ATTRIBUTES)
    if (_identity(path / ".git" / "commondir") is not None
            or _identity(path / ".git" / "config.worktree") is not None):
        raise _Boundary("controlled repository объявил общий каталог")
    config = path / ".git" / "config"
    problem = _config_problem(_local_config_entries(config, _read_config(config)),
                              _CONTROLLED_CONFIG_POLICY)
    if problem:
        raise _Boundary(f"конфигурация controlled repository не соответствует ожидаемой: {problem}")
    if alternate is not None:
        (path / ".git" / "objects" / "info").mkdir(mode=0o700, exist_ok=True)
        # The verified object store of the live repository. It is read-only here:
        # every object it supplies is content-addressed, and the path does not
        # remain in a snapshot handed to the candidate.
        (path / ".git" / "objects" / "info" / "alternates").write_bytes(
            os.fsencode(str(alternate)) + b"\n")


@contextmanager
def _controlled_repository(path: Path, *, alternate: Path | None, object_format: str):
    _create_controlled_repository(path, alternate, object_format)
    yield path


_EFFECT_READER = threading.Lock()
_effect_reader: dict = {"key": None, "base": None}


def _forget_effect_reader() -> None:
    base = _effect_reader["base"]
    if base is not None:
        shutil.rmtree(base, ignore_errors=True)
        _effect_reader.update(key=None, base=None)


atexit.register(_forget_effect_reader)


@contextmanager
def _effect_repository(live: "_LiveRepository"):
    """One controlled repository over the live objects for repeated merge predictions."""
    key = (os.fsencode(str(live.objects)), _identity(live.objects), live.object_format)
    with _EFFECT_READER:
        if _effect_reader["key"] != key:
            _forget_effect_reader()
            base = Path(tempfile.mkdtemp(prefix="praxis-proposal-effect-", dir=_stage_parent()))
            _create_controlled_repository(base / "repo", live.objects, live.object_format)
            _effect_reader.update(key=key, base=base)
        yield _effect_reader["base"] / "repo"


def _worktree_index(link: dict, reader: Path) -> list[tuple[str, str, str, bytes]]:
    """Entries of the proposal worktree index, read as a data file by controlled Git."""
    listing = _snapshot_git(reader, "ls-files", "--stage", "-v", "-z",
                            env={"GIT_INDEX_FILE": str(link["index"])})
    entries = []
    for record in listing.split(b"\0"):
        head, separator, path = record.partition(b"\t")
        fields = head.split(b" ")
        if not record:
            continue
        if (not separator or not path or len(fields) != 4
                or len(fields[2]) not in {40, 64} or not fields[2].isalnum()):
            raise RuntimeError("индекс предложения не разобран")
        entries.append((fields[0].decode("ascii"), fields[1].decode("ascii"),
                        fields[2].decode("ascii"), path))
    return entries


def _apply_worktree_index(reader: Path, entries) -> tuple[frozenset[bytes], dict[bytes, str]]:
    """Carry the proposal worktree index into literal staging.

    A tracked path stays staged even when an ignore rule matches it. An entry
    hidden by skip-worktree or assume-unchanged whose file is absent keeps its
    blob: hiding a file from status must never delete it from the live tree.
    Returns those carried paths and every flagged path with its flag.
    """
    if any(tag == "M" for tag, _, _, _ in entries):
        raise RuntimeError("в worktree предложения есть неразрешённые конфликты")
    staged = set(_snapshot_git(reader, "ls-files", "-z").split(b"\0")) - {b""}
    present = set()
    gitlinks = {path for _, mode, _, path in entries if mode == "160000"}
    for base, names, leafs in os.walk(reader, followlinks=False):
        if Path(base) == reader:
            names[:] = [name for name in names if name != ".git"]
        for name in list(names):
            path = os.fsencode((Path(base) / name).relative_to(reader).as_posix())
            if path in gitlinks:
                names.remove(name)
                present.add(path)
        present.update(os.fsencode((Path(base) / name).relative_to(reader).as_posix())
                       for name in names + leafs)
    forced = sorted(path for _, _, _, path in entries if path in present and path not in staged)
    if forced:
        _snapshot_git(reader, "--literal-pathspecs", "add", "-f", "--pathspec-from-file=-",
                      "--pathspec-file-nul", data=b"\0".join(forced) + b"\0")
        staged.update(forced)
    # `S` is skip-worktree; a lowercase tag is assume-unchanged.
    flags = {path: "S" if tag == "S" else "u" for tag, _, _, path in entries
             if tag == "S" or tag.islower()}
    # An absent gitlink normally means "not checked out", never a deletion:
    # the proposal's own index remains authoritative for its commit identity.
    kept = [(mode, oid, path) for tag, mode, oid, path in entries
            if (path in flags or mode == "160000") and path not in present and path not in staged]
    if kept:
        _snapshot_git(reader, "update-index", "-z", "--index-info",
                      data=b"".join(
                          f"{mode} {'commit' if mode == '160000' else 'blob'} {oid}\t".encode("ascii")
                          + path + b"\0" for mode, oid, path in kept))
    return frozenset(path for _, _, path in kept), flags


def _tree_paths(root: Path, tree: str) -> dict[bytes, bytes]:
    listing = _snapshot_git(root, "ls-tree", "-rz", "--full-tree", tree)
    paths = {}
    for entry in listing.split(b"\0"):
        if entry:
            metadata, _, path = entry.partition(b"\t")
            paths[path] = metadata.split()[0]
    return paths


def _overlay_integrated(root: Path, proposal: str, integrated: str, object_format: str) -> None:
    """Move the literal checkout from the proposal tree to the predicted integrated tree."""
    files = _tree_paths(root, integrated)
    directories = set()
    for path in files:
        parts = path.split(b"/")[:-1]
        directories.update(b"/".join(parts[:size]) for size in range(1, len(parts) + 1))
    staged = _tree_paths(root, proposal)
    gitlinks = {path for path, mode in (files | staged).items() if mode == b"160000"}
    real_directories, others = set(), set()

    def relative(base: Path, name: str) -> bytes:
        return os.fsencode((base / name).relative_to(root).as_posix())

    for folder, names, leafs in os.walk(root, followlinks=False):
        base = Path(folder)
        if base == root:
            names[:] = [name for name in names if name != ".git"]
        for name in list(names):
            path = relative(base, name)
            if path in gitlinks:
                real_directories.add(path)
                names.remove(name)  # never inspect an existing submodule work copy
        for name in names:
            (others if (base / name).is_symlink() else real_directories).add(relative(base, name))
        others.update(relative(base, name) for name in leafs)
    # An untracked or ignored input may not sit where the integrated tree needs
    # a file, nor be a non-directory where it needs a directory.
    for entry in sorted(real_directories | others):
        if entry in staged:
            continue
        if entry in files or (entry in others and entry in directories):
            raise RuntimeError("незатрекнутые inputs предложения пересекаются с integrated tree")
    # One tree, not a two-way merge: entries carried without file information
    # on disk are rewritten from their blobs rather than doubted.
    _snapshot_git(root, "read-tree", "-u", "--reset", integrated)
    # A tree carries only the executable bit: the files it names, and the
    # directories it created, get tree modes, independent of the umask.
    for folder, names, leafs in os.walk(root, followlinks=False):
        base = Path(folder)
        if base == root:
            names[:] = [name for name in names if name != ".git"]
        names[:] = [name for name in names if relative(base, name) not in gitlinks]
        for name in names:
            if relative(base, name) not in real_directories and not (base / name).is_symlink():
                (base / name).chmod(0o755)
        for name in leafs:
            path = base / name
            mode = files.get(relative(base, name))
            if mode and mode != b"120000" and not path.is_symlink():
                path.chmod(0o755 if mode == b"100755" else 0o644)
    _verify_snapshot_tree(root, integrated, object_format)


def _import_objects(root: Path, live: "_LiveRepository", commit: str, trees: set[str]) -> None:
    """Carry exactly the pinned commit and the objects of the given trees."""
    needed = {commit.encode("ascii")}
    for tree in trees:
        needed.add(tree.encode("ascii"))
        for entry in _snapshot_git(root, "ls-tree", "-rzt", "--full-tree", tree).split(b"\0"):
            if entry:
                metadata = entry.partition(b"\t")[0].split()
                # A gitlink names a commit in another repository, not an object
                # that the candidate or its snapshot must possess.
                if len(metadata) == 3 and metadata[1] != b"commit":
                    needed.add(metadata[2])
    if not all(re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid) for oid in needed):
        raise RuntimeError("некорректная запись Git-снимка")
    (root / ".git" / "objects" / "info" / "alternates").unlink()

    def missing() -> set[bytes]:
        check = _snapshot_git(root, "cat-file", "--batch-check",
                              data=b"\n".join(sorted(needed)) + b"\n")
        return {line.split()[0] for line in check.splitlines()
                if len(line.split()) != 3 or line.split()[1] == b"missing"}

    absent = missing()
    if absent:
        pack = subprocess.run(
            live.argv("pack-objects", "--no-reuse-delta",
                      str(root / ".git" / "objects" / "pack" / "snapshot")),
            input=b"\n".join(sorted(absent)) + b"\n", env=_proposal_git_env(),
            capture_output=True, timeout=GIT_TIMEOUT)
        if pack.returncode or missing():
            raise RuntimeError("не удалось перенести объекты в изолированное хранилище Git-снимка")


class _ProposalMergeConflict(RuntimeError):
    """Git reported a content conflict, not a failure to compute the merge."""


def _compose_proposal(root: Path, pid: str, *, self_contained: bool, freeze=False) -> tuple[dict, dict, frozenset, dict]:
    """Stage the proposal literally and predict its integration from the live tip.

    The controlled repository's work tree is a literal copy; the editable
    worktree is only read. Its object store is the one verified for the live
    repository. A self-contained composition (the test snapshot) keeps no path
    to it: the objects it needs are carried in. Returns the observation, the
    worktree linkage, the entries carried although hidden, and the index flags.
    """
    link = _proposal_linkage(pid)
    live = _live_repository()
    branch_ref = f"refs/heads/proposal/{pid}"
    parent = _live_bytes("rev-parse", "--verify", branch_ref).decode("ascii").strip()
    with _controlled_repository(root, alternate=live.objects, object_format=live.object_format):
        entries = _worktree_index(link, root)
        # The copy carries exactly the bytes that are hashed below.
        _input_manifest(link["worktree"], root,
                        tracked=frozenset(path for *_, path in entries),
                        gitlinks=frozenset(path for _, mode, _, path in entries if mode == "160000"))
        _snapshot_git(root, "add", "-A")
        hidden, flags = _apply_worktree_index(root, entries)
        proposal = _snapshot_git(root, "write-tree").decode("ascii").strip()
        _materialize_hidden(root, proposal, hidden, live.object_format)
        _verify_snapshot_tree(root, proposal, live.object_format)
        parent_tree = _snapshot_git(root, "rev-parse", "--verify", f"{parent}^{{tree}}").decode(
            "ascii").strip()
        source = parent
        if proposal != parent_tree:
            # Freeze a draft commit without moving the branch or touching its index.
            # Keep its date through poll/restart; a later submit will publish these exact
            # bytes. Never reuse a receipt for a different commit with the same tree.
            pins = (get(pid) or {}).get("test_pins", {})
            key = parent + ":" + proposal
            if key not in pins and freeze:
                pins = {**pins, key: int(time.time())}
                _update(pid, test_pins=pins)
            dated = key in pins
            dates = {}
            if dated:
                if type(pins[key]) is not int:
                    raise RuntimeError("invalid frozen proposal time")
                dates = dict.fromkeys(("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"), f"@{pins[key]} +0000")
            source = _snapshot_git(root, "-c", "user.name=Praxis", "-c", "user.email=praxis@local",
                                   "commit-tree", proposal, "-p", parent, "-m",
                                   f"proposal {pid}: verification snapshot", env=dates).decode("ascii").strip()
            if dated:
                link["test_commit"] = source
        destination = _integration_head(f"proposal/{pid}")
        if destination is None:
            raise RuntimeError("HEAD не указывает на пригодную целевую ветку")
        live_ref, live_tip = destination
        merged = subprocess.run(_proposal_git_argv(root, "merge-tree", "--write-tree", live_tip, source),
                                env=_proposal_git_env(), capture_output=True, timeout=GIT_TIMEOUT)
        integrated = merged.stdout.split(b"\n", 1)[0].decode("ascii", "replace").strip()
        if merged.returncode == 1 and re.fullmatch(_OID, integrated):
            raise _ProposalMergeConflict("предложение конфликтует с живой веткой — обнови ветку предложения")
        if merged.returncode or not re.fullmatch(_OID, integrated):
            raise RuntimeError("не удалось предсказать точное дерево мёржа")
        if integrated != proposal:
            _overlay_integrated(root, proposal, integrated, live.object_format)
        # The tested inputs are the integrated tree plus the proposal's
        # untracked inputs: hash what the candidate will actually receive.
        inputs = _input_manifest(root)
        if _live_bytes("rev-parse", "--verify", branch_ref).decode("ascii").strip() != parent:
            raise RuntimeError("ветка предложения изменилась при чтении")
        observed = {"commit": parent, "tree_sha": integrated, "proposal_tree_sha": proposal,
                    "inputs_sha256": inputs, "target_ref": live_ref, "target_old": live_tip}
        if self_contained:
            if "test_commit" in link:
                parent, parent_tree = link["test_commit"], proposal
                observed["commit"] = parent
            _import_objects(root, live, parent, {parent_tree, integrated})
            # The original commit is retained, but history traversal ends there.
            (root / ".git" / "shallow").write_bytes(parent.encode("ascii") + b"\n")
            _snapshot_git(root, "update-ref", "HEAD", parent)
            if integrated == proposal:
                _snapshot_git(root, "read-tree", integrated)
        # Expected against actual, once the snapshot is complete: the index
        # names the integrated tree, every blob is on disk as its bytes, and
        # nothing is there but the proposal's untracked inputs.
        observed["snapshot_composition"] = _snapshot_composition(root, integrated, live.object_format)
    return observed, link, hidden, flags


class _ProposalStage:
    """The proposal staged outside its worktree, with its predicted integration."""

    def __init__(self, root: Path, link: dict, observed: dict, flags: dict[bytes, str]):
        self.root, self.link, self.observed, self.flags = root, link, observed, flags

    def bytes(self, *args: str, data: bytes | None = None,
              env: dict[str, str] | None = None) -> bytes:
        return _snapshot_git(self.root, *args, data=data, env=env)

    def text(self, *args: str):
        return subprocess.run(_proposal_git_argv(self.root, *args), env=_proposal_git_env(),
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=GIT_TIMEOUT)

    def diff(self, *args: str):
        """A plain text diff of verified objects: no external diff, no textconv."""
        return self.text("diff", "--no-ext-diff", "--no-textconv", *args)

    def _commit(self, *args: str) -> str:
        return self.bytes("-c", "user.name=Praxis", "-c", "user.email=praxis@local",
                          "commit-tree", *args).decode("ascii").strip()

    def _pack(self, *revs: str) -> bytes:
        return self.bytes("pack-objects", "--stdout", "--revs", "--no-reuse-delta",
                          data="".join(rev + "\n" for rev in revs).encode("ascii"))

    def merge_tree(self, live: str, source: str) -> str:
        return self.bytes("merge-tree", "--write-tree", live, source).decode(
            "ascii").split("\n", 1)[0].strip()

    def is_ancestor(self, source: str, live: str) -> int:
        return subprocess.run(_proposal_git_argv(self.root, "merge-base", "--is-ancestor", source, live),
                              env=_proposal_git_env(), capture_output=True,
                              timeout=GIT_TIMEOUT).returncode

    def publishable(self, message: str) -> tuple[str, bytes | None]:
        """The reviewed commit and the pack that carries it to the live repository."""
        observed = self.observed
        head_tree = self.bytes("rev-parse", "--verify", f"{observed['commit']}^{{tree}}").decode(
            "ascii").strip()
        if observed["proposal_tree_sha"] == head_tree:
            return observed["commit"], None
        commit = self.link.get("test_commit") or self._commit(
            observed["proposal_tree_sha"], "-p", observed["commit"], "-m", message)
        return commit, self._pack(commit, "^" + observed["commit"])

    def merge_commit(self, tree: str, live: str, source: str, message: str) -> tuple[str, bytes]:
        commit = self._commit(tree, "-p", live, "-p", source, "-m", message)
        return commit, self._pack(commit, "^" + live, "^" + source)

    def sync_index(self, tree: str) -> None:
        """Point the worktree index at the published commit; Git reads only its path."""
        environment = {"GIT_INDEX_FILE": str(self.link["index"])}
        _snapshot_git(self.root, "read-tree", tree, env=environment)
        # What she hid from status stays hidden: the flags are hers, not the tree's.
        for flag, option in (("S", "--skip-worktree"), ("u", "--assume-unchanged")):
            paths = sorted(path for path, mark in self.flags.items() if mark == flag)
            if paths:
                _snapshot_git(self.root, "update-index", option, "-z", "--stdin",
                              data=b"\0".join(paths) + b"\0", env=environment)


@contextmanager
def _proposal_stage(pid: str, *, freeze=False):
    """Stage the proposal in a private controlled repository for one operation."""
    base = Path(tempfile.mkdtemp(prefix="praxis-proposal-stage-", dir=_stage_parent()))
    try:
        observed, link, _, flags = _compose_proposal(base / "checkout", pid, self_contained=False, freeze=freeze)
        yield _ProposalStage(base / "checkout", link, observed, flags)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _test_tree(pid: str, *, freeze=False) -> dict:
    """Identity of the exact tree the live tip would receive.

    ``tree_sha`` is the predicted integrated tree that the gate tests and apply
    publishes; ``proposal_tree_sha`` is the proposal content it is predicted
    from. Both are staged literally outside the editable worktree.
    """
    with _proposal_stage(pid, freeze=freeze) as stage:
        return dict(stage.observed, commit=stage.link.get("test_commit", stage.observed["commit"]))


def _test_environment() -> dict:
    """The supervisor and its custody helper must not import candidate code."""
    env = {k: v for k, v in os.environ.items() if k in TEST_ENV_KEEP}
    env.setdefault("HOME", "/root")
    env.setdefault("LANG", "C.UTF-8")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _snapshot_test_harness(target: Path, revision: str) -> None:
    """Materialize the same immutable deployed revision already bound to the run."""
    target.mkdir(mode=0o700)
    for name in _TEST_HARNESS_FILES:
        path = target / name
        with path.open("xb") as handle:
            handle.write(_live_bytes("cat-file", "blob", f"{revision}:{name}"))
        path.chmod(0o400)


_SNAPSHOT_POLICY = "literal"
# Snapshot and every path changed by publication are literal. Unchanged managed files carry
# a destination witness; unrelated runtime and pre-existing clean Git normalization stay alive.
_DESTINATION_POLICY = "literal"


class _Discrepancy(RuntimeError):
    """The checkout is not the tree; the message names the path."""


def _shown(path: bytes) -> str:
    return os.fsdecode(path)


def _blob_id(data: bytes, object_format: str) -> bytes:
    """The id Git gives to ``data`` stored as a blob."""
    return hashlib.new(object_format, b"blob %d\0" % len(data) + data).hexdigest().encode("ascii")


def _tree_listing(listing: bytes, object_format: str) -> dict[bytes, tuple[bytes, bytes]]:
    """Validated tree output: path → (mode, blob OID or external commit OID)."""
    width = {"sha1": 40, "sha256": 64}[object_format]
    entries: dict[bytes, tuple[bytes, bytes]] = {}
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, separator, name = entry.partition(b"\t")
        fields = metadata.split()
        if (not separator or not name or len(fields) != 3
                or any(part in {b"", b".", b"..", b".git"} for part in name.split(b"/"))):
            raise RuntimeError("некорректная запись tree предложения")
        mode, kind, oid = fields
        if (not ((kind == b"blob" and mode in {b"100644", b"100755", b"120000"})
                 or (kind == b"commit" and mode == b"160000"))
                or not re.fullmatch(rb"[0-9a-f]{%d}" % width, oid) or name in entries):
            raise RuntimeError("неподдерживаемый тип записи tree предложения")
        entries[name] = (mode, oid)
    return entries


def _index_listing(listing: bytes, what: str) -> dict[bytes, tuple[bytes, bytes]]:
    """Validated ``ls-files -s -z`` output: every tracked path → (mode, blob), at stage 0."""
    entries: dict[bytes, tuple[bytes, bytes]] = {}
    for record in listing.split(b"\0"):
        if not record:
            continue
        head, separator, path = record.partition(b"\t")
        fields = head.split(b" ")
        if not separator or not path or len(fields) != 3 or fields[2] != b"0":
            raise _Discrepancy(f"индекс {what} не соответствует tree: {_shown(path) if path else '?'}")
        entries[path] = (fields[0], fields[1])
    return entries


def _entry_kind(meta: os.stat_result) -> tuple[str, bool]:
    """(kind, executable bit) of what is on disk; a tree carries only that bit."""
    if stat.S_ISLNK(meta.st_mode):
        return "link", False
    if stat.S_ISDIR(meta.st_mode):
        return "dir", False
    if stat.S_ISREG(meta.st_mode):
        return "file", bool(meta.st_mode & stat.S_IXUSR)
    return "other", False


def _disk_entries(root: Path, gitlinks: set[bytes]) -> dict[bytes, tuple[str, bool]]:
    """Disk entries besides ``.git`` and the opaque contents of gitlink directories."""

    def unreadable(failure: OSError) -> None:
        raise failure

    present = {}
    for folder, names, leafs in os.walk(root, followlinks=False, onerror=unreadable):
        base = Path(folder)
        if base == root:
            names[:] = [name for name in names if name != ".git"]
        for name in list(names):
            path = base / name
            relative = os.fsencode(path.relative_to(root).as_posix())
            if relative in gitlinks:
                present[relative] = _entry_kind(path.lstat())
                names.remove(name)  # a submodule work copy is opaque runtime state
        for name in names + leafs:
            path = base / name
            present[os.fsencode(path.relative_to(root).as_posix())] = _entry_kind(path.lstat())
    return present


def _file_blob_id(path: Path, object_format: str, what: str) -> bytes:
    """The blob id of a regular file's bytes as they are, read through one unchanged file."""
    digest = hashlib.new(object_format)
    before = path.lstat()
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as source:
        opened = os.fstat(source.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise RuntimeError(f"{what} изменился при сверке tree")
        digest.update(b"blob %d\0" % opened.st_size)
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    after = path.lstat()
    if (not os.path.samestat(before, after)
            or (before.st_size, before.st_mode, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_size, after.st_mode, after.st_mtime_ns, after.st_ctime_ns)):
        raise RuntimeError(f"{what} изменился при сверке tree")
    return digest.hexdigest().encode("ascii")


def _composition(target: Path, tree: str, object_format: str, *, listing: bytes | None = None,
                 tracked: bytes | None = None, extras: bool = True, what: str = "snapshot",
                 paths: set[bytes] | None = None, normalized: set[bytes] | None = None) -> dict:
    """Literal expected-versus-actual composition of ``target`` against ``tree``.

    Expected: every path ``tree`` names, with its mode and its blob. Actual:
    what is on disk. An entry is present only as the bytes of its blob — a
    regular file with the tree's executable bit, or a symlink whose target is
    the blob — below real directories. ``tracked`` (an index listing) must
    name the same paths, modes and blobs. Any difference is a ``_Discrepancy``
    that names the path; nothing else is a verdict. With ``extras`` the
    entries the tree does not name are enumerated and bound into the record.
    """
    width = {"sha1": 40, "sha256": 64}.get(object_format)
    if width is None or not re.fullmatch(r"[0-9a-f]{%d}" % width, tree):
        raise RuntimeError("неподдерживаемая идентичность tree предложения")
    raw_listing = listing if listing is not None else _snapshot_git(
        target, "ls-tree", "-rz", "--full-tree", tree)
    if paths is not None:
        raw_listing = b"\0".join(entry for entry in raw_listing.split(b"\0")
                                 if entry and entry.partition(b"\t")[2] in paths) + b"\0"
    expected = _tree_listing(raw_listing, object_format)
    if paths is not None:
        expected = {path: entry for path, entry in expected.items() if path in paths}
    if tracked is not None:
        staged = _index_listing(tracked, what)
        if paths is not None:
            staged = {path: entry for path, entry in staged.items() if path in paths}
        for path in sorted(set(expected) | set(staged)):
            if expected.get(path) != staged.get(path):
                raise _Discrepancy(f"индекс {what} не соответствует tree: {_shown(path)}")
    directories = set()
    for path in expected:
        parts = path.split(b"/")
        directories.update(b"/".join(parts[:size]) for size in range(1, len(parts)))
    gitlinks = {path for path, (mode, _) in expected.items() if mode == b"160000"}
    present = _disk_entries(target, gitlinks) if extras else None

    def entry(path: bytes) -> tuple[str, bool]:
        if present is not None:
            return present.get(path, ("missing", False))
        try:
            return _entry_kind((target / os.fsdecode(path)).lstat())
        except (FileNotFoundError, NotADirectoryError):
            return "missing", False

    digest = hashlib.sha256()
    for path, (mode, oid) in sorted(expected.items()):
        digest.update(b"tree\0" + mode + b" " + oid + b"\t" + path + b"\0")
        # A file where the tree needs a directory is named before the entry
        # that is missing below it; a directory that is simply absent is not.
        parts = path.split(b"/")
        for size in range(1, len(parts)):
            prefix = b"/".join(parts[:size])
            if entry(prefix)[0] not in {"dir", "missing"}:
                raise _Discrepancy(f"{what} не соответствует типу каталога в tree: {_shown(prefix)}")
        found = entry(path)
        name = target / os.fsdecode(path)
        if mode == b"160000":
            # Index/tree equality above is the complete identity check. A work
            # copy is optional and opaque; a file or link cannot be a gitlink.
            if found[0] not in {"missing", "dir"}:
                raise _Discrepancy(f"{what} не соответствует типу gitlink в tree: {_shown(path)}")
            continue
        if found[0] == "missing":
            raise _Discrepancy(f"в {what} отсутствует путь из tree: {_shown(path)}")
        if mode == b"120000" and found[0] == "link":
            literal = _blob_id(os.fsencode(os.readlink(name)), object_format)
        elif mode != b"120000" and found == ("file", mode == b"100755"):
            literal = _file_blob_id(name, object_format, what)
        else:
            raise _Discrepancy(f"{what} не соответствует типу или режиму в tree: {_shown(path)}")
        if literal != oid and (normalized is None or path not in normalized):
            raise _Discrepancy(f"буквальные байты {what} не соответствуют проверяемому tree: {_shown(path)}")
    record = {"policy": _DESTINATION_POLICY if what == "checkout" else _SNAPSHOT_POLICY,
              "tree_sha": tree, "tree_entries": len(expected)}
    if not extras:
        return record
    others = 0
    for path, found in sorted(present.items()):
        if path in gitlinks and found[0] == "dir":
            # Bind only its presence, never names or bytes inside the work copy.
            digest.update(b"extra\0gitlink-dir\t" + path + b"\0")
            others += 1
            continue
        if path in expected or path in directories:
            continue
        name = target / os.fsdecode(path)
        if found[0] == "other":
            raise _Discrepancy(f"в {what} необычный тип файла: {_shown(path)}")
        literal = (b"-" if found[0] == "dir" else
                   _blob_id(os.fsencode(os.readlink(name)), object_format) if found[0] == "link" else
                   _file_blob_id(name, object_format, what))
        digest.update(b"extra\0" + found[0].encode("ascii") + (b" 1 " if found[1] else b" 0 ")
                      + literal + b"\t" + path + b"\0")
        others += 1
    return {**record, "input_extras": others, "sha256": digest.hexdigest()}


def _snapshot_composition(target: Path, tree: str, object_format: str) -> dict:
    """A test snapshot against the tree it has to be: index, bytes and untracked inputs."""
    return _composition(target, tree, object_format,
                        tracked=_snapshot_git(target, "ls-files", "-s", "-z"))


def _destination_state(tree: str, paths: set[bytes] | None = None) -> dict:
    """Prove literal destination bytes for the complete tree or a named publication subset."""
    return _composition(REPO, tree, _live_repository().object_format,
                        listing=_live_bytes("ls-tree", "-rz", "--full-tree", tree),
                        tracked=_live_bytes("ls-files", "-s", "-z"), extras=False, what="checkout",
                        paths=paths)


_RUNTIME_ROOTS = (b"memory/", b"soul/", b"workspace/", b".proposal-orphans/")


def _runtime_path(path: bytes) -> bool:
    return any(path.startswith(root) for root in _RUNTIME_ROOTS)


def _tree_rows(tree: str) -> list[bytes]:
    return [row for row in _live_bytes("ls-tree", "-rz", "--full-tree", tree).split(b"\0") if row]


def _selected_tree_listing(tree: str, paths: set[bytes]) -> dict[bytes, tuple[bytes, bytes]]:
    rows = [row for row in _tree_rows(tree) if row.partition(b"\t")[2] in paths]
    return _tree_listing(b"\0".join(rows) + b"\0", _live_repository().object_format)


def _managed_paths(tree: str) -> set[bytes]:
    paths = {row.partition(b"\t")[2] for row in _tree_rows(tree)}
    managed = {path for path in paths if not _runtime_path(path)}
    _selected_tree_listing(tree, managed)  # unsupported managed entries refuse before publication
    return managed


def _publication_paths(old: str, new: str, root: Path | None = None) -> set[bytes]:
    args = ("diff-tree", "--no-ext-diff", "--no-textconv", "-r", "--no-commit-id",
            "--name-only", "-z", "--no-renames", old, new)
    rows = _snapshot_git(root, *args) if root is not None else _live_bytes(*args)
    return {path for path in rows.split(b"\0") if path}


def _checkout_witness(tree: str, paths: set[bytes]) -> str:
    """Bind the current index and actual bytes without requiring Git-normalized bytes to equal blobs."""
    expected = _selected_tree_listing(tree, paths)
    staged = _index_listing(_live_bytes("ls-files", "-s", "-z"), "checkout")
    digest = hashlib.sha256()
    for path in sorted(paths):
        if expected.get(path) != staged.get(path):
            raise _Discrepancy(f"индекс checkout не соответствует исходному tree: {_shown(path)}")
        mode, oid = expected[path]
        name = REPO / os.fsdecode(path)
        try:
            kind, executable = _entry_kind(name.lstat())
        except (FileNotFoundError, NotADirectoryError):
            kind, executable, literal = "missing", False, b"-"
        else:
            if mode == b"160000":
                if kind not in {"missing", "dir"}:
                    raise RuntimeError(f"неподдерживаемый тип gitlink в checkout: {_shown(path)}")
                literal = b"-"
            elif kind == "link":
                literal = _blob_id(os.fsencode(os.readlink(name)), _live_repository().object_format)
            elif kind == "file":
                literal = _file_blob_id(name, _live_repository().object_format, "checkout")
            else:
                literal = b"-"
        digest.update(b"entry\0" + mode + b" " + oid + b" " + kind.encode("ascii")
                      + (b" 1 " if executable else b" 0 ") + literal + b"\t" + path + b"\0")
    return digest.hexdigest()


def _destination_witness(old: str, new: str, changed: set[bytes] | None = None) -> str:
    changed = _publication_paths(old, new) if changed is None else changed
    unchanged = _managed_paths(old) - changed
    return _checkout_witness(old, unchanged)


def _deleted_publication_paths_clear(old: str, new: str) -> None:
    old_paths = {row.partition(b"\t")[2] for row in _tree_rows(old)}
    new_paths = {row.partition(b"\t")[2] for row in _tree_rows(new)}
    for path in sorted(_publication_paths(old, new)):
        if path in old_paths and path not in new_paths and os.path.lexists(REPO / os.fsdecode(path)):
            raise _Discrepancy(f"удалённый путь остался в checkout: {_shown(path)}")


def _normalized_live_paths(tree: str) -> set[bytes]:
    """Pre-existing clean Git conversions, later allowed only when rehearsal reproduces them exactly."""
    paths = _managed_paths(tree)
    expected = _selected_tree_listing(tree, paths)
    normalized = set()
    for path, (mode, oid) in expected.items():
        if mode == b"160000":
            continue  # no normalization or blob identity exists for a gitlink
        name = REPO / os.fsdecode(path)
        try:
            kind, executable = _entry_kind(name.lstat())
        except (FileNotFoundError, NotADirectoryError):
            continue
        if mode == b"120000" and kind == "link":
            literal = _blob_id(os.fsencode(os.readlink(name)), _live_repository().object_format)
        elif mode != b"120000" and kind == "file" and executable == (mode == b"100755"):
            literal = _file_blob_id(name, _live_repository().object_format, "checkout")
        else:
            raise _Discrepancy(f"checkout не соответствует типу или режиму tree: {_shown(path)}")
        if literal != oid:
            normalized.add(path)
    return normalized


def _same_normalized_entry(root: Path, path: bytes) -> bool:
    left, right = REPO / os.fsdecode(path), root / os.fsdecode(path)
    try:
        left_kind, left_executable = _entry_kind(left.lstat())
        right_kind, right_executable = _entry_kind(right.lstat())
    except (FileNotFoundError, NotADirectoryError):
        return False
    if (left_kind, left_executable) != (right_kind, right_executable):
        return False
    if left_kind == "link":
        return os.readlink(left) == os.readlink(right)
    if left_kind != "file":
        return False
    fmt = _live_repository().object_format
    return (_file_blob_id(left, fmt, "checkout")
            == _file_blob_id(right, fmt, "репетиция destination"))


def _verify_snapshot_tree(target: Path, tree: str, object_format: str,
                          entries: bytes | None = None) -> None:
    """Every entry of ``tree`` is on disk literally; what the tree does not name is not judged.

    ``entries`` is the tree listing when the caller reads it through another boundary.
    """
    _composition(target, tree, object_format, listing=entries, extras=False)


def _materialize_hidden(root: Path, tree: str, hidden, object_format: str) -> None:
    """Write the entries the proposal worktree hides and therefore never copied.

    Their blobs are in the tree. Without the files every snapshot would lack
    them, and a run without them is a run on another tree.
    """
    expected = _tree_listing(_snapshot_git(root, "ls-tree", "-rz", "--full-tree", tree), object_format)
    for path in sorted(hidden):
        entry = expected.get(path)
        name = root / os.fsdecode(path)
        if entry is None or os.path.lexists(name):
            continue  # removed upstream, or already on disk
        mode, oid = entry
        if mode == b"160000":
            continue  # a hidden gitlink needs no submodule work copy
        data = _snapshot_git(root, "cat-file", "blob", oid.decode("ascii"))
        parent = root
        for part in path.split(b"/")[:-1]:
            parent = parent / os.fsdecode(part)
            if not os.path.lexists(parent):
                parent.mkdir(mode=0o755)
        if mode == b"120000":
            os.symlink(os.fsdecode(data), name)
        else:
            with name.open("xb") as handle:
                handle.write(data)
            name.chmod(0o755 if mode == b"100755" else 0o644)


def _snapshot_git(wt: Path, *args: str, data: bytes | None = None,
                  env: dict[str, str] | None = None) -> bytes:
    """Git plumbing for a repository this module created; no inherited Git overrides."""
    environment = _proposal_git_env()
    environment.update(env or {})
    result = subprocess.run(_proposal_git_argv(wt, *args), input=data,
                            env=environment, capture_output=True, timeout=GIT_TIMEOUT)
    if result.returncode:
        raise RuntimeError("не удалось подготовить изолированное хранилище Git-снимка")
    return result.stdout


def _snapshot(wt: Path, target: Path, observed: dict) -> None:
    # Materialize exactly the pinned commit, the proposal tree and the tested
    # integrated tree. No alternate, parent commits, remote refs, source index
    # or source configuration remain in the snapshot.
    built, _, _, _ = _compose_proposal(target, wt.name, self_contained=True)
    if any(built[key] != observed.get(key) for key in (
            "commit", "tree_sha", "proposal_tree_sha", "inputs_sha256", "target_ref", "target_old",
            "snapshot_composition")):
        raise RuntimeError("inputs предложения изменились при копировании")


def _candidate_identity() -> tuple[int, int]:
    """Proposal code is hostile input to the control plane, so drop its uid."""
    if not sys.platform.startswith("linux") or os.geteuid() != 0:
        raise RuntimeError("проверка предложения требует Linux/root для отдельного uid")
    import pwd
    user = pwd.getpwnam("nobody")
    if user.pw_uid <= 0 or user.pw_gid < 0:
        raise RuntimeError("небезопасный uid/gid nobody")
    return user.pw_uid, user.pw_gid


def _checked_runtime_parent(parent: Path) -> Path:
    """Require a path whose entries cannot be renamed by unprivileged users."""
    if not parent.is_absolute() or ".." in parent.parts:
        raise OSError("proposal runtime parent must be an absolute, canonical directory")
    trusted_uids = {0, os.geteuid()}
    for path in (*reversed(parent.parents), parent):
        meta = path.lstat()
        # A sticky directory (such as /tmp) permits creating new entries but
        # does not let an unrelated user rename a trusted owner's entry.
        if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid not in trusted_uids
                or (meta.st_mode & 0o022 and not meta.st_mode & stat.S_ISVTX)):
            raise OSError("proposal runtime parent or ancestor is not controlled")
    return parent


def _candidate_snapshot(wt: Path, observed: dict) -> tuple[Path, Path, dict, int, int]:
    """Build the disposable tree outside the root-only receipt directory."""
    uid, gid = _candidate_identity()
    parent = _checked_runtime_parent(Path(tempfile.gettempdir()))
    runtime = Path(tempfile.mkdtemp(prefix="praxis-proposal-runtime-", dir=parent))
    try:
        target = runtime / "checkout"
        home, tmp = runtime / "home", runtime / "tmp"
        home.mkdir(mode=0o700)
        tmp.mkdir(mode=0o700)
        # Dotenv fallback must never climb to a live file outside this runtime.
        (runtime / ".env").touch(mode=0o600)
        (runtime / ".env").chmod(0o644)  # readable empty decoy, never a live secret
        _snapshot(wt, target, observed)
        # The checkout is frozen evidence, not a candidate scratch directory.
        # Keep every regular file, symlink and directory root-owned so tests
        # cannot change the on-disk snapshot under discovery or execution. Preserve the
        # original modes because they are part of inputs_sha256; owner-write
        # bits now name only root. Reject group/other-writable inputs instead
        # of chmodding them into a different manifest or exposing a write race.
        for root, dirs, files, _ in os.fwalk(target):
            if Path(root) == target:
                # The synthetic checkout root itself is outside the manifest.
                os.chmod(root, 0o755)
            elif os.stat(root).st_mode & 0o022:
                raise RuntimeError("групповая/общая запись в inputs предложения небезопасна")
            for name in files:
                path = Path(root) / name
                if not path.is_symlink() and path.stat().st_mode & 0o022:
                    raise RuntimeError("групповая/общая запись в inputs предложения небезопасна")
        for tree in (home, tmp):
            for root, dirs, files, _ in os.fwalk(tree):
                os.chown(root, uid, gid, follow_symlinks=False)
                for name in dirs + files:
                    os.chown(Path(root) / name, uid, gid, follow_symlinks=False)
        # Descriptor-relative evidence reads open every ancestor O_RDONLY |
        # O_DIRECTORY, so search permission alone is not enough. Keep the root
        # non-writable to protect the harness; verification state lives elsewhere.
        runtime.chmod(0o755)
        env = {"HOME": str(home), "TMPDIR": str(tmp)}
        return runtime, target, env, uid, gid
    except BaseException:
        shutil.rmtree(runtime, ignore_errors=True)
        raise


@contextmanager
def _stage_candidate_snapshot(directory: Path, wt: Path, observed: dict):
    """Remove a failed unpublished snapshot while the caller owns run.lock."""
    staged = _candidate_snapshot(wt, observed)
    runtime = staged[0]
    try:
        yield staged
    except BaseException:
        record = _read_recovery_record(directory / "request.json")
        # A durable write can raise after rename. Keep an already published
        # runtime, and do not guess if the request record is unreadable.
        if record is None or (record and record.get("runtime") != str(runtime)):
            shutil.rmtree(runtime, ignore_errors=True)
            link = directory / "checkout"
            try:
                if not runtime.exists() and os.readlink(link) == str(staged[1]):
                    link.unlink()
            except OSError:
                pass  # preserve missing or conflicting metadata; do not mask the original error
        raise


def _runtime_owner(request: dict) -> dict:
    return {"schema": "proposal-runtime.v1", "id": request["id"],
            "proposal_id": request["proposal_id"], "attempt": request["attempt"],
            "runtime": request["runtime"]}


def _remove_owned_test_runtime(directory: Path, runtime: Path, owner: dict) -> bool:
    """Recheck identity inside a private staging directory with a retained address.

    Cleanup is serialized under the ledger lock. This does not fence other
    privileged processes. Publish the random staging address before moving data.
    """
    parent = _checked_runtime_parent(runtime.parent)
    fd_safe = getattr(shutil.rmtree, "avoids_symlink_attacks",
                      getattr(shutil, "_use_fd_functions", False))
    if fd_safe is not True:
        return False
    intent_path = directory / owner["attempt"] / "runtime-cleanup.json"
    binding = {"schema": "proposal-runtime-cleanup.v1",
               **{k: owner[k] for k in ("id", "proposal_id", "attempt", "runtime", "device", "inode")}}

    def owned(path: Path) -> bool:
        meta = path.lstat()
        return (stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.geteuid()
                and not meta.st_mode & 0o022
                and (meta.st_dev, meta.st_ino) == (owner["device"], owner["inode"]))

    intent = _read_recovery_record(intent_path)
    if intent is None:
        try:
            if not owned(runtime):
                return False
        except FileNotFoundError:
            return True
        quarantine = Path(tempfile.mkdtemp(prefix=".praxis-proposal-cleanup-", dir=parent))
        qmeta = quarantine.lstat()
        intent = {**binding, "staging_name": quarantine.name,
                  "staging_device": qmeta.st_dev, "staging_inode": qmeta.st_ino}
        # Never move the runtime after a failed publication. If the marker
        # is conclusively absent, reclaim just this empty allocation; with
        # a published or unreadable marker, retain its retry address.
        try:
            _write_receipt(intent_path, intent)
        except OSError:
            if _read_recovery_record(intent_path) is None:
                try:
                    if quarantine.lstat() == qmeta:
                        quarantine.rmdir()
                except OSError:
                    pass  # Cleanup is best effort; keep the original error.
            raise
    else:
        if any(type(intent.get(k)) is not type(v) or intent[k] != v for k, v in binding.items()):
            return False
        name = intent.get("staging_name")
        if not isinstance(name, str) or not re.fullmatch(r"\.praxis-proposal-cleanup-[a-z0-9_]{8}", name):
            return False
        quarantine = parent / name
    try:
        qmeta = quarantine.lstat()
    except FileNotFoundError:
        try:
            runtime.lstat()
        except FileNotFoundError:
            return True  # Staging and original were both removed.
        return False  # Do not replace a missing staging directory with a new one.
    if (not stat.S_ISDIR(qmeta.st_mode) or qmeta.st_uid != os.geteuid()
            or stat.S_IMODE(qmeta.st_mode) != 0o700
            or any(type(intent.get(k)) is not int for k in ("staging_device", "staging_inode"))
            or (qmeta.st_dev, qmeta.st_ino) != (intent["staging_device"], intent["staging_inode"])):
        return False
    staged = quarantine / runtime.name
    try:
        matching = owned(staged)
    except FileNotFoundError:
        try:
            if not owned(runtime):
                return False
        except FileNotFoundError:
            quarantine.rmdir()
            return True
        runtime.rename(staged)
        matching = owned(staged)
    if not matching:
        return False  # Preserve conflicting objects for reconciliation.
    shutil.rmtree(staged)
    quarantine.rmdir()
    # Do not unlink the checkout pointer if the original name has reappeared.
    try:
        runtime.lstat()
    except FileNotFoundError:
        return True
    return False


def _cleanup_test_runtime(directory: Path, request: dict, *, retired_attempt: str | None = None) -> bool:
    """Return whether cleanup finished, after settlement or proven non-admission."""
    attempt = retired_attempt if retired_attempt is not None else request.get("attempt")
    if not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt):
        return False
    try:
        owner = _runtime_owner({**request, "attempt": attempt})
        runtime = Path(owner["runtime"])
        if (owner["id"] != directory.name or not runtime.is_absolute()
                or not runtime.name.startswith("praxis-proposal-runtime-")
                or request.get("root") != str(runtime / "checkout")):
            return False
        record = _read_recovery_record(directory / attempt / "runtime-owner.json")
        if (not record or any(record.get(k) != v for k, v in owner.items())
                or type(record.get("device")) is not int or record["device"] < 0
                or type(record.get("inode")) is not int or record["inode"] <= 0):
            return False
        if not _remove_owned_test_runtime(directory, runtime, record):
            return False
        link = directory / "checkout"
        if link.is_symlink() and os.readlink(link) == str(runtime / "checkout"):
            link.unlink(missing_ok=True)
        return True
    except (OSError, KeyError, TypeError, ValueError):
        log.warning("proposal runtime cleanup deferred for %s/%s", directory.name, attempt)
        return False


def _verification_receipt(pid: str, verification_id: str, request: dict,
                          status: str = "running", summary: str = "") -> dict:
    return {"ok": False, "status": status, "blocking": True,
            "incomplete": True, "verification_id": verification_id,
            "proposal_id": pid, "commit": request.get("commit", ""),
            "tree_sha": request.get("tree_sha", ""),
            "proposal_tree_sha": request.get("proposal_tree_sha", ""),
            "target_ref": request.get("target_ref", ""), "target_old": request.get("target_old", ""),
            "inputs_sha256": request.get("inputs_sha256", ""),
            "snapshot_composition": request.get("snapshot_composition"),
            "harness_commit": request.get("harness_commit", ""),
            "command": request.get("command", ""), "command_sha256": request.get("command_sha256", ""),
            "exit": None, "stopped_early": None, **dict.fromkeys(_SUITE_COUNT_FIELDS),
            "summary": summary or f"проверка {verification_id} идёт вне синхронного вызова"}


def _deployed_harness_commit() -> str:
    """The revision whose harness files the gate materializes; part of the run identity."""
    return _live_bytes("rev-parse", "--verify", "HEAD^{commit}").decode().strip()


def _test_argv(runtime: Path, uid: int, gid: int) -> list[str]:
    return [sys.executable, "-I", "-B", "-c", _TEST_RUNNER_BOOTSTRAP,
            str(runtime / "harness/praxis_test_parallel.py"), str(uid), str(gid)]


def _command_sha256(argv: list[str]) -> str:
    return hashlib.sha256(json.dumps(argv, separators=(",", ":")).encode()).hexdigest()


def _test_versions() -> dict:
    from importlib.metadata import PackageNotFoundError, version
    try:
        framework = version("pytest")
    except PackageNotFoundError:
        framework = None
    return {"python": sys.version, "pytest": framework}


def _verification_id(pid: str, observed: dict, *, harness_commit: str | None = None,
                     timeout: int | None = None) -> str:
    # Runtime paths/uid are bound to the attempt, not used for single-flight.
    # The runner template and pinned harness revision are part of run identity.
    harness_commit = harness_commit if harness_commit is not None else _deployed_harness_commit()
    timeout = TEST_TIMEOUT if timeout is None else timeout
    template = _command_sha256(_test_argv(Path("."), 0, 0))
    # The gate tests the predicted integrated tree: its identity includes the
    # live tip it was predicted against and the proposal tree it came from.
    versions = observed.get("test_versions")
    if versions is None:
        versions = _test_versions()
    template += "\0" + json.dumps(versions, sort_keys=True)
    subject = (f"v6\0{pid}\0{observed['commit']}\0{observed['tree_sha']}\0"
               f"{observed.get('proposal_tree_sha', '')}\0{observed['inputs_sha256']}\0"
               f"{observed.get('target_ref', '')}\0{observed.get('target_old', '')}"
               f"\0{timeout}\0{harness_commit}\0{template}")
    return "verify-" + hashlib.sha256(subject.encode()).hexdigest()[:32]


def _matches_test_request(pid: str, verification_id: str, request: dict) -> bool:
    if (request.get("id") != verification_id or request.get("proposal_id") != pid
            or "preparing" in request or request.get("command") != _TEST_COMMAND
            or request.get("mode") != "battery-all" or not isinstance(request.get("test_versions"), dict)):
        return False
    try:
        runtime = Path(request["runtime"])
        uid, gid = request["child_uid"], request["child_gid"]
        timeout, revision = request["timeout"], request["harness_commit"]
        if (not runtime.is_absolute() or any(request.get(k) != str(runtime / "checkout") for k in ("cwd", "root"))
                or type(uid) is not int or type(gid) is not int or not revision or type(timeout) is not int):
            return False
        argv = _test_argv(runtime, uid, gid)
        return (request.get("argv") == argv and request.get("command_sha256") == _command_sha256(argv)
                and verification_id == _verification_id(pid, request, harness_commit=revision, timeout=timeout))
    except (KeyError, TypeError, ValueError):
        return False


def _spawn_test_supervisor(supervisor: Path, request: Path) -> subprocess.Popen:
    """Detached bootstrap hands off to trusted forge_process without candidate imports."""
    record = _read_recovery_record(request)
    attempt = record.get("attempt") if record else None
    if not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt) or "preparing" in record:
        raise RuntimeError("proposal launch request is unavailable")
    with (request.parent / "supervisor.log").open("ab") as output:
        kwargs = {"cwd": str(supervisor.parent), "env": _test_environment(),
                  "stdin": subprocess.DEVNULL, "stdout": output,
                  "stderr": subprocess.STDOUT, "close_fds": True}
        if os.name == "nt":
            kwargs["creationflags"] = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                                       | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", _TEST_SUPERVISOR_BOOTSTRAP,
                                 str(supervisor.with_name("selfdev.py")), str(request), attempt], **kwargs)
    threading.Thread(target=proc.wait, daemon=True, name="proposal-supervisor-reap").start()
    return proc


def _supervise_test(supervisor: Path, request: Path, attempt: str) -> int:
    # The parent can die even between Popen and recording its PID. A bootstrap
    # that loses this race checks its attempt under the lock before doing work.
    with _file_lock(request.parent / "run.lock"):
        record = _read_recovery_record(request)
        if not record or record.get("attempt") != attempt or "preparing" in record:
            return 0
        from forge_process import run
        assert supervisor == Path(__file__).resolve().with_name("forge_process.py")
        # The spawner holds run.lock until it either publishes launch.json or
        # dies. If it dies after Popen, this bootstrap is the only process that
        # can attest the exact supervisor birth identity. Publish that receipt
        # before forge_process can create state/result, so every authentic
        # terminal execution has a matching launch even after a parent crash.
        _write_receipt(request.parent / "launch.json", {
            "supervisor_pid": os.getpid(), "started": _now(), "detached": True,
            "attempt": attempt,
            "supervisor_started_at": process_liveness.process_started_at(os.getpid()),
        })
        return run(request)


def _process_identity(state: dict, role: str) -> str:
    return process_liveness.identify(state.get(f"{role}_pid", 0),
                                     state.get(f"{role}_started_at", "")).verdict


def _read_recovery_record(path: Path) -> dict | None:
    """None means missing; an empty dict means present but not trustworthy."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    if not stat.S_ISREG(metadata.st_mode):
        return {}
    try:
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if (not stat.S_ISREG(opened.st_mode)
                    or (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino)):
                return {}
            # Control records are small; damaged metadata cannot monopolize recovery.
            limit = (9 if path.name == "execution.json" else 1) * 1024 * 1024
            with os.fdopen(fd, "rb", closefd=False) as handle:
                data = handle.read(limit + 1)
            if len(data) > limit:
                return {}
            value = json.loads(data)
            return value if isinstance(value, dict) else {}
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError, RecursionError):
        return {}


def _report_target_unavailable(path: Path) -> bool:
    """A missing or non-file report target cannot supply execution evidence."""
    try:
        return not stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return True
    except OSError:
        return False  # Preserve the snapshot when the observation itself failed.


def _abort_result_unpublished(path: Path, record: dict | None) -> bool:
    """A missing result or directory blocking publication supplies no verdict."""
    if record is None:
        return True
    if record:
        return False
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return False


def _attempt_has_custody(directory: Path, attempt: str) -> bool:
    """Even unreadable evidence for the current attempt prevents a no-state retry."""
    try:
        (directory / attempt / "custody").lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def _dead_attempt_status(directory: Path, request: dict | None, *, cross_id: bool = False) -> str:
    """Called holding run.lock. Only proven dead/settled attempts may be replaced."""
    state = _read_recovery_record(directory / "state.json")
    launch = _read_recovery_record(directory / "launch.json")
    if request is None:
        if (state is not None or launch is not None
                or any(_read_recovery_record(directory / name) is not None
                       for name in ("stop-request.json", "stop.json", "result.json", "receipt.json"))):
            return "unknown"
        # An empty claim is recoverable; a missing request next to retained
        # custody is not an empty claim.
        # A retained pointer cannot be attributed to a settled attempt.
        try:
            (directory / "checkout").lstat()
        except FileNotFoundError:
            pass
        except OSError:
            return "unknown"
        else:
            return "unknown"
        try:
            has_attempt_evidence = any(
                re.fullmatch(r"[0-9a-f]{32}", entry.name)
                and (_attempt_has_custody(directory, entry.name)
                     or _read_recovery_record(entry / "runtime-owner.json") is not None)
                for entry in directory.iterdir()
            )
        except OSError:
            return "unknown"
        return "unknown" if has_attempt_evidence else "retry"
    attempt = request.get("attempt")
    if (request.get("recoverable_custody") is not True or not isinstance(attempt, str)
            or not re.fullmatch(r"[0-9a-f]{32}", attempt)):
        return "unknown"
    for record in (state, launch):
        if record is None:
            continue
        if (record.get("attempt") != attempt or type(record.get("supervisor_pid")) is not int
                or not 0 < record["supervisor_pid"] <= 2**31 - 1):
            return "unknown"
        if _process_identity(record, "supervisor") in {process_liveness.SAME, process_liveness.UNPROVEN}:
            return "running"
    if state is None:
        # An exited recorded supervisor is not proof that its child was never
        # admitted. Require positive pre-construction evidence if it launched.
        if _attempt_has_custody(directory, attempt):
            return "unknown"
        if launch is None:
            return "retry"  # same-ID replacement fences a pending bootstrap
        result = _read_recovery_record(directory / "result.json")
        return "retry" if result and _pre_state_supervisor_failure(directory, request, result) else "unknown"
    pid = request.get("proposal_id")
    if not isinstance(pid, str) or not pid:
        return "unknown"
    if cross_id and not _matches_test_request(pid, directory.name, request):
        # A previous runner can release the shared UID, never its own ID,
        # snapshot or verdict. Do not retry failed observations under another rule.
        return "retry" if _historical_runner_settled(directory, pid, request, state, launch) else "unknown"
    return "retry" if _settlement_proof(directory, pid, request) is not None else "unknown"


def _v5_verification_id(pid: str, observed: dict, timeout: int, harness_commit: str, template: str) -> str:
    """Frozen v5 single-flight key, only for checking old process custody."""
    subject = (f"v5\0{pid}\0{observed['commit']}\0{observed['tree_sha']}\0"
               f"{observed.get('proposal_tree_sha', '')}\0{observed['inputs_sha256']}\0"
               f"{observed.get('target_ref', '')}\0{observed.get('target_old', '')}"
               f"\0{timeout}\0{harness_commit}\0{template}")
    return "verify-" + hashlib.sha256(subject.encode()).hexdigest()[:32]


# Exact deployed v5 wrappers on either side of the NoNewPrivs correction.
# For cross-ID process release only; never load or run their code.
_V5_WRAPPERS = {
    "bd15ce6b041292f2d0634f94a3887865346ec1306ccf54335130c284af026bb0",
    "952c4a73f4c93147ae10d01db7cd412a57cbf7be32cbbcde4b72c76fe76e9a98",
}


def _recorded_v5_runner(pid: str, request: dict, state: dict) -> bool:
    """Authenticate the old *identity*, never execute or trust its bootstrap."""
    try:
        argv, runtime = request["argv"], Path(request["runtime"])
        uid, gid = request["child_uid"], request["child_gid"]
        timeout, revision = request["timeout"], request["harness_commit"]
        if (not isinstance(argv, list) or len(argv) != 8 or not all(type(a) is str and a for a in argv)
                or argv[0] != sys.executable or hashlib.sha256(argv[4].encode()).hexdigest() not in _V5_WRAPPERS
                or argv[1:4] != ["-I", "-B", "-c"]
                or not runtime.is_absolute() or type(uid) is not int or uid <= 0 or type(gid) is not int or gid < 0
                or type(timeout) is not int or timeout <= 0 or type(revision) is not str or not revision
                or request.get("command") != "pinned proposal bootstrap: unittest discover -q"
                or request.get("execution_channel") is not True or request.get("external_runner") is not True
                or argv[5:] != [str(runtime / "harness/praxis_test.py"), str(uid), str(gid)]
                or request.get("command_sha256") != _command_sha256(argv)
                or state.get("command_cwd") != str(runtime / "checkout")
                or any(request.get(k) != state["command_cwd"] for k in ("cwd", "root"))):
            return False
        # v5 binds interpreter + wrapper bytes, with runtime and uid/gid normalized.
        template = _command_sha256(argv[:5] + ["harness/praxis_test.py", "0", "0"])
        return request["id"] == _v5_verification_id(pid, request, timeout, revision, template)
    except (KeyError, TypeError, ValueError):
        return False


def _historical_runner_settled(directory: Path, pid: str, request: dict, state: dict, launch: dict | None) -> bool:
    """Under run.lock, prove process release for cross-ID admission only.

    A terminal label, a dead leader or a cached verdict cannot replace the
    attempt's own subreaper receipt. The two formats differ only in how we
    correlate that attempt with the command that was actually launched.
    """
    if (not sys.platform.startswith("linux") or not launch or "preparing" in request
            or request.get("id") != directory.name or request.get("proposal_id") != pid):
        return False
    legacy = "command_sha256" not in request
    # A v5 supervisor can die with its initial state still on disk, or
    # record an unresolved exit before the independent subreaper settles.
    # Neither state includes child_running. Pre-digest records still need
    # a terminal state; all formats need exact process and command proof.
    status = state.get("status")
    terminal = (status in ("done", "failed", "stopped", "timed_out")
                and state.get("child_running") is False)
    unresolved = (status == "unknown" and all(isinstance(state.get(k), str) and state[k]
                                              for k in ("liveness", "finished")))
    interrupted = (not legacy and "child_running" not in state
                   and (status == "running" or unresolved))
    if not (terminal or interrupted):
        return False
    attempt = directory / request["attempt"]
    custody = attempt / "custody"
    # Only use the supervisor's control plane, not a redirected custody
    # directory, a candidate-owned receipt or a writable old checkout.
    directories = (directory, attempt, custody)
    records = [directory / "run.lock", directory / "request.json", directory / "state.json", directory / "launch.json",
               custody / "settled.json"]
    if legacy:
        records.append(custody / "request.json")
    try:
        for paths, expected in ((directories, stat.S_ISDIR), (records, stat.S_ISREG)):
            for path in paths:
                meta = path.lstat()
                if not expected(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o022:
                    return False
    except OSError:
        return False
    settled = _settled_process_tree(directory, request, state, launch)
    if settled is None:
        return False
    if not legacy:
        return _recorded_v5_runner(pid, request, state)

    # The December runner already pinned its harness but had neither a command
    # digest nor a cwd echo. Use its independent deferred command record, not
    # a reconstruction of today's argv or a guessed historical verification ID.
    helper = _read_recovery_record(custody / "request.json")
    if (not helper or "command_cwd" in state or not isinstance(request.get("cwd"), str)
            or not request["cwd"] or helper.get("deferred") is not True
            or type(helper.get("parent_pid")) is not int or helper["parent_pid"] != launch["supervisor_pid"]
            or helper.get("nonce") != settled["nonce"]):
        return False
    argv = request.get("argv")
    if "harness_commit" in request:
        if (any(k in request for k in ("proposal_tree_sha", "target_ref", "target_old", "snapshot_composition"))
                or not all(isinstance(request.get(k), str) and re.fullmatch(_OID, request[k])
                           for k in ("harness_commit", "tree_sha", "commit"))
                or not isinstance(request.get("runtime"), str) or not Path(request["runtime"]).is_absolute()
                or request["cwd"] != request.get("root") or request["cwd"] != str(Path(request["runtime"]) / "checkout")
                or any(row.get(k) is not True for row in (request, helper)
                       for k in ("external_runner", "execution_channel"))
                or type(request.get("child_uid")) is not int or request["child_uid"] <= 0
                or type(request.get("child_gid")) is not int or request["child_gid"] < 0
                or any(helper.get(k) != request[k] for k in ("child_uid", "child_gid"))
                or not argv):
            return False
    elif (any(k in request for k in ("target_ref", "target_old", "proposal_tree_sha", "snapshot_composition"))
          or any(row.get(k, False) is not False for row in (request, helper)
                 for k in ("external_runner", "execution_channel"))):
        return False
    if argv is None:
        command = request.get("command")
        return (type(command) is str and bool(command) and helper.get("shell") is True
                and helper.get("command") == command)
    return (isinstance(argv, list) and bool(argv) and all(type(a) is str for a in argv)
            and helper.get("shell") is False and helper.get("command") == argv)


def _pre_state_supervisor_failure(directory: Path, request: dict, result: dict) -> bool:
    """Recognize an early error only when the current attempt has no custody."""
    attempt = request.get("attempt")
    return (request.get("recoverable_custody") is True and isinstance(attempt, str)
            and re.fullmatch(r"[0-9a-f]{32}", attempt) is not None
            and result.get("attempt") == attempt
            and result.get("status") == "error" and result.get("failure_phase") == "before-command-construction"
            and type(result.get("error")) is str and bool(result["error"])
            and _read_recovery_record(directory / "state.json") is None
            and _read_recovery_record(directory / "stop.json") is None
            and not _attempt_has_custody(directory, attempt))


def _previous_verification_status(pid: str, claim: dict, current_id: str) -> tuple[str, str]:
    """Under the proposal lock, prove whether another ID may be replaced."""
    prior = claim.get("verification_id")
    if (claim.get("schema") != 1 or claim.get("proposal_id") != pid
            or not isinstance(prior, str) or not re.fullmatch(r"verify-[0-9a-f]{32}", prior)):
        return "unknown", ""
    if prior == current_id:
        return "retry", prior  # same-ID recovery is checked under its run.lock
    directory = VERIFICATION_DIR / prior
    try:
        with _file_lock(directory / "run.lock", blocking=False):
            request = _read_recovery_record(directory / "request.json")
            launch = _read_recovery_record(directory / "launch.json")
            # A claim is written before Popen. Without a launch record a bootstrap
            # may still be between spawn and taking run.lock; only same-ID recovery
            # can safely replace its request and fence that bootstrap.
            if (not request or request.get("proposal_id") != pid or request.get("id") != prior
                    or not launch or launch.get("attempt") != request.get("attempt")
                    or not launch.get("supervisor_started_at")):
                return "unknown", prior
            status = _dead_attempt_status(directory, request, cross_id=True)
            if status != "retry":
                return status, prior
            # Cross-ID admission needs positive evidence. An exited supervisor
            # and missing state/custody alone do not prove non-admission.
            if _read_recovery_record(directory / "state.json") is None:
                result = _read_recovery_record(directory / "result.json")
                if not result or not _pre_state_supervisor_failure(directory, request, result):
                    return "unknown", prior
            return "retry", prior
    except BlockingIOError:
        return "running", prior


def _find_unsettled_verification(current_id: str) -> tuple[str, str]:
    """Prove prior attempts have settled before reusing the shared test UID.

    Called under the shared admission lock, before publishing a new request.
    An unsettled or unattributable attempt blocks a different verification ID,
    even if it belongs to a different proposal. Same-ID recovery is separate.
    """
    try:
        for directory in sorted(VERIFICATION_DIR.iterdir()):
            prior = directory.name
            if prior == current_id or not re.fullmatch(r"verify-[0-9a-f]{32}", prior):
                continue
            request = _read_recovery_record(directory / "request.json")
            if request is None and _dead_attempt_status(directory, None) == "retry":
                continue  # an unused directory, with no recorded admission
            if not request or request.get("id") != prior:
                return "unknown", prior
            owner = request.get("proposal_id")
            if not isinstance(owner, str) or not owner:
                return "unknown", prior
            status, _ = _previous_verification_status(owner, {
                "schema": 1, "proposal_id": owner, "verification_id": prior,
            }, current_id)
            if status != "retry":
                return status, prior
    except OSError:
        return "unknown", ""
    return "retry", ""


def _resume_test_preparation(directory: Path, request: dict, pid: str, verification_id: str) -> bool:
    """Recognize a durable, not-yet-launchable rollover under run.lock."""
    attempt, retired = request.get("attempt"), request.get("retired_attempt")
    if (request.get("preparing") is not True or request.get("id") != verification_id
            or request.get("proposal_id") != pid
            or not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value)
                       for value in (attempt, retired))
            or attempt == retired or _attempt_has_custody(directory, attempt)):
        return False
    prior = {k: v for k, v in request.items() if k not in {"preparing", "retired_attempt"}}
    prior["attempt"] = retired
    if not _matches_test_request(pid, verification_id, prior):
        return False
    for name in ("state.json", "launch.json", "result.json"):
        record = _read_recovery_record(directory / name)
        if record is not None and record.get("attempt") != retired:
            return False
    return True


def _start_test_verification(pid: str) -> dict:
    t = get(pid) or {}
    if t.get("status") not in {"building", "proposed"}:
        return t.get("tests") or _verification_receipt(pid, "", {}, "error", "нет открытого предложения")
    if type(TEST_TIMEOUT) is not int or TEST_TIMEOUT <= 0:
        return _verification_receipt(pid, "", {}, "error",
                                     "PRAXIS_PROPOSAL_TEST_TIMEOUT должен быть целым числом больше нуля")
    try:
        observed = dict(_test_tree(pid, freeze=True), test_versions=_test_versions())
        harness_commit = _deployed_harness_commit()
    except (OSError, RuntimeError, subprocess.SubprocessError) as failure:
        # Name the Git-boundary offense: it is her signal, not a silent refusal.
        detail = " ".join(str(failure).split()) or type(failure).__name__
        return _verification_receipt(pid, "", {}, "error",
                                     f"не удалось прочитать inputs предложения: {detail[:300]}")
    verification_id = _verification_id(pid, observed, harness_commit=harness_commit)
    request = observed
    try:
        directory = VERIFICATION_DIR / verification_id
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (directory / "receipt.json").is_file():
            return _read_test_verification(pid, verification_id)
        claim_path = VERIFICATION_DIR / "proposal-admission" / (hashlib.sha256(pid.encode()).hexdigest() + ".json")
        try:
            with (_file_lock(VERIFICATION_DIR / "shared-uid-admission.lock", blocking=False),
                  _file_lock(claim_path.with_suffix(".lock"), blocking=False),
                  _file_lock(directory / "run.lock", blocking=False)):
                prior_request = _read_recovery_record(directory / "request.json")
                preparing = prior_request is not None and "preparing" in prior_request
                if preparing and not _resume_test_preparation(directory, prior_request, pid, verification_id):
                    return _verification_receipt(pid, verification_id, observed, "unknown",
                                                 "состояние смены попытки проверки недоступно")
                settled_result = _read_recovery_record(directory / "result.json")
                if not preparing and _abort_result_unpublished(directory / "result.json", settled_result):
                    state = _read_recovery_record(directory / "state.json")
                    if state and state.get("status") in ("timed_out", "stopped"):
                        # Never retire a recorded abort just because the result write failed.
                        return _read_test_verification(pid, verification_id)
                if not preparing and settled_result is not None:
                    if not settled_result:
                        return _verification_receipt(pid, verification_id, prior_request or {}, "unknown",
                                                     "сохранённый результат проверки недоступен")
                    if not _pre_state_supervisor_failure(directory, prior_request or {}, settled_result):
                        # Terminal results, including timeouts, never start a new attempt.
                        return _read_test_verification(pid, verification_id)
                claim = _read_recovery_record(claim_path)
                status, prior = ("retry", "") if claim is None else _previous_verification_status(
                    pid, claim, verification_id)
                if status == "retry":
                    status, prior = _find_unsettled_verification(verification_id)
                if status != "retry":
                    receipt = _verification_receipt(pid, verification_id, observed, status,
                        "прогон не запущен: завершение предыдущей проверки под общим UID не доказано")
                    return {**receipt, "blocked_by_verification_id": prior or None, "launch_status": "not_started"}
                request = prior_request or {}
                prior_attempt = request.get("retired_attempt" if preparing else "attempt")
                if isinstance(prior_attempt, str) and re.fullmatch(r"[0-9a-f]{32}", prior_attempt):
                    abort_path = directory / prior_attempt / "custody" / "abort-intent.json"
                    stop = _read_recovery_record(directory / "stop.json")
                    ordinary_failure = (stop and stop.get("state") == "unresolved"
                        and stop.get("kind") == "ordinary-result-publication"
                        and stop.get("attempt") == prior_attempt)
                    if (_read_recovery_record(abort_path) is not None
                            or _read_recovery_record(directory / "stop-request.json") is not None
                            or (stop is not None and not ordinary_failure)):
                        return _verification_receipt(pid, verification_id, request, "unknown",
                                                     "остановка или завершение не сверены; повтор не запущен")
                status = "retry" if preparing else _dead_attempt_status(directory, prior_request)
                if status != "retry":
                    return _verification_receipt(pid, verification_id, request, status,
                        "проверка без результата; завершение прошлого запуска не доказано" if status == "unknown" else "")
                attempt = request["attempt"] if preparing else uuid.uuid4().hex
                if prior_request and not preparing:
                    # Fence the retired bootstrap atomically before removing any
                    # of its evidence. A crash leaves either the original proof
                    # or this explicit, non-launchable preparation record.
                    _write_receipt(directory / "request.json", {
                        **request, "attempt": attempt, "preparing": True,
                        "retired_attempt": request["attempt"],
                    })
                if request.get("runtime") and not _cleanup_test_runtime(
                        directory, request, retired_attempt=request.get("retired_attempt") if preparing else None):
                    return _verification_receipt(pid, verification_id, request, "unknown",
                                                 "снимок прежней попытки сохранён: уборка не подтверждена")
                evidence_link = directory / "checkout"
                try:
                    evidence_link.lstat()
                except FileNotFoundError:
                    pass
                else:
                    return _verification_receipt(pid, verification_id, request, "unknown",
                                                 "checkout сохранён: требуется сверка принадлежности снимка")
                wt = worktree_path(pid)
                (directory / attempt).mkdir(mode=0o700, exist_ok=preparing)
                with _stage_candidate_snapshot(directory, wt, observed) as staged:
                    runtime, target, child_env, child_uid, child_gid = staged
                    harness = runtime / "harness"
                    _snapshot_test_harness(harness, harness_commit)
                    harness.chmod(0o555)
                    for harness_file in harness.iterdir():
                        harness_file.chmod(0o444)
                    argv = _test_argv(runtime, child_uid, child_gid)
                    request = {"id": verification_id, "proposal_id": pid, "root": str(target),
                               "cwd": str(target), "runtime": str(runtime), "argv": argv,
                               "harness_commit": harness_commit, "command_sha256": _command_sha256(argv),
                               "command": _TEST_COMMAND, "recoverable_custody": True,
                               "child_uid": child_uid, "child_gid": child_gid,
                               "child_env": child_env, "execution_channel": True,
                               "external_runner": True,
                               "timeout": TEST_TIMEOUT, "mode": "battery-all", "env_whitelist": list(TEST_ENV_KEEP),
                               "started": _now(), "attempt": attempt, **observed}
                    # During rollover preparation stays non-launchable until
                    # every active marker belongs to the new request.
                    for name in ("state.json", "launch.json", "command.log", "stop.json",
                                 "stop-request.json", "result.json"):
                        (directory / name).unlink(missing_ok=True)
                    metadata = runtime.lstat()
                    _write_receipt(directory / attempt / "runtime-owner.json", {
                        **_runtime_owner(request), "device": metadata.st_dev, "inode": metadata.st_ino,
                    })
                    _write_receipt(directory / "request.json", request)
                    # Publish ownership and the exact request before exposing the
                    # pointer. No bootstrap for this attempt is spawned until the
                    # link exists; an interruption leaves an attributable runtime.
                    # Exclusive creation: never replace an unexpected entry.
                    evidence_link.symlink_to(target, target_is_directory=True)
                _write_receipt(claim_path, {"schema": 1, "proposal_id": pid, "verification_id": verification_id})
                try:
                    proc = _spawn_test_supervisor(harness / "forge_process.py", directory / "request.json")
                except BlockingIOError:
                    # EAGAIN from Popen is not contention on any of the three
                    # admission locks. No claim about launch without a receipt.
                    return _verification_receipt(pid, verification_id, request, 'unknown',
                        'запуск не подтверждён: нет ресурсов; сверь повторным test той же сборки')
                _write_receipt(directory / "launch.json",
                               {"supervisor_pid": proc.pid, "started": _now(), "detached": True,
                                "attempt": attempt,
                                "supervisor_started_at": process_liveness.process_started_at(proc.pid)})
        except BlockingIOError:
            saved = _read_recovery_record(directory / "request.json")
            if saved == {}:
                return _verification_receipt(pid, verification_id, observed, "unknown",
                                             "сохранённый запрос проверки недоступен")
            if saved is None:
                receipt = _verification_receipt(pid, verification_id, observed, "running",
                                                "прогон не запущен: допуск к проверке занят")
                return {**receipt, "launch_status": "not_started"}
            request = saved
        return _verification_receipt(pid, verification_id, request)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return _verification_receipt(pid, verification_id, request, "error", "не удалось подготовить проверку предложения")


def _authentic_test_execution(directory: Path, pid: str, verification_id: str,
                              request: dict, result: dict) -> dict | None:
    """Bind a terminal result to root-owned state, exact attempt and tree receipt.

    Candidate output is never authority. In particular an adjacent result.json or
    a synthetic unittest footer cannot become a cached green receipt before the
    privileged supervisor has reaped the whole candidate tree.
    """
    if (not _matches_test_request(pid, verification_id, request)
            or request.get("recoverable_custody") is not True
            or request.get("execution_channel") is not True
            or request.get("external_runner") is not True):
        return None
    attempt = request.get("attempt")
    proof = _settlement_proof(directory, pid, request)
    if (proof is None or result.get("attempt") != attempt
            or result.get("log") != str(directory / "command.log")):
        return None
    state, settled = proof
    raw_status = result.get("status")
    if not isinstance(raw_status, str) or state.get("status") != raw_status or state.get("child_running") is not False:
        return None
    report_path = directory / attempt / "custody" / "execution.json"
    execution = _read_recovery_record(report_path)
    nonce = state["custody"]["nonce"]
    code = result.get("code")
    if raw_status in {"timed_out", "stopped"} and (type(code) is not int or code != -1):
        return None
    stop_proven = settled.get("stopped") is True
    if raw_status == "stopped" and not stop_proven:
        # A supervisor may accept Stop just after poll settles an already
        # completed tree. The helper then has no stop flag of its own.
        intent = _read_recovery_record(report_path.with_name("abort-intent.json"))
        stop_proven = (intent is not None and intent.get("status") == "stopped"
                       and intent.get("attempt") == attempt and intent.get("nonce") == nonce)
    reportless_abort = raw_status == "timed_out" or (raw_status == "stopped" and stop_proven)
    write_error = settled.get("execution_record_error")
    if reportless_abort and (execution is None or (
            type(write_error) is str and write_error and _report_target_unavailable(report_path))):
        # Cleanup may proceed on a settled abort even if a recorded publication
        # failure left a non-file target. This carries no suite verdict.
        execution = {}
    elif (not execution or execution.get("nonce") != nonce
          or execution.get("exit_code") != settled.get("exit_code")):
        return None
    if raw_status in {"done", "failed"}:
        if type(code) is not int or code != settled.get("exit_code"):
            return None
    elif raw_status not in {"timed_out", "stopped", "unknown", "error"}:
        return None
    return {"state": state, "settled": settled, "execution": execution}


_TEST_RECEIPT_SCHEMA = "proposal-test-receipt.v3"


def _test_snapshot_observation(directory: Path, request: dict, authentic: dict,
                               *, publish: bool) -> dict:
    """Retain the settled attempt's input observation independently of its summary."""
    attempt = request["attempt"]
    path = directory / attempt / "custody" / "snapshot.json"
    binding = {"schema": "proposal-test-snapshot.v1", "attempt": attempt,
               "nonce": authentic["settled"]["nonce"],
               "root": authentic["state"]["command_cwd"],
               "expected_inputs_sha256": request["inputs_sha256"]}
    observation = _read_recovery_record(path)
    if observation is None and publish:
        root = Path(binding["root"])
        link = directory / "checkout"
        try:
            root_mode = root.lstat().st_mode
            link_mode = link.lstat().st_mode
            digest = None  # present entries that demonstrably do not match
            composition = None
            if (stat.S_ISDIR(root_mode) and stat.S_ISLNK(link_mode)
                    and link.resolve(strict=True) == root.resolve(strict=True)):
                digest = _input_manifest(root)
                try:
                    composition = _snapshot_composition(
                        root, request["tree_sha"], _live_repository().object_format)
                except _Discrepancy as discrepancy:
                    # The settled snapshot is not the verified tree any more:
                    # keep what is wrong, by name, with the observation.
                    composition = {"changed": " ".join(str(discrepancy).split())[:300]}
        except (OSError, RuntimeError, subprocess.SubprocessError):
            # A failed observation is not a mismatch. Retain the settled
            # snapshot and let a later poll try again before publishing.
            return {}
        observation = {**binding, "observed_inputs_sha256": digest,
                       "observed_composition": composition}
        _write_receipt(path, observation)
    if not observation or any(observation.get(k) != v for k, v in binding.items()):
        return {}
    digest = observation.get("observed_inputs_sha256")
    if ("observed_inputs_sha256" not in observation or "observed_composition" not in observation
            or (digest is not None and (type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest)))):
        return {}
    return observation


def _terminal_test_fields(result: dict, authentic: dict, snapshot_changed: bool) -> dict:
    """Shared classification for publication and cached-read validation."""
    raw_status = result["status"]
    code = result.get("code") if raw_status in {"done", "failed"} else None
    execution = authentic["execution"]
    battery = execution.get("summary")
    evidence = (_battery_evidence(battery) if code is not None and not execution.get("error") else {})
    report = battery["summary"] if evidence else {}
    complete = (bool(evidence) and evidence["discovery_errors"] == 0
                and evidence["executed_cases"] > 0
                and not evidence["stopped_early"] and not snapshot_changed)
    ok = bool(complete and raw_status == "done" and code == 0 and report["ok"])
    if ok:
        status = "passed"
    elif raw_status in {"timed_out", "unknown", "error", "stopped"}:
        status, complete = raw_status, False
    elif snapshot_changed:
        status = "stale"
    elif complete and raw_status == "failed" and code == 1 and not report["ok"]:
        status = "failed"
    else:
        status, complete = "incomplete", False
    return {"ok": ok, "status": status, "blocking": not ok, "incomplete": not complete,
            "exit": code, "stopped_early": None, **dict.fromkeys(_SUITE_COUNT_FIELDS), **evidence,
            "suite_report_source": "candidate_unittest_pytest" if evidence else None,
            "jobs": battery.get("jobs") if evidence else None,
            "battery_sha256": hashlib.sha256(json.dumps(battery, sort_keys=True,
                separators=(",", ":")).encode()).hexdigest() if evidence else None,
            "process_settlement_verified": True}


def _test_receipt_binding(request: dict, result: dict, authentic: dict) -> dict:
    return {"schema": _TEST_RECEIPT_SCHEMA, "attempt": request["attempt"],
            "settlement_nonce": authentic["settled"]["nonce"],
            "settled_exit_code": authentic["settled"]["exit_code"],
            "pinned_test_imports": list(_PINNED_TEST_IMPORTS),
            "test_versions": request["test_versions"],
            "verification_id": request["id"], "proposal_id": request["proposal_id"],
            "timeout_s": request["timeout"], "mode": str(request.get("mode") or "serial"),
            "started": request.get("started", ""), "finished": result.get("finished", ""),
            "duration_s": result.get("duration_s"), "log": result["log"],
            **{k: request.get(k, "") for k in ("commit", "tree_sha", "proposal_tree_sha", "target_ref",
                                               "target_old", "inputs_sha256", "snapshot_composition",
                                               "harness_commit", "command", "command_sha256")}}


def _read_test_verification(pid: str, verification_id: str, *, published_only: bool = False) -> dict:
    if not isinstance(verification_id, str) or not re.fullmatch(r"verify-[0-9a-f]{32}", verification_id):
        return _verification_receipt(pid, "", {}, "unknown", "нет точного ID проверки")
    directory = VERIFICATION_DIR / verification_id
    request = _read_recovery_record(directory / "request.json")
    if request == {}:
        return _verification_receipt(pid, verification_id, {}, "unknown",
                                     "запрос проверки не является читаемой канонической записью")
    request = request or {}
    cache = directory / "receipt.json"
    receipt = _read_recovery_record(cache)
    result = _read_recovery_record(directory / "result.json")
    if request and _abort_result_unpublished(directory / "result.json", result):
        proof = _settlement_proof(directory, pid, request)
        if proof is not None:
            state, _ = proof
            if state.get("status") in ("timed_out", "stopped") and state.get("child_running") is False:
                # Only a non-authorizing outcome may come from settled state alone.
                # Keep its canonical binding identical on subsequent reads.
                result = {"status": state["status"], "code": -1, "attempt": request["attempt"],
                          "finished": state.get("finished", ""), "log": str(directory / "command.log")}
    if not published_only and receipt is None and not request:
        return _verification_receipt(pid, verification_id, request)
    authentic = _authentic_test_execution(directory, pid, verification_id, request, result or {})
    cached = published_only or receipt is not None
    try:
        observation = (_test_snapshot_observation(directory, request, authentic, publish=not cached)
                       if authentic is not None else {})
    except OSError:
        observation = {}
    # The snapshot the run used must still be the whole verified tree, with the
    # same untracked inputs: another composition is another run's subject.
    changed = (observation.get("observed_inputs_sha256") != request.get("inputs_sha256")
               or observation.get("observed_composition") != request.get("snapshot_composition"))
    if cached:
        # Never repair incomplete published evidence from the ledger or receipt.
        if authentic is not None and observation:
            expected = {**_test_receipt_binding(request, result, authentic),
                        **_terminal_test_fields(result, authentic, changed),
                        "snapshot_changed_during_check": changed}
            if receipt and all(k in receipt and type(receipt[k]) is type(v) and receipt[k] == v
                   for k, v in expected.items()):
                if not published_only and result["status"] in {"done", "failed", "timed_out", "stopped", "error"}:
                    _cleanup_test_runtime(directory, request)
                return receipt
        return _verification_receipt(pid, verification_id, request, "unknown",
                                     "сохранённая проверка не связана с каноническим settlement")
    if authentic is None:
        state = _read_recovery_record(directory / "state.json") or {}
        launch = _read_recovery_record(directory / "launch.json") or {}
        live = _process_identity(state or launch, "supervisor") in {
            process_liveness.SAME, process_liveness.UNPROVEN,
        }
        return _verification_receipt(
            pid, verification_id, request, "running" if live else "unknown",
            "терминальный результат не связан с доверенным состоянием и settlement")
    if not observation:
        return _verification_receipt(pid, verification_id, request, "unknown",
                                     "наблюдение снимка не связано с завершённой попыткой")
    raw_status = result["status"]
    try:
        current = _test_tree(pid)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        current = {}
    snapshot_changed = changed
    tree_changed = current.get("tree_sha") != request.get("tree_sha")
    inputs_changed = current.get("inputs_sha256") != request.get("inputs_sha256")
    # Changes in the editable proposal do not invalidate this historical receipt:
    # it names the snapshot, not the branch today. Apply independently rechecks.
    fields = _terminal_test_fields(result, authentic, snapshot_changed)
    status, code, count, skips, incomplete = (fields[k] for k in (
        "status", "exit", "count", "skips", "incomplete"))
    if status == "passed":
        summary_text = (f"{count} тестов, {fields['whole_case_skips']} целиком пропущено "
                        f"({skips} skip-записей), exit {code} — успешно по отчёту unittest + pytest")
    elif status == "timed_out":
        summary_text = f"тесты не уложились в {request.get('timeout', TEST_TIMEOUT)}s — проверки нет"
    elif status == "incomplete" and fields["discovery_errors"]:
        summary_text = (f"обнаружение тестов неполное: ошибок {fields['discovery_errors']}; "
                        f"exit={code}, count={count}, skips={skips} — завершённого допуска нет")
    elif snapshot_changed:
        # The settled snapshot is another composition than the verified one: say what is known about it.
        seen = observation.get("observed_composition")
        verified = request.get("snapshot_composition")
        if isinstance(seen, dict) and "changed" in seen:
            summary_text = "снимок после прогона — уже не проверенное tree: " + seen["changed"]
        elif isinstance(seen, dict) and isinstance(verified, dict):
            summary_text = (f"состав снимка после прогона другой: записей tree {seen.get('tree_entries')} "
                            f"(было {verified.get('tree_entries')}), "
                            f"незатрекнутых входов {seen.get('input_extras')} "
                            f"(было {verified.get('input_extras')})")
        else:
            summary_text = f"состав снимка после прогона не сверён с проверенным: status={status}, exit={code}"
    else:
        summary_text = (f"status={status}, exit={code}, count={count}, skips={skips}, "
                        f"incomplete={incomplete}")
    receipt = {**_test_receipt_binding(request, result, authentic), **fields,
               "head_commit": str(current.get("commit") or ""),
               "observed_tree_sha": str(current.get("tree_sha") or ""),
               "tree_changed_during_check": tree_changed,
               "inputs_changed_during_check": inputs_changed,
               "snapshot_changed_during_check": snapshot_changed,
               "summary": summary_text}
    _write_receipt(directory / "receipt.json", receipt)
    # Keep requests, receipts and private logs, not an extra long-lived copy of
    # ignored data. Authentic settlement is required before removing the runtime.
    if raw_status in {"done", "failed", "timed_out", "stopped", "error"}:
        _cleanup_test_runtime(directory, request)
    return receipt


def _submitted_tests(pid: str) -> dict:
    """Submission is an observer. Only an explicit test request can start work."""
    observed = _test_tree(pid)
    identity = _verification_id(pid, observed)
    directory = VERIFICATION_DIR / identity
    if _read_recovery_record(directory / "request.json") is None:
        return _verification_receipt(pid, identity, observed, "not_run",
            f'Нет прогона для этой сборки. Запусти proposal(action="test", id="{pid}") '
            'или явно укажи skip_tests. Submit не запускает тесты.')
    return _read_test_verification(pid, identity)


def _skip_or_verdict(proposal: dict, skip: dict) -> dict:
    """An explicit skip waives a run, not a verdict already earned by this build."""
    pid = proposal["id"]
    identity = skip.get("verification_id")
    if not isinstance(identity, str) or not re.fullmatch(r"verify-[0-9a-f]{32}", identity):
        return _verification_receipt(pid, "", {}, "unknown", "нет точного ID проверки")
    directory = VERIFICATION_DIR / identity
    known_red = any(row and row.get("verification_id") == identity and test_status(row) == "failed"
                    for row in (proposal.get("tests"), proposal.get("test_observation")))
    cached = _read_recovery_record(directory / "receipt.json")
    if cached is None and _read_recovery_record(directory / "request.json") is None and not known_red:
        return skip
    # A supervisor may have finished without anyone polling test yet. Resolve
    # that result too; never start a run, or trust the ledger as a verdict.
    receipt = _read_test_verification(pid, identity, published_only=cached is not None)
    if test_status(receipt) in {"passed", "failed"}:
        return receipt
    if known_red or (cached is not None and test_status(receipt) == "unknown"):
        return _verification_receipt(pid, identity, skip, "unknown",
                                     "не удалось подтвердить сохранённый результат проверки")
    return skip


def _application_tests(proposal: dict) -> dict:
    recorded = proposal.get("tests") or {}
    if proposal.get("skip_tests") is True and test_status(recorded) == "skipped":
        return _skip_or_verdict(proposal, recorded)
    return _read_test_verification(proposal["id"], proposal.get("verification_id"), published_only=True)


@_serialized
def run_tests(pid: str) -> dict:
    """Explicitly start/poll one sharded battery. Never called by submit/apply."""
    receipt = _start_test_verification(pid)
    t = get(pid) or {}
    if t.get("status") == "building":
        _update(pid, tests=receipt, verification_id=receipt.get("verification_id"), test_observation=None)
    elif t.get("status") == "proposed" and not t.get("merge_intent"):
        # A poll may concern another draft. It cannot retarget an outstanding apply.
        _update(pid, test_observation=receipt)
    return receipt


# PASS 16.4: «код она ревьюит сама» — submit требует ЕЁ вердикт по диффу.
# Не LLM-ревью и не цензор: ритуал чтения собственного диффа перед отправкой.
REVIEW_MIN_CHARS = 40                 # короче — отписка, не ревью
SAME_DIFF_REJECT_CAP = 3              # байт-в-байт дифф, отклонённый столько раз → «измени подход»


def _review_problem(review: str, title: str, why: str) -> str:
    """'' если ревью живое; иначе — короткая причина отказа (пустое/отписочное)."""
    r = (review or "").strip()
    if not r:
        return "пустое"
    if len(r) < REVIEW_MIN_CHARS:
        return f"слишком короткое ({len(r)} симв. — это отписка, не вердикт)"
    if r.lower() in {(title or "").strip().lower(), (why or "").strip().lower()}:
        return "просто повторяет title/why"
    return ""


def _fingerprint(diff: str) -> str:
    return hashlib.sha256(diff.encode("utf-8", "replace")).hexdigest()[:16]


def _reviewer_verdict(text: str) -> str | None:
    """Parse display text for contradictions; this is never submit authority.

    Only explicit APPROVED/BLOCKED markers are recognized. The Forge receipt,
    not this text, must supply the actual CLEAR verdict and exact tree binding.
    """
    t = str(text or "")
    m = re.search(r"(?:verdict|вердикт)\s*[:=]\s*\**\s*(approved?|unblocked|clear|blocked|block)\b",
                  t, re.IGNORECASE)
    if m:
        tok = m.group(1).lower()
        return "blocked" if tok.startswith("block") else "approved"
    up = t.upper()
    if "**BLOCKED**" in up or up.lstrip().startswith("BLOCKED"):
        return "blocked"
    if "**APPROVE" in up or up.lstrip().startswith("APPROVE"):
        return "approved"
    return None


def _reviewable_tree_path(path: bytes, excluded: set[str]) -> bool:
    parts = os.fsdecode(path).split("/")
    name = parts[-1]
    return (not any(part in excluded for part in parts)
            and not name.startswith(".env")
            and not name.lower().endswith((".key", ".pem", ".session")))


def _assert_review_tree(stage: _ProposalStage, subject: dict, record: dict) -> None:
    """Ordinary snapshots remain readable evidence, never authority for a new merge."""
    import forge
    import forge_review_diff
    if subject.get("scope") != forge_review_diff.SCOPE:
        raise RuntimeError("нужен новый proposal diff интеграции, не снимок файлов")
    task_id = record["task_id"]
    task = forge.get(task_id) or {}
    if (subject.get("task_id") != task_id or subject.get("id") != record["id"]
            or task.get("id") != task_id or task.get("isolation") != "proposal-worktree"
            or task.get("proposal_id") != subject["proposal"]["proposal_id"]
            or not forge._owns_proposal(task) or record["sources"]["candidate"] != task["root"]):
        raise RuntimeError("ревью не принадлежит задаче этого предложения")
    # Rebuild both images, modes, patch and dependency snapshot against the
    # current target. project() also checks this proposal's actual worktree.
    forge_review_diff.assert_matches(stage, subject)


def reviewer_gate(reviewer: str, review_task_id: str = "", review_id: str = "",
                  stage: _ProposalStage | None = None) -> dict:
    """Require independent CLEAR for the integration, retaining the draft tree binding."""
    r = str(reviewer or "").strip()
    if re.match(r"^skip(?:\b|:)", r, re.IGNORECASE):
        return {"status": "missing", "note": "пропуск не заменяет независимое ревью"}
    if not review_task_id or not review_id:
        return {"status": "missing", "note": "не передана квитанция Forge-ревью (review_task_id + review_id)"}
    if stage is None:
        return {"status": "missing", "note": "квитанция ревью не привязана к точному proposal tree"}
    try:
        import forge_review
        state = forge_review.status(review_task_id, review_id)
        directory, record = forge_review._record(review_task_id, review_id)
        independent = record.get("review_task_id")
        if (record.get("kind") != "review" or not isinstance(independent, str)
                or not independent or independent == review_task_id):
            return {"status": "blocked", "note": "квитанция не принадлежит отдельной reviewer-задаче"}
        critics = state.get("critics")
        complete = (isinstance(critics, list) and bool(critics) and all(
            isinstance(critic, dict) and critic.get("execution") == "done"
            and critic.get("verdict") == "clear"
            and isinstance(critic.get("result_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", critic["result_sha256"])
            for critic in critics))
        if (state.get("verdict") != "clear" or not complete
                or state.get("subject_sha256") != record["subject_sha256"]
                or state.get("review_task_id") != independent or state.get("units") != record.get("units")
                or state.get("current_eligibility") != "current" or state.get("stale_sources")):
            return {"status": "blocked", "note": "Forge-ревью не является завершённым актуальным CLEAR"}
        if _reviewer_verdict(r) == "blocked":
            return {"status": "blocked", "note": "текст ревью содержит BLOCKED; нужен новый CLEAR"}
        subject = forge_review.validate_snapshot(directory, record["subject_sha256"])
        _assert_review_tree(stage, subject, record)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError,
            subprocess.SubprocessError) as failure:
        note = " ".join(str(failure).split())[:240]
        return {"status": "stale", "note": "квитанция ревью не подтверждает точное tree: " + note}
    return {"status": "ok", "verdict": "approved",
            "note": r or f"Forge {review_id}: VERDICT: CLEAR",
            "review_task_id": review_task_id, "review_id": review_id,
            "reviewer_tree": stage.observed["proposal_tree_sha"],
            "reviewer_subject_sha256": record["subject_sha256"]}


def _submitted_review(proposal: dict, stage: _ProposalStage) -> dict | None:
    """A new apply decision must use the exact review accepted by submit."""
    review = reviewer_gate(proposal.get("reviewer_raw") or "", proposal.get("review_task_id") or "",
                           proposal.get("review_id") or "", stage=stage)
    tree = stage.observed["proposal_tree_sha"]
    if (review["status"] != "ok" or review.get("reviewer_tree") != tree
            or proposal.get("reviewer_tree") not in {None, "", tree}
            or (review.get("reviewer_subject_sha256") or "") != (proposal.get("reviewer_subject_sha256") or "")):
        return None
    return review


def _submit_record(proposal, operation, state, message):
    import forge_finish
    facts = dict(proposal_id=proposal["id"], proposal_status=proposal["status"], message=message)
    if proposal.get("submit_operation") == operation or state in {"merged", "already_merged"}:
        tests = proposal.get("tests") or {}
        # This operation cleared the prior observation on submission. A later
        # apply check may have resolved a skip before refusing the merge.
        observed = proposal.get("test_observation") or {}
        if (state == "blocked" and observed.get("verification_id")
                and observed["verification_id"] == proposal.get("verification_id")):
            tests = observed
        facts.update(reviewed_commit=proposal.get("reviewed_commit"),
                     target_ref=proposal.get("target_ref"), target_old=proposal.get("target_old"),
                     tree_sha=tests.get("tree_sha"), review_id=proposal.get("review_id"),
                     review_task_id=proposal.get("review_task_id"), test_status=test_status(tests),
                     skip_tests=proposal.get("skip_tests") is True,
                     verification_id=proposal.get("verification_id"))
    if state in {"merged", "already_merged"}:
        facts["merge_sha"] = proposal.get("merge_commit")
    return forge_finish.seal(operation, state, **facts)


def submission_receipt(pid, operation):
    """Lookup only. A later manual apply is not evidence that an earlier call merged."""
    import forge_finish
    proposal = get(pid) or {}
    row = forge_finish.lookup(proposal, "submit_operations", operation)
    if row and row.get("proposal_id") != pid:
        raise ValueError("proposal receipt belongs to a different subject")
    return row


def recover_submission(pid, operation, *, finish_branch=None):
    """Only a locked, pending Forge finish supplies its owning proposal branch."""
    import forge_finish
    row = submission_receipt(pid, operation)
    if (row and row['state'] in {'pending', 'unknown'}) or (row is None and finish_branch):
        try:
            row = _settle_submitted_merge(pid, operation, finish_branch)
        except BlockingIOError:
            return None  # The submitter (or its Git child) still owns publication.
    if row and forge_finish.proof(row):
        return row
    return None


@_serialized(blocking=False)
def _settle_submitted_merge(pid, operation, finish_branch=None):
    import forge_finish
    # Re-read the exact receipt and intent together: a concurrent merge may
    # have atomically replaced pending with merged and cleared its intent.
    current = get(pid) or {}
    row = forge_finish.lookup(current, 'submit_operations', operation)
    if row and row.get('proposal_id') != pid:
        raise ValueError('proposal receipt belongs to a different subject')
    if row and row['state'] not in {'pending', 'unknown'}:
        return row
    intent = current.get('merge_intent')
    if row and isinstance(intent, dict) and intent.get('submit_operation') == operation:
        _recover_merge(current, observe_only=True)
        return submission_receipt(pid, operation)
    # Updating the target ref/checkout requires a durable merge_intent; only
    # the atomic merged decision clears it. Objects and the proposal branch
    # may already have changed. Don't infer draft, test or review outcomes.
    if (not finish_branch or current.get('branch') != finish_branch
            or current.get('status') not in {'building', 'proposed'}
            or intent is not None or current.get('merge_commit')
            or (row is not None and row['state'] != 'pending')):
        return None
    bound = current.get('submit_operation')
    if bound is not None:
        if not isinstance(bound, dict) or not bound.get('operation_id'):
            return None
        if bound['operation_id'] == operation['operation_id'] and (bound != operation or row is None):
            return None  # a bound submission cannot predate its own pending receipt
    blocked = forge_finish.seal(
        operation, 'blocked', proposal_id=pid, proposal_status=current['status'],
        target_publication_started=False, draft_outcome='unknown',
        message='Finish прерван до публикации в целевую ветку. Черновик мог измениться; проверь его перед новой подачей.')
    # Fence this identity in the ledger first. A crash before Forge saves the
    # corresponding blocked receipt then reduces to ordinary terminal recovery.
    operations = {**current.get('submit_operations', {}), operation['operation_id']: blocked}
    saved = _update(pid, submit_operations=operations)
    return blocked if saved else None


@contextmanager
def _coordinator_guard(pid, task_id, outer_operation):
    """Direct decisions must respect the same writer and Stop fences as finish.

    finish already holds the Forge transaction, and auto-apply runs inside its
    caller's transaction. Never wait indefinitely for it while holding the
    proposal ledger: concurrent finish takes those locks in the other order.
    Missing review IDs are rejected by reviewer_gate before any integration.
    """
    if outer_operation is not None or not re.fullmatch(r'code-[0-9a-f]{8}', task_id or ''):
        yield ''
        return
    import forge
    taken = False
    try:
        with forge._mutation_lock(task_id, timeout=.1, create_task_dir=False) as beat:
            taken = True
            task = forge.get(task_id) or {}
            if task.get('proposal_id') != pid or not forge._owns_proposal(task):
                yield 'нужен CLEAR на исходной задаче этого предложения'
                return
            beat(forge._submit_lease())
            reason = forge._finish_blocker(task_id)
            if not reason:
                # The local unit fence, not the rest of finish (diff, remote RPCs, lessons).
                unfinished = forge._unfinished_units(task_id)
                if unfinished:
                    kind, unit = unfinished[0]
                    reason = f"незавершённая работа Forge: {kind}/{unit['id']} ({unit['status']})"
            yield reason
    except (TimeoutError, FileNotFoundError):
        if taken:
            raise
        yield 'задача Forge занята или недоступна, повтори после сверки'


@_serialized
def submit(pid: str, title: str, why: str = "", review: str = "", checked: str = "",
           override_reason: str = "", reviewer: str = "", review_task_id: str = "",
           review_id: str = "", skip_tests: bool = False, *, _execution=None, _operation=None) -> str:
    """A new tool call may poll/advance a proposal. A replay only reads its own result."""
    import forge_finish
    operation = _operation or forge_finish.identity("proposal", _execution)
    key = operation["operation_id"]
    proposal = get(pid)
    if not proposal:
        return forge_finish.Reply(f"Не вижу предложения {pid} — начни с proposal(action=start).",
                                  forge_finish.seal(operation, "blocked", proposal_id=pid))
    prior = submission_receipt(pid, operation)
    if prior:
        prior = recover_submission(pid, operation) or prior
        return forge_finish.Reply(prior["message"], prior)
    pending = _submit_record(proposal, operation, "pending", "Submit outcome unknown; inspect the proposal ledger.")
    _update(pid, submit_operations={**proposal.get("submit_operations", {}), key: pending})
    with _coordinator_guard(pid, review_task_id, _operation) as blocker:
        if blocker:
            state, message = 'blocked', 'Не отправляю: ' + blocker
        else:
            state, message = _submit_once(pid, title, why, review, checked, override_reason, reviewer,
                                          review_task_id, review_id, skip_tests, operation=operation)
    proposal = get(pid)
    # The merge receipt is already committed with the merge SHA, before restart.
    if state in {"merged", "running"}:
        receipt = submission_receipt(pid, operation)
        if receipt["state"] != state:
            raise RuntimeError("no matching durable submission receipt")
    else:
        receipt = _submit_record(proposal, operation, state, message)
        _update(pid, submit_operations={**proposal["submit_operations"], key: receipt})
    return forge_finish.Reply(message, receipt)


def _submit_once(pid: str, title: str, why: str = "", review: str = "", checked: str = "",
           override_reason: str = "", reviewer: str = "", review_task_id: str = "",
           review_id: str = "", skip_tests: bool = False, *, operation) -> tuple[str, str]:
    """Commit, verify, classify and enact Praxis's reviewed decision.

    review is her own verdict on the diff. Integration also requires a current
    independent Forge CLEAR receipt bound to the exact proposal tree. skip_tests
    omits only the full test run; it never bypasses review or tree validation.
    """
    t = get(pid)
    if not t:
        return "blocked", f"Не вижу предложения {pid} — начни с proposal(action=start)."
    if type(skip_tests) is not bool:
        return "blocked", "Не отправляю: skip_tests должен быть boolean."
    settled = _recover_merge(t)
    if settled and not settled["ok"]:
        return "unknown", "Не отправляю: " + settled["msg"]
    if settled or t["status"] not in ("building", "proposed"):
        state = "already_merged" if settled or t["status"] == "merged" else "rejected" if t["status"] == "rejected" else "blocked"
        return state, f"Предложение {pid} уже {'merged' if settled else t['status']} — оно закрыто."
    wt = worktree_path(pid)
    if not wt.exists():
        return "blocked", f"Рабочая копия предложения {pid} пропала — начни заново."
    problem = _review_problem(review, title, why)
    if problem:
        _deny("proposal_review", "submit", f"{pid}: ревью {problem}")
        return "blocked", (f"Не отправляю: ревью {problem}. Прочитай свой дифф глазами — "
                f"proposal(action=\"diff\", id=\"{pid}\") — и передай review=: что меняется, чем рискует, "
                "почему это правильно. Твой код ревьюишь ты сама, никто за тебя.")
    try:
        destination = _integration_head(t["branch"])
    except RuntimeError as failure:
        return "blocked", f"Не отправляю: {failure}"
    if destination is None:
        return "blocked", "Не отправляю: HEAD не указывает на пригодную целевую ветку."
    target_ref, target_old = destination
    branch_ref = f"refs/heads/{t['branch']}"
    try:
        # The proposal is staged and committed in a controlled repository. Only
        # a verified commit crosses into the live repository, objects before ref.
        with _proposal_stage(pid) as stage:
            if (stage.observed["target_ref"], stage.observed["target_old"]) != destination:
                return "blocked", ("Не отправляю: целевая ветка изменилась во время чтения предложения — "
                        "повтори submit.")
            revspec = f"{target_old}..{stage.observed['tree_sha']}"
            names = stage.diff("--name-only", revspec)
            if names.returncode:
                return "blocked", "Не отправляю: не удалось прочитать предмет ревью."
            files = [l for l in names.stdout.splitlines() if l]
            if not files:
                return "blocked", ("В предложении нет изменений — нечего отправлять. Правь файлы в его копии "
                        "или закрой его (reject).")
            # Review authority is the frozen Forge receipt, not caller-supplied prose.
            rg = reviewer_gate(reviewer, review_task_id, review_id, stage=stage)
            if rg["status"] != "ok":
                _deny("proposal_reviewer", "submit", f"{pid}: независимое ревью {rg['note']}")
                return "blocked", ("Не отправляю: независимое ревью " + rg["note"] + ". Нужен завершённый "
                        "актуальный CLEAR по полному diff интеграции в задаче этого предложения: "
                        "coding_review(action=prepare), затем start; review_task_id — ID задачи предложения, "
                        "review_id — ID её ревью. "
                        "override_reason и skip_tests не заменяют эту квитанцию.")
            reviewed_commit, pack = stage.publishable(
                f"proposal {pid}: {title.strip() or 'без названия'}")
            if pack:
                if _integration_git("unpack-objects", "-q", data=pack).returncode:
                    return "blocked", "Не отправляю: не удалось перенести объекты предложения в репозиторий."
                published = _integration_git(
                    "update-ref", "-m", f"proposal {pid}: submit", branch_ref, reviewed_commit,
                    stage.observed["commit"])
                if published.returncode:
                    return "blocked", "Не отправляю: ветка предложения изменилась — повтори submit."
                try:
                    stage.sync_index(stage.observed["proposal_tree_sha"])
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    log.warning("proposal %s: индекс worktree не синхронизирован", pid, exc_info=True)
            tip = _git("rev-parse", "--verify", branch_ref)
            if tip.returncode or tip.stdout.strip() != reviewed_commit:
                return "blocked", "Не отправляю: HEAD рабочей копии не совпадает с веткой предложения."
            # 16.4: кап идентичных диффов — анти-жвачка, не цензура. Изменившийся дифф = новый отпечаток.
            reviewed = stage.diff("--binary", revspec)
            if reviewed.returncode:
                return "blocked", "Не отправляю: не удалось прочитать полный предмет ревью."
            fp = _fingerprint(reviewed.stdout)
            stat = stage.diff("--stat", revspec)
            if stat.returncode:
                return "blocked", "Не отправляю: не удалось прочитать предмет ревью."
            lines = stat.stdout.strip().splitlines()
    except RuntimeError as failure:
        return "blocked", f"Не отправляю: {failure}"
    override_reason = str(override_reason or "").strip()
    same_rejected = [x for x in _load()
                     if x.get("id") != pid and x.get("status") == "rejected"
                     and x.get("fingerprint") == fp]
    if len(same_rejected) >= SAME_DIFF_REJECT_CAP and not override_reason:
        _update(pid, fingerprint=fp)
        _deny("proposal_review", "submit", f"{pid}: кап идентичных диффов ×{len(same_rejected)}")
        return "blocked", (f"Стоп: байт-в-байт такой же дифф уже отклонялся {len(same_rejected)} раза. "
                "Повторная подача того же — жвачка. Измени подход (другой дифф обнуляет счёт) "
                "или передай осознанный override_reason, почему именно этот вариант всё же нужен.")
    diffstat = lines[-1].strip() if lines else ""
    # Keep the new title even across a crash, but never pair it with the
    # previous verdict. The last submitted evidence stays bound to its apply.
    _update(pid, title=title.strip(), why=(why or t.get("why") or "").strip(),
            files=files, diffstat=diffstat, reason="",
            test_observation={"status": "unknown", "tree_sha": stage.observed["tree_sha"],
                              "summary": "результат ещё не сверён"})
    if skip_tests:
        observed = {**stage.observed, "commit": reviewed_commit}
        skip = {"ok": True, "status": "skipped", "proposal_id": pid,
                "verification_id": _verification_id(pid, observed), **observed,
                "incomplete": False, "exit": None, "blocking": False,
                "summary": "полный тест-гейт явно пропущен; CLEAR-ревью обязательно"}
        tests = _skip_or_verdict(t, skip)
        if test_status(tests) == "unknown":
            _update(pid, test_observation=tests)
            return "blocked", tests["summary"]
    else:
        try:
            tests = _submitted_tests(pid)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return "blocked", f"Не смогла сверить прогон: {exc}"
        if test_status(tests) == "not_run":
            _update(pid, test_observation=tests)
            return "blocked", tests["summary"]
    if tests.get("verification_id") and tests.get("commit") != reviewed_commit:
        return "blocked", "Не отправляю: проверка не для текущего reviewed_commit; повтори submit."
    zone = zone_for(files)
    # Review provenance stays beside her own review and the test/skip receipt.
    reviewer_note = (f"[{rg['status']}] {rg.get('verdict') or '—'}: {rg['note']}"[:400])
    fields = dict(title=title.strip(), why=(why or t.get("why") or "").strip(),
            review=review.strip(), checked=(checked or "").strip(), fingerprint=fp,
            override_reason=override_reason,
            files=files, diffstat=diffstat, tests=tests, test_observation=None, zone=zone,
            reviewed_commit=reviewed_commit, verification_id=tests.get("verification_id"),
            target_ref=target_ref, target_old=target_old,
            reviewer=reviewer_note, reviewer_raw=reviewer,
            review_task_id=rg.get("review_task_id") or review_task_id,
            review_id=rg.get("review_id") or review_id,
            reviewer_tree=rg.get("reviewer_tree") or stage.observed["proposal_tree_sha"],
            reviewer_subject_sha256=rg.get("reviewer_subject_sha256") or "",
            skip_tests=skip_tests, submit_operation=operation,
            status="proposed", notified=False)
    if test_status(tests) == 'running':
        # Committing the report of acceptance cannot wait for journal/voice I/O.
        running = json.dumps({"ok": True, "status": "running", "running": True,
                              "proposal_id": pid, "proposal_status": "proposed",
                              "verification_id": tests.get("verification_id", ""),
                              "tree_sha": tests.get("tree_sha", ""),
                              "commit": tests.get("commit", ""),
                              "message": "Опрос: proposal(action=test, id=...) не мержит; "
                                         "для применения повтори submit с этим id после проверки."},
                             ensure_ascii=False)
        submitted = _submit_record({**t, **fields}, operation, 'running', running)
        fields['submit_operations'] = {**t['submit_operations'], operation['operation_id']: submitted}
    _update(pid, **fields)
    _journal(f"моё ревью «{title.strip() or pid}» ({pid}): {review.strip()[:300]}"
             + (f" | проверено: {checked.strip()[:120]}" if (checked or "").strip() else ""))
    log.info("proposal %s submitted: zone=%s tests_status=%s files=%d",
             pid, zone, test_status(tests), len(files))

    if test_status(tests) == "running":
        # The voice boundary gets a durable reference immediately. A retry for the
        # same commit/tree/inputs never starts a second full test process.
        return "running", running

    if test_status(tests) == "timed_out":
        # 24.09: таймаут — не «пропущено», а «не проверено». Предложение остаётся
        # proposed; повторный submit читает тот же durable receipt и не запускает дубль.
        _journal(f"«{title.strip() or pid}» ({pid}): гейт не уложился в {TEST_TIMEOUT} с — "
                 "мёрж отложен; результат и срок сохранены в durable verification.")
        return "blocked", (f"Предложение {pid} «{title.strip()}» НЕ смёржено: тесты не уложились в "
                f"{TEST_TIMEOUT} с, проверки нет. verification_id={tests.get('verification_id', '')}. "
                "Таймаут нельзя обойти через override_reason. Повторный submit вернёт существующий "
                "результат и не запустит второй одинаковый gate.")

    if should_automerge(zone):
        # 26.09 immunity contract (по слову Егора): красные тесты — блок, не предупреждение.
        # Sovereign contract сохраняется: моё завершённое review — решение о мёрже, но
        # решение не может игнорировать красный гейт. ``override_reason`` — осознанный
        # именованный обход блока (provenance), а не молчаливая выдача красного в master.
        state0 = test_status(tests)
        if state0 == "failed" and not override_reason:
            _update(pid, status="proposed", reason="блок иммунитета: красные тесты без override_reason")
            _journal(f"[иммунитет] мёрж «{title.strip() or pid}» ({pid}) заблокирован: "
                     "тесты красные, override_reason не дан. Стоит в proposed — "
                     "исправь тесты или дай осознанный override_reason.")
            return "blocked", (f"Предложение {pid} «{title.strip()}» НЕ смёржено (зона {zone}): "
                    f"гейт красный ({state0}). Иммунитет по слову Егора от 26.09: "
                    "красные тесты блокируют автомёрж. Исправь тесты/код или передай "
                    "override_reason с объяснением, почему красное в этом диффе не относится к нему.")
        res = apply(pid, by="auto", override_reason=override_reason, _operation=operation)
        how = f"self-authority, зона {zone}"
        if res["ok"] is True:
            state = submission_receipt(pid, operation)["test_status"]
            if state == "passed":
                proof = "успешно по отчёту unittest + pytest, независимое Forge CLEAR"
            elif state == "skipped":
                proof = "полный тест-гейт явно пропущен, независимое Forge CLEAR проверено"
            elif override_reason:
                proof = f"красные тесты; объяснение: {override_reason}"
            else:
                proof = "тесты красные; Егору уйдёт предупреждение постфактум"
            return "merged", (f"Предложение {pid} «{title.strip()}» ({how}), {proof} — смёржила сама. "
                    f"{res['msg']}")
        state = "unknown" if (get(pid) or {}).get("merge_intent") else "blocked"
        return state, f"Предложение {pid} ({how}), но технически не смёржилось: {res['msg']}."
    return "blocked", (f"Предложение {pid} «{title.strip()}» не получило известную risk-зону {zone!r}; "
            "это неисправность классификатора, а не запрос Егору на мёрж.")


@_serialized
def diff_text(pid: str, cap: int | None = 12000) -> str:
    """Полный дифф предложения против основной ветки (для карточки/плитки/её глаз).

    PASS 16.4: пока worktree жив, видны и ещё НЕ закоммиченные правки (add -A + дифф
    от целевой версии к ожидаемому результату слияния) — она читает дифф ДО submit, ревью пишется по нему."""
    t = get(pid)
    if not t:
        return ""
    main = _main_branch()
    wt = worktree_path(pid)
    if wt.exists():
        # Staged literally outside the worktree: uncommitted edits are visible
        # as they are on disk, and no filter or external diff rewrites them.
        try:
            with _proposal_stage(pid) as stage:
                result = stage.diff(stage.observed["target_old"], stage.observed["tree_sha"])
                if cap is None and result.returncode:
                    raise RuntimeError("не удалось прочитать полный дифф предложения")
        except (OSError, RuntimeError, subprocess.SubprocessError):
            if cap is None:
                raise
            return ""  # the card keeps its silent limit; the reviewer path never does
    else:
        result = _git("diff", "--no-ext-diff", "--no-textconv", f"{main}...{t['branch']}")
        if cap is None and result.returncode:
            raise RuntimeError("не удалось прочитать полный дифф предложения")
    out = result.stdout
    # Карточка ограничена; внутренний рецензент получает весь предмет (cap=None).
    return out if cap is None else out[:cap] + ("\n… (обрезано)" if len(out) > cap else "")


def live_effect(branch: str, main: str | None = None) -> tuple[str, str]:
    """Что мёрж этой ветки сделает с ЖИВЫМ деревом СЕГОДНЯ. Только чтение.

    Реконсайлер спрашивал `git diff main...branch` — трёхточечный дифф от точки
    ответвления, то есть «что ветка изменила относительно СВОЕГО ПРОШЛОГО». Точка
    ответвления заморожена навсегда, поэтому такой дифф непуст ВСЕГДА, сколько бы
    живое дерево ни ушло вперёд. А вопрос, который он на самом деле задавал, записан
    в его же строке причины: «изменение уже в живом дереве». Разные вопросы.

    Цена ошибки была не теоретическая: на 01.08 все 35 building-предложений показывали
    «ждёт, 1 file changed» при том, что 8 из них не изменили бы ничего, 27 конфликтуют,
    и ни одно не принесло бы нового кода — она писала их против кода двухнедельной
    давности, а потом сама же поправила те же места живыми правками.

    ('noop', …) — дерево не изменится; ('conflict', …) — мёрж не пройдёт;
    ('real', stat) — честный diffstat против живого дерева;
    ('unknown', '') — git не ответил: молчим, а не врём.
    """
    # Predicted in a controlled repository over the live objects: no live merge
    # or diff setting can turn a real proposal into an empty one.
    try:
        main = main or _main_branch()
        live = _live_repository()
        tips = [_live_bytes("rev-parse", "--verify", f"{name}^{{commit}}").decode("ascii").strip()
                for name in (main, branch)]
        with _effect_repository(live) as repo:
            probe = subprocess.run(
                _proposal_git_argv(repo, "merge-tree", "--write-tree", "--name-only", *tips),
                env=_proposal_git_env(), capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=GIT_TIMEOUT)
            lines = (probe.stdout or "").split("\n")
            tree = lines[0].strip() if lines else ""
            if probe.returncode == 1:
                hit = len([x for x in lines[1:] if x.strip()])
                return "conflict", f"против живого дерева: конфликт в {hit} файл(ах)"
            if probe.returncode != 0 or not re.fullmatch(_OID, tree):
                return "unknown", ""
            root = _snapshot_git(repo, "rev-parse", "--verify", f"{tips[0]}^{{tree}}").decode(
                "ascii").strip()
            if tree == root:
                return "noop", "против живого дерева: пусто — мёрж ничего не изменит"
            stat = subprocess.run(
                _proposal_git_argv(repo, "diff", "--no-ext-diff", "--no-textconv", "--stat",
                                   root, tree),
                env=_proposal_git_env(), capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=GIT_TIMEOUT)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return "unknown", ""
    rows = stat.stdout.strip().splitlines()
    return "real", (rows[-1].strip() if stat.returncode == 0 and rows else "")


def _worktree_state(pid: str) -> str:
    """Observe the proposal directory without treating failed reads as absence."""
    wt = worktree_path(pid)
    try:
        if not stat.S_ISDIR(wt.lstat().st_mode):
            return "unknown"
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unknown"
    # Through the verified admin directory, never discovered from the editable
    # worktree: a replaced .git pointer makes the state unknown, not clean.
    try:
        link = _proposal_linkage(pid)
        probe = _worktree_git(link, "status", "--porcelain", "--untracked-files=all")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return "unknown"
    if probe.returncode != 0 or not isinstance(probe.stdout, str):
        return "unknown"
    return "dirty" if probe.stdout else "clean"


def worktree_has_work(pid: str) -> bool:
    """Protect dirty trees and trees whose clean/absent state is not proven.

    ⚠ 13.08.2026, стоило ей целой задачи. `_cleanup` сносил дерево через `--force`, то
    есть «удали, даже если там правки». А правки там были: forge-воркер 36 итераций
    писал в этот worktree починку адресной отправки медиа и ещё не коммитил. Через
    минуту уборщик прошёл мимо, увидел ветку на HEAD, решил «пустая оболочка» и снёс
    дерево вместе с патчем. Задача закрылась как `abandoned` — «корень задачи пропал»,
    — а ей это досталось в виде «гномы не вернулись», и она записала это себе в ложь.

    Некоммитнутое — это работа. Уборщик не имеет права её оценивать.
    """
    return _worktree_state(pid) not in {"clean", "absent"}


def _cleanup(pid: str, drop_branch: bool, *, spare_live_work: bool = False) -> bool:
    """Убрать оболочку. -> False, если автоматическая уборка не подтверждена.

    `spare_live_work` включает АВТОМАТИЧЕСКИЙ уборщик и только он. `apply` и `reject` —
    это её решение или решение Егора по конкретному предложению, названное вслух; там
    уборка санкционирована, и подменять её догадкой о содержимом дерева нельзя.
    Разница ровно в том, кто распорядился: человек или расписание.
    """
    wt = worktree_path(pid)
    try:
        if spare_live_work:
            state = _worktree_state(pid)
            if state not in {"clean", "absent"}:
                log.warning("selfdev: оболочку %s не трогаю — worktree %s", pid, state)
                return False
            if state == "clean":
                # Let Git refuse removal if work appeared after the status sample.
                removed = _git("worktree", "remove", str(wt))
                if removed.returncode != 0:
                    return False
        else:
            try:
                wt.lstat()
            except FileNotFoundError:
                pass  # explicitly observed absence needs no forced removal
            else:
                # Git would read that worktree's registration: it must be the expected one.
                try:
                    _proposal_linkage(pid)
                except (OSError, RuntimeError, ValueError):
                    log.warning("selfdev: worktree %s не трогаю — привязка не подтверждена", pid)
                    return False
                removed = _git("worktree", "remove", "--force", str(wt))
                if removed.returncode != 0:
                    return False
        # Reconcile owns only this proposal, not stale registrations across the repo.
        if not spare_live_work:
            _git("worktree", "prune")
        if drop_branch:
            branch = f"refs/heads/proposal/{pid}"
            deleted = _git("branch", "-D", f"proposal/{pid}")
            if deleted.returncode != 0:
                # A failed delete is success only when a separate read proves
                # that this exact branch is absent; other Git failures stay unknown.
                absent = _git("rev-parse", "--verify", "-q", branch)
                if absent.returncode != 1:
                    return False
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def _proposals_at_work() -> frozenset[str]:
    """Предложения, за которыми прямо сейчас сидит живая coding-задача.

    Импорт ленивый и в обе стороны безопасный: `forge` импортирует `selfdev`, поэтому
    на уровне модуля этой связи быть не может. Если форж недоступен — возвращаем пусто
    и остаёмся при проверке «в дереве есть правки»: она одна уже не даёт потерять код.
    """
    try:
        import forge
        return frozenset(forge.active_proposal_ids())
    except Exception:
        log.debug("selfdev: список живых coding-задач недоступен", exc_info=True)
        return frozenset()


def _settlement_proof(directory: Path, pid: str, request: dict) -> tuple[dict, dict] | None:
    """Verify attempt and exited process identities without relying on a suite report."""
    if not _matches_test_request(pid, directory.name, request):
        return None
    attempt = request.get("attempt")
    if not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt):
        return None
    state = _read_recovery_record(directory / "state.json")
    launch = _read_recovery_record(directory / "launch.json")
    if (not state or not launch or any(row.get("attempt") != attempt for row in (state, launch))
            or state.get("command_cwd") != request.get("root")):
        return None
    settled = _settled_process_tree(directory, request, state, launch)
    return (state, settled) if settled is not None else None


def _settled_process_tree(directory: Path, request: dict, state: dict, launch: dict) -> dict | None:
    """Both callers have already matched the request, state and launch attempt."""
    birth = launch.get("supervisor_started_at")
    supervisor = launch.get("supervisor_pid")
    custody = state.get("custody")
    if (type(supervisor) is not int or not 0 < supervisor <= 2**31 - 1
            or type(state.get("child_pid")) is not int or not 0 < state["child_pid"] <= 2**31 - 1
            or not isinstance(custody, dict) or type(custody.get("pid")) is not int
            or type(custody.get("nonce")) is not str or type(state.get("supervisor_pid")) is not int
            or state["supervisor_pid"] != supervisor or state.get("supervisor_started_at") != birth):
        return None
    if not all(type(mark) is str and re.fullmatch(r"[0-9]+", mark)
               for mark in (birth, state.get("child_started_at"))):
        return None
    if _process_identity(launch, "supervisor") not in {process_liveness.GONE, process_liveness.OTHER}:
        return None
    from forge_process import recoverable_attempt_receipt
    return recoverable_attempt_receipt(directory, request, state)


def _reconcile_verification_runtimes() -> None:
    """Retry cleanup for quiescent IDs without starting tests or applying proposals.

    The caller holds the ledger lock. A supervisor still owning run.lock is
    skipped; a missing or unreadable record never authorizes cleanup.
    """
    try:
        directories = list(VERIFICATION_DIR.iterdir())
    except OSError:
        return
    for directory in directories:
        if not re.fullmatch(r"verify-[0-9a-f]{32}", directory.name):
            continue
        try:
            if not directory.is_dir() or directory.is_symlink():
                continue
            with _file_lock(directory / "run.lock", blocking=False):
                request = _read_recovery_record(directory / "request.json")
                pid = request.get("proposal_id") if request else None
                if not isinstance(pid, str) or not pid:
                    continue
                if "preparing" in request:
                    if _resume_test_preparation(directory, request, pid, directory.name):
                        _cleanup_test_runtime(directory, request, retired_attempt=request["retired_attempt"])
                else:
                    result = _read_recovery_record(directory / "result.json")
                    state = _read_recovery_record(directory / "state.json")
                    abort_pending = (state and state.get("status") in ("timed_out", "stopped")
                                     and _abort_result_unpublished(directory / "result.json", result))
                    if result or abort_pending:
                        # The normal receipt reader rechecks custody and observes the
                        # snapshot before cleanup. It never submits or applies.
                        _read_test_verification(pid, directory.name)
                    if _read_recovery_record(directory / "receipt.json") is not None:
                        continue
                    proof = _settlement_proof(directory, pid, request)
                    if proof is not None:
                        # Do not discard a snapshot whose observation can still be
                        # retried. An absent result, or a recorded report-write
                        # failure with a missing or non-file target already rules
                        # out a verdict. An inaccessible regular report does not.
                        custody = directory / request["attempt"] / "custody"
                        _, settled = proof
                        report_write_failed = (result and result.get("attempt") == request["attempt"]
                            and result.get("status") in ("done", "failed")
                            and settled and isinstance(settled.get("execution_record_error"), str)
                            and bool(settled["execution_record_error"])
                            and _report_target_unavailable(custody / "execution.json"))
                        if (result is None and not abort_pending) or report_write_failed:
                            _cleanup_test_runtime(directory, request)
        except BlockingIOError:
            continue
        except OSError:
            log.warning("proposal verification maintenance deferred for %s", directory.name)


@_serialized
def reconcile() -> dict:
    """Прибрать осиротевшие building-оболочки; восстановить титулы из бранч-коммитов.

    Рестарт посреди submit() (длинный гейт; рестарты штатны) оставлял титулованный
    коммит в ветке и безымянную building-запись — их накопилось десятки. Ничего не
    решает ЗА Praxis: беспредметные оболочки (нет ветки / пустой дифф) закрываются с
    честной причиной, титулованным возвращается имя + заметка в журнал; повторный
    submit с её ревью остаётся её решением."""
    _reconcile_verification_runtimes()
    closed = restored = described = spared = 0
    try:
        main = _main_branch()
    except RuntimeError:
        # Nothing is decided or removed on an unverified repository.
        log.warning("selfdev.reconcile отложен: граница Git-репозитория не подтверждена")
        return {"closed": 0, "restored": 0, "described": 0, "spared": 0}
    at_work = _proposals_at_work()
    for t in _load():
        if t.get("status") == "merged":
            if t.get("merge_restart_pending"):
                t = _publish_merge_restart(t["id"]) or t
            if type(t.get("merge_notice_restart")) is bool:
                _emit_merge_notice(t)
        if t.get("status") == "proposed" and t.get("merge_intent"):
            _recover_merge(t)
        if t.get("status") != "building":
            continue
        pid = str(t.get("id") or "")
        branch = str(t.get("branch") or f"proposal/{pid}")
        # Оболочка «после рестарта» и оболочка «за которой прямо сейчас работают»
        # выглядят одинаково: ветка на HEAD, диффа нет. Разница только во времени —
        # и раньше её никто не спрашивал. Живую задачу уборщик пропускает молча.
        if pid in at_work or worktree_has_work(pid):
            spared += 1
            continue
        if _git("rev-parse", "--verify", "-q", branch).returncode != 0:
            if not _cleanup(pid, drop_branch=False, spare_live_work=True):
                spared += 1
                continue
            _update(pid, status="rejected", decided_by="auto",
                    reason="ветка предложения пропала — оболочка после рестарта")
            closed += 1
            continue
        effect, stat = live_effect(branch, main)
        if effect == "noop":
            if not _cleanup(pid, drop_branch=True, spare_live_work=True):
                spared += 1
                continue
            _update(pid, status="rejected", decided_by="auto",
                    reason="мёрж не изменил бы живое дерево — изменение уже в нём")
            closed += 1
            continue
        if effect in ("conflict", "real") and stat and not str(t.get("diffstat") or "").strip():
            # Реестр обязан говорить правду о СЕГОДНЯШНЕМ предложении, а не молчать.
            # Раньше он восстанавливал только title, поэтому у всех оставалось
            # diffstat='' — и панель, и почта, и её собственный список печатали «без
            # диффа», хотя в ветке сотни строк, а у конфликтующих не было ни намёка,
            # что мёрж вообще не пройдёт. Закрывать при этом ничего нельзя: закрытие —
            # её решение (контракт R1), наше дело — не врать.
            _update(pid, diffstat=stat)
            described += 1
        if not str(t.get("title") or "").strip():
            subject = _git("log", "-1", "--format=%s", branch).stdout.strip()
            prefix = f"proposal {pid}: "
            recovered = subject[len(prefix):].strip() if subject.startswith(prefix) else ""
            if recovered and recovered != "без названия":
                _update(pid, title=recovered)
                restored += 1
    if closed or restored or described or spared:
        told = (f", диффов против живого дерева записано {described}" if described else "")
        # Пропущенное называется вслух. Молчаливая уборка — это ровно тот случай, когда
        # «ничего не произошло» и «я снесла твою работу» печатаются одинаково.
        kept = (f", живой работы не тронуто {spared}" if spared else "")
        _journal(f"[selfdev] прибрала оболочки предложений: закрыто {closed} (без ветки / мёрж ничего "
                 f"не изменит), титулов восстановлено {restored}{told}{kept} — титулованные building "
                 f"ждут моего submit или reject")
        log.info("selfdev.reconcile: closed=%d restored=%d described=%d spared=%d",
                 closed, restored, described, spared)
    return {"closed": closed, "restored": restored, "described": described,
            "spared": spared}


def _public_test_receipt(receipt: dict) -> dict:
    """The low-level busy status concerns admission, not the requested build."""
    if "blocked_by_verification_id" not in receipt and receipt.get("launch_status") != "not_started":
        return receipt
    reason = receipt.get("summary") or "прогон не запущен: общий UID недоступен"
    return {**receipt, "launch_status": "not_started", "status": "not_started",
            "blocked_by_status": receipt.get("status"),
            "summary": reason + '. Автоочереди нет; повтори proposal(action="test", id=...) позже.'}


@_serialized
def poll_tests(pid: str) -> str:
    """run_tests alone records this observation; never rewrite a submitted decision."""
    receipt = _public_test_receipt(run_tests(pid))
    return json.dumps({**receipt, "proposal_status": (get(pid) or {}).get("status")}, ensure_ascii=False)


def _emit_merge_notice(proposal: dict) -> None:
    pid, merge_sha = proposal["id"], proposal["merge_commit"]
    try:
        import notification_text
        from core import events as core_events
        event = core_events.emit(
            "deployment_notice", "selfdev.apply",
            notification_text.deployment_payload(
                f"proposal {pid} merged — {proposal.get('title') or pid}", sha=merge_sha, merge=True,
                details_ref="memory/.control/restart_request.txt", phase="merged",
                restart_request=proposal["merge_notice_restart"]),
            dedup_key=notification_text.deployment_key("merged", merge_sha or pid))
        if event is not None:
            _update(pid, merge_notice_restart=None)
    except Exception:
        log.warning("deployment notice для %s не записался", pid, exc_info=True)


@_serialized
def _publish_merge_restart(pid: str) -> dict | None:
    from core import file_state

    reason = f"proposal {pid} merged"
    with file_state.locked(RESTART_REQ.with_suffix(".lock")):
        recorded = get(pid)
        if not recorded or not recorded.get("merge_restart_pending"):
            return recorded
        current = restart_requested()
        if current:
            if current.split(" ", 1)[-1] != reason:
                return recorded
        elif not _write_restart_request(reason):
            return recorded
        return _update(pid, merge_restart_pending=False, merge_notice_restart=True)


def _record_merge(t: dict, intent: dict) -> dict:
    """One durable replacement for intent, exact result and ordinary restart outbox."""
    pid, by = t["id"], intent["by"]
    override = intent["override_reason"]
    checkout_changed = intent["commit"] != intent["old"]
    fields = {}
    operation = intent.get("submit_operation")
    if operation is not None:
        # t can predate a later observer's submit. Preserve all operation rows.
        current = get(pid)
        prior = submission_receipt(pid, operation)
        if (not prior or prior["state"] not in {"pending", "unknown"}
                or current.get("submit_operation") != operation
                or current.get('merge_intent') != intent
                or current.get('reviewed_commit') != intent['source']
                or (current.get('tests') or {}).get('tree_sha') != intent['tree_sha']):
            raise RuntimeError("merge intent lost its submission binding")
        receipt = _submit_record({**current, "status": "merged", "merge_commit": intent["commit"]},
                                 operation, "merged", f"Merged {pid}: {intent['commit']}")
        fields["submit_operations"] = {**current["submit_operations"], operation["operation_id"]: receipt}
    merged = _update(pid, **fields, status="merged", decided_by=by, notified=(by != "auto"),
                     override_reason=override, merge_commit=intent["commit"],
                     merge_ref=intent["ref"], merge_old=intent["old"], merge_intent=None,
                     merge_restart_pending=checkout_changed, merge_notice_restart=None)
    if merged is None:
        raise RuntimeError('proposal disappeared before merge receipt')
    return merged


def _finish_merge(t: dict, intent: dict, *, guarded=False) -> dict:
    pid, by = t['id'], intent['by']
    override = intent['override_reason']
    checkout_changed = intent['commit'] != intent['old']
    merged = _record_merge(t, intent)
    # Only the ordinary integration path cleans up, after the durable result.
    # A writer admitted after the crash can finish a new checkpoint while
    # we wait for the coordinator. A clean checkout is not proof of its tip.
    guard = nullcontext('') if guarded else _coordinator_guard(pid, t.get('review_task_id'), None)
    with guard as blocker:
        if not blocker:
            branch = _git("rev-parse", "--verify", f"refs/heads/{t['branch']}")
            if not branch.returncode and branch.stdout.strip() == intent["source"]:
                _cleanup(pid, drop_branch=True, spare_live_work=True)
    merge_sha = intent["commit"]
    if not checkout_changed:
        _journal(f"«{t.get('title') or pid}» ({pid}) уже входит в текущий HEAD {merge_sha}.")
        return {"ok": True, "merge_sha": merge_sha, "restart_requested": False,
                "msg": "предложение уже входит в текущий HEAD"}
    if merged is not None:
        merged = _publish_merge_restart(pid) or merged
        if type(merged.get("merge_notice_restart")) is bool:
            _emit_merge_notice(merged)
    restart_recorded = bool(merged and not merged.get("merge_restart_pending"))
    actor = "сама, после собственного review" if by == "auto" else "Егор одобрил"
    _journal(f"«{t.get('title') or pid}» ({pid}) смёржено ({actor})"
             + (f"; override: {override}" if override else "")
             + (" — перезапущусь на новом коде." if restart_recorded else
                " — запрос на перезапуск ожидает записи."))
    return {"ok": True, "merge_sha": merge_sha, "restart_requested": restart_recorded,
            "msg": ("смёржено; перезапуск на новом коде запрошен" if restart_recorded else
                    "смёржено; запрос на перезапуск ожидает записи")}


def _integration_head(source_branch: str) -> tuple[str, str] | None:
    """Sample the checkout's direct branch and immutable commit, not a short name."""
    head = _git("symbolic-ref", "--quiet", "--no-recurse", "HEAD")
    ref = head.stdout.strip()
    if (head.returncode or not ref.startswith("refs/heads/") or
            ref == f"refs/heads/{source_branch}"):
        return None
    direct = _git("symbolic-ref", "--quiet", "--no-recurse", ref)
    tip = _git("rev-parse", "--verify", f"{ref}^{{commit}}")
    if direct.returncode != 1 or tip.returncode:
        return None
    oid = tip.stdout.strip()
    return (ref, oid) if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid) else None


def _integration_clean() -> bool:
    # A clean porcelain report alone does not rule out a paused Git operation.
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply",
                   "rebase-merge", "sequencer", "BISECT_START", "index.lock", "HEAD.lock"):
        path = _git("rev-parse", "--path-format=absolute", "--git-path", marker)
        if path.returncode or not path.stdout.strip():
            return False
        try:
            os.lstat(path.stdout.rstrip("\n"))
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    entries = _git("ls-files", "-v", "-z")
    if entries.returncode:
        return False
    for entry in entries.stdout.split("\0"):
        if not entry or _runtime_path(os.fsencode(entry[2:])):
            continue
        if entry[0] == "S" or entry[0].islower():
            return False  # managed sparse/assume-unchanged entries can hide worktree changes
    status = _git("--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain",
                  "--untracked-files=all", "--ignore-submodules=none", "--", ".",
                  ":(exclude)memory/", ":(exclude)soul/", ":(exclude)workspace/",
                  ":(exclude).proposal-orphans/")
    return status.returncode == 0 and not status.stdout.strip()


def _integration_paths_clear(old: str, new: str) -> bool:
    # A dry run of read-tree did not reject an ignored path in the integration
    # fixture. Explicitly protect new tracked paths, including ignored names.
    paths = _live_bytes("diff-tree", "--no-ext-diff", "--no-textconv", "-r", "--no-commit-id",
                        "--name-only", "-z", "--no-renames", "--diff-filter=A", old, new)
    return _added_paths_clear(REPO, paths)


def _added_paths_clear(root: Path, paths: bytes) -> bool:
    for raw in paths.split(b"\0"):
        if not raw:
            continue
        parts = os.fsdecode(raw).split("/")
        if any(part in {"", ".", ".."} for part in parts):
            return False
        path = root
        for i, part in enumerate(parts):
            path /= part
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                break
            except OSError:
                return False
            if i == len(parts) - 1 or not stat.S_ISDIR(mode):
                return False  # never walk through symlinks or replace an existing name
    return True


def _integration_git(*args: str, data: bytes | None = None):
    """Git that writes into the live repository: the publication boundary.

    The pinned gitdir and work tree are passed explicitly and the local
    configuration is re-checked against its verified bytes before every call.
    A killed caller must not release the proposal ledger before Git exits.
    """
    kwargs = {"pass_fds": (_LEDGER_OWNER.handle.fileno(),)} if os.name != "nt" else {}
    repository = _live_repository()
    return subprocess.run(repository.argv("-c", "user.name=Praxis", "-c", "user.email=praxis@local",
                                         *args),
                          env=_proposal_git_env(), input=data, capture_output=True,
                          timeout=GIT_TIMEOUT, **kwargs)


def _destination_ready(live: "_LiveRepository", old: str, new: str, pack: bytes) -> None:
    """Rehearse publication without writing live and return its unchanged-checkout witness.

    Changed runtime starts from exact old bytes. Unchanged managed files are bound by their actual
    bytes, including pre-existing clean normalization. The controlled transition must produce the
    new tree literally except for those unrelated normalized paths; changed conversions refuse.
    """
    if not _integration_clean():
        raise _Discrepancy("управляемый checkout содержит незакоммиченные изменения")
    base = Path(tempfile.mkdtemp(prefix="praxis-proposal-destination-", dir=_stage_parent()))
    try:
        with _controlled_repository(base / "repo", alternate=live.objects,
                                    object_format=live.object_format) as root:
            def run(*args: str, data: bytes | None = None) -> subprocess.CompletedProcess:
                return subprocess.run(_proposal_git_argv(root, *args), input=data,
                                      env=_proposal_git_env(), capture_output=True, timeout=GIT_TIMEOUT)

            def step(*args: str) -> bytes:
                result = run(*args)
                if result.returncode:
                    raise RuntimeError("Git не выполнил переход на destination: " + " ".join(
                        result.stderr.decode("utf-8", "replace").split())[:200])
                return result.stdout

            def named(*args: str) -> str:
                return ", ".join(_shown(path) for path in step(*args).split(b"\0") if path)[:300]

            if run("unpack-objects", "-q", data=pack).returncode:
                raise RuntimeError("объекты merge commit не перенесены в репетицию")
            changed = _publication_paths(old, new, root=root)
            attributes_changed = any(path == b".gitattributes" or path.endswith(b"/.gitattributes")
                                     for path in changed)
            normalized = _normalized_live_paths(old) - changed
            runtime_changed = {path for path in changed if _runtime_path(path)}
            if runtime_changed:
                # A proposal may change runtime state only from its exact old bytes.
                _destination_state(old, paths=runtime_changed)
            witness = _destination_witness(old, new, changed)
            # The state the live checkout was just proven to be in.
            step("read-tree", "-u", "--reset", old)
            (root / ".git" / "info" / "attributes").unlink()
            # What Git assumes about the destination's filesystem it assumes here too.
            for key, value in _local_config_entries(live.config, _read_config(live.config)):
                if key == "core.symlinks":
                    step("config", "core.symlinks", value)
            step("read-tree", "-u", "-m", old, new)
            changed = named("diff-index", "--cached", "--name-only", "-z", new)
            if changed:
                raise _Discrepancy(f"индекс checkout не соответствует tree: {changed}")
            changed = named("diff-files", "--name-only", "-z")
            if changed:
                # Git would not call the checkout clean: the next proposal would be blocked.
                raise _Discrepancy(f"Git на destination считает изменёнными: {changed}")
            for path in sorted(normalized):
                if attributes_changed and not _same_normalized_entry(root, path):
                    raise _Discrepancy(
                        f"destination изменил нормализованные байты: {_shown(path)}")
            _composition(root, new, live.object_format, what="checkout",
                         tracked=_snapshot_git(root, "ls-files", "-s", "-z"), normalized=normalized)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    return witness


def _destination_intact(tree: str, new: str, witness: str) -> bool:
    """The pre-publication witness still describes unchanged managed files and touched runtime."""
    try:
        changed = _publication_paths(tree, new)
        runtime_changed = {path for path in changed if _runtime_path(path)}
        if runtime_changed:
            _destination_state(tree, paths=runtime_changed)
        return _integration_clean() and _destination_witness(tree, new) == witness
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False


def _recover_merge(t: dict, *, observe_only: bool = False, guarded=False) -> dict | None:
    intent = t.get("merge_intent")
    if t.get("status") != "proposed" or not intent:
        return None
    # Never infer synchronization from ancestry. An unresolved intent fences
    # retries and cleanup, including legacy intents that lack an old OID.
    unknown = {"ok": False, "msg": "merge outcome неизвестен; требуется сверка ref/HEAD/index/ledger"}
    if (not isinstance(intent, dict) or intent.get("schema") != 2 or not intent.get("old") or
            (intent.get("ref"), intent.get("old")) != (t.get("target_ref"), t.get("target_old"))):
        return unknown
    expected = (intent["ref"], intent.get("commit"))
    try:
        if (_integration_head(t["branch"]) != expected or not _integration_clean() or
                _integration_head(t["branch"]) != expected):
            return unknown
        tree = _git("rev-parse", "--verify", f"{intent['commit']}^{{tree}}")
        if tree.returncode or tree.stdout.strip() != intent.get("tree_sha"):
            return unknown
        if intent["old"] != intent["commit"]:
            witness = intent.get("destination_witness")
            if not isinstance(witness, str) or len(witness) != 64:
                return unknown
            changed = _publication_paths(intent["old"], intent["commit"])
            _destination_state(intent["tree_sha"], paths=changed)
            _deleted_publication_paths_clear(intent["old"], intent["commit"])
            if _destination_witness(intent["old"], intent["commit"]) != witness:
                return unknown
        if _integration_head(t["branch"]) != expected:
            return unknown
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return unknown
    if observe_only:
        # WAL recovery may prove publication. It may not remove a checkout,
        # emit a deployment notice or publish a restart. The ordinary proposal
        # sweep already drains merge_restart_pending under the ledger lock.
        _record_merge(t, intent)
        return {"ok": True, "merge_sha": intent['commit'], "restart_requested": False}
    return _finish_merge(t, intent, guarded=guarded)


@contextmanager
def _merge_stage(pid: str, t: dict, tests: dict):
    """A fresh observation bound to the submitted review and its published receipt.

    Yields the staged proposal, or None when the proposal branch, its tree or
    its inputs are not exactly what was reviewed and verified.
    """
    try:
        with _proposal_stage(pid) as stage:
            observed = stage.observed
            head_tree = stage.bytes("rev-parse", "--verify",
                                    f"{observed['commit']}^{{tree}}").decode("ascii").strip()
            bound = (t.get("reviewed_commit") == observed["commit"]
                     and tests.get("proposal_id") == pid
                     and tests.get("verification_id") == _verification_id(pid, observed)
                     and all(tests.get(k) == observed[k] for k in _OBSERVED_KEYS)
                     and head_tree == observed["proposal_tree_sha"])
            yield stage if bound else None
    except _Boundary:
        raise  # an unverified repository is named, not reported as a changed proposal
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        yield None


@_serialized
def apply(pid: str, by: str = "egor", override_reason: str = "", *, _operation=None) -> dict:
    """Integrate only a reviewed commit whose exact final tree was verified."""
    t = get(pid)
    if not t:
        return {"ok": False, "msg": f"нет предложения {pid}"}
    settled = _recover_merge(t)
    if settled:
        return settled
    if t["status"] == "merged":
        return {"ok": True, "msg": "предложение уже merged"}
    if any(row.get("merge_intent") for row in _load() if row.get("id") != pid):
        return {"ok": False, "msg": "merge заблокирован: у другого предложения не сверён merge_intent"}
    with _coordinator_guard(pid, t.get('review_task_id'), _operation) as blocker:
        if blocker:
            return {"ok": False, "msg": "merge заблокирован: " + blocker}
        return _apply_current(pid, t, by, override_reason, _operation)


def _apply_current(pid, t, by, override_reason, _operation):
    override_reason = str(override_reason or "").strip()

    def observe_tests():
        # Any check, including the last one before intent, can be the first
        # observer of a verdict. Never replace a different draft's observation.
        result = _application_tests(t)
        last = t.get("test_observation") or t.get("tests") or {}
        if (t["status"] == "proposed" and test_status(result) in {"passed", "failed"}
                and test_status(last) != test_status(result) and result.get("verification_id")
                and last.get("verification_id") == result["verification_id"]):
            _update(pid, test_observation=result)
            t["test_observation"] = result
        return result

    tests = observe_tests()
    state = test_status(tests)
    red_override = (state == "failed" and tests.get("ok") is False
                    and tests.get("exit") != 0 and bool(override_reason)
                    and _complete_test_receipt(tests))
    if state == "skipped":
        if (t.get("skip_tests") is not True or tests.get("ok") is not True
                or tests.get("exit") is not None or tests.get("incomplete") is not False):
            return {"ok": False, "msg": "merge заблокирован: некорректная квитанция skip_tests"}
    elif state == "failed" and not override_reason:
        return {"ok": False, "msg": "merge заблокирован: тесты failed, нужен override_reason даже при skip_tests"}
    elif tests_block_merge(tests) and not red_override:
        return {"ok": False, "msg": f"merge заблокирован: тесты {state}, завершённого допуска нет"}
    stale = {"ok": False, "msg": "merge заблокирован: ревью или проверка не для текущего HEAD/tree/inputs"}
    if t["status"] != "proposed" or _review_problem(t.get("review"), t.get("title"), t.get("why")):
        return stale
    try:
        # ``tree`` is the integrated tree the gate verified. It is rebuilt from
        # the live tip and the proposal commit and must be that exact tree.
        with _merge_stage(pid, t, tests) as reviewed:
            if reviewed is None:
                return stale
            observed = reviewed.observed
            if _submitted_review(t, reviewed) is None:
                return stale
            source, tree = observed["commit"], observed["tree_sha"]
            destination = _integration_head(t["branch"])
            if destination is None or destination != (t.get("target_ref"), t.get("target_old")):
                return {"ok": False, "msg": "merge заблокирован: не для текущего HEAD/tree/inputs (целевая ветка или её tip изменились; повтори submit)"}
            live_ref, live = destination
            if not _integration_clean():
                return {"ok": False, "msg": "merge заблокирован: live checkout не чист; сохрани правки отдельно"}
            if reviewed.merge_tree(live, source) != tree:
                return {"ok": False, "msg": "merge заблокирован: live merge даёт другой tree; обнови ветку и прогони gate"}
            diff = reviewed.diff("--binary", f"{live}..{tree}")
            if diff.returncode or _fingerprint(diff.stdout) != t.get("fingerprint"):
                return stale
    except (OSError, RuntimeError, subprocess.SubprocessError) as failure:
        return {"ok": False, "msg": f"merge заблокирован: {failure}"}
    if by == "auto":
        try:
            import immune
            verdict, why = immune.review(diff.stdout, message=t.get("title") or "", reason=t.get("why") or "")
        except Exception:
            log.warning("иммунитет не отработал на %s — считаю warn", pid, exc_info=True)
            verdict, why = "warn", "иммунитет не отработал (исключение) — след в логе"
        _update(pid, immune={"verdict": verdict, "why": why})
        if verdict in {"red", "warn"}:
            _journal(f"[иммунитет] {verdict} «{t.get('title') or pid}» ({pid}): {why} — "
                     "это второе мнение; решение и rollback остаются моими.")
    title = t.get("title") or "без названия"
    try:
        # A fresh observation after the review: the merge commit is built from
        # re-verified content, in the controlled repository, never in the live one.
        with _merge_stage(pid, t, tests) as stage:
            current_tests = observe_tests()
            if current_tests != tests:
                return {"ok": False, "msg": f"результат проверки изменился: {test_status(current_tests)}; повтори submit"}
            if (stage is None or stage.observed != observed
                    or not _integration_clean() or _integration_head(t["branch"]) != destination):
                return stale
            if _submitted_review(t, stage) is None:
                return stale
            ancestor = stage.is_ancestor(source, live)
            prepared, pack = live, None
            if ancestor == 1:
                prepared, pack = stage.merge_commit(
                    tree, live, source, f"proposal {pid}: {title} (merged by {by})")
            elif ancestor != 0:
                prepared = ""  # already integrated independently only when 0
    except _Boundary as failure:
        return {"ok": False, "msg": f"merge заблокирован: {failure}"}
    except (OSError, RuntimeError, subprocess.SubprocessError):
        prepared = ""
    if not prepared:
        return {"ok": False, "msg": "не удалось подготовить точный merge commit"}
    old_tree = ""
    witness = ""
    if prepared != live:
        # Nothing is written while the destination is not proven to hold the
        # verified tree as it is: neither objects, nor the ref, nor a file.
        try:
            old_tree = _git("rev-parse", "--verify", f"{live}^{{tree}}").stdout.strip()
            if not re.fullmatch(_OID, old_tree):
                raise RuntimeError("не удалось прочитать tree целевой ветки")
            witness = _destination_ready(_live_repository(), old_tree, tree, pack)
        except _Boundary:
            raise  # an unverified repository is named, not reported as a changed destination
        except (OSError, RuntimeError, subprocess.SubprocessError) as failure:
            log.info("proposal %s: destination не принимает проверенное tree: %s", pid, failure)
            return {"ok": False, "msg": "merge заблокирован: destination не примет проверенное tree как есть — "
                                        + " ".join(str(failure).split())[:300]}
    if prepared != live:
        # Objects before any reference: a refused probe or a lost ref update
        # leaves only unreferenced objects, never a branch naming a missing commit.
        try:
            if _integration_git("unpack-objects", "-q", data=pack).returncode:
                raise RuntimeError("объекты merge commit не перенесены")
            clear = (_integration_paths_clear(live, prepared) and
                     _integration_git("read-tree", "-n", "-u", "-m", live, prepared).returncode == 0)
        except (OSError, RuntimeError, subprocess.SubprocessError) as failure:
            clear = False
            log.info("proposal %s: проба перехода не прошла: %s", pid, failure)
        if not clear:
            return {"ok": False, "msg": "merge заблокирован: конфликт или ошибка в пробе перехода index/checkout"}
    try:
        with _merge_stage(pid, t, tests) as final_stage:
            current_tests = observe_tests()
            if current_tests != tests:
                return {"ok": False, "msg": f"результат проверки изменился: {test_status(current_tests)}; повтори submit"}
            if (final_stage is None or final_stage.observed != observed
                    or _integration_head(t["branch"]) != destination):
                return stale
            final_review = _submitted_review(t, final_stage)
            if final_review is None:
                return stale
    except _Boundary as failure:
        return {"ok": False, "msg": f"merge заблокирован: {failure}"}
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return stale
    intent = {"schema": 2, "commit": prepared, "source": source, "tree_sha": tree,
              "ref": live_ref, "old": live, "by": by, "override_reason": override_reason,
              "destination_witness": witness,
              "review_task_id": t.get("review_task_id") or "",
              "review_id": t.get("review_id") or "",
              "reviewer_subject_sha256": final_review.get("reviewer_subject_sha256") or "",
              "reviewer_tree": final_review["reviewer_tree"]}
    if _operation is not None:
        intent["submit_operation"] = _operation
    # A delayed apply may have found a settled run since the original submit.
    # Record that exact verdict, not the earlier running/skipped placeholder.
    # The supervisor publishes its outcome under run.lock, independently of
    # the proposal ledger. Serialize the skip decision with that publication.
    # A busy worker is never waited for under the ledger or Forge mutex.
    if state == 'skipped':
        run_dir = VERIFICATION_DIR / tests['verification_id']
        try:
            with (_file_lock(run_dir / 'run.lock', blocking=False) if run_dir.exists() else nullcontext()):
                current_tests = observe_tests()
                if current_tests != tests:
                    return {'ok': False, 'msg': f'результат проверки изменился: {test_status(current_tests)}; повтори submit'}
                # The bootstrap can be about to enter run.lock, or still
                # alive just after leaving it. Neither is an absent run.
                if (_read_recovery_record(run_dir / 'request.json') is not None
                        and not _read_recovery_record(run_dir / 'receipt.json')):
                    _update(pid, test_observation=_verification_receipt(pid, tests['verification_id'], tests,
                            'unknown', 'запуск уже запрошен, но исход не подтверждён'))
                    return {'ok': False, 'msg': 'запуск уже запрошен, но исход не подтверждён; сверь test и повтори submit'}
                _update(pid, merge_intent=intent, tests=tests, test_observation=None)
        except BlockingIOError:
            _update(pid, test_observation=_verification_receipt(pid, tests['verification_id'], tests,
                    'running', 'проверка выполняется; сверь результат и повтори submit'))
            return {'ok': False, 'msg': 'проверка выполняется; сверь результат и повтори submit'}
    else:
        _update(pid, merge_intent=intent, tests=tests, test_observation=None)
    if prepared != live:
        # Git protects the exact ref/old OID, not the index and working tree as
        # a unit. External checkout writers must be fenced operationally. Keep
        # the intent across refusals or crashes; never force-reset or roll back.
        try:
            if _integration_head(t["branch"]) == destination:
                # The destination is read again right before the ref moves: the
                # rehearsal and the dry run say nothing about this moment.
                if not _destination_intact(old_tree, tree, witness):
                    log.warning("proposal %s: checkout изменён до обновления ref; intent сохранён", pid)
                else:
                    published = _integration_git("update-ref", "--no-deref", "-m", f"proposal {pid}",
                                                 live_ref, prepared, live)
                    if (published.returncode == 0 and
                            _integration_head(t["branch"]) == (live_ref, prepared) and
                            _integration_paths_clear(live, prepared)):
                        _integration_git("read-tree", "-u", "-m", live, prepared)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            log.warning("proposal %s integration interrupted; preserving intent", pid, exc_info=True)
    return _recover_merge({**t, "merge_intent": intent}, guarded=True)


@_serialized
def reject(pid: str, reason: str = "", by: str = "egor") -> dict:
    """Отклонить: копия и ветка убираются, причина — ей в дневник (отказ — тоже сигнал)."""
    t = get(pid)
    if not t:
        return {"ok": False, "msg": f"нет предложения {pid}"}
    settled = _recover_merge(t)
    if settled or t["status"] in ("merged", "rejected"):
        return {"ok": False, "msg": settled["msg"] if settled else f"предложение уже {t['status']}"}
    try:
        cleaned = _cleanup(pid, drop_branch=True)
    except RuntimeError as failure:
        return {"ok": False, "msg": f"не отклоняю: {failure}"}
    if not cleaned:
        return {"ok": False, "msg": "не отклоняю: привязка worktree предложения не подтверждена — всё оставлено на месте"}
    _update(pid, status="rejected", decided_by=by, reason=(reason or "").strip())
    title = t.get("title") or t.get("why") or pid
    _journal(f"Егор отклонил «{title}» ({pid})" + (f": {reason.strip()}" if reason.strip() else " (без причины)")
             + ". Это сигнал, не поражение — учту.")
    log.info("proposal %s rejected: %s", pid, (reason or "")[:80])
    return {"ok": True, "msg": "отклонено"}


# --------------------------------------------------------------------------- #
#  Списки / уведомления / перезапуск
# --------------------------------------------------------------------------- #

def current_item(item: dict) -> dict:
    """Display only. Lists never copy worktrees or claim a fresh Git observation.

    get() retains the actual decision and its verification ID for apply/recovery.
    A later poll or refused submit can describe a different build altogether.
    """
    if item.get("status") == "merged":
        return {**item, "tests_basis": "decision"}
    tests = _public_test_receipt(item.get("test_observation") or item.get("tests") or {})
    if not tests:
        return {**item, "tests_basis": "last_observation"}
    tree = (tests.get("tree_sha") or "")[:12] or "без ID"
    label = f"Последняя сверка (снимок {tree}, не live)"
    return {**item, "tests_basis": "last_observation", "tests_label": label,
            "verification_id": tests.get("verification_id"),
            "tests": {**tests, "summary": label + ": " + (tests.get("summary") or test_status(tests))}}


def all_items(limit: int = 30) -> list[dict]:
    return [current_item(t) for t in _load()[-limit:]]


def pending_review() -> list[dict]:
    return [current_item(t) for t in _load() if t.get("status") == "proposed"]


def unnotified() -> list[dict]:
    return [current_item(t) for t in _load()
            if t.get("status") in ("proposed", "merged") and not t.get("notified")]


def mark_notified(pid: str) -> None:
    _update(pid, notified=True)


def list_text() -> str:
    """Краткий список для её тула."""
    items = all_items(10)
    if not items:
        return "Предложений ещё не было."
    out = []
    for t in items:
        tests = t.get("tests") or {}
        mark = {"proposed": "ждёт", "merged": "смёржено", "rejected": "отклонено",
                "building": "строится"}.get(t.get("status"), t.get("status"))
        state = test_status(tests)
        test_mark = {"passed": "тесты прошли", "failed": "тесты не прошли",
                     "error": "ошибка проверки", "timed_out": "таймаут: завершённого результата нет",
                     "not_run": "нет прогона", "unknown": "результат не подтверждён",
                     "not_started": "прогон не запущен; повтори test позже",
                     "skipped": "явно пропущены", "running": "идут"}.get(state, state)
        out.append(f"#{t['id']} [{mark}] «{t.get('title') or t.get('why') or '—'}» "
                   f"({t.get('diffstat') or 'без диффа'}; {t.get('tests_label') or 'тесты'}: {test_mark})"
                   + (f" — {t['reason']}" if t.get("reason") else ""))
    return "\n".join(out)


def _write_restart_request(reason: str) -> bool:
    try:
        from core import file_state

        file_state.replace_text(RESTART_REQ, f"{_now()} {reason}".strip())
        return True
    except Exception:
        log.warning("restart_request не записался", exc_info=True)
        return False


def request_restart(reason: str) -> bool:
    from core import file_state

    with file_state.locked(RESTART_REQ.with_suffix(".lock")):
        return _write_restart_request(reason)


def restart_requested() -> str:
    try:
        return RESTART_REQ.read_text(encoding="utf-8").strip() if RESTART_REQ.exists() else ""
    except Exception:
        return ""


@_serialized
def clear_restart_request(expected: str | None = None) -> bool:
    try:
        from core import file_state

        with file_state.locked(RESTART_REQ.with_suffix(".lock")):
            current = restart_requested()
            if expected is not None and current != expected:
                return False
            match = re.fullmatch(r"proposal ([a-f0-9]{8}) merged", current.split(" ", 1)[-1])
            if match:
                record = get(match[1]) or {}
                if record.get("merge_restart_pending") and not _update(
                        match[1], merge_restart_pending=False, merge_notice_restart=True):
                    return False
            RESTART_REQ.unlink(missing_ok=True)
            return True
    except Exception:
        log.debug("clear_restart_request не удался", exc_info=True)
        return False


def interrupt_requested() -> dict:
    """Просьба Пульта прервать ход: {"by", "scope": "all"|run_id, "reason", "at"} или {}."""
    try:
        if not INTERRUPT_REQ.exists():
            return {}
        data = json.loads(INTERRUPT_REQ.read_text(encoding="utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        log.debug("interrupt_requested не прочитался", exc_info=True)
        return {}


def clear_interrupt_request() -> None:
    try:
        INTERRUPT_REQ.unlink(missing_ok=True)
    except Exception:
        log.debug("clear_interrupt_request не удался", exc_info=True)
