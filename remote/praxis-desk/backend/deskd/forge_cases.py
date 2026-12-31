"""Small read-only index for the Praxis phone. The full roster is opt-in.

Only public-to-Forge fields go to a paired device. Never serialize a work
card, its history, address, waits, raw result, prompt or delivery receipt.
No runtime imports, evaluations, writes, journal replay or process probes.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import forge_reader as forge, forge_snapshot, phone_activity

TASK = re.compile(r"[hw]?code-[0-9a-f]{8}")
ROOT = re.compile(r"code-[0-9a-f]{8}")
UNIT = re.compile(r"(?:agent|verify|proc)-[0-9a-f]{8}")
REVIEW = re.compile(r"review-[0-9a-f]{16}")
SCHEMA = "praxis.work.linked.pilot.v2"
PHASES = {"active", "blocked", "ready", "waiting", "deferred", "uncertain", "done", "dropped"}
CHOICES = {"continue", "block", "resume", "defer", "finish", "drop"}
DELIVERY = {"idle", "ready", "presented", "reserved", "settled", "needs_reconciliation", "retryable"}
VERDICTS = {"clear", "insufficient", "findings"}
STATUS = forge._TERMINAL | forge._IN_PROGRESS | {
    "active", "submitted", "unknown", "succeeded", "observed", "stop_pending", "skipped"}
INVALID = (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError)
PAGE = 12
MAX_LINKED = 32


def _check(value):
    if not value:
        raise forge.ReadError("Не удалось сверить запись Forge", 409)


def _enum(value, allowed, fallback="unknown"):
    return value if isinstance(value, str) and value in allowed else fallback


def _id(value, pattern=TASK):
    return value if isinstance(value, str) and pattern.fullmatch(value) else ""


def _path(root, *parts):
    path = root
    for part in parts:
        path = path / (part if part == ".forge" else forge.identity(part))
        info = path.lstat()
        _check(not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 1024)
    return path


def _raw(root, *parts, limit=2_000_000):
    path = _path(root, *parts)
    info = path.lstat()
    _check(stat.S_ISREG(info.st_mode) and info.st_size <= limit)
    with path.open("rb") as f:
        data = f.read(limit + 1)
    _check(len(data) == info.st_size)
    return data


def _object(pairs):
    result = dict(pairs)
    _check(len(result) == len(pairs))
    return result


def _read(root, *parts, **kw):
    data = json.loads(_raw(root, *parts, **kw), object_pairs_hook=_object)
    _check(isinstance(data, dict))
    return data


def _digest(data):
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _text(value, limit):
    """Only short labels from the allowed source. Suppress credentials and private paths."""
    if not isinstance(value, str) or re.search(
            r"(?i)(?:bearer\s|authorization\b|(?:key|password|token|secret|credential|cookie|пароль|токен)"
            r"[\s'\x22]*[=:]|-----BEGIN |(?:sk|dk)-[\w-]{12,}|(?:^|[/\\])(?:private|\.env|\.ssh)(?:[/\\\s]|$)"
            r"|(?:^|\s)[a-z]+://\S*[@?]|[\w-]{60,})", value):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _time(value):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d[T ][0-9:.+Z-]{5,32}", value):
        return value
    return ""


def _task(root, tid):
    _check(_id(tid))
    row = _read(root, tid, "task.json", limit=262144)
    _check(row.get("id") == tid)
    return row


def _card(tree, task):
    tid = task["id"]
    proof = dict(task["linked_work"])
    seal = proof.pop("seal")
    _check(proof["schema"] == SCHEMA and proof["root_id"] == tid and _digest(proof) == seal
           and proof["goal"] == task["goal"])
    data = _raw(tree, "memory", "work", "linked", tid, "TASK.md", limit=4_000_000)
    header, sep, _ = data.decode().partition("\n---\n")
    _check(sep and header.startswith("---\n"))
    row = _object([(k, json.loads(v, object_pairs_hook=_object))
                   for line in header[4:].split("\n") for k, _, v in [line.partition(":")]])
    digest = row.pop("state_sha256")
    _check(_digest(row) == digest and row["schema"] == SCHEMA and row["root_id"] == tid
           and row["id"] == "linked-" + tid and row["start_seal"] == seal
           and type(row["revision"]) is int and row["revision"] == len(row["history"])
           and row["revision"] > 0 and row["phase"] in PHASES)
    return row


def _decision(card, owner):
    # Same identity checks as work_lifecycle.last_decision. Never fall back to
    # an older choice if the newest record has no matching direct receipt.
    for i, entry in reversed(list(enumerate(card["history"], 1))):
        if entry.get("action") not in CHOICES:
            continue
        origin = entry.get("origin") or {}
        key = _digest([origin.get("run_id"), origin.get("call_id")])
        call = card["calls"].get(key) or {}
        receipt = call.get("receipt") or {}
        if not (entry["revision"] == i and entry.get("evidence_scope") == "authored decision only"
                and origin.get("tool") == "coding_session" and origin.get("call_key") == key
                and origin.get("run_id") and origin.get("call_id") and call.get("origin") == origin
                and receipt.get("id") == card["id"] and receipt.get("root_id") == card["root_id"]
                and all(receipt.get(k) == entry.get(k) for k in
                        ("action", "revision", "phase", "target", "resume_on", "evidence_scope"))
                and _time(entry.get("at")) and dt.datetime.fromisoformat(entry["at"]).tzinfo):
            return {"action": "unverified"}
        basis = []
        for k in entry.get("results", []):
            item = card["results"].get(k) or {}
            if item.get("decision") == key and item.get("shown") and not item.get("superseded"):
                fact = _fact(item["fact"], card["root_id"])
                if fact:
                    basis.append(fact)
        out = {"action": entry["action"], "revision": i, "at": entry["at"], "basis": basis[:8]}
        if owner:
            out["reason"] = _text(entry.get("reason"), 1000)
        return out
    return None


def _fact(fact, tid):
    if not (fact.get("root") == tid and fact.get("verified") is True and fact.get("can_finish_wait") is True):
        return None
    kind = _enum(fact.get("kind"), {"review", "worker", "verification", "verify", "process"})
    item = _id(fact.get("item"), REVIEW if kind == "review" else UNIT)
    if not item or kind == "unknown":
        return None
    return dict(kind=kind, item=item, status=_enum(fact.get("status"), STATUS),
                execution=_enum(fact.get("execution"), STATUS),
                verdict=_enum(fact.get("verdict"), VERDICTS, "") if kind == "review" else "")


def _work(card, owner, detail):
    tid = card["root_id"]
    results = []
    for item in card["results"].values():
        if item.get("superseded"):
            continue
        fact = _fact(item["fact"], tid)
        if fact:
            results.append(dict(fact, shown=bool(item.get("shown")), decided=bool(item.get("decision"))))
    waits = []
    for wait in card["waits"].values():
        if wait.get("root") == tid and wait.get("verified") is True:
            waits.append(dict(kind=_enum(wait.get("kind"), {"worker", "review", "verify", "verification", "process"}),
                              item=_id(wait.get("item"), UNIT) or _id(wait.get("item"), REVIEW)))
    return dict(phase=card["phase"], author=_enum(card.get("author_phase"), PHASES),
                revision=card["revision"], updated=_time(card.get("updated_at")),
                delivery=_enum(card.get("delivery_state"), DELIVERY),
                decision=_decision(card, owner and detail), waits=waits[:12], waiting=len(card["waits"]),
                results=results[-40:] if detail else [], result_count=len(results),
                findings=sum(r["verdict"] == "findings" for r in results),
                failed=sum(r["execution"] in {"failed", "error", "timed_out"} for r in results))


def _directories(path, pattern, limit=16384):
    rows = []
    try:
        with os.scandir(path) as entries:
            for e in entries:
                if pattern.fullmatch(e.name) and e.is_dir(follow_symlinks=False):
                    info = e.stat(follow_symlinks=False)
                    _check(not getattr(info, "st_file_attributes", 0) & 1024)
                    rows.append((info.st_mtime_ns, e.name))
                    _check(len(rows) <= limit)
    except FileNotFoundError:
        pass
    return [name for _, name in sorted(rows, reverse=True)]


def _actors(folder, detail):
    """No recovery, logs, outputs or full tree here. An active task isn't a live worker."""
    now = dt.datetime.now(dt.timezone.utc)
    rows = []
    for kind in ("agents", "verifications", "processes"):
        try:
            ids = _directories(_path(folder, kind), UNIT)
        except FileNotFoundError:
            continue
        for uid in ids[:24 if detail else 6]:
            unit = _path(folder, kind, uid)
            status = "unknown"
            reason = ""
            try:
                finished = (unit / "result.json").exists()
                if finished and not detail:
                    continue
                req = _read(unit, "request.json")
                _check(req.get("task_id") == folder.name and req.get("id") == uid)
                if (unit / "stop.json").exists() and _read(unit, "stop.json").get("state") in {"pending", "unresolved"}:
                    status = "stop_pending"
                elif finished:
                    result = _read(unit, "result.json", limit=1024 * 1024)
                    _check(result.get("task_id", folder.name) == folder.name and
                           result.get("agent_id", uid) == uid)
                    status = _enum(result.get("status"), forge._TERMINAL)
                    reason = forge._finish_reason(status, result)
                else:
                    status = _enum(req.get("status"), {"queued", "paused", "pending"})
                    if req.get("status") in {"running", "starting", "finishing"}:
                        live = _read(unit, "liveness.json")
                        age = (now - dt.datetime.fromisoformat(live["observed_at"])).total_seconds()
                        if (live.get("schema") == 1 and live.get("state") == "alive" and -5 <= age < 15
                                and live.get("task_id") == folder.name and live.get("unit_id") == uid
                                and req.get("supervisor_pid") and req.get("process_identity")
                                and all(req[k] == live.get(k) for k in ("supervisor_pid", "process_identity"))):
                            status = "running"
            except INVALID:
                status = "unknown"
            rows.append(dict(kind=kind, id=uid, status=status, reason=reason))
    return rows


def _summary(tree, root, task, detail=False, owner=False):
    tid = task["id"]
    status = _enum(task.get("status"), STATUS)
    linked = bool(task.get("linked_work"))
    result = dict(id=tid, title=_text(task.get("goal"), 400 if detail else 130),
                  kind="review" if task.get("self_review") else "work", status=status,
                  updated=_time(task.get("updated")) or _time(task.get("created")), linked=linked)
    if linked:
        try:
            result["work"] = _work(_card(tree, task), owner, detail)
        except INVALID:
            result["unverified"] = True
    if detail or linked or status in {"active", "submitted"}:
        actors = _actors(_path(root, tid), detail)
        result.update(running=sum(a["status"] == "running" for a in actors),
                      queued=sum(a["status"] in {"queued", "pending", "paused"} for a in actors))
        if detail:
            result["actors"] = actors
    return result


def overview(tree, before=""):
    tree = Path(tree).resolve()
    try:
        root = _path(tree, "memory", ".forge", "tasks")
    except FileNotFoundError:
        return dict(items=[], more="", skipped=0, linked_more=False)
    try:
        linked = _directories(_path(tree, "memory", "work", "linked"), ROOT)
    except FileNotFoundError:
        linked = []
    # One directory listing, only open the visible page and pinned cases.
    # No assertion of completeness about processes outside this selection.
    pinned = list(dict.fromkeys(linked[:MAX_LINKED] + list(forge_snapshot.candidates(tree))))
    recent = [tid for tid in _directories(root, TASK) if tid not in pinned]
    if before:
        _check(before in recent)
        recent = recent[recent.index(before) + 1:]
    items, skipped = [], 0
    for tid in ([] if before else pinned) + recent[:PAGE]:
        try:
            items.append(_summary(tree, root, _task(root, tid)))
        except INVALID:
            skipped += 1
    return dict(items=items, skipped=skipped, more=recent[PAGE-1] if len(recent) > PAGE else "",
                linked_more=len(linked) > MAX_LINKED)


def _review(root, tid, rid):
    """Bind links in both directions. No verdict inferred from a child's exit."""
    folder = _path(root, tid, "reviews", rid)
    record = _read(folder, "record.json")
    _check(record["id"] == rid and record["task_id"] == tid and record["kind"] == "review"
           and record["schema"] == 1)
    digest = record["subject_sha256"]
    subject = _raw(folder, "subject.json", limit=4_000_000)
    _check(hashlib.sha256(subject).hexdigest() == digest)
    identity = json.loads(subject, object_pairs_hook=_object)
    _check(identity["id"] == rid and identity["task_id"] == tid and identity["schema"] == 1)
    result = {"id": rid, "created": _time(record.get("created"))}
    for key, target in (("team", record.get("review_task_id")),
                        ("checks", (record.get("verification") or {}).get("task_id"))):
        if not target:
            continue
        child = _task(root, target)
        _check(target != tid and child.get("coordinator_task_id") == tid
               and child.get("coordinator_review_id") == rid)
        if key == "team":
            _check(child.get("self_review", {}).get("subject_sha256") == digest)
        else:
            _check(not child.get("self_review") and target != record.get("review_task_id"))
        result[key] = target
    members = [u["id"] for u in record.get("units", []) if _id(u.get("id"), UNIT)]
    _check(len(members) == len(set(members)) == len(record.get("units", [])))
    result["critics"] = members[:16]
    return result, digest


def report(tree, tid, rid):
    """Only a reviewer's matching structured findings, on explicit request.

    The parent, review subject and participant must agree. This is the same
    result a paired phone may already open by its exact Forge payload ref.
    """
    _check(_id(tid) and _id(rid, REVIEW))
    root = _path(tree, "memory", ".forge", "tasks")
    _task(root, tid)
    review, sha = _review(root, tid, rid)
    team = review["team"]
    records, unavailable = [], 0
    for uid in review["critics"]:
        try:
            folder = _path(root, team, "agents", uid)
            req = _read(folder, "request.json")
            _check(req["id"] == uid and req["task_id"] == team and req["role"] == "reviewer"
                   and req.get("self_review", {}).get("subject_sha256") == sha)
            data = _read(folder, "result.json")
            _check(data.get("task_id", team) == team and data.get("agent_id", uid) == uid
                   and data.get("subject_sha256") == sha and data.get("status") == "done"
                   and data.get("self_review") is True)
            body = json.loads(data["result"], object_pairs_hook=_object)
            _check(body["subject_sha256"] == sha and body["verdict"] in VERDICTS)
            findings = body.get("findings") or []
            _check(isinstance(findings, list))
            notes = []
            for issue in findings[:20]:
                if not isinstance(issue, dict):
                    continue
                name = _text(issue.get("path"), 140)
                if name.startswith(("/", "\\")) or ":" in name or ".." in name:
                    name = ""
                reason = _text(issue.get("reason"), 700)
                if reason:
                    notes.append(dict(file=name, reason=reason))
            records.append(dict(id=uid, verdict=body["verdict"], count=len(findings), notes=notes))
        except INVALID:
            unavailable += 1
    return dict(id=rid, task=tid, records=records, unavailable=unavailable)


def detail(tree, tid, owner=False):
    _check(_id(tid))
    root = _path(tree, "memory", ".forge", "tasks")
    task = _task(root, tid)
    result = _summary(tree, root, task, True, owner)
    reviews, skipped = [], 0
    try:
        ids = _directories(_path(root, tid, "reviews"), REVIEW)
    except FileNotFoundError:
        ids = []
    for rid in ids[:16]:
        try:
            review, _ = _review(root, tid, rid)
            reviews.append(review)
        except INVALID:
            skipped += 1
    parent = _id(task.get("coordinator_task_id"))
    rid = _id(task.get("coordinator_review_id"), REVIEW)
    if parent and rid:
        try:
            item, _ = _review(root, parent, rid)
            if tid in (item.get("team"), item.get("checks")):
                result["parent"] = parent
        except INVALID:
            skipped += 1
    return dict(result, reviews=sorted(reviews, key=lambda v: v["created"], reverse=True),
                skipped=skipped + max(0, len(ids) - 16))


def page(tree, query, owner):
    """Keep /tasks?view=active (including cursors) on the old wire contract."""
    tree = Path(tree).resolve()
    view = query.get("view")
    tid = query.get("task_id", "")
    if view == "cases":
        return overview(tree, query.get("before", ""))
    if view == "case":
        return detail(tree, tid, owner)
    if view == "report":
        return report(tree, tid, query.get("review_id", ""))
    _check(view == "team" and _id(tid))
    _task(_path(tree, "memory", ".forge", "tasks"), tid)
    row = forge.task_detail(tree, tid)
    active = any(row["activity_counts"].values())
    return phone_activity.project(dict(active=[row] if active else [], recent=[] if active else [row],
                                       next_cursor=None))
