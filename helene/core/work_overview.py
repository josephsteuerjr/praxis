"""Private, manually invoked work inventory. No scheduling or writes.

Input is a trusted local copy or a quiescent tree, never an execution request.
A task being active, an approval on one review, and permission to resume are
different facts. Free text (including a coordinator's next_action) is neither
an instruction nor a key. Unknowns are reported, never silently promoted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections import Counter, defaultdict
from datetime import datetime, timezone

import frame_language
from pathlib import Path

from forge_outcome import Outcome
import work_receipts

UTC = timezone.utc
FORGE = Path(".forge/tasks")
TASK = r"[hw]?code-[0-9a-f]{8}"
REVIEW = r"review-[0-9a-f]{16}"
CARD = r"[a-z0-9][a-z0-9-]{0,63}"
ALARM = r"[0-9a-f]{8}"
HASH = r"[0-9a-f]{64}"
UNIT = {"agents": "agent", "verifications": "verify", "processes": "proc"}
CLOSED = {"done", "cancelled", "failed"}
OPEN = {"ready", "waiting", "blocked", "inbox", "running", "verifying"}
TERMINAL = {
    "agents": ("done", "failed", "stalled", "stopped", "timed_out", "error"),
    "processes": ("done", "failed", "stopped", "timed_out", "error"),
    "verifications": ("passed", "passed_with_skips", "failed", "stopped", "timed_out", "error", "stale"),
}
LIVE = {"starting", "running", "queued", "pending"}
MAX_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 8192


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _stamp(value):
    """Legacy tasks.when is naive on the current server, whose clock is UTC."""
    if isinstance(value, str) and len(value) <= 48:
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.year in (1, 9999):
                return None
            return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)
        except (ValueError, OverflowError):
            pass
    return None


def _pairs(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate key")
        result[k] = v
    return result


def _invalid_number(value):
    raise ValueError("nonfinite number")


def _json(raw):
    return json.loads(raw, object_pairs_hook=_pairs, parse_constant=_invalid_number)


def _mapping(v):
    return v if isinstance(v, dict) else {}


class _Files:
    """Bounded, explicit reads. Do not follow symlinks or Windows junctions.
    Paths, invalid keys and exception messages can contain private text.
    """
    def __init__(self, base, *, entry_budget=None):
        self.base = Path(base)
        self.problems = Counter()
        self.remaining = 512 * 1024 * 1024
        self.entry_budget = entry_budget

    def charge(self, size):
        if size > min(self.remaining, MAX_BYTES):
            self.warn("evidence", "overflow")
            return False
        self.remaining -= size
        return True

    def warn(self, source, kind="invalid"):
        self.problems[f"{source}.{kind}"] += 1

    def safe(self, rel, *, directory=False):
        path = self.base
        parts = ("memory", *Path(rel).parts)
        if any(p in (".", "..") or Path(p).anchor for p in parts):
            raise ValueError("invalid selector")
        for i, p in enumerate(("", *parts)):
            path = path / p
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
                raise ValueError("unsafe file")
            if i < len(parts) or directory:
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError("not a directory")
            elif not stat.S_ISREG(info.st_mode):
                raise ValueError("not a file")
        return path

    def ids(self, path, pattern, source, *, required=False, max_entries=MAX_ENTRIES):
        try:
            result = []
            with os.scandir(self.safe(path, directory=True)) as entries:
                for i, entry in enumerate(entries):
                    if i >= max_entries or self.entry_budget == 0:
                        self.warn(source, "overflow")
                        return []
                    if self.entry_budget is not None:
                        self.entry_budget -= 1
                    if _matches(pattern, entry.name):
                        result.append(entry.name)
            return sorted(result)
        except FileNotFoundError:
            if required:
                self.warn(source, "absent")
        except (OSError, ValueError):
            self.warn(source)
        return []

    def present(self, path, source="control"):
        try:
            self.safe(path)
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            self.warn(source)
        return True

    def load(self, path, source, form="object", *, required=False, expected_hash=None):
        try:
            f = self.safe(path)
            maximum = min(MAX_BYTES, self.remaining)
            if f.stat().st_size > maximum:
                self.warn(source, "overflow")
                return None
            with f.open("rb") as handle:
                raw = handle.read(maximum + 1)
            self.remaining -= len(raw)
            if len(raw) > maximum:
                self.warn(source, "overflow")
                return None
            if expected_hash is not None and expected_hash != hashlib.sha256(raw).hexdigest():
                self.warn(source, "digest")
                return None
            if form == "header":
                start, header, _ = raw.decode("utf-8").replace("\r\n", "\n").split("---\n", 2)
                if start:
                    raise ValueError("frontmatter")
                data = _pairs((k.strip(), _json(v)) for k, _, v in
                              (line.partition(":") for line in header.split('\n') if line.strip()))
            elif form == "events":
                data = [_json(line) for line in raw.splitlines() if line.strip()]
            else:
                data = _json(raw)
            if form in {"events", "list"}:
                if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
                    raise ValueError("bad list")
            elif not isinstance(data, dict):
                raise ValueError("bad object")
            return data
        except FileNotFoundError:
            if required:
                self.warn(source, "absent")
        except (OSError, ValueError, RecursionError, OverflowError):
            self.warn(source)
        return None


def _unit_outcome(category, task, uid, req, receipt):
    """A reported result, never proof of custody, health or qualification."""
    status = receipt.get("status")
    if (status not in TERMINAL[category] or req.get("status") == "queued"
            or receipt.get("id", uid) != uid or receipt.get("task_id", task) != task
            or (category == "agents" and receipt.get("agent_id", uid) != uid)
            or (req.get("generation") and receipt.get("generation") != req["generation"])):
        return "unknown"
    if category == "processes" and req.get("remote"):
        # Remote commands publish an observation of the backend operation
        # rather than the local supervisor's 'finished' timestamp.
        scope = {"hcode": "host", "wcode": "windows"}.get(task.partition("-")[0])
        if not scope or req.get("scope") != scope or receipt.get("scope") != scope:
            return "unknown"
        if receipt.get("prelaunch_refused") is True and status == "failed":
            return status
        if (_mapping(receipt.get("remote_result")).get("ok") is not True
                or not req.get("remote_id") or req["remote_id"] != receipt.get("remote_id")):
            return "unknown"
    elif not _stamp(receipt.get("finished")):
        return "unknown"
    return status


def _units(fs, task, category, *, linked=False, metadata_only=False):
    base = FORGE / task / category
    result = []
    for uid in fs.ids(base, UNIT[category] + r"-[0-9a-f]{8}", category):
        p = base / uid
        req = fs.load(p / "request.json", category, required=True) or {}
        state = "unknown"
        receipt = None
        if req.get("id") != uid or req.get("task_id") != task:
            fs.warn(category, "identity")
        else:
            stop = fs.load(p / "stop.json", category)
            receipt = fs.load(p / "result.json", category,
                              expected_hash=(stop or {}).get("result_sha256"))
            stopping = fs.present(p / "stop-request.json", category)
            if ((stopping or fs.present(p / "stop.json", category))
                    and (not stop or stop.get("state") != "settled"
                         or not _matches(HASH, stop.get("result_sha256")))):
                state = "unknown"
                receipt = None
            elif isinstance(receipt, dict):
                state = _unit_outcome(category, task, uid, req, receipt)
            elif not stopping and not stop and not fs.present(p / "result.json", category):
                status_file = "progress.json" if category == "agents" else "state.json"
                progress = fs.load(p / status_file, category) or {}
                candidate = progress.get("status")
                if category == "agents" and candidate in (None, "observed"):
                    candidate = req.get("status")
                if isinstance(candidate, str) and candidate in LIVE:
                    state = candidate
        entry = {"id": uid, "task": task, "state": state}
        if metadata_only:
            # Only the observed status; validating the raw logs belongs to
            # the explicit receipt reader, never to the agenda census.
            result.append(entry)
            continue
        if category == "agents" and linked and receipt:
            fact = work_receipts.recover(fs.base, task, uid, read_limit=fs.charge)
            outcome = Outcome.read(fact)
            if outcome.can_finish_wait and fact["kind"] == "worker":
                entry.update(state=fact["forge_status"], **outcome.fields())
            else:
                entry.update(state="unknown", observed=state)
        if category == "verifications":
            # A backlink alone is not evidence. Keep a bare status as an
            # observation by id, never as an attributed result.
            pending = state in LIVE
            inspect = work_receipts.lookup if pending else work_receipts.recover
            fact = inspect(fs.base, task, uid, read_limit=fs.charge)
            outcome = Outcome.read(fact)
            if fact["verified"] and (pending or outcome.can_finish_wait):
                entry.update(review_id=fact["review_id"], subject_sha256=fact["subject_sha256"],
                             root=fact["root"], **outcome.fields())
                if not pending:
                    entry["state"] = fact["status"]
            elif not pending:
                observed = (receipt or {}).get("status")
                entry.update(state="unknown", observed=observed if observed in TERMINAL[category] else state)
        result.append(entry)
    return result


def _reviews(fs, tid, tasks, *, metadata_only=False):
    """Only collapse independently corroborated child links. A critic result
    is not the author's decision. A test result is not release qualification.
    """
    rows = []
    for rid in fs.ids(FORGE / tid / "reviews", REVIEW, "reviews"):
        where = FORGE / tid / "reviews" / rid
        record = fs.load(where / "record.json", "reviews", required=True) or {}
        sha = record.get("subject_sha256")
        if (record.get("id") != rid or record.get("task_id") != tid or
                (metadata_only and record.get("schema") != 1) or
                record.get("kind") != "review" or not _matches(HASH, sha)):
            fs.warn("reviews", "identity")
            continue
        subject = fs.load(where / "subject.json", "subject", required=True, expected_hash=sha)
        if (not subject or subject.get("schema") != 1 or subject.get("task_id") != tid
                or subject.get("id") != rid):
            fs.warn("reviews", "subject_unverified")
            continue
        decision = fs.load(where / "author-disposition.json", "disposition")
        state = "unknown" if fs.present(where / "author-disposition.json", "disposition") else "open"
        if decision is not None:
            if (decision.get("subject_sha256") == sha and
                    decision.get("decision") in ("reject", "accept", "override", "defer")):
                state = decision["decision"]
            else:
                fs.warn("disposition", "identity")
        entry = {"id": rid, "root": tid, "subject_sha256": sha, "decision": state}
        if state not in ("open", "unknown"):
            stamp = decision.get("critic_evidence_sha256")
            entry["decision_digest"] = stamp if _matches(HASH, stamp) else None
        if isinstance(record.get("units"), list):
            entry["pending_admission"] = [u["id"] for u in record["units"]
                                          if isinstance(u, dict) and _matches(r"agent-[0-9a-f]{8}", u.get("id"))
                                          and u.get("status") in ("reserved", "unknown")]
        previous = record.get("previous_review_id")
        if previous is not None and previous != "":
            if _matches(REVIEW, previous):
                entry["previous_review_id"] = previous
            else:
                fs.warn("reviews", "invalid_predecessor")
                entry["previous_review_id"] = "invalid"
        reviewer = record.get("review_task_id")
        if reviewer:
            child = tasks.get(reviewer, {}) if _matches(TASK, reviewer) else {}
            if (reviewer != tid and child.get("coordinator_task_id") == tid
                    and child.get("coordinator_review_id") == rid
                    and _mapping(child.get("self_review")).get("subject_sha256") == sha):
                entry["review_task"] = reviewer
            else:
                fs.warn("reviews", "unlinked")
        plan = _mapping(record.get("verification"))
        stand = plan.get("task_id")
        if stand:
            child = tasks.get(stand, {}) if _matches(TASK, stand) else {}
            if (stand != tid and child.get("coordinator_task_id") == tid
                    and child.get("coordinator_review_id") == rid
                    and (not metadata_only or (plan.get("schema") == 1 and plan.get("root")
                         and plan["root"] == child.get("root") and not child.get("self_review")
                         and _matches(HASH, plan.get("candidate_sha256"))))):
                entry["verify_task"] = stand
            else:
                fs.warn("verify", "unlinked")
        rows.append(entry)
    if metadata_only:
        # A live agenda must not walk frozen trees or probe critic custody.
        return rows
    # Facts by ID remain useful even when no unique revision order exists.
    for entry in rows:
        if not entry.get("review_task"):
            continue
        fact = work_receipts.review_status(fs.base, tid, entry["id"], read_limit=fs.charge)
        outcome = Outcome.read(fact)
        if (outcome.can_finish_wait and fact["root"] == tid
                and fact["subject_sha256"] == entry["subject_sha256"]
                and fact["review_task_id"] == entry["review_task"]
                and fact["review_id"] == entry["id"]):
            entry.pop("pending_admission", None)
            entry["outcome"] = fact["verdict"]
            entry.update(outcome.fields())
            if "decision_digest" in entry:
                saved = entry["decision_digest"]
                if not saved or saved != fact.get("critic_evidence_sha256"):
                    entry["decision_note"] = ("решение по другому составу ответов" if saved else
                                              "состав ответов при решении не подтверждён")
    return rows


def _tasks(fs, *, inventory=False):
    tasks = {}
    for tid in fs.ids(FORGE, TASK, "forge", required=not inventory):
        if inventory:
            tasks[tid] = {"status": "unknown"}
        data = fs.load(FORGE / tid / "task.json", "forge", required=True)
        if data is None:
            continue
        if data.get("id") != tid or data.get("status") not in (
                "active", "submitted", "lost", "done", "stopped", "abandoned", "cancelled", "failed"):
            fs.warn("forge", "identity")
            continue
        tasks[tid] = {k: data[k] for k in (
            "status", "priority", "proposal_id", "coordinator_task_id",
            "coordinator_review_id", "self_review") if k in data}
        tasks[tid]["linked"] = bool(data.get("linked_work"))
        if inventory:
            tasks[tid].update(root=data.get("root"), finish_unknowns=bool(data.get("finish_unknowns")),
                              at=_stamp(data.get("updated")) or _stamp(data.get("created")))
    return tasks


PHASES = {
    "reporting": (7, ""),
    "ready": (10, "Есть результат по принятой работе. Нужен разбор перед выбором следующего шага."),
    "active": (15, "Работа принята. Видимая фаза не доказывает, что процесс запущен."),
    "waiting": (48, "Зафиксировано ожидание. Новый запуск не следует из таймера."),
    "deferred": (52, "Отложено тобой."),
    "blocked": (54, "Названо препятствие. Нужны сведения об изменении условий."),
    "uncertain": (7, "Исход не установлен. Сначала нужна сверка."),
    "done": (90, "По карточке работа завершена."),
    "dropped": (90, "Работа снята."),
}


def _alias(key):
    # Legacy slugs can contain words from a private title.
    return "ref-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _lifecycle(fs, rows):
    by_root = {}
    for row in rows:
        row = _mapping(row)
        root = row.get("root_id")
        phase = row.get("phase")
        revision = row.get("revision")
        count = row.get("pending_count", 0)
        if (not _matches(r"code-[0-9a-f]{8}", root) or row.get("id", "linked-" + root) != "linked-" + root
                or not isinstance(phase, str) or phase not in PHASES or
                type(revision) is not int or revision <= 0 or type(count) is not int or count < 0):
            fs.warn("lifecycle")
            continue
        if root in by_root:
            fs.warn("lifecycle", "conflict")
            by_root[root] = {"phase": "uncertain"}
        else:
            by_root[root] = {"phase": phase, "revision": revision, "pending_count": count,
                             **({"report": row.get("report_state"), "decision": row.get("report_revision")}
                                if phase == "reporting" else {}),
                             **({"return_barrier": row["return_barrier"]} if row.get("return_barrier") else {}),
                             "reserved": bool(row.get("reserved_run")),
                             "delivery": row.get("delivery_state", ""),
                             "condition": "pending" if row.get("condition_state") == "pending" else "",
                             "findings": {key: sha for key, sha in _mapping(row.get("findings")).items()
                                          if _matches(REVIEW, key) and _matches(HASH, sha)}}
    return by_root


def _item(rank, ident, kind, state, reason, refs, **facts):
    return dict(rank=rank, id=ident, kind=kind, state=state, reason=reason, refs=refs, **facts)


def _forge_state(life, fence, units, reviews, has_checkpoint, task_status, incomplete):
    phase = life.get("phase")
    if fence in ("pause", "stop"):
        return 50, fence, "Остановка Forge." if fence == "stop" else "Пауза Forge."
    if phase == "reporting":
        return 7, phase, frame_language.text("work.linked.reporting")
    if phase == "uncertain" and life.get("delivery") == "retryable":
        return 7, phase, "Ответ не получен. Для новой попытки выбери continue."
    if phase == "uncertain" and life.get("delivery") == "needs_reconciliation":
        return 7, phase, "Доставка приостановлена. Проверь источник и ход перед reconcile."
    if phase in ("deferred", "blocked", "done", "dropped", "uncertain"):
        rank, why = PHASES[phase]
        if phase == "deferred" and life.get("condition") == "pending":
            why = "Отложено тобой. Условие возврата не изменилось."
        return rank, phase, why
    if incomplete or task_status not in ("active", "submitted"):
        return 25, "uncertain", "Состояние источников требует сверки."
    if "unknown" in units or any(r["decision"] == "unknown" for r in reviews):
        return 18, "uncertain", "Есть незавершённая или неподтверждённая запись."
    if life.get("reserved"):
        return 44, "reserved", "Для возврата уже выделен ход. Его исход требует сверки."
    if phase == "ready":
        rank, why = PHASES[phase]
        return rank, phase, why
    if has_checkpoint and not phase:
        if reviews and all(r["decision"] == "reject" for r in reviews):
            return (24, "checkpoint",
                    "Рассмотренные версии отклонены. Решение сохранено у координатора.")
        return 24, "checkpoint", "Есть запись координатора. Для выбора шага нужна сверка с ней."
    if any(k in LIVE for k in units):
        return 43, "running", "Есть запись о выполняемом шаге. Живость процесса не проверялась."
    if phase:
        rank, why = PHASES[phase]
        return rank, phase, why
    if task_status == "submitted":
        return 49, "submitted", "Есть отметка о передаче. Итог ещё не подтверждён."
    if reviews and all(r["decision"] == "reject" for r in reviews):
        return 31, "rejected", "Все рассмотренные версии отклонены. Продолжение требует решения."
    if units:
        return 32, "recorded", "Есть результаты. Принятие всей работы не установлено."
    return 60, "unconfirmed", "Статус active сам по себе не подтверждает текущую работу."


def _chain(reviews):
    """Only a single unbroken chain of distinct subjects has version numbers."""
    if len({r["id"] for r in reviews}) != len(reviews):
        return []
    successors = {}
    for review in reviews:
        key = review.get("previous_review_id") or ""
        if key in successors:
            return []
        successors[key] = review
    if len({r["subject_sha256"] for r in reviews}) != len(reviews):
        return []
    chain, key = [], ""
    while key in successors:
        row = successors.pop(key)
        chain.append(row)
        key = row["id"]
    return [] if successors else chain


def _headline(reviews, checks, state, fallback, findings=None):
    # Never displace a pause or infer an author's choice from their free text.
    if not reviews or state not in {"running", "checkpoint", "ready", "rejected",
                                    "active", "waiting", "recorded", "submitted"}:
        return fallback
    return _review_fact(reviews, checks, fallback, findings)


def _review_path(reviews, partial):
    return [] if partial else _chain(reviews)


def _belongs(review, check):
    return (review.get("verify_task") == check["task"]
            and check.get("root") == review.get("root")
            and check.get("review_id") == review["id"]
            and check.get("subject_sha256") == review["subject_sha256"]
            and (check["state"] in LIVE or check.get("can_finish_wait")))


def _review_fact(reviews, checks, fallback, findings=None):
    chain = _chain(reviews)
    if not chain:
        return "Порядок редакций не подтверждён. " + fallback
    n = len(chain)
    last = chain[-1]
    label = {1: "первой", 2: "второй", 3: "третьей"}.get(n, f"{n}-й")
    outcome = last.get("outcome")
    if outcome == "findings":
        first = f"Пришло ревью {label} версии. Есть замечания."
    elif outcome == "clear":
        first = f"Ревью {label} версии завершено."
    elif outcome == "insufficient":
        first = f"Получен итог ревью {label} версии. Недостаточно доказательств."
    else:
        first = f"Завершение ревью {label} версии не подтверждено."
        if (findings or {}).get(last["id"]) == last["subject_sha256"]:
            first += " В карточке этой версии есть замечания."
    first += {"reject": " Версия отклонена.", "accept": " Ревью принято автором.",
              "defer": " Решение по ревью отложено.",
              "override": " Решение принято с отступлением от ревью."}.get(last["decision"], "")
    if last.get("decision_note"):
        first += " Внимание, " + last["decision_note"] + "."
    if not outcome and last["decision"] == "open" and fallback:
        first += " " + fallback
    if not checks:
        return first
    if len(checks) > 1:
        return first + " Проверок несколько. Первыми показаны проверки новейших подтверждённых версий."
    v = checks[0]
    linked = [i for i, r in enumerate(chain, 1) if _belongs(r, v)]
    name = {"passed_with_skips": "Проверка с пропусками", "failed": "Неудачная проверка",
            "passed": "Успешная проверка"}.get(v["state"], "Проверка")
    if len(linked) != 1:
        return first + f" {name} без подтверждённой связи с версией."
    i = linked[0]
    if i == n and v["state"] in LIVE:
        return first + " Проверка этой версии ещё идёт."
    where = "этой" if i == n else "предыдущей" if i == n - 1 else f"{i}-й"
    return first + f" {name} относится к {where} версии."


def private_overview(base, ctx):
    """Explicit my_agenda read. No materialization, timer, or model."""
    if (os.getenv("PRAXIS_WORK_OVERVIEW") != "1" or ctx is None or
            ctx.scope != "owner" or ctx.principal_id != "praxis:self"):
        return ""
    # A rolled-back pilot can leave a signed card. Read it through the same
    # bounded, link-safe path as other records, without entering the pump.
    fs, cards = _Files(base), []
    for root in fs.ids(Path("work/linked"), r"code-[0-9a-f]{8}", "linked"):
        import work_lifecycle
        row = fs.load(Path("work/linked") / root / "TASK.md", "linked", form="header", required=True)
        if row is not None:
            try:
                cards.append(work_lifecycle.view(work_lifecycle.validate(row, root)))
            except (KeyError, TypeError, ValueError, AttributeError, IndexError):
                fs.warn("linked")
    report = collect(base, now=datetime.now(UTC), limit=6, lifecycle=cards)
    report["issues"].update(fs.problems)
    decisions = {c["root_id"]: c["last_decision"] for c in cards}
    return "\n" + render(report, decisions=decisions) + "\n"


def _families(fs, tasks, roots, life, *, metadata_only=False):
    by_root, incomplete = {}, set()
    # A child created on a different task must have exactly one parent.
    parents = defaultdict(list)
    for tid in sorted(roots):
        before = sum(fs.problems.values())
        by_root[tid] = _reviews(fs, tid, tasks, metadata_only=metadata_only)
        if sum(fs.problems.values()) != before:
            incomplete.add(tid)
        for review in by_root[tid]:
            for key in ("review_task", "verify_task"):
                if key in review:
                    parents[review[key]].append(tid)
    joins = defaultdict(set)
    children = set()
    for child, refs in parents.items():
        if len(refs) == 1 and refs[0] not in parents and child not in life:
            joins[refs[0]].add(child)
            children.add(child)
        else:
            fs.warn("forge", "ambiguous")
            incomplete.update([child, *refs])
    return by_root, joins, children, incomplete


def _forge(fs, life, items, counts, proposals):
    tasks = _tasks(fs)
    counts["forge"] = dict(Counter(t["status"] for t in tasks.values()))
    active = {tid for tid, t in tasks.items() if t["status"] == "active"}
    roots = active | {tid for tid, t in tasks.items() if t["status"] == "submitted"} | set(life)
    by_root, joins, children, incomplete = _families(fs, tasks, roots, life)
    counts["forge_joined_active"] = len(active & children)
    counts["forge_roots"] = len(roots - children)
    for tid in sorted(roots - children):
        t = tasks.get(tid, {})
        row = life.get(tid, {})
        before = sum(fs.problems.values())
        base = FORGE / tid
        control = fs.load(base / "control.json", "control") or {}
        checkpoint = fs.load(base / "coordinator-checkpoint.json", "checkpoint") or {}
        revision = checkpoint.get("revision")
        if checkpoint and (checkpoint.get("task_id") != tid or
                           type(revision) is not int or revision <= 0):
            fs.warn("checkpoint", "identity")
            revision = None
        if fs.present(base / "control.json") and control.get("action") not in ("pause", "stop", "resume"):
            fs.warn("control", "unknown")
        counts_by_kind, units, verifications, workers = {}, Counter(), [], []
        for category in UNIT:
            rows = [unit for key in [tid, *sorted(joins[tid])]
                    for unit in _units(fs, key, category, linked=tasks.get(key, {}).get("linked"))]
            counts_by_kind[category] = dict(Counter(x["state"] for x in rows))
            units.update(counts_by_kind[category])
            if category == "verifications":
                verifications = rows
            if category == "agents":
                workers = rows
        partial = (tid in incomplete or sum(fs.problems.values()) != before or
                   bool(t.get("self_review") or t.get("coordinator_task_id")))
        reviews = by_root[tid]
        rank, state, why = _forge_state(row, control.get("action"), units, reviews, revision,
                                        t.get("status", "missing"), partial)
        ordered = bool(_review_path(reviews, tid in incomplete))
        if reviews and not ordered and state not in ("pause", "stop", "deferred", "blocked"):
            why = "Порядок редакций не подтверждён. " + why
        elif ordered:
            why = _headline(reviews, verifications, state, why, row.get("findings"))
        processes = counts_by_kind["processes"]
        if state == "recorded" and processes and not workers and not reviews and not verifications:
            rank, state = 71, "commands"
            why = (f"Записано команд — {sum(processes.values())}, с ошибками — "
                   f"{processes.get('failed', 0) + processes.get('error', 0)}. "
                   "Осталось ли поручение, по этим записям неясно.")
        refs = [f"forge/{tid}"]
        if row:
            refs.append("linked/" + tid + "@" + str(row.get("revision", "?")))
        if revision:
            refs.append("checkpoint/" + str(revision))
        proposal = t.get("proposal_id")
        if _matches(ALARM, proposal) and proposal in proposals:
            refs.append("proposal/" + proposal)
        if state in ("done", "dropped") and not row.get("pending_count"):
            counts["closed_work"] = counts.get("closed_work", 0) + 1
            continue
        items.append(_item(rank, tid, "forge", state, why, refs, work=row,
                           notification="urgent" if t.get("priority") == "urgent" else "normal",
                           units=counts_by_kind, linked=sorted(joins[tid]), reviews=reviews,
                           verifications=verifications, workers=workers, partial=partial, ordered=ordered))


def _prior_states(fs, ids):
    """Read only manifests of runs named by a bound alarm's card.

    The scheduler uses run_is_terminal, not the work card's 'blocked' flag.
    A manifest is a diagnostic hint, not authority to allocate another run.
    """
    if not isinstance(ids, list) or len(ids) > 128:
        fs.warn("runs", "identity")
        return {"unknown": 1}
    if not ids:
        return {}
    buckets = fs.ids("runs", r"[0-9]{4}-[0-9]{2}", "runs", required=True)
    result = Counter()
    for rid in ids:
        if not _matches(r"run-[0-9]{8}T[0-9]{12}Z-[a-f0-9]{8}", rid):
            fs.warn("runs", "identity")
            result["unknown"] += 1
            continue
        hits = []
        for bucket in buckets:
            path = Path("runs") / bucket / rid / "manifest.json"
            if fs.present(path, "runs"):
                hits.append(path)
        m = (fs.load(hits[0], "runs", required=True) or {}) if len(hits) == 1 else {}
        state = m.get("status")
        if (_mapping(m.get("context")).get("run_id") != rid or not isinstance(state, str)
                or state not in CLOSED | {"blocked", "in_doubt", "paused", "pending", "running"}):
            fs.warn("runs", "unresolved")
            state = "unknown"
        result[state] += 1
    return dict(result)


def _work_store(fs, now, items, counts):
    cards = {}
    runs = {}
    frozen = set()
    for wid in fs.ids(Path("work/tasks"), CARD, "cards", required=True):
        if re.fullmatch(r'case-[0-9a-f]{32}', wid):
            continue  # Room-local commitments have their own scoped reader.
        card = fs.load(Path("work/tasks") / wid / "TASK.md", "cards", "header", required=True)
        if not card:
            continue
        state = card.get("status")
        if (card.get("id") != wid or card.get("schema") != "praxis.work.card.v1" or
                not isinstance(state, str) or state not in CLOSED | OPEN):
            fs.warn("cards", "identity")
            continue
        cards[wid] = state
        runs[wid] = card.get("run_ids", [])
        if card.get("frozen_by_her") is True:
            frozen.add(wid)
    counts["cards"] = dict(Counter(cards.values()))
    counts["cards_frozen"] = len(frozen)
    ready = sorted(_alias(key) for key, state in cards.items() if state == "ready" and key not in frozen)
    if ready:
        items.append(_item(39, "ready", "cards", "check",
                           f"Карточек в статусе ready — {len(ready)}. Нужна сверка с текущим решением.",
                           ["work/tasks"], aliases=ready[:6]))
    jobs = fs.load("tasks.json", "alarms", "list", required=True) or []
    pending, timed = Counter(), []
    signals, previous = defaultdict(list), {}
    duplicates = Counter(a["id"] for a in jobs if _matches(ALARM, a.get("id")))
    for a in jobs:
        aid, wid = a.get("id"), a.get("work_id")
        if a.get("status") not in ("pending", "focus_pending"):
            if a.get("claim") and wid:
                pending["retained_claim"] += 1
            continue
        if (not _matches(ALARM, aid) or duplicates[aid] != 1 or
                a.get("kind") not in ("message", "note", "window", "wake", "email") or
                bool(wid) != (a["status"] == "focus_pending") or (wid and not _matches(CARD, wid))):
            fs.warn("alarms")
            continue
        pending["open"] += 1
        if wid:
            pending["bound"] += 1
            if cards.get(wid) not in OPEN:
                pending["conflict"] += 1
                signals["conflict"].append(aid)
                continue
            if a.get("kind") not in ("wake", "window") or a.get("author") != "praxis" or a.get("recur"):
                fs.warn("alarms", "authority")
                continue
            if wid not in previous:
                previous[wid] = _prior_states(fs, runs[wid])
            if set(previous[wid]) - CLOSED:
                pending["prior_run"] += 1
                signals["prior_run"].append(aid)
                continue
        dep, receipt = a.get("after_forge"), _mapping(a.get("forge_result"))
        if dep or receipt:
            if (not wid or not isinstance(dep, list) or len(dep) != 2 or not _matches(TASK, dep[0])
                    or not _matches(r"agent-[a-f0-9]{8}", dep[1]) or a.get("after_run")
                    or (receipt and [receipt.get("task_id"), receipt.get("agent_id")] != dep)):
                fs.warn("alarms", "identity")
                continue
            if receipt and (receipt.get("status") not in TERMINAL["agents"] or
                            not _matches(HASH, receipt.get("result_sha256"))):
                pending["unconfirmed"] += 1
                signals["unconfirmed"].append(aid)
                continue
        if a.get("claim") or a.get("after_run") or (dep and not receipt):
            pending["conditional"] += 1
            continue
        if wid and (cards[wid] == "blocked" or wid in frozen):
            pending["check_condition"] += 1
            signals["check_condition"].append(aid)
            continue
        at = _stamp(a.get("when"))
        if a.get("when") and not at:
            fs.warn("alarms", "time")
        elif not at and a.get("recur"):
            pending["without_time"] += 1
        elif not at or at <= now:
            pending["elapsed"] += 1
            signals["elapsed"].append(aid)
        else:
            timed.append((at, aid, bool(a.get("recur"))))
    if timed:
        pending["scheduled"] = len(timed)
    counts["alarms"] = dict(pending)
    counts["bound_prior_runs"] = dict(sum((Counter(v) for v in previous.values()), Counter()))

    def refs(key):
        return ["tasks.json/" + aid for aid in sorted(signals[key])[:3]]

    if pending["unconfirmed"]:
        items.append(_item(17, "unconfirmed", "alarm", "uncertain",
                           "Есть возврат без установленного результата исполнителя. Нужна сверка.",
                           refs("unconfirmed")))
    if pending["prior_run"]:
        prior = counts["bound_prior_runs"]
        states = ", ".join(sorted(set(prior) - CLOSED))
        items.append(_item(42, "prior", "cards", "held",
                           f"Для возврата нужен завершённый ход. Статус по манифестам — {states}. "
                           f"Таких возвратов — {pending['prior_run']}.",
                           refs("prior_run") + ["work/tasks", "runs"]))
    if pending["check_condition"]:
        items.append(_item(46, "condition", "cards", "check",
                           f"Возвратов к заблокированной или отложенной работе — {pending['check_condition']}. "
                           "Нужна сверка прежнего условия.",
                           refs("check_condition") + ["work/tasks"]))
    if pending["conflict"]:
        items.append(_item(42, "conflict", "cards", "uncertain",
                           f"Возвратов без открытой карточки — {pending['conflict']}.",
                           refs("conflict") + ["work/tasks"]))
    if pending["elapsed"]:
        items.append(_item(28, "elapsed", "alarm", "check",
                           f"Возвратов по времени или без срока — {pending['elapsed']}. Нужна сверка.",
                           refs("elapsed")))
    if timed:
        when, aid, recurring = min(timed)
        label = "Повторяющееся" if recurring else "Разовое"
        local = when.astimezone().strftime("%d.%m %H:%M")
        items.append(_item(58, aid, "alarm", "scheduled",
                           f"{label} напоминание {local}. Всего предстоящих — {len(timed)}.",
                           ["tasks.json/" + aid], schedule=[
                               dict(id=ident, when=at.isoformat(), recurring=repeat)
                               for at, ident, repeat in sorted(timed)[:6]]))
    n = sum(x in OPEN for x in cards.values())
    if n:
        items.append(_item(78, "cards", "cards", "inventory",
                           f"Открыто карточек — {n}. Статус карточки не подтверждает готовность к запуску.",
                           ["work/tasks"]))


def _signals(fs, now, items, counts, *, inventory=False):
    ledger = fs.load(".state/telegram_followups.json", "followups", required=True) or {}
    entries = ledger.get("items", [])
    if not isinstance(entries, list):
        fs.warn("followups")
        entries = []
    pending = notice = 0
    for row in entries:
        if not isinstance(row, dict):
            fs.warn("followups")
            continue
        if row.get("status") == "answered" and row.get("notify_owner") is True:
            if not row.get("notified_at") and not row.get("notice_skipped"):
                notice += 1
        if row.get("status") == "pending":
            until = row.get("expires_at")
            if until is None or (type(until) in (int, float) and until > now.timestamp()):
                pending += 1
    counts["followups"] = {"pending_outbound": pending, "owner_notices": notice}
    if notice:
        items.append(_item(5, "notify", "followup", "decision",
                           f"Получен ответ. Нет отметки об уведомлении владельца по {notice} нитям.",
                           [".state/telegram_followups.json"]))
    if pending:
        items.append(_item(84, "sent", "followup", "waiting",
                           f"Ожидается ответ собеседника по {pending} исходящим сообщениям.",
                           [".state/telegram_followups.json"]))
    inbox = fs.load(".state/unanswered.json", "unanswered", required=True) or {}
    counts["unanswered_markers"] = len(inbox)
    if inbox:
        items.append(_item(72, "unanswered", "followup", "inventory",
                           f"Отметок без ответа — {len(inbox)}. Давность и актуальность требуют сверки.",
                           [".state/unanswered.json"]))
    mail = fs.load("mailbox.json", "mail", required=True) or {}
    counts["mail"] = {k: sum(_mapping(m).get("status") == k for m in mail.values())
                      for k in ("new", "drafted", "approved", "send_unknown")}
    if inventory:
        counts['mail']['sending'] = sum(_mapping(m).get('status') == 'sending' for m in mail.values())
    if counts["mail"]["send_unknown"] or counts['mail'].get('sending'):
        items.append(_item(8, "mail", "mail", "uncertain",
                           "В почте есть отправки с неизвестным исходом. Нужна сверка.",
                           ["mailbox.json"]))
    pulse = fs.load(".state/social_pulse.json", "pulse")
    if pulse is not None:
        seen = pulse.get("mailbox_seen")
        if isinstance(seen, list) and all(isinstance(s, str) for s in seen):
            hashes = set(seen)
            counts["mail"]["outside_seen"] = sum(
                _mapping(m).get("status") in ("new", "drafted", "approved")
                and isinstance(m.get("hash"), str) and m["hash"] not in hashes
                for m in mail.values())
        else:
            fs.warn("pulse")
    ps = fs.load("proposals.json", "proposals", "list", required=True) or []
    proposals = {}
    for v in ps:
        if _matches(ALARM, v.get("id")) and v.get("status") in ("proposed", "building"):
            proposals[v["id"]] = v["status"]
    counts["proposals"] = dict(Counter(proposals.values()))
    proposed = counts["proposals"].get("proposed", 0)
    if proposed:
        items.append(_item(75, "proposals", "proposals", "inventory",
                           f"Предложений со статусом proposed — {proposed}. Актуальность не проверена.",
                           ["proposals.json"]))
    return proposals


def _maintenance(fs, now, items, counts):
    record = fs.load(".state/sleep.json", "maintenance")
    if record is None:
        return
    stamp = record.get("last_run_ts")
    if not (type(stamp) in (float, int) and 0 < stamp <= now.timestamp()):
        fs.warn("maintenance", "time")
        return
    age = int((now.timestamp() - stamp) // 3600)
    ok = record.get("last_ok_ts") == stamp and not record.get("last_error")
    counts["maintenance"] = {"night_age_hours": age, "night_ok": ok}
    if not ok or age >= 48:
        reason = ("Успех последнего ночного цикла не подтверждён." if not ok else
                  "Отметка ночного цикла старше двух суток. Нужна сверка с расписанием.")
        items.append(_item(73, "night", "maintenance", "check", reason, [".state/sleep.json"]))


def _interests(fs, items, counts):
    # Only metadata counts. Do not import a ledger that could repair its
    # projection on open or promote episodic text to a current instruction.
    desires = {}
    for event in fs.load("desires/events.jsonl", "desires", "events", required=True) or []:
        key = event.get("desire_id")
        state = _mapping(event.get("state"))
        if (event.get("schema") != "praxis.desire.event.v1" or
                not _matches(r"desire-[A-Za-z0-9][A-Za-z0-9._:-]{0,91}", key) or
                state.get("status") not in ("active", "latent", "blocked", "satisfied", "released")):
            fs.warn("desires")
            continue
        desires[key] = state["status"]
    counts["desires"] = dict(Counter(desires.values()))
    active = counts["desires"].get("active", 0)
    if active:
        items.append(_item(62, "active", "desires", "option",
                           f"Активных намерений — {active}. Их следующий шаг требует отдельного выбора.",
                           ["desires/events.jsonl"]))
    opened = set()
    for event in fs.load("notes/events.jsonl", "notes", "events", required=True) or []:
        key = event.get("note_id")
        if (event.get("schema") != "praxis.authored_note.event.v1" or
                not _matches(r"note-[A-Za-z0-9][A-Za-z0-9._:-]{0,91}", key)):
            fs.warn("notes")
            continue
        if event.get("event_type") in ("written", "closed"):
            opened.discard(key)
        if (event.get("event_type") == "written" and event.get("scope") == "global"
                and event.get("kind") in ("note", "question")):
            opened.add(key)
    counts["global_notes"] = len(opened)
    if opened:
        items.append(_item(86, "notes", "notes", "option",
                           f"Глобальных заметок и вопросов — {len(opened)}. Это ориентиры для выбора.",
                           ["notes/events.jsonl"]))


def collect(base: Path, *, now: datetime, limit: int = 6, lifecycle=(), labels=None) -> dict:
    """Summarise a local copy under base/memory without executing app code.

    lifecycle must be pre-validated summaries from work_lifecycle.list_cards.
    labels is an optional, trusted operator-written ID-to-short-title mapping.
    Neither titles nor instructions are derived from messages, logs or goals.
    """
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if type(limit) is not int or limit < 0:
        raise ValueError("limit must be a nonnegative integer")
    now = now.astimezone(UTC)
    items, counts = [], {}
    fs = _Files(base)
    controls = [name for name in (".panic", ".control/autonomy-paused.json") if fs.present(name)]
    if controls:
        items.append(_item(0, "stop", "control", "hold",
                           "Есть сигнал остановки или паузы владельца.", controls))
    life = _lifecycle(fs, lifecycle)
    proposals = _signals(fs, now, items, counts)
    _forge(fs, life, items, counts, proposals)
    _work_store(fs, now, items, counts)
    _interests(fs, items, counts)
    _maintenance(fs, now, items, counts)
    # A published label is explicitly external annotation, never agent intent.
    for row in items:
        label = _mapping(labels).get(row["id"])
        if label is not None:
            if not _matches(r"[\w .«»(),—…!?+-]{1,70}", label):
                raise ValueError("unsafe overview label")
            row["label"] = label
        if controls and row["kind"] != "control":
            row["held"] = True
    items.sort(key=lambda x: (x["rank"], x["kind"], x["id"]))
    return {"schema": "praxis.work.overview.v1", "as_of": now.isoformat(),
            "items": items[:limit], "omitted": max(0, len(items) - limit),
            "counts": counts, "issues": dict(sorted(fs.problems.items())),
            "controls": controls}


def _decision_line(choice, moment):
    if choice is None:
        return "Решение о продолжении не записано."
    verbs = {"continue": "Ты решила продолжить", "defer": "Отложено тобой",
             "block": "Ты отметила препятствие", "resume": "Ты возобновила работу",
             "finish": "Ты завершила дело", "drop": "Ты сняла дело"}
    verb = verbs.get(choice.get("action"))
    when = _stamp(choice.get("at"))
    if not verb or not when or choice.get("unverified"):
        return "Запись о решении требует сверки."
    local = when.astimezone()
    fmt = "в %H:%M" if local.date() == moment.date() else "%d.%m.%Y в %H:%M"
    stamp = local.strftime(fmt)
    if choice["action"] == "defer" and choice.get("condition") == "met":
        return f"Пауза снята: условие возврата выполнено. Ты отложила дело {stamp}."
    text = verb + " " + stamp + "."
    if choice["action"] == "defer":
        text += {"pending": " Условие возврата не изменилось.",
                 "cancelled": " Ожидаемая работа отменена. Пауза сохранена.",
                 "unknown": " Состояние паузы требует сверки."}.get(choice.get("condition"), "")
    return text


def _pilot_lines(row, choice, moment):
    # Disposition of a reviewed version and a decision about the whole task are independent.
    state, fact = row["state"], row["reason"]
    if state in ("deferred", "blocked"):
        fact = "Работа на паузе." if state == "deferred" else "Отмечено препятствие."
    if row["reviews"]:
        chain = _review_path(row["reviews"], not row.get("ordered"))
        if chain:
            last = chain[-1]
            findings = row["work"].get("findings", {})
            if (last.get("outcome") or last["decision"] in ("reject", "accept", "defer", "override")
                    or findings.get(last["id"]) == last["subject_sha256"]):
                verdict = _review_fact(row["reviews"], row["verifications"], "", findings)
                # An unresolved worker or a reserved turn does not erase a separate review.
                keep = state in ("pause", "stop", "uncertain", "reserved", "done", "dropped")
                fact = verdict + (" " + fact if keep else "")
    return fact, _decision_line(choice, moment)


def render(report: dict, *, decisions=None) -> str:
    """Human-readable private shadow view of a trusted collect() result."""
    moment = datetime.fromisoformat(report["as_of"]).astimezone()
    if frame_language.language() != "ru":
        # Keep machine status and IDs stable across languages. The projection
        # intentionally excludes arbitrary task prose, prompts and evidence.
        lines = [frame_language.text("work.inventory", time=moment.isoformat(timespec="minutes"))]
        for item in report["items"]:
            facts = {key: item[key] for key in ("id", "kind", "state", "refs", "schedule") if key in item}
            for kind in ("reviews", "verifications", "workers"):
                if item.get(kind):
                    facts[kind] = [{k: obj[k] for k in ("id", "state", "execution", "review_id",
                                   "decision", "outcome", "pending_admission", "can_finish_wait") if k in obj}
                                   for obj in item[kind][:6]]
            decision = (decisions or {}).get(item["id"])
            if decision:
                facts["decision"] = {key: decision[key] for key in ("action", "at", "condition", "unverified")
                                     if key in decision}
            lines.append(json.dumps(facts, ensure_ascii=False))
        lines.append(json.dumps(dict(issues=report["issues"], controls=bool(report["controls"]),
                                     omitted=report["omitted"]), ensure_ascii=False))
        return "\n".join(lines)
    rows = [f"Частный обзор · {moment:%d.%m.%Y %H:%M %z} · без запуска"]
    if report["issues"]:
        faults = dict(report["issues"])
        missing = []
        for key, name in (("cards.absent", "карточек"), ("forge.absent", "задач Forge")):
            if key in faults:
                missing.append(f"{name} — {faults.pop(key)}")
        if missing:
            rows.append("Не найдены ожидаемые файлы · " + " · ".join(missing) + ".")
        if faults:
            rows.append(f"Неполные данные · ошибок чтения или сверки — {sum(faults.values())}.")
    if report["controls"] and not report["items"]:
        rows.append("Есть сигнал остановки или паузы владельца.")
    for idx, row in enumerate(report["items"], 1):
        refs = " · ".join(row["refs"])
        header = f"{idx}. " + (row["label"] + " · " if "label" in row else "")
        fact, decision = row["reason"], ""
        if decisions is not None and row["kind"] == "forge" and (row["reviews"] or row["work"]):
            fact, decision = _pilot_lines(row, decisions.get(row["id"]), moment)
        if decision and row["state"] in ("deferred", "blocked"):
            fact, decision = decision, fact
        rows.append(f"{header}{fact} [{refs}]")
        if decision:
            rows.append("   " + decision)
        if row["kind"] == "forge":
            details = []
            if row["reviews"]:
                n = len(row["reviews"])
                rejected = sum(x["decision"] == "reject" for x in row["reviews"])
                details.append(f"ревью {n}, решений об отклонении {rejected}")
                for review in row["reviews"]:
                    if review.get("pending_admission"):
                        details.append(review["id"] + " — допуск критиков не подтверждён для "
                                       + ", ".join(review["pending_admission"]))
                if not row.get("ordered"):
                    for review in row["reviews"]:
                        label = {"reject": "отклонено", "accept": "принято", "defer": "отложено",
                                 "override": "принято с отступлением"}.get(review["decision"], "")
                        outcome = {"findings": "Есть замечания.", "clear": "без замечаний",
                                   "insufficient": "недостаточно данных"}.get(review.get("outcome"), "")
                        if label or outcome:
                            labels = (label, outcome, review.get("decision_note"))
                            details.append(review["id"] + " — " + ", ".join(filter(None, labels)))
            if row["workers"]:
                workers = [w for w in row["workers"] if w["task"] == row["id"]]
                details.append(f"исполнителей основной задачи {len(workers)}")
                for worker in workers:
                    if worker.get("can_finish_wait"):
                        label = {"succeeded": "завершил работу", "failed": "ошибка",
                                 "cancelled": "остановлен"}.get(worker["execution"], "исход требует сверки")
                        details.append(worker["id"] + " — " + label)
                if row["units"]["agents"].get("unknown"):
                    details.append("есть неподтверждённый исход")
            if row["verifications"]:
                chain = _review_path(row["reviews"], not row.get("ordered"))
                ordinal = {r["id"]: n for n, r in enumerate(chain, 1)}
                checks = []
                by_id = {r["id"]: r for r in row["reviews"]}
                for v in row["verifications"]:
                    match = by_id.get(v.get("review_id"))
                    if not match or not _belongs(match, v):
                        match = None
                    checks.append((ordinal.get(match["id"], 0) if match else 0, match, v))
                checks.sort(key=lambda triple: -triple[0])
                for n, match, v in checks[:2]:
                    note = " по отклонённой версии" if match and match["decision"] == "reject" else ""
                    if n:
                        note += f" · версия {n} ({match['id']})"
                    elif match:
                        note = " у " + match["id"]
                    else:
                        note = " · связь с версией не подтверждена"
                    status = {"passed_with_skips": "завершена с пропусками", "passed": "пройдена",
                              "running": "есть отметка о запуске", "failed": "не прошла",
                              "unknown": "исход не подтверждён"}.get(v["state"], v["state"])
                    if v.get("observed") and v["observed"] != "unknown":
                        status = "отметка " + v["observed"] + ", принадлежность не подтверждена"
                    details.append(v["id"] + note + " — " + status)
                if len(checks) > 2:
                    details.append(f"ещё проверок вне строки: {len(checks)-2}")
            if row["work"].get("pending_count"):
                details.append("новых событий " + str(row["work"]["pending_count"]))
            if details:
                rows.append("   " + " · ".join(details))
    if report["omitted"]:
        c = report["counts"]
        rows.append(f"Осталось вне сводки — {report['omitted']}.")
        rows.append(f"Всего · дел Forge {c['forge_roots']} · открытых карточек "
                    f"{sum(n for k, n in c['cards'].items() if k in OPEN)} · "
                    f"будильников {c['alarms'].get('open', 0)} · "
                    f"активных намерений {c['desires'].get('active', 0)}.")
    if len(rows) == 1:
        rows.append("Среди прочитанных источников нет сигналов для показа.")
    return "\n".join(rows)
