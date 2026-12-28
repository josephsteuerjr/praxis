"""Proposal checks and exact application for a Git-managed Hélène core.

Owner data, the imported code tree and source updates are separate. The model
explicitly tests an integrated draft, then submits to apply. Only a tree
never checked may be explicitly skipped. A critic is optional; no prose certifies
an independent review. A timed-out or incomplete run cannot be overridden.
"""

from __future__ import annotations

import datetime as _dt
from contextlib import contextmanager
import frame_language
import praxis_time
import fnmatch
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
import uuid
from functools import wraps
import threading

import forge_finish
import forge_runtime
import forge_roots
import selfdev_gate as gate
from pathlib import Path

T = frame_language.text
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
_ENV_DECOY = ("# proposal sandbox: пусто, живой .env не подхватывать" + os.linesep).encode('utf-8')
GIT_TIMEOUT = 60
# Последовательный прогон всего набора — около 7 минут на пустой машине (23.09);
# 600 с роняли его под любой нагрузкой. Таймаут держит мёрж, поэтому запас нужен честный.
TEST_TIMEOUT = int(os.getenv("PRAXIS_PROPOSAL_TEST_TIMEOUT", "1200"))

# High-risk classifier.  It affects receipts/review attention, never authority to merge.
PROTECTED_PATTERNS = (
    "bootguard.py", "selfgit.py", "selfdev.py", "selfdev_gate.py",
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


def _git(*args: str, cwd: Path | None = None):
    return subprocess.run(["git", "-C", str(cwd or REPO), *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=GIT_TIMEOUT)


def _main_branch() -> str:
    r = _git("rev-parse", "--abbrev-ref", "HEAD")
    name = (r.stdout or "").strip()
    return name if name and name != "HEAD" else "master"


_local = threading.local()


def _serialized(fn):
    """One process or thread at a time for each ledger and physical checkout.

    Forge may hold its task's worktree lock already. These locks use a
    separate namespace and are never acquired by test workers.
    """
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if getattr(_local, 'writing', False):
            return fn(*args, **kwargs)
        with forge_roots.transaction(LEDGER, _store().parent):
            # Profiles sharing a code tree also share its application lock.
            shared = REPO / '.git'
            with forge_roots.transaction(REPO if shared.is_dir() else None, shared / 'selfdev'):
                _local.writing = True
                try:
                    return fn(*args, **kwargs)
                finally:
                    del _local.writing
    return wrapped


def _load() -> list[dict]:
    items = forge_runtime._read(LEDGER, [])
    if not isinstance(items, list) or any(not isinstance(t, dict) or not isinstance(t.get('id'), str)
                                         for t in items) or len(set(t['id'] for t in items)) != len(items):
        raise ValueError('invalid_proposal_ledger')
    return items


def _save(items: list[dict]) -> None:
    forge_runtime.atomic_json(LEDGER, items)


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


@frame_language.pinned
def autonomy_change(action: str, pattern: str = "") -> str:
    """Manage low-risk classification globs; all zones retain the same merge authority."""
    action = (action or "").strip().lower()
    pats = list(policy().get("auto") or [])
    if action == "list":
        eff = floor()
        skipped = [p for p in PROTECTED_PATTERNS if p not in eff]
        return T('selfdev.autonomy.list', patterns=", ".join(pats) or "—",
                 authority=f"{merge_mode()}", markers=', '.join(eff) or '—',
                 skipped=("; " + T('selfdev.autonomy.skipped', patterns=', '.join(skipped))
                          if skipped else ""))
    pattern = (pattern or "").strip().replace("\\", "/")
    if not pattern:
        return T('selfdev.autonomy.need_pattern')
    if action == "add":
        if pattern in pats:
            return T('selfdev.autonomy.already', pattern=pattern)
        pats.append(pattern)
    elif action == "remove":
        if pattern not in pats:
            return T('selfdev.autonomy.absent', pattern=pattern)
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
        return T('selfdev.autonomy.write_failed', error=f"{e}")
    _journal(T('selfdev.autonomy.journal', action=action, pattern=pattern,
               patterns=', '.join(pats) or '—'))
    return T('selfdev.autonomy.now', patterns=', '.join(pats) or '—')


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
        return {"ok": False, "msg": T('selfdev.begin.no_git')}
    pid = uuid.uuid4().hex[:8]
    wt = worktree_path(pid)
    wt.parent.mkdir(parents=True, exist_ok=True)
    r = _git("worktree", "add", "-b", f"proposal/{pid}", str(wt), "HEAD")
    if r.returncode != 0:
        return {"ok": False, "msg": T('selfdev.begin.worktree_failed',
                                      error=(r.stderr or '').strip()[:200])}
    try:  # заглушка: чтобы load_dotenv в тестах не дошёл до живого /app/.env (find_dotenv идёт вверх)
        with (wt / '.env').open('xb') as stream:
            stream.write(_ENV_DECOY)
    except OSError:
        log.debug("decoy .env не записался", exc_info=True)
    items = _load()
    items.append({"id": pid, "title": "", "why": (reason or "").strip(),
                  "branch": f"proposal/{pid}", "status": "building",
                  "zone": None, "files": [], "diffstat": "", "tests": None, "test_attempts": {},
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


def tests_block_merge(tests: dict | None) -> bool:
    """A failed/error verdict or a gate that never finished blocks self-merge.

    A wall-clock timeout is not "skipped": a diff that makes a test hang produces exactly
    this verdict, so merging on it would let the worst regressions through unverified.
    """
    return test_status(tests) != 'passed'


def _store():
    # The shared desktop/server .gitignore already excludes memory/.state.
    return LEDGER.parent / '.state' / 'selfdev' / 'checks'


def _test_view(pid, tests):
    status = tests['status']
    if status == 'running':
        text = T('selfdev.gate.running', verification=tests['verification_id'], pid=pid)
    elif status == 'timed_out':
        text = T('selfdev.tests.timeout', seconds=f'{TEST_TIMEOUT}')
    elif status in ('passed', 'failed'):
        text = T('selfdev.tests.summary_ok' if status == 'passed' else 'selfdev.tests.summary_failed',
                 ran=str(tests['counts']['ran']))
    elif status == 'skipped':
        text = T('selfdev.tests.skipped')
    elif status == 'not_run':
        text = T('selfdev.tests.not_run', pid=pid)
    elif tests.get('detail') == 'previous_attempt':
        text = T('selfdev.tests.previous_attempt', pid=pid)
    else:
        text = T('selfdev.gate.held', pid=pid, state=status, detail=tests.get('detail', ''))
    return {**tests, 'summary': text}


def _attempt_history(row):
    """Index all attempted trees before either observation can be replaced."""
    history = {tree: set(keys) for tree, keys in row.get('test_attempts', {}).items()}
    for saved in (row.get('tests'), row.get('test_observation')):
        if (saved and saved.get('tree_sha') and saved.get('verification_id')
                and test_status(saved) not in ('not_run', 'skipped') and saved.get('detail') != 'previous_attempt'):
            history.setdefault(saved['tree_sha'], set()).add(saved['verification_id'])
    if 'test_attempts' not in row and row.get('id'):
        # 3.7.2 submitted and launched together. Earlier trees may survive
        # only in sealed receipts; standalone checks wrote only request.json.
        for op_id, receipt in row.get('submit_operations', {}).items():
            operation = dict(operation_id=op_id, source_call_sha256=receipt.get('source_call_sha256'))
            if not forge_finish.check(receipt, operation) or receipt.get('proposal_id') != row['id']:
                raise ValueError('verification_receipt_changed')
            if (receipt.get('tree_sha') and receipt.get('verification_id')
                    and receipt.get('test_status') not in ('not_run', 'skipped')):
                history.setdefault(receipt['tree_sha'], set()).add(receipt['verification_id'])
        for request in _store().glob('*/request.json'):
            key = request.parent.name
            claim = forge_runtime._read(request, {})
            subject = claim.get('subject') if isinstance(claim, dict) else None
            if isinstance(subject, dict) and subject.get('proposal_id') == row['id']:
                if forge_finish.digest(subject) != key or not subject.get('tree_sha'):
                    raise ValueError('verification_identity')
                history.setdefault(subject['tree_sha'], set()).add(key)
        # An interrupted legacy submit bound the ID before launching. If
        # neither request nor result survives, require a check, never a skip.
        key = row.get('verification_id')
        if key and not any(key in keys for keys in history.values()):
            history.setdefault('*', set()).add(key)
    return {tree: sorted(keys) for tree, keys in history.items()}


def _submitted_tests(row, candidate, skip):
    """Read only. Missing evidence of a prior attempt is not permission to skip."""
    tests = gate.verify(_store(), candidate)
    if tests['status'] == 'not_run':
        history = _attempt_history(row)
        keys = history.get(candidate['tree_sha'], [])
        if tests['verification_id'] in keys or (skip and (keys or history.get('*'))):
            tests.update(status='unknown', detail='previous_attempt')
        elif skip:
            tests.update(status='skipped', blocking=False)
    return tests


@frame_language.pinned
@_serialized
def run_tests(pid: str, *, background=True) -> dict:
    """Explicit start or observation of this exact draft, never an application."""
    row = get(pid)
    if not row or row['status'] not in ('building', 'proposed') or row.get('merge_intent'):
        return _test_view(pid, dict(status='error', ok=False, blocking=True, detail='proposal_not_open'))
    try:
        with _coordinator_guard(pid, None) as blocker:
            if blocker:
                return _test_view(pid, dict(status='error', ok=False, blocking=True, detail=blocker))
            candidate = gate.subject(REPO, worktree_path(pid), pid, TEST_TIMEOUT, draft=True)
            tree, key = candidate['tree_sha'], forge_finish.digest(candidate)
            history = _attempt_history(row)
            keys = history.setdefault(tree, [])
            if key in keys:
                tests = _submitted_tests(row, candidate, False)
            else:
                # One durable admission per identity. An interrupted launch is not
                # permission for a retry, even after reverting an intervening edit.
                history[tree] = sorted([*keys, key])
                _update(pid, test_attempts=history)
                tests = gate.verify(_store(), candidate, start=True, background=background)
    except subprocess.TimeoutExpired:
        return _test_view(pid, dict(ok=False, status='timed_out', blocking=True))
    except gate._FAILURES as exc:
        return _test_view(pid, dict(ok=False, status='error', blocking=True, detail=str(exc)[:500]))
    tests = _test_view(pid, tests)
    if row['status'] == 'building':
        _update(pid, tests=tests, verification_id=tests.get('verification_id'), test_observation=None)
    else:
        _update(pid, test_observation=tests)
    return tests


@frame_language.pinned
@_serialized
def poll_tests(pid: str) -> str:
    """Observe one named verification; no implicit apply, staging or new run."""
    row = get(pid)
    if not row:
        return T('selfdev.submit.unknown', pid=pid)
    tests = row.get('test_observation') or row.get('tests') or {}
    if not tests.get('subject'):
        return json.dumps({'proposal_id': pid, 'status': 'not_run'})
    candidate = tests['subject']
    try:
        if candidate['proposal_id'] != pid or forge_finish.digest(candidate) != tests.get('verification_id'):
            raise ValueError('verification_subject_changed')
        tests = _test_view(pid, _submitted_tests(row, candidate, test_status(tests) == 'skipped'))
        if not row.get('merge_intent') and row['status'] in ('building', 'proposed'):
            _update(pid, test_observation=tests)
        current = (row['status'] in ('building', 'proposed') and
                   gate.subject(REPO, worktree_path(pid), pid, TEST_TIMEOUT, draft=True) == candidate)
        return json.dumps({'proposal_id': pid, 'current': current, **tests}, ensure_ascii=False)
    except gate._FAILURES as exc:
        return json.dumps({'proposal_id': pid, 'current': False, 'status': 'unknown',
                           'verification_id': tests.get('verification_id'), 'detail': str(exc)[:500]}, ensure_ascii=False)


# PASS 16.4: «код она ревьюит сама» — submit требует ЕЁ вердикт по диффу.
# Не LLM-ревью и не цензор: ритуал чтения собственного диффа перед отправкой.
REVIEW_MIN_CHARS = 40                 # короче — отписка, не ревью
SAME_DIFF_REJECT_CAP = 3              # байт-в-байт дифф, отклонённый столько раз → «измени подход»


def _review_problem(review: str, title: str, why: str) -> str:
    """'' если ревью живое; иначе — короткая причина отказа (пустое/отписочное)."""
    r = (review or "").strip()
    if not r:
        return T('selfdev.review.empty')
    if len(r) < REVIEW_MIN_CHARS:
        return T('selfdev.review.short', chars=f"{len(r)}")
    if r.lower() in {(title or "").strip().lower(), (why or "").strip().lower()}:
        return T('selfdev.review.repeat')
    return ""


def _fingerprint(diff: str) -> str:
    return hashlib.sha256(diff.encode("utf-8", "replace")).hexdigest()[:16]


def _reviewer_verdict(text: str) -> str | None:
    """Машиночитаемый вердикт гнома из его результата: 'blocked' | 'approved' | None.

    Каналы, по порядку надёжности: строка 'VERDICT: APPROVED/BLOCKED' (её просит
    системный промпт reviewer-юнита), маркер '**BLOCKED**'/'**APPROVE...**' из
    markdown-вердикта. Проза не парсится: «no blocking issues found» не должно
    читаться как блок — поэтому ловим только явные маркеры."""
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


def reviewer_gate(reviewer: str) -> dict:
    """Legacy name for an optional critic observation, never ordinary merge authority.

    Preserve the caller's exact evidence, including BLOCKED and old skip spellings.
    An absent critic needs neither a skip ritual nor an override. Source-update
    reconciliation has a separate exact-battery/panel gate in the application.
    """
    r = str(reviewer or "").strip()
    if not r:
        return {"status": "not_requested", "note": "", "verdict": None}
    low = r.lower()
    if low.startswith("skip"):
        why_skip = r[4:].lstrip(":").strip()
        return {"status": "skip", "note": why_skip, "verdict": None}
    v = _reviewer_verdict(r)
    return {"status": "ok", "note": r, "verdict": v}


def _submit_record(proposal, operation, state, message):
    import forge_finish
    facts = dict(proposal_id=proposal["id"], proposal_status=proposal["status"], message=message)
    if proposal.get("submit_operation") == operation or state in {"merged", "already_merged"}:
        tests = proposal.get("tests") or {}
        facts.update(reviewed_commit=proposal.get("reviewed_commit"),
                     target_ref=proposal.get("target_ref"), target_old=proposal.get("target_old"),
                     tree_sha=tests.get("tree_sha"), review_id=proposal.get("review_id"),
                     review_task_id=proposal.get("review_task_id"), test_status=test_status(tests),
                     skip_tests=proposal.get('skip_tests') is True,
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


@frame_language.pinned
@_serialized
def recover_submission(pid, operation, *, finish_branch=None):
    row = submission_receipt(pid, operation)
    # A locked Forge finish may have lost the submit ACK before there was
    # even a ledger binding. No target write can precede a durable intent.
    if finish_branch and (not row or row['state'] == 'pending'):
        current = get(pid) or {}
        bound = current.get('submit_operation')
        if (finish_branch == current.get('branch') == 'proposal/' + pid
                and current.get('status') in ('building', 'proposed')
                and current.get('merge_intent') is None and not current.get('merge_commit')
                and (bound is None or (isinstance(bound, dict) and bound.get('operation_id')
                     and (bound['operation_id'] != operation['operation_id'] or (bound == operation and row))))):
            blocked = forge_finish.seal(operation, 'blocked', proposal_id=pid, proposal_status=current['status'],
                                        target_publication_started=False, draft_outcome='unknown',
                                        message=T('selfdev.gate.interrupted'))
            _update(pid, submit_operations={**current.get('submit_operations', {}), operation['operation_id']: blocked})
            return blocked
    if row and row['state'] in {'pending', 'unknown'}:
        current = get(pid)
        if (current.get('merge_intent') or {}).get('submit_operation') == operation:
            _recover_merge(current)
            row = submission_receipt(pid, operation)
        elif (row['state'] == 'pending' and not current.get('merge_intent')
              and current.get('submit_operation') == operation and current['status'] in ('building', 'proposed')):
            # Older writers saved tests before the running ACK. A poll may
            # already have replaced them with the final verdict. Never launch
            # a worker, publish, or borrow another operation's verification.
            saved = current.get('tests') or {}
            try:
                candidate = gate.admitted(_store(), current['verification_id'])
                if (candidate['proposal_id'] != pid or candidate['repository'] != str(REPO.resolve())
                        or candidate['commit'] != current['reviewed_commit']
                        or candidate['target_old'] != current['target_old'] or candidate['target_ref'] != current['target_ref']
                        or (saved and (saved.get('subject') != candidate
                                       or saved.get('verification_id') != current['verification_id']))):
                    return None
                observed = _test_view(pid, gate.verify(_store(), candidate))
            except gate._FAILURES:
                return None
            if saved and saved.get('status') != 'running' and saved != {**observed, 'summary': saved.get('summary')}:
                return None
            if observed['status'] == 'running' or saved.get('status') == 'running':
                snapshot = saved if saved.get('status') == 'running' else observed
                row = _running(current, operation, snapshot, candidate).receipt
            else:
                # No historical running ACK can be proven, and the verified
                # tests have settled or lost their owner before publication.
                reason = T('selfdev.gate.held', pid=pid, state=observed['status'], detail='submit_interrupted')
                row = _record(current, operation, 'blocked', reason, tests=observed, status='proposed').receipt
    return row if row and forge_finish.proof(row) else None


class SubmitReply(forge_finish.Reply):
    """Current outcome, independent of arbitrary text and historical reviews."""
    def __new__(cls, text, *, status, receipt=None):
        if status not in {'merged', 'refused', 'unknown', 'running'}:
            raise ValueError('invalid submission status')
        value = super().__new__(cls, text, receipt)
        value.submission_status = status
        return value


def _reply(row):
    status = {'merged': 'merged', 'already_merged': 'merged', 'running': 'running',
              'pending': 'unknown', 'unknown': 'unknown'}.get(row['state'], 'refused')
    return SubmitReply(row['message'], status=status, receipt=row)


def _record(t, operation, state, message, **fields):
    row = _submit_record({**t, **fields}, operation, state, message)
    _update(t['id'], **fields, submit_operations={**t.get('submit_operations', {}), operation['operation_id']: row})
    return _reply(row)


def _running(t, operation, tests, candidate, **fields):
    message = json.dumps(dict(proposal_id=t['id'], proposal_status='proposed', running=True,
        status='running', verification_id=tests['verification_id'], tree_sha=candidate['tree_sha'],
        commit=candidate['commit'], message=tests['summary'], critic=fields.get('critic', t.get('critic', {}))),
        ensure_ascii=False)
    return _record(t, operation, 'running', message, **fields, tests=tests, status='proposed', notified=False, reason='')


def _critic(task_id, review_id, candidate, files):
    """Voluntary Forge evidence. An ID and a free-text verdict are not proof."""
    if not review_id:
        return {}
    info = dict(review_task_id=task_id, review_id=review_id, tree_sha=candidate['tree_sha'], state='stale')
    try:
        import forge_review
        state = forge_review.status(task_id, review_id)
        directory, record = forge_review._record(task_id, review_id)
        info['subject_sha256'] = record['subject_sha256']
        if (record['kind'] != 'review' or not record['review_task_id'] or record['review_task_id'] == task_id
                or state['subject_sha256'] != record['subject_sha256'] or state['current_eligibility'] != 'current'
                or state['stale_sources'] or not state['critics'] or any(
                    c.get('execution') != 'done' or not re.fullmatch('[a-f0-9]{64}', c.get('result_sha256') or '')
                    for c in state['critics'])):
            return info
        frozen = forge_review.validate_snapshot(directory, record['subject_sha256'])
        if frozen.get('scope') == 'proposal diff':
            import forge_review_diff
            forge_review_diff.assert_matches(candidate, frozen, record)
        else:
            rows = frozen['manifests']['candidate']
            selected = record.get('selected_paths')
            with gate.snapshot(REPO, candidate['tree_sha'], candidate['target_old']) as (root, names, _):
                if selected is None:
                    # A whole snapshot can prove a deletion via absence, but must
                    # not omit a private changed file and call the result complete.
                    if not set(files).intersection(names) <= rows.keys():
                        return info
                    if any(set(Path(path).parts) & forge_review.EXCLUDED for path in files):
                        return info
                elif not set(files) <= set(selected):
                    return info
                if rows != forge_review.inventory(root, selected):
                    return info
            # Legacy evidence can identify the selected files, not their base
            # or integration. Keep the verdict without claiming approval.
            return {**info, 'state': 'files_only', 'observed_verdict': state['verdict'],
                    'results': [c['result_sha256'] for c in state['critics']]}
        return {**info, 'state': 'current', 'verdict': state['verdict'],
                'results': [c['result_sha256'] for c in state['critics']]}
    except gate._FAILURES as exc:
        return {**info, 'detail': str(exc)[:250]}


_BLOCKING = object()


@contextmanager
def _coordinator_guard(pid, outer_operation, *, cleanup=False):
    """Direct decisions respect Forge writers and Stop even with no critic.

    Finish already owns the transaction. Never wait for its mutation lock
    while holding the proposal ledger: it takes these locks in reverse order.
    """
    if outer_operation is not None:
        yield ''
        return
    import forge
    owners = []
    for path in forge.TASKS_DIR.glob('*/task.json'):
        task = forge_runtime._read(path, {})
        if task.get('proposal_id') == pid:
            owners.append(path.parent.name)
    if not owners:
        yield ''
        return
    task_id = owners[0]
    with forge._mutation_lock(task_id, timeout=.1, create_task_dir=False) as beat:
        task = forge.get(task_id) or {}
        if (len(owners) != 1 or task.get('id') != task_id or task.get('proposal_id') != pid
                or not forge._owns_proposal(task, live_only=False)):
            yield 'proposal_owner_unconfirmed'
            return
        beat(forge._submit_lease())
        status = task.get('status')
        if status in forge.LIVE_TASK_STATUSES:
            reason = forge._finish_blocker(task_id)
        else:
            # A stopped queue is not proof of process exit. Conversely a
            # done task (finish without submit) may leave a proposal for a
            # separate decision. Stop still wins over that decision.
            action = forge_runtime._read(forge._task_dir(task_id)/'control.json', {}).get('action')
            if (task.get('finish_pending') or status not in ('done', 'abandoned', 'stopped')
                    or action == 'pause' or (not cleanup and (status == 'stopped' or action == 'stop'))):
                yield 'proposal_owner_unconfirmed'
                return
            reason = forge._shared_writer_reason(task_id, '')
        if not reason and (unfinished := forge._recovery_outstanding(task_id)):
            reason = ', '.join(unfinished)
        yield reason


@frame_language.pinned
@_serialized
def submit(pid: str, title: str, why: str = '', review: str = '', checked: str = '',
           override_reason: str = '', reviewer: str = '', review_task_id: str = '',
           review_id: str = '', skip_tests: bool = False, *, _execution=_BLOCKING, _operation=None) -> str:
    """Check an existing receipt or explicit skip. A replay observes only."""
    operation = _operation or forge_finish.identity('proposal', None if _execution is _BLOCKING else _execution)
    t = get(pid)
    if not t:
        return _reply(forge_finish.seal(operation, 'blocked', proposal_id=pid,
                                       message=T('selfdev.submit.unknown', pid=pid)))
    prior = submission_receipt(pid, operation)
    if prior:
        return _reply(recover_submission(pid, operation) or prior)
    if t.get('merge_intent'):
        outcome = _recover_merge(t)
        if not outcome['ok']:
            return _record(get(pid), operation, 'unknown', outcome['msg'])
        t = get(pid)
    if t['status'] not in ('building', 'proposed'):
        state = 'already_merged' if t['status'] == 'merged' else 'rejected'
        return _record(t, operation, state, T('selfdev.submit.closed', pid=pid, status=t['status']))
    problem = _review_problem(review, title, why)
    if problem or type(skip_tests) is not bool:
        if problem:
            _deny('proposal_review', 'submit', f'{pid}: {problem}')
            reason = T('selfdev.submit.review_refused', problem=problem, pid=pid)
        else:
            reason = T('selfdev.tests.bad_skip')
        if _operation or _execution is not _BLOCKING:
            return _record(t, operation, 'blocked', reason)
        return _reply(_submit_record(t, operation, 'blocked', reason))
    _record(t, operation, 'pending', T('selfdev.gate.unconfirmed', pid=pid, detail=operation['operation_id']))
    try:
        with _coordinator_guard(pid, _operation) as blocker:
            if blocker:
                return _record(get(pid), operation, 'blocked', T('selfdev.gate.busy', pid=pid, detail=blocker))
            reply = _submit_once(t, title, why, review, checked, override_reason, reviewer,
                                 review_task_id, review_id, operation, skip_tests)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        committed = submission_receipt(pid, operation)
        if committed and forge_finish.proof(committed):
            return _reply(committed)
        if (get(pid) or {}).get('merge_intent'):
            return _record(get(pid), operation, 'unknown', T('selfdev.gate.unconfirmed', pid=pid, detail=str(exc)))
        return _record(get(pid), operation, 'blocked', T('selfdev.gate.held', pid=pid, state='error', detail=str(exc)))
    if reply.receipt is not None:
        return reply
    if reply.submission_status == 'merged':
        reply.receipt = submission_receipt(pid, operation)
        return reply
    state = {'refused': 'blocked'}.get(reply.submission_status, reply.submission_status)
    return _record(get(pid), operation, state, str(reply))


def _submit_once(t, title, why, review, checked, override_reason, reviewer,
                 review_task_id, review_id, operation, skip_tests):
    pid = t['id']
    wt = worktree_path(pid)
    if not wt.exists():
        return SubmitReply(T('selfdev.submit.no_worktree', pid=pid), status='refused')
    candidate = gate.subject(REPO, wt, pid, TEST_TIMEOUT, checkpoint=f'proposal {pid}: {title.strip() or pid}')
    diff = ('diff', '--no-renames', '--no-ext-diff', '--no-textconv', candidate['target_old'], candidate['tree_sha'])
    files = [p for p in gate.git(REPO, *diff, '--name-only', '-z').split('\0') if p]
    if not files:
        return SubmitReply(T('selfdev.submit.no_changes'), status='refused')
    evidence = list(t.get('reviewer_evidence') or [])
    if str(reviewer or '').strip():
        observation = {'text': str(reviewer), **reviewer_gate(reviewer), 'verified': False,
                       'supplied_for_tree': candidate['tree_sha']}
        if not evidence or any(evidence[-1].get(k) != v for k, v in observation.items()):
            evidence.append({'at': _now(), **observation})
        _update(pid, reviewer=str(reviewer), reviewer_evidence=evidence)
    rg = evidence[-1] if evidence and evidence[-1].get('supplied_for_tree') == candidate['tree_sha'] else reviewer_gate('')
    critic = _critic(review_task_id or t.get('review_task_id'), review_id or t.get('review_id'), candidate, files)
    history = t.get('critic_history', [])
    if critic and (not history or history[-1] != critic):
        history = [*history, critic]
    reviewed = gate.git(REPO, *diff, '--binary')
    fp = _fingerprint(reviewed if 'GIT binary patch' in reviewed else gate.git(REPO, *diff))
    same_rejected = [x for x in _load()
                     if x.get("id") != pid and x.get("status") == "rejected"
                     and x.get("fingerprint") == fp]
    override_reason = str(override_reason or "").strip()
    if len(same_rejected) >= SAME_DIFF_REJECT_CAP and not override_reason:
        _update(pid, fingerprint=fp)
        _deny("proposal_review", "submit", f"{pid}: кап идентичных диффов ×{len(same_rejected)}")
        return SubmitReply(T('selfdev.submit.same_diff', count=f"{len(same_rejected)}"),
                           status='refused')
    stat = gate.git(REPO, *diff, '--stat').strip().splitlines()
    diffstat = stat[-1].strip() if stat else ""
    # Preserve the title across a crash, but never pair it with the preceding
    # build's test verdict or retarget that decision's application evidence.
    zone = zone_for(files)
    t = _update(pid, title=title.strip(), why=(why or t.get('why') or '').strip(),
                files=files, diffstat=diffstat, reason='',
                test_attempts=_attempt_history(t),
                test_observation={'status': 'unknown', 'tree_sha': candidate['tree_sha']})
    tests = _test_view(pid, _submitted_tests(t, candidate, skip_tests))
    fields = dict(
            review=review.strip(), checked=(checked or "").strip(), fingerprint=fp,
            reviewed_commit=candidate['commit'],
            zone=zone, override_reason=override_reason,
            reviewer=str(reviewer or t.get("reviewer") or ""), reviewer_evidence=evidence,
            review_task_id=critic.get('review_task_id', ''), review_id=critic.get('review_id', ''),
            target_ref=candidate['target_ref'], target_old=candidate['target_old'],
            submit_operation=operation, critic=critic, critic_history=history,
            verification_id=forge_finish.digest(candidate), skip_tests=skip_tests, test_observation=None)
    if test_status(tests) == 'not_run' or tests.get('detail') == 'previous_attempt':
        row = _submit_record({**t, **fields, 'tests': tests}, operation, 'blocked', tests['summary'])
        _update(pid, test_observation=tests,
                submit_operations={**t['submit_operations'], operation['operation_id']: row})
        return _reply(row)
    # Test observation and its running receipt have a single commit point.
    running = None
    if test_status(tests) == 'running':
        running = _running(t, operation, tests, candidate, **fields)
    else:
        _update(pid, **fields, tests=tests, status='proposed', notified=False, reason='')
    _journal(T('selfdev.journal.review', title=title.strip() or pid, pid=pid,
               review=review.strip()[:300])
             + (" | " + T('selfdev.journal.checked', checked=checked.strip()[:120])
                if (checked or "").strip() else ""))
    log.info("proposal %s submitted: zone=%s tests_status=%s files=%d",
             pid, zone, test_status(tests), len(files))

    if running is not None:
        return running
    if test_status(tests) == "timed_out":
        return SubmitReply(T('selfdev.gate.timeout', pid=pid, verification=tests['verification_id']), status='refused')

    if should_automerge(zone):
        # 26.09 immunity contract (по слову владельца): красные тесты — блок, не предупреждение.
        # Sovereign contract сохраняется: моё завершённое review — решение о мёрже, но
        # решение не может игнорировать красный гейт. ``override_reason`` — осознанный
        # именованный обход блока (provenance), а не молчаливая выдача красного в master.
        state0 = test_status(tests)
        if state0 == "failed" and not override_reason:
            _update(pid, status="proposed", reason=T('selfdev.reason.immunity_block'))
            # The journal tag stays canonical: the panel recognizes it literally.
            _journal("[иммунитет] " + T('selfdev.journal.immunity_block',
                                        title=title.strip() or pid, pid=pid))
            return SubmitReply(T('selfdev.submit.immunity_block', pid=pid, title=title.strip(),
                                 zone=f"{zone}", state=f"{state0}"), status='refused')
        if state0 not in ('passed', 'failed', 'skipped'):
            return SubmitReply(T('selfdev.gate.held', pid=pid, state=state0,
                                 detail=tests.get('detail', '')), status='refused')
        res = apply(pid, by="auto", override_reason=override_reason, _operation=operation)
        how = T('selfdev.submit.how', zone=f"{zone}")
        if res["ok"]:
            state = submission_receipt(pid, operation)['test_status']
            if state in ('passed', 'skipped'):
                proof = T('selfdev.proof.green' if state == 'passed' else 'selfdev.tests.skipped')
                if res.get('critic', {}).get('verdict') == 'clear':
                    proof += ", " + T('selfdev.proof.reviewer_approved')
                elif rg["status"] == "skip":
                    proof += ", " + T('selfdev.proof.reviewer_skipped', note=rg['note'][:80])
                elif rg["status"] == "ok":
                    proof += ", " + (T('selfdev.proof.critic_blocked')
                                     if rg.get("verdict") == "blocked"
                                     else T('selfdev.proof.critic_evidence'))
                elif not critic:
                    proof += ", " + T('selfdev.proof.no_reviewer')
            elif override_reason:
                proof = T('selfdev.proof.red_override', reason=override_reason)
            else:
                proof = T('selfdev.proof.red_notice')
            if critic:
                actual = res['critic']
                proof += ' ' + T('selfdev.gate.critic', review=actual.get('review_id') or '—',
                                 state=actual.get('verdict') or actual['state'])
            return SubmitReply(T('selfdev.submit.merged' , pid=pid, title=title.strip(), how=how,
                                 proof=proof, msg=f"{res['msg']}"), status='merged')
        if res.get('receipt'):
            return _reply(res['receipt'])
        return SubmitReply(T('selfdev.submit.merge_failed', pid=pid, how=how,
                             msg=f"{res['msg']}"), status='unknown' if get(pid).get('merge_intent') else 'refused')
    return SubmitReply(T('selfdev.submit.unknown_zone', pid=pid, title=title.strip(),
                         zone=f"{zone!r}"), status='refused')


@frame_language.pinned
@_serialized
def diff_text(pid: str, cap: int | None = 12000) -> str:
    """Review the actual proposed integration, including unstaged edits, without staging them."""
    t = get(pid)
    if not t:
        return ""
    wt = worktree_path(pid)
    if wt.exists():
        try:
            draft = gate.preview(REPO, wt, pid)
            out = gate.git(REPO, 'diff', '--no-renames', '--no-ext-diff', '--no-textconv',
                           draft['target_old'], draft['tree_sha'])
        except gate._FAILURES as exc:
            if cap is None:
                raise RuntimeError(T('selfdev.diff.subject_failed')) from exc
            return T('selfdev.diff.subject_failed') + ': ' + str(exc)[:400]
    else:
        result = _git('diff', '--no-ext-diff', '--no-textconv', f"{_main_branch()}...{t['branch']}")
        if cap is None and result.returncode != 0:
            raise RuntimeError(T('selfdev.diff.read_failed'))
        out = result.stdout
    # Карточка ограничена; внутренний рецензент получает весь предмет (cap=None).
    return out if cap is None else out[:cap] + (
        "\n" + T('selfdev.diff.cut') if len(out) > cap else "")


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
    main = main or _main_branch()
    probe = _git("merge-tree", "--write-tree", "--name-only", main, branch)
    lines = (probe.stdout or "").split("\n")
    tree = lines[0].strip() if lines else ""
    if probe.returncode == 1:
        hit = len([x for x in lines[1:] if x.strip()])
        return "conflict", T('selfdev.effect.conflict', count=f"{hit}")
    if probe.returncode != 0 or not tree:
        return "unknown", ""
    base = _git("rev-parse", f"{main}^{{tree}}").stdout.strip()
    if tree == base:
        return "noop", T('selfdev.effect.noop')
    stat = _git("diff", "--stat", base, tree).stdout.strip().splitlines()
    return "real", (stat[-1].strip() if stat else "")


def worktree_has_work(pid: str) -> bool:
    """Есть ли в рабочем дереве предложения несохранённая работа.

    ⚠ 13.08.2026, стоило ей целой задачи. `_cleanup` сносил дерево через `--force`, то
    есть «удали, даже если там правки». А правки там были: forge-воркер 36 итераций
    писал в этот worktree починку адресной отправки медиа и ещё не коммитил. Через
    минуту уборщик прошёл мимо, увидел ветку на HEAD, решил «пустая оболочка» и снёс
    дерево вместе с патчем. Задача закрылась как `abandoned` — «корень задачи пропал»,
    — а ей это досталось в виде «гномы не вернулись», и она записала это себе в ложь.

    Некоммитнутое — это работа. Уборщик не имеет права её оценивать.
    """
    wt = worktree_path(pid)
    try:
        wt.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        gate.proposal(REPO, wt, pid)
        probe = _git('-C', str(wt), 'status', '--porcelain', '-z', '--ignored', '--untracked-files=all')
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return True
    # An unreadable directory may produce a warning with a zero exit status.
    # Ignore only our own marker. _cleanup verifies its exact bytes again.
    return bool(probe.returncode or probe.stderr or probe.stdout not in ('', '!! .env\0'))


def _env_disposable(wt: Path) -> bool:
    """An ignored name alone never identifies our sandbox marker."""
    path = wt / '.env'
    try:
        st = path.lstat()
        return (stat.S_ISREG(st.st_mode) and st.st_size == len(_ENV_DECOY)
                and not getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                and path.read_bytes() == _ENV_DECOY)
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _cleanup(pid: str, drop_branch: bool, *, spare_live_work: bool = False) -> bool:
    """Убрать оболочку. -> False, если внутри лежит незакоммиченная работа.

    `spare_live_work` включает АВТОМАТИЧЕСКИЙ уборщик и только он. `apply` и `reject` —
    это её решение или решение владельца по конкретному предложению, названное вслух; там
    уборка санкционирована, и подменять её догадкой о содержимом дерева нельзя.
    Разница ровно в том, кто распорядился: человек или расписание.
    """
    if not spare_live_work:  # explicit reject already holds the coordinator lock
        return _remove_worktree(pid, drop_branch, force=True)
    try:
        with _coordinator_guard(pid, None, cleanup=True) as blocker:
            if blocker or worktree_has_work(pid):
                return False
            return _remove_worktree(pid, drop_branch, force=False)
    except (OSError, ValueError):
        log.warning('proposal %s cleanup deferred', pid, exc_info=True)
        return False


def _remove_worktree(pid, drop_branch, *, force):
    wt = worktree_path(pid)
    if wt.exists():
        try:
            gate.proposal(REPO, wt, pid)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            log.warning('proposal %s cleanup deferred: unconfirmed worktree', pid, exc_info=True)
            return False
        if not _env_disposable(wt):
            log.warning('proposal %s cleanup deferred: .env', pid)
            return False
        # Recheck at removal: a writer may have arrived since status.
        flags = ("--force",) if force else ()
        if _git("worktree", "remove", *flags, str(wt)).returncode:
            return False
    # `remove` unregisters this exact worktree. Pruning would affect unrelated
    # registrations (e.g. another drive temporarily absent from this machine).
    if drop_branch and _git("branch", "-D", f"proposal/{pid}").returncode:
        return False
    return True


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


@frame_language.pinned
@_serialized
def reconcile() -> dict:
    """Прибрать осиротевшие building-оболочки; восстановить титулы из бранч-коммитов.

    Рестарт посреди submit() (длинный гейт; рестарты штатны) оставлял титулованный
    коммит в ветке и безымянную building-запись — их накопилось десятки. Ничего не
    решает ЗА Praxis: беспредметные оболочки (нет ветки / пустой дифф) закрываются с
    честной причиной, титулованным возвращается имя + заметка в журнал; повторный
    submit с её ревью остаётся её решением."""
    closed = restored = described = spared = 0
    for row in _load():
        if row.get('merge_intent'):
            _recover_merge(row)
    main = _main_branch()
    at_work = _proposals_at_work()
    for t in [x for x in _load() if x.get("status") == "building"]:
        pid = str(t.get("id") or "")
        branch = str(t.get("branch") or f"proposal/{pid}")
        # Оболочка «после рестарта» и оболочка «за которой прямо сейчас работают»
        # выглядят одинаково: ветка на HEAD, диффа нет. Разница только во времени —
        # и раньше её никто не спрашивал. Живую задачу уборщик пропускает молча.
        if pid in at_work or worktree_has_work(pid):
            spared += 1
            continue
        branch_status = _git("rev-parse", "--verify", "-q", branch).returncode
        if branch_status not in (0, 1):
            spared += 1
            continue
        if branch_status == 1:
            if not _cleanup(pid, drop_branch=False, spare_live_work=True):
                spared += 1
                continue
            _update(pid, status="rejected", decided_by="auto",
                    reason=T('selfdev.reason.branch_gone'))
            closed += 1
            continue
        effect, stat = live_effect(branch, main)
        if effect == "noop":
            if not _cleanup(pid, drop_branch=True, spare_live_work=True):
                spared += 1
                continue
            _update(pid, status="rejected", decided_by="auto",
                    reason=T('selfdev.reason.noop'))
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
        told = (", " + T('selfdev.journal.described', count=f"{described}") if described else "")
        # Пропущенное называется вслух. Молчаливая уборка — это ровно тот случай, когда
        # «ничего не произошло» и «я снесла твою работу» печатаются одинаково.
        kept = (", " + T('selfdev.journal.spared', count=f"{spared}") if spared else "")
        _journal("[selfdev] " + T('selfdev.journal.reconcile', closed=f"{closed}",
                                  restored=f"{restored}", described=told, spared=kept))
        log.info("selfdev.reconcile: closed=%d restored=%d described=%d spared=%d",
                 closed, restored, described, spared)
    return {"closed": closed, "restored": restored, "described": described,
            "spared": spared}


def _recover_merge(t):
    """A missing receipt is not an instruction to try Git again."""
    intent = t['merge_intent']
    pid = t['id']
    try:
        candidate = intent['subject']
        operation = intent['submit_operation']
        old, source, tree = (candidate[k] for k in ('target_old', 'commit', 'tree_sha'))
        ref, head = gate.target(REPO)
        if (ref != candidate['target_ref'] or str(REPO.resolve()) != candidate['repository']
                or pid != candidate['proposal_id'] or candidate != t['tests']['subject']
                or forge_finish.digest(candidate) != t['verification_id']):
            raise ValueError('merge_subject_changed')
        expected = intent['merge_sha']
        history = gate.git(REPO, 'log', '--first-parent', '-256', '--format=%H', head).splitlines()
        if (expected not in history or gate.git(REPO, 'show', '-s', '--format=%P', expected).split() != [old, source]
                or gate.git(REPO, 'show', '-s', '--format=%T', expected).strip() != tree
                or not gate.git(REPO, 'show', '-s', '--format=%B', expected).strip().endswith(
                    '\nForge-Operation: ' + operation['operation_id'])):
            raise ValueError('merge_not_confirmed')
        if head == expected and gate.manifest(REPO, gate._names(REPO, tree)) != t['tests']['inputs_sha256']:
            raise ValueError('integrated_checkout_changed')
        if gate.target(REPO) != (ref, head):
            raise ValueError('target_moved')
    except gate._FAILURES as exc:
        return {'ok': False, 'msg': T('selfdev.gate.unconfirmed', pid=pid, detail=str(exc))}
    by = intent['by']
    fields = dict(status='merged', merge_commit=expected, decided_by=by, notified=by != 'auto',
                  merge_receipt=intent, merge_intent=None, override_reason=intent['override_reason'])
    # Atomically bind the operation and SHA *before* cleanup or restart.
    if intent.get('submit'):
        previous = submission_receipt(pid, operation)
        if not previous or previous['state'] not in ('pending', 'unknown'):
            raise ValueError('merge_operation_missing')
        receipt = _submit_record({**t, **fields}, operation, 'merged', 'merged: ' + expected)
        fields['submit_operations'] = {**t['submit_operations'], operation['operation_id']: receipt}
    _update(pid, **fields)
    try:
        gate.proposal(REPO, worktree_path(pid), pid)
        if gate.git(worktree_path(pid), 'rev-parse', 'HEAD').strip() == source:
            gate.clean(worktree_path(pid))
            # Never force-remove edits. Leave unknown ignored material intact.
            ignored = gate.git(worktree_path(pid), 'ls-files', '--others', '--ignored', '--exclude-standard', '-z')
            if (any(path and path != '.env' for path in ignored.split('\0'))
                    or not _env_disposable(worktree_path(pid))):
                raise ValueError('uncommitted_ignored_files')
            if not _git('worktree', 'remove', str(worktree_path(pid))).returncode:
                _git('update-ref', '-d', 'refs/heads/proposal/' + pid, source)
    except gate._FAILURES:
        log.warning('proposal %s cleanup deferred', pid, exc_info=True)
    actor = T('selfdev.actor.auto') if by == 'auto' else T('selfdev.actor.owner')
    override = intent['override_reason']
    _journal(T('selfdev.journal.merged', title=t.get('title') or pid, pid=pid, actor=actor,
               override=(f'; override: {override}' if override else '')))
    accepted = request_restart(f'proposal {pid} merged')
    return {'ok': True, 'merge_sha': expected, 'critic': t.get('critic', {}),
            'msg': T('selfdev.apply.merged') if accepted else T('selfdev.gate.restart', sha=expected)}


def _checked(t, override_reason):
    pid = t['id']
    candidate = gate.subject(REPO, worktree_path(pid), pid, TEST_TIMEOUT)
    saved = t['tests'] or {}
    if (candidate != saved.get('subject') or candidate['commit'] != t.get('reviewed_commit')
            or forge_finish.digest(candidate) != t.get('verification_id') or not t.get('review')):
        raise ValueError('verification_subject_changed')
    skipped = saved.get('status') == 'skipped' and t.get('skip_tests') is True
    tests = _submitted_tests(t, candidate, skipped)
    if not (tests['status'] == 'passed' or (skipped and tests['status'] == 'skipped')
            or (tests['status'] == 'failed' and override_reason)):
        _update(pid, test_observation=_test_view(pid, tests))
        raise ValueError('verification_' + tests['status'])
    if (saved.get('status') != 'running' and not (skipped and tests['status'] in ('passed', 'failed'))
            and saved != {**tests, 'summary': saved.get('summary')}):
        raise ValueError('verification_receipt_changed')
    return candidate, tests


@frame_language.pinned
@_serialized
def apply(pid: str, by: str = 'owner', override_reason: str = '', *, _operation=None) -> dict:
    """Owner and auto apply recheck the same evidence, including explicit skips."""
    t = get(pid)
    if not t:
        return {'ok': False, 'msg': T('selfdev.apply.unknown', pid=pid)}
    if t.get('merge_intent'):
        return _recover_merge(t)
    if t['status'] != 'proposed':
        return {'ok': False, 'msg': T('selfdev.apply.closed', status=t['status'])}
    try:
        with _coordinator_guard(pid, _operation) as blocker:
            if blocker:
                return {'ok': False, 'msg': T('selfdev.gate.busy', pid=pid, detail=blocker)}
            return _apply_current(pid, t, by, override_reason, _operation)
    except (OSError, ValueError) as exc:
        return {'ok': False, 'msg': T('selfdev.gate.held', pid=pid, state='blocked', detail=str(exc))}


def _apply_current(pid, t, by, override_reason, _operation):
    override_reason = str(override_reason or '').strip()
    try:
        candidate, tests = _checked(t, override_reason)
    except gate._FAILURES as exc:
        return {'ok': False, 'msg': T('selfdev.gate.held', pid=pid, state='blocked', detail=str(exc))}
    if by == "auto":
        try:
            import immune
            reviewed = gate.git(REPO, 'diff', '--no-ext-diff', '--binary', candidate['target_old'], candidate['tree_sha'])
            verdict, why = immune.review(reviewed, message=t.get("title") or "",
                                         reason=t.get("why") or "")
        except Exception:
            log.warning("иммунитет не отработал на %s — считаю warn", pid, exc_info=True)
            verdict, why = "warn", T('selfdev.immune.failed')
        _update(pid, immune={"verdict": verdict, "why": why})
        if verdict in {"red", "warn"}:
            _journal("[иммунитет] " + T('selfdev.journal.immune', verdict=f"{verdict}",
                                        title=f"{t.get('title') or pid}", pid=pid,
                                        why=f"{why}"))
            log.warning("иммунитет %s на %s: %s", verdict, pid, (why or "")[:120])
    try:
        # The optional opinion may have taken minutes. Recheck after it.
        critic = _critic(t.get('review_task_id'), t.get('review_id'), candidate, t['files'])
        history = t.get('critic_history', [])
        if critic and (not history or history[-1] != critic):
            history = [*history, critic]
        old, source, tree = (candidate[k] for k in ('target_old', 'commit', 'tree_sha'))
        gate.current_inputs(REPO, candidate, tests)
        added = gate.git(REPO, 'diff', '--no-renames', '--diff-filter=A', '--name-only', '-z', old, tree)
        if not forge_finish.added_paths_clear(REPO, added):
            raise ValueError('destination_occupied')
        operation = _operation or forge_finish.identity('proposal', None)
        title = t.get('title') or pid
        message = f"proposal {pid}: {title} (merged by {by})\n\nForge-Operation: {operation['operation_id']}"
        sha = gate.git(REPO, 'commit-tree', tree, '-p', old, '-p', source, '-m', message).strip()
        if _checked(t, override_reason) != (candidate, tests):
            raise ValueError('candidate_changed')
        intent = dict(subject=candidate, merge_sha=sha, by=by, override_reason=override_reason,
                      submit_operation=operation, submit=_operation is not None)
    except gate._FAILURES as exc:
        return {'ok': False, 'msg': T('selfdev.gate.held', pid=pid, state='blocked', detail=str(exc))}
    try:
        t = _update(pid, merge_intent=intent, critic=critic, critic_history=history, test_observation=None,
                    tests=_test_view(pid, tests))
        if gate.target(REPO) != (candidate['target_ref'], old):
            raise ValueError('target_moved_before_application')
    except gate._FAILURES as exc:
        # This process still owns both locks and has not called merge. Only
        # here can we retire the intent without proof of publication.
        msg = T('selfdev.gate.held', pid=pid, state='blocked', detail=str(exc))
        result = {'ok': False, 'msg': msg}
        t = get(pid)
        if t and t.get('merge_intent') == intent:
            if _operation is None:
                _update(pid, merge_intent=None)
            else:
                result['receipt'] = _record(t, operation, 'blocked', msg, merge_intent=None).receipt
        return result
    try:
        # Publish the precomputed two-parent commit, never recompute its tree.
        gate.git(REPO, 'merge', '--ff-only', '--no-overwrite-ignore', sha)
    except gate._FAILURES:
        # Even a timeout may have published. Keep the intent until proven.
        log.warning('proposal %s merge dispatch unconfirmed', pid, exc_info=True)
    return _recover_merge(t)


@frame_language.pinned
@_serialized
def reject(pid: str, reason: str = "", by: str = "owner") -> dict:
    """Отклонить: копия и ветка убираются, причина — ей в дневник (отказ — тоже сигнал)."""
    t = get(pid)
    if not t:
        return {"ok": False, "msg": T('selfdev.apply.unknown', pid=pid)}
    if t.get('merge_intent'):
        return {'ok': False, 'msg': T('selfdev.gate.unconfirmed', pid=pid, detail='merge_intent')}
    if t["status"] in ("merged", "rejected"):
        return {"ok": False, "msg": T('selfdev.apply.closed', status=f"{t['status']}")}
    try:
        with _coordinator_guard(pid, None, cleanup=True) as blocker:
            if blocker:
                return {'ok': False, 'msg': T('selfdev.gate.busy', pid=pid, detail=blocker)}
            _cleanup(pid, drop_branch=True)
            _update(pid, status="rejected", decided_by=by, reason=(reason or "").strip())
    except (OSError, ValueError) as exc:
        return {'ok': False, 'msg': T('selfdev.gate.busy', pid=pid, detail=str(exc))}
    title = t.get("title") or t.get("why") or pid
    _journal(T('selfdev.journal.rejected', title=f"{title}", pid=pid,
               reason=(f": {reason.strip()}" if reason.strip()
                       else " " + T('selfdev.journal.no_reason'))))
    log.info("proposal %s rejected: %s", pid, (reason or "")[:80])
    return {"ok": True, "msg": T('selfdev.reject.done')}


# --------------------------------------------------------------------------- #
#  Списки / уведомления / перезапуск
# --------------------------------------------------------------------------- #

@frame_language.pinned
def current_item(item: dict) -> dict:
    """Display observations only; never change the submitted decision or inspect Git here."""
    if item.get('status') == 'merged':
        return {**item, 'tests_basis': 'decision'}
    tests = item.get('test_observation') or item.get('tests') or {}
    if not tests:
        return {**item, 'tests_basis': 'last_observation'}
    label = T('selfdev.list.observation', tree=(tests.get('tree_sha') or '')[:12] or '—')
    return {**item, 'tests_basis': 'last_observation', 'tests_label': label,
            'verification_id': tests.get('verification_id'),
            'tests': {**tests, 'summary': label + ': ' + (tests.get('summary') or test_status(tests))}}


@frame_language.pinned
def all_items(limit: int = 30) -> list[dict]:
    return [current_item(t) for t in _load()[-limit:]]


@frame_language.pinned
def pending_review() -> list[dict]:
    return [current_item(t) for t in _load() if t.get("status") == "proposed"]


@frame_language.pinned
def unnotified() -> list[dict]:
    return [current_item(t) for t in _load() if t.get("status") in ("proposed", "merged") and not t.get("notified")]


def mark_notified(pid: str) -> None:
    _update(pid, notified=True)


@frame_language.pinned
def list_text() -> str:
    """Краткий список для её тула."""
    items = all_items(10)
    if not items:
        return T('selfdev.list.empty')
    out = []
    for t in items:
        tests = t.get("tests") or {}
        status = t.get("status")
        mark = (T(f"selfdev.list.status.{status}")
                if status in ("proposed", "merged", "rejected", "building") else status)
        state = test_status(tests)
        test_mark = (T(f"selfdev.list.tests.{state}")
                     if state in ('passed', 'failed', 'error', 'timed_out', 'not_run', 'skipped',
                                  'running', 'unknown', 'incomplete') else state)
        if t.get('tests_label'):
            test_mark = t['tests_label'] + ': ' + test_mark
        # Stored reasons are recorded prose and are shown exactly as written.
        out.append(T('selfdev.list.row', id=f"{t['id']}", status=f"{mark}",
                     title=f"{t.get('title') or t.get('why') or '—'}",
                     diffstat=t.get('diffstat') or T('selfdev.list.no_diff'),
                     tests=f"{test_mark}")
                   + (" — " + T('selfdev.list.reason', reason=f"{t['reason']}")
                      if t.get("reason") else ""))
    return "\n".join(out)


def request_restart(reason: str) -> bool:
    try:
        CONTROL_DIR.mkdir(parents=True, exist_ok=True)
        forge_runtime._atomic_bytes(RESTART_REQ, f"{_now()} {reason}".strip().encode())
        return True
    except Exception:
        log.warning("restart_request не записался", exc_info=True)
        return False


def restart_requested() -> str:
    try:
        return RESTART_REQ.read_text(encoding="utf-8").strip() if RESTART_REQ.exists() else ""
    except Exception:
        return ""


def clear_restart_request() -> None:
    try:
        RESTART_REQ.unlink(missing_ok=True)
    except Exception:
        log.debug("clear_restart_request не удался", exc_info=True)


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
