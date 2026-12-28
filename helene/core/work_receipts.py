"""Read-only links from Forge receipts to the particular work being awaited.

The only live fallback is Forge's own unit-state projection for an absent
critic result. A projection alone is never evidence of a published aggregate.
A verified receipt says nothing about permission, success, delivery or review
eligibility. The consumer owns deduplication by key and matching by target.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat

from forge_outcome import (Outcome, WORKER_STATUS as _STATUS, critic_assignment, critic_identity,
                           critic_object, critic_report, critic_version, result_stop_issue, review_result)


_TASK = r"[hw]?code-[0-9a-f]{8}"
_UNIT = r"agent-[0-9a-f]{8}"
_REVIEW = r"review-[0-9a-f]{16}"
_VERIFY = r"verify-[0-9a-f]{8}"
_SHA = r"[a-f0-9]{64}"


class _Unresolved(Exception):
    pass


def _check(valid, reason):
    if not valid:
        raise _Unresolved(reason)


def _valid(value, pattern):
    return isinstance(value, str) and bool(re.fullmatch(pattern, value))


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _digest(*args):
    return _sha(json.dumps(args, sort_keys=True).encode())


def _canonical(value):
    return _sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def _assignment(request):
    # Project the launcher's exact normalization before computing the same
    # identity as the worker. The desktop queue's memory hint is transient.
    from forge_runtime import request_identity
    if request.get("status") == "queued":
        request = dict(request, queued_reason="")
        request.pop("queued_for_memory", None)
    return request_identity(request)


def _unique(pairs):
    value = dict(pairs)
    _check(len(value) == len(pairs), "duplicate_field")
    return value


def _stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _check(not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_reparse_tag", 0),
           "redirected_source")
    if stat.S_ISDIR(info.st_mode):
        return ("dir", info.st_dev, info.st_ino)
    _check(stat.S_ISREG(info.st_mode), "nonregular_source")
    return ("file", info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class _Reader:
    """All paths below the trusted base are constants or validated identifiers."""
    def __init__(self, base, *, read_limit=None):
        self.read_limit = read_limit
        self.base = Path(base).absolute()
        self.tasks = self.base / "memory/.forge/tasks"
        self.stamps = {}

    def raw(self, path, *, optional=False):
        here = self.base
        for name in path.relative_to(self.base).parts:
            here = here / name
            stamp = _stamp(here)
            _check(self.stamps.setdefault(here, stamp) == stamp, "source_changed")
            if stamp is None:
                if optional and here == path:
                    return None
                raise _Unresolved("missing_" + here.stem if here == path else "missing_directory")
            _check(stamp[0] == ("file" if here == path else "dir"), "wrong_file_type")
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            _check((info.st_dev, info.st_ino) == stamp[1:3], "source_changed")
            if self.read_limit:
                _check(self.read_limit(info.st_size), "read_budget_exceeded")
                raw = handle.read(info.st_size + 1)
                _check(len(raw) == info.st_size, "source_changed")
                return raw
            return handle.read()

    def require_absent(self, path):
        # A deleted nested member may have no parent in the frozen copy.
        # Pin the first missing component, including for the final recheck.
        here = self.base
        for name in path.relative_to(self.base).parts:
            here = here / name
            stamp = _stamp(here)
            _check(self.stamps.setdefault(here, stamp) == stamp, "source_changed")
            if stamp is None:
                return
            _check(stamp[0] == "dir", "frozen_absence_changed")
        raise _Unresolved("frozen_absence_changed")

    def read(self, path, *, optional=False):
        raw = self.raw(path, optional=optional)
        if raw is None:
            return {}, ""
        data = json.loads(raw, object_pairs_hook=_unique)
        _check(isinstance(data, dict), "invalid_record")
        return data, _sha(raw)

    def finish(self):
        for path, stamp in self.stamps.items():
            _check(_stamp(path) == stamp, "source_changed")
        return [p.relative_to(self.base).as_posix() for p, s in self.stamps.items() if s and s[0] == "file"]

    def task(self, tid, *, root=False):
        _check(_valid(tid, _TASK), "invalid_task_id")
        value, _ = self.read(self.tasks / tid / "task.json")
        _check(value.get("id") == tid and not value.get("source_update"), "wrong_task")
        if root:
            _check(not any(k in value for k in ("coordinator_task_id", "coordinator_review_id"))
                   and not value.get("self_review"), "not_a_root")
        return value

    def unit(self, tid, uid, *, verify=False):
        _check(_valid(tid, _TASK) and _valid(uid, _VERIFY if verify else _UNIT), "invalid_unit_id")
        directory = self.tasks / tid / ("verifications" if verify else "agents") / uid
        request, _ = self.read(directory / "request.json")
        _check(request.get("task_id") == tid and request.get("id") == uid
               and not request.get("source_update"), "wrong_request")
        _check(not request.get("parent_unit_id"), "nested_unit")
        return directory, request

    def record(self, root, rid, *, allow_merge=False):
        _check(_valid(rid, _REVIEW) or (allow_merge and _valid(rid, r"merge-[0-9a-f]{16}")),
               "invalid_review_id")
        self.task(root, root=True)
        directory = self.tasks / root / "reviews" / rid
        record, _ = self.read(directory / "record.json")
        _check(record.get("schema") == 1 and record.get("task_id") == root and record.get("id") == rid
               and record.get("kind") == rid.split("-")[0], "wrong_record")
        if record["kind"] == "review":
            subject, sha = self.read(directory / "subject.json")
            _check(subject.get("id") == rid and subject.get("task_id") == root
                   and subject.get("schema") == 1 and record.get("subject_sha256") == sha,
                   "wrong_subject")
        return directory, record


def _target(root, kind, item, revision, tid, uid="", **extra):
    return dict(root=root, kind=kind, item=item, revision=revision, task_id=tid, agent_id=uid,
                target=_digest(root, kind, item, revision), **extra)


def _review(reader, child, root, rid):
    tid = child["id"]
    _check(tid != root and child.get("coordinator_task_id") == root
           and child.get("coordinator_review_id") == rid, "wrong_coordinator")
    directory, record = reader.record(root, rid)
    _check(record.get("review_task_id") == tid, "wrong_review_task")
    metadata = child.get("self_review")
    _check(isinstance(metadata, dict) and metadata.get("schema") == 1
           and metadata.get("subject_sha256") == record["subject_sha256"]
           and metadata.get("root") and metadata.get("root") == child.get("root"),
           "wrong_review_adapter")
    rows = record.get("units")
    _check(isinstance(rows, list) and rows and all(isinstance(u, dict) and _valid(u.get("id"), _UNIT)
           for u in rows), "invalid_units")
    units = [u["id"] for u in rows]
    _check(len(set(units)) == len(units), "duplicate_unit")
    return directory, record, units


def _critic(reader, child, unit):
    uid = unit["id"]
    where, request = reader.unit(child["id"], uid)
    _check(critic_assignment(child, request, uid), "wrong_critic")
    checkpoint, sha = reader.read(where / "checkpoint.json", optional=True)
    return where, critic_version(request, unit, checkpoint if sha else None)


def _stand(reader, task, uid):
    tid = task["id"]
    root, rid = task.get("coordinator_task_id"), task.get("coordinator_review_id")
    _, record = reader.record(root, rid, allow_merge=True)
    plan = record.get("verification")
    _check(isinstance(plan, dict) and plan.get("schema") == 1 and plan.get("task_id") == tid
           and tid not in (root, record.get("review_task_id"), record.get("merge_task_id"))
           and not task.get("self_review"), "wrong_verification_task")
    _, request = reader.unit(tid, uid, verify=True)
    candidate = plan.get("candidate_sha256")
    _check(isinstance(plan.get("manifest"), dict) and candidate == _canonical(plan["manifest"])
           and plan.get("root") and plan["root"] == task.get("root") == request.get("root")
           and request.get("scope") == "self" and not request.get("self_review"), "wrong_composition")
    checks = request["checks"]
    planned = plan.get("expected_checks") or plan["plan"]["checks"]
    _check(isinstance(checks, list) and checks and len(checks) == len(planned)
           and len({c["id"] for c in checks}) == len(checks)
           and sorted(c["command"] for c in checks) == sorted(plan["expected_commands"])
           and all(all(check.get(k) == v for k, v in wanted.items())
                   for check, wanted in zip(checks, planned)), "wrong_verification_plan")
    return _target(root, "verify", uid, _digest(rid, tid, candidate, _assignment(request)), tid, uid,
                   review_id=rid, subject_sha256=record.get("subject_sha256", ""),
                   candidate_sha256=candidate, verification_id=uid)


def _direct(reader, task, uid):
    _check(not any(k in task for k in ("coordinator_task_id", "coordinator_review_id"))
           and not task.get("self_review"), "coordinated_task")
    where, request = reader.unit(task["id"], uid)
    _check(not request.get("self_review") and task.get("root") and request.get("root") == task["root"]
           and request.get("role") in {"worker", "scout", "reviewer"} and request.get("created"), "wrong_worker")
    return where, request, _target(task["id"], "worker", uid, _assignment(request), task["id"], uid)


def _lookup(reader, tid, uid):
    task = reader.task(tid)
    if _valid(uid, _VERIFY):
        return _stand(reader, task, uid)
    if "coordinator_task_id" in task or "coordinator_review_id" in task:
        root, rid = task.get("coordinator_task_id"), task.get("coordinator_review_id")
        _, record, units = _review(reader, task, root, rid)
        _check(uid in units, "unit_not_in_review")
        versions = []
        for unit in record["units"]:
            try:
                versions.append(_critic(reader, task, unit)[1])
            except _Unresolved as exc:
                # A reservation may predate the first request of a sibling.
                # Never erase a known version, skip the named unit or accept
                # a damaged request in place of a not-yet-admitted sibling.
                if (unit["id"] == uid or unit.get("status") not in {"reserved", "unknown"}
                        or "assignment_sha256" in unit or str(exc) not in {"missing_request", "missing_directory"}):
                    raise
                reader.require_absent(reader.tasks / tid / "agents" / unit["id"] / "request.json")
                versions.append(None)
        sha = record["subject_sha256"]
        return _target(root, "review", rid, sha, tid, uid, review_id=rid,
                       review_task_id=tid, subject_sha256=sha, members=units, assignments=versions)
    return _direct(reader, task, uid)[2]


def matches_target(wait, result):
    if wait.get("target") != result.get("target") or wait.get("root") != result.get("root"):
        return False
    if wait["kind"] == "verify":
        return all(wait.get(k) == result.get(k) for k in
                   ("review_id", "subject_sha256", "candidate_sha256", "verification_id"))
    if wait["kind"] == "review":
        # Preserve older target hashes. Pin every critic contributing to the aggregate.
        return (wait.get("review_task_id") == result.get("review_task_id")
                and (not wait.get("members") or wait["members"] == result.get("members"))
                and ("assignments" not in wait or (
                    len(wait["assignments"]) == len(result.get("assignments", ()))
                    and all(a is None or a == b for a, b in zip(wait["assignments"], result["assignments"])))))
    return True


def _result_stop(reader, where, sha):
    # Observe both names even when absent. A racing new request must also
    # invalidate the snapshot before this outcome can consume a named wait.
    requested = reader.raw(where / "stop-request.json", optional=True) is not None
    stop, present = reader.read(where / "stop.json", optional=True)
    issue = result_stop_issue(requested, stop if present else None, sha)
    _check(not issue, issue)
    return stop


def _unpublished_wait_stop(reader, where, request, stop, target):
    """The old worker ran; the reserved replacement never obtained a PID."""
    handoff, digest = reader.read(where / 'handoff.json')
    checkpoint, sha = reader.read(where / 'checkpoint.json')
    wait = handoff.get('wait') or {}
    launch = request.get('wait_launch_id')
    _check(stop.get('unpublished_wait_sha256') == digest and stop.get('request_sha256')
           and _valid(launch, r'[0-9a-f]{32}') and handoff.get('wait_launch_id') == launch
           and handoff.get('state') == 'returned' and handoff.get('restart_requested') is True
           and request.get('status') == 'starting' and request.get('supervisor_publication_required') is True
           and not any(request.get(k) for k in ('supervisor_pid', 'supervisor_started_at', 'process_identity'))
           and wait.get('checkpoint_sha256') == sha and wait.get('generation') == checkpoint.get('generation')
           and checkpoint.get('task_id') == target['task_id'] and checkpoint.get('unit_id') == where.name
           and checkpoint.get('request_sha256') == target['revision']
           and reader.raw(where / 'windows-job.json', optional=True) is None, 'worker_stop_mismatch')


def _worker(reader, tid, uid, payload=None):
    where, request, target = _direct(reader, reader.task(tid, root=True), uid)
    result, sha = reader.read(where / "result.json")
    stop = _result_stop(reader, where, sha)
    _check(result.get("status") in _STATUS and result.get("finished"), "nonterminal_result")
    raw_status = result["status"]
    _check(result.get("task_id", tid) == tid
           and result.get("agent_id", uid) == uid and not result.get("self_review") and not result.get("source_update")
           and result.get("role", request.get("role")) == request.get("role"), "wrong_result")
    if payload is not None:
        _check(payload.get("status") == _STATUS[raw_status] and payload.get("forge_status") == raw_status
               and payload.get("started_at") == request["created"] and payload.get("finished_at") == result["finished"]
               and payload.get("role") == request["role"]
               and payload.get("generation") == result.get("generation")
               and payload.get("result_sha256") == sha, "worker_event_mismatch")
    generation = result.get("generation")
    queued = request.get("status") == "queued"
    if queued or result.get("never_started") or (raw_status == "stopped" and stop):
        _check(raw_status == "stopped" and stop.get("state") == "settled"
               and stop.get("result_sha256") == sha, "stop_unconfirmed")
        _, request_sha = reader.read(where / "request.json")
        _check(stop.get('request_sha256', request_sha) == request_sha, 'worker_stop_mismatch')
        if queued or result.get("never_started"):
            _check(queued and result.get("never_started") is True and not generation
                   and not request.get("supervisor_pid")
                   and reader.raw(where / "checkpoint.json", optional=True) is None,
                   "queued_identity_mismatch")
        else:
            _check(stop.get("process_identity") == request.get("process_identity"), "worker_stop_mismatch")
            if not request.get('supervisor_pid') or 'unpublished_wait_sha256' in stop:
                _unpublished_wait_stop(reader, where, request, stop, target)
            if generation:
                checkpoint, _ = reader.read(where / "checkpoint.json")
                _check(_valid(generation, r"[a-f0-9]{32}") and checkpoint.get("generation") == generation
                       and checkpoint.get("unit_id") == uid and checkpoint.get("task_id") == tid
                       and checkpoint.get("request_sha256") == target["revision"], "wrong_generation")
        return dict(target, source_key=f"forge:{tid}:{uid}", generation=generation or "", result_sha=sha,
                    quiet=True, status="cancelled", forge_status="stopped")
    if raw_status == "error" and generation is None:
        # No worker was born to write a checkpoint. A replacement launch can
        # even leave an older checkpoint behind. Pin the launcher's receipt to
        # both files, not just the stable assignment or the absence of a PID.
        _, request_sha = reader.read(where / "request.json")
        release, _ = reader.read(where / "root-released.json")
        _check(request.get("status") == "starting" and request.get("supervisor_publication_required") is True
               and not any(request.get(k) for k in ("supervisor_pid", "supervisor_started_at", "process_identity"))
               and release.get("unit_id") == uid and release.get("failed_start_for") == request_sha
               and release.get("result_sha256") == sha, "unconfirmed_launch_failure")
        return dict(target, source_key=f"forge:{tid}:{uid}", generation="", result_sha=sha,
                    reply_complete=False, quiet=result.get("reported_inline") is True,
                    status=_STATUS[raw_status], forge_status=raw_status)
    checkpoint, _ = reader.read(where / "checkpoint.json")
    _check(_valid(generation, r"[a-f0-9]{32}") and generation == checkpoint.get("generation")
           and checkpoint.get("unit_id") == uid and checkpoint.get("task_id") == tid
           and checkpoint.get("request_sha256") == target["revision"], "wrong_generation")
    if (checkpoint.get("next_boundary") == "finalize"
            and raw_status in {"done", "stalled"} and checkpoint.get("prepared_result_sha256")):
        # The terminal file is the commit point. Its exact bytes, including any
        # merged observations, must match the preceding durable checkpoint.
        _check(checkpoint["prepared_result_sha256"] == sha, "unsettled_result")
    elif raw_status == "done" or checkpoint.get("next_boundary") == "settled":
        _check(checkpoint.get("next_boundary") == "settled" and checkpoint.get("result_sha256") == sha,
               "unsettled_result")
    elif raw_status in {"stalled", "error", "stopped"}:
        progress, _ = reader.read(where / "progress.json")
        phase = "stopped" if raw_status == "stopped" else "error"
        _check(progress.get("generation") == generation and progress.get("phase") == phase,
               "error_generation_unconfirmed")
        # A legacy event carries an independently matched payload digest.
        # Cold recovery cannot manufacture that proof from the current file.
        _check(progress.get("result_sha256") == sha or
               (payload is not None and "result_sha256" not in progress),
               "unsettled_result")
    else:
        raise _Unresolved("unsettled_result")
    return dict(target, source_key=f"forge:{tid}:{uid}", generation=generation, result_sha=sha,
                reply_complete=(result.get("complete", True) is True and isinstance(result.get("result"), str)
                                and bool(result["result"].strip())),
                quiet=bool(result.get("reported_inline") or raw_status == "stopped"),
                status=_STATUS[raw_status], forge_status=raw_status)


def _writer_free(directory: Path) -> bool:
    """No process holds this unit's writer lock. A missing lock file was never taken.

    Read-only towards the journal: the probe takes the lock for an instant and
    releases it, exactly as a reader of historical units must.
    """
    path = Path(directory) / "writer.lock"
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


def branch_closed(forge, unit, tid, uid, state, *, writer_free=_writer_free):
    """A missing supervisor alone does not prove that the branch has exited."""
    if not state.get("custody_recovered"):
        if (not forge._writer_ended(unit) or not writer_free(unit)
                or (unit / "resume.json").exists()):
            return False
    # Descendant workers, commands and checks can own separate process groups.
    for family in ("agents", "processes", "verifications"):
        for member in forge._units(tid, family):
            ident = member["id"]
            if family == "agents" and ident == uid:
                continue
            parent = member.get("parent_unit_id")
            if not parent or not forge._in_subtree(tid, uid, parent):
                continue
            if member.get("custody_recovered"):
                continue
            if family == "agents":
                # A stalled worker can have exited. Its result is never a success.
                if member.get("status") not in forge._TERMINAL_AGENT_STATES:
                    return False
                child = unit.parent / ident
                if (not forge._writer_ended(child) or not writer_free(child)
                        or (child / "resume.json").exists()):
                    return False
            elif member.get("status") not in {"done", "stopped", "failed", "error", "timed_out",
                                              "passed", "passed_with_skips", "stale"}:
                return False
            # A supervisor exception after spawn can leave a live command group.
            if (family == "processes" and member["status"] == "error"
                    and member.get("failure_phase") != "before-command-construction"):
                return False
            if family == "verifications" and any(
                    (check.get("custody") or {}).get("group_exit_verified") is not True
                    for check in member.get("checks", ())):
                return False
    return True


CRITIC_STATE_FILES = ("stop.json", "stop-request.json", "state.json", "custody-recovery.json",
                      "wait-restart-refused.json", "handoff.json", "checkpoint.json")


def _outcome(reader, child, directory, record):
    import forge_review
    subject = forge_review.validate_snapshot(directory, record["subject_sha256"], reader=reader)
    expected = forge_review.required_files(subject)
    critics, versions = [], []
    for unit in record["units"]:
        uid = unit["id"]
        where, version = _critic(reader, child, unit)
        versions.append(version)
        # forge_review.tick publishes terminal aggregates, including a critic
        # lost without a result file. Do not synthesize success or a worker receipt.
        raw = reader.raw(where / "result.json", optional=True)
        result, sha = (critic_object(raw), _sha(raw)) if raw is not None else ({}, "")
        execution = result.get("status")
        if not execution:
            _check(not sha, "invalid_critic_result")
            for name in CRITIC_STATE_FILES:
                reader.raw(where / name, optional=True)
            import forge
            _check(reader.tasks.resolve() == Path(forge.TASKS_DIR).resolve(), "foreign_custody")
            state = forge._unit_state(where)
            _check(state.get("id") == uid and state.get("task_id") == child["id"], "wrong_critic_state")
            execution = state.get("status", "unknown")
            _check(execution == "lost", "critic_not_terminal")
            _check((state.get("custody_recovered") or (state.get("supervisor_pid")
                    and state.get("supervisor_started_at"))) and
                   branch_closed(forge, where, child["id"], uid, state), "critic_exit_unconfirmed")
        else:
            _check(execution in _STATUS, "critic_not_terminal")
            _result_stop(reader, where, sha)
        _check(critic_identity(child, uid, record["subject_sha256"], result), "wrong_critic_result")

        def reads():
            import forge_review_chain
            request, _ = reader.read(where / "request.json")
            return forge_review_chain.proof(where, subject, request, result, sha, raw=reader.raw)

        critics.append(critic_report(uid, execution, sha, result, record["subject_sha256"], expected, reads))
    return review_result(record, critics), versions



def _aggregate(reader, root, rid, tid, payload=None, *, publishing=False):
    child = reader.task(tid)
    directory, record, units = _review(reader, child, root, rid)
    subject = record["subject_sha256"]
    if payload is not None:
        _check(payload.get("status") == "observed" and payload.get("subject_sha256") == subject,
               "review_event_mismatch")
    outcome, versions = _outcome(reader, child, directory, record)
    sha = _canonical(outcome)
    if payload is not None:
        _check(payload.get("outcome_sha256") == sha and payload.get("verdict") == outcome["verdict"],
               "outcome_mismatch")
    key = f"forge-review:{root}:{rid}:{sha}"
    if not publishing:
        _marker(reader, directory, sha, key)
    outcome_state = Outcome.review(outcome["critics"], outcome["verdict"], verified=True)
    _check(outcome_state.can_finish_wait, "critic_not_terminal")
    return _target(root, "review", rid, subject, root, review_id=rid,
                   review_task_id=tid, subject_sha256=subject, source_key=key, unit_id=units[0],
                   members=units, assignments=versions,
                   critic_evidence_sha256=_canonical(outcome["critics"]),
                   result_sha=sha, status="observed", verdict=outcome["verdict"],
                   executions=[c["execution"] for c in outcome["critics"]],
                   reports_complete=all("report" in c for c in outcome["critics"]))


def _marker(reader, directory, sha, key):
    _check(_valid(sha, _SHA), "invalid_marker_digest")
    marker, _ = reader.read(directory / "completion-events" / (sha + ".json"))
    _check(type(marker.get("schema")) is int and marker["schema"] == 1 and marker.get("event_key") == key
           and _canonical(marker.get("outcome")) == sha, "wrong_marker")
    return marker["outcome"]


def publishable_review(base, record, outcome):
    """Validate the exact bytes and membership before Forge publishes a linked verdict."""
    try:
        reader = _Reader(base)
        fact = _aggregate(reader, record["task_id"], record["id"], record["review_task_id"],
                          publishing=True)
        reader.finish()
        return fact["result_sha"] == _canonical(outcome)
    except (OSError, _Unresolved, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return False


def provisional(base, fact):
    """Cold v2 receipts did not record member states. Inspect their own marker."""
    if fact["kind"] != "review" or fact.get("executions"):
        return False
    try:
        reader = _Reader(base)
        root, rid, sha = fact["root"], fact["review_id"], fact["result_sha"]
        directory, record = reader.record(root, rid)
        outcome = _marker(reader, directory, sha, f"forge-review:{root}:{rid}:{sha}")
        reader.finish()
        return (record["subject_sha256"] == fact["subject_sha256"] == outcome["subject_sha256"]
                and outcome["review_id"] == rid and record["review_task_id"] == fact["review_task_id"]
                and [u["id"] for u in record["units"]] == [c["unit_id"] for c in outcome["critics"]]
                and any(c["execution"] == "unknown" for c in outcome["critics"]))
    except (OSError, _Unresolved, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return False


def superseded_publication(base, event, new):
    """An old journal entry can be retired only beside the exact refinement."""
    p = event.get("payload", {})
    if (event.get("kind") != "forge_review_result" or event.get("source") != "forge_review"
            or p.get("schema") != "praxis.forge-review-result.v1" or p.get("status") != "observed"
            or p.get("task_id") != new["root"] or p.get("review_id") != new["review_id"]):
        return False
    old = dict(p, kind="review", source_key=event.get("dedup_key"), result_sha=p.get("outcome_sha256"))
    return refines(base, old, new)


def refines(base, old, new):
    """Only unknown rows may change in an old aggregate. Keep both immutable markers."""
    if new.get("kind") != "review" or old.get("kind") != "review":
        return False
    try:
        reader = _Reader(base)
        root, rid = new["root"], new["review_id"]
        directory, record = reader.record(root, rid)
        before, after = [], []
        for fact, rows in ((old, before), (new, after)):
            sha = fact["result_sha"]
            key = f"forge-review:{root}:{rid}:{sha}"
            if (fact["source_key"] != key or fact["review_task_id"] != record["review_task_id"]
                    or fact["subject_sha256"] != record["subject_sha256"]):
                return False
            outcome = _marker(reader, directory, sha, key)
            if (outcome["review_id"] != rid or outcome["verdict"] != fact["verdict"]
                    or outcome["subject_sha256"] != record["subject_sha256"]):
                return False
            rows.extend(outcome["critics"])
        reader.finish()
        return (len(before) == len(after) == len(record["units"])
                and any(c["execution"] == "unknown" for c in before)
                and all(a["unit_id"] == b["unit_id"] == u["id"]
                        and (a == b or a["execution"] == "unknown" and not a.get("result_sha256"))
                        for a, b, u in zip(before, after, record["units"])))
    except (OSError, _Unresolved, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return False


def _compact_custody(custody):
    """Two local shapes emitted by reconcile_dead_supervisor for a self stand."""
    if custody.get("spawned") is False:
        return custody.get("never_admitted") is True
    receipt = custody.get("receipt") or {}
    return custody.get("spawned") is True and receipt.get("settled") is True and bool(receipt.get("nonce"))


def _verification(reader, target, *, exit_only=False):
    tid, uid = target["task_id"], target["agent_id"]
    directory, record = reader.record(target["root"], target["review_id"], allow_merge=True)
    where, request = reader.unit(tid, uid, verify=True)
    verification = directory / "verification"
    evidence = verification / "evidence"
    # A terminal non-green run is evidence for returning to the author,
    # never evidence for finish. A publication-grade report need not exist.
    terminal, result_digest = reader.read(where / "result.json")
    import forge_verify_remote
    status = terminal.get("status")
    scope = reader.task(tid).get("scope") or "self"
    _check(forge_verify_remote.result_status(request, terminal, scope) == status
           and status not in ("unknown", None), "unconfirmed_verification")
    stop = _result_stop(reader, where, result_digest)
    _check(stop.get("result_status", status) == status, "stop_status_changed")
    receipt = dict(target, result_sha=result_digest, status=status,
                   source_key=f"forge-verify:{tid}:{uid}:{result_digest}")
    if exit_only:
        # _stand pinned every planned check and the candidate. Only the
        # producer's actual successful exits can wake the author before bind.
        checks, rows = request["checks"], terminal["checks"]
        _check(status == "passed" and terminal.get("finished")
               and terminal.get("failed") == terminal.get("skipped") == 0
               and terminal.get("passed") == len(rows) == len(checks)
               and not terminal.get("tree_changed_during_checks")
               and terminal.get("tree_sha", "") == request.get("tree_sha", "")
               and all(r.get("status") == "passed" and type(r.get("exit")) is int and r["exit"] == 0
                       and r.get("command") == c["command"] and r.get("id") == c["id"]
                       and not c.get("skip") and not r.get("dedup")
                       and r.get("custody", {}).get("spawned") is True
                       and r["custody"].get("group_exit_verified") is True for c, r in zip(checks, rows)),
               "unconfirmed_exit")
        return dict(receipt, status="passed_unbound")
    if status == "error":
        # forge_verify.main writes this shape only when no check retains custody.
        _check(terminal.get("finished") and isinstance(terminal.get("error"), str)
               and terminal["error"].strip() and "checks" not in terminal,
               "unconfirmed_supervisor_error")
        return receipt
    if status in {"failed", "passed_with_skips", "stopped", "stale"}:
        _check(terminal.get("finished"), "unfinished_verification")
        checks, rows = request["checks"], terminal["checks"]
        _check(len(rows) == len(checks) and all(actual.get("id") == check["id"]
               for actual, check in zip(rows, checks)), "incomplete_verification")
        if status == "stopped" and terminal.get("reconciled"):
            # reconcile_dead_supervisor records custody, not log/command counters.
            _check(request.get("verification_custody") == "check-tree-v1"
                   and stop.get("result_sha256") == result_digest
                   and all(row.get("status") == "stopped"
                           and row.get("custody", {}).get("group_exit_verified") is True
                           and _compact_custody(row["custody"])
                           and row.get("command", check["command"]) == check["command"]
                           for row, check in zip(rows, checks)), "unproven_check_exit")
            return receipt
        for actual, check in zip(rows, checks):
            _check(actual.get("command") == check["command"]
                   and actual.get("status") in {"failed", "error", "passed", "skipped_already_green",
                                                 "timed_out", "stopped"}, "wrong_check_identity")
        failures = sum(a["status"] in {"failed", "error"} for a in rows)
        skips = sum(a["status"] == "timed_out" for a in rows)
        _check(terminal.get("failed") == failures and terminal.get("skipped") == skips
               and ((status == "failed" and failures)
                    or (status == "passed_with_skips" and skips and not failures)
                    or (status == "stopped" and stop.get("state") == "settled")
                    or (status == "stale" and terminal.get("tree_changed_during_checks"))),
               "inconsistent_verification")
        return receipt
    report, sha = reader.read(verification / "report.json")
    _, copy_sha = reader.read(evidence / "report.json")
    _, request_sha = reader.read(where / "request.json")
    result, result_sha = terminal, result_digest
    _check(sha == copy_sha and report.get("schema") == 1 and report.get("status") == "passed"
           and report.get("verification_task_id") == tid and report.get("verification_id") == uid
           and report.get("candidate_sha256") == target["candidate_sha256"]
           and report.get("request_sha256") == request_sha and report.get("result_sha256") == result_sha
           and report.get("tests_observed", 0) > 0, "wrong_verification_report")
    _check(result.get("status") == "passed" and not result.get("skipped") and not result.get("failed"),
           "invalid_verification_result")
    plan = record["verification"]
    logs = report["logs"]
    requested, results = request["checks"], result["checks"]
    planned = plan.get("expected_checks") or plan["plan"]["checks"]
    _check(logs and len(logs) == len(results) == len(requested) == len(planned)
           and sorted(c["command"] for c in requested) == sorted(plan["expected_commands"]),
           "incomplete_verification")
    for i, (log, outcome, intent, wanted) in enumerate(zip(logs, results, requested, planned)):
        _check(all(intent.get(k) == v for k, v in wanted.items()) and not intent.get("skip")
               and outcome.get("status") == "passed" and outcome.get("exit") == 0 and not outcome.get("dedup")
               and log.get("command") == intent["command"] == outcome.get("command")
               and log.get("check_id") == outcome.get("id") == intent.get("id")
               and _valid(log.get("sha256"), _SHA)
               and log.get("file") == f"check-{i:03d}-{log['sha256']}.txt", "wrong_verification_check")
        data = reader.raw(evidence / log["file"])
        _check(_sha(data) == log["sha256"] and len(data) == log["bytes"], "wrong_verification_log")
    return dict(target, terminal_sha=result_digest, result_sha=sha, status="passed",
                source_key=f"forge-verify:{tid}:{uid}:{sha}")


def _resolve(reader, event):
    _check(isinstance(event, dict) and event.get("schema", "praxis.event.v1") == "praxis.event.v1",
           "wrong_event_schema")
    p = event.get("payload")
    _check(isinstance(p, dict), "missing_payload")
    tid, uid = p.get("task_id"), p.get("agent_id")
    key = event.get("dedup_key")
    if event.get("kind") == "forge_review_result":
        _check(event.get("source") == "forge_review" and p.get("schema") == "praxis.forge-review-result.v1",
               "wrong_review_source")
        value = _aggregate(reader, tid, p.get("review_id"), p.get("review_task_id"), p)
    else:
        _check(event.get("kind") == "subagent_result" and event.get("source") == "forge"
               and p.get("schema") == "praxis.subagent-result.v1", "wrong_worker_source")
        _check(_valid(tid, _TASK), "invalid_task_id")
        if uid == "task" and p.get("role") == "task" and p.get("forge_status") == "lost":
            _check(_valid(key, f"forge:{tid}:task:lost[1-9][0-9]*"), "wrong_event_key")
            reader.task(tid, root=True)
            return dict(kind="signal", root=tid, task_id=tid, item="task", reason="task_lost")
        _check(_valid(uid, _UNIT), "invalid_unit_id")
        ordinary = f"forge:{tid}:{uid}"
        signal = "overdue" if key == ordinary + ":overdue" else p.get("forge_status")
        if signal in {"overdue", "lost", "needs_input"}:
            _check(key == ordinary or key == ordinary + ":overdue", "wrong_event_key")
            _, request, assignment = _direct(reader, reader.task(tid, root=True), uid)
            matches = (p.get("started_at") == request["created"] and p.get("role") == request["role"])
            return dict(kind="signal", root=tid, task_id=tid, item=uid, agent_id=uid, reason=signal,
                        target=assignment["target"] if matches else "")
        value = _worker(reader, tid, uid, p)
    _check(value["source_key"] == key, "wrong_event_key")
    return value


def verify_exit(base, tid, uid, *, before_binding=False, reader=None):
    """Return only evidence of execution. Never substitute this for a verified report."""
    def inspect_exit(reader, tid, uid):
        target = _lookup(reader, tid, uid)
        _check(target["kind"] == "verify", "not_a_stand")
        fact = _verification(reader, target, exit_only=True)
        if before_binding:
            folder = reader.tasks / fact["root"] / "reviews" / fact["review_id"] / "verification"
            # bind writes the report first, then its copy. An interrupted
            # publication may name only this precise request and result.
            primary, sha = reader.read(folder / "report.json", optional=True)
            if sha:
                _, request_sha = reader.read(reader.tasks / tid / "verifications" / uid / "request.json")
                _check(primary.get("schema") == 1 and primary.get("status") == "passed"
                       and primary.get("verification_task_id") == tid
                       and primary.get("verification_id") == uid
                       and primary.get("candidate_sha256") == fact["candidate_sha256"]
                       and primary.get("request_sha256") == request_sha
                       and primary.get("result_sha256") == fact["result_sha"], "inconsistent_partial_binding")
            reader.require_absent(folder / "evidence" / "report.json")
        return fact
    return _inspect(base, inspect_exit, tid, uid, reader=reader)


def _recover(reader, tid, uid):
    target = _lookup(reader, tid, uid)
    if target["kind"] == "worker":
        return _worker(reader, tid, uid)
    if target["kind"] == "review":
        return _aggregate(reader, target["root"], target["review_id"], tid)
    return _verification(reader, target)


def _inspect(base, operation, *args, read_limit=None, reader=None):
    key = ""
    if operation is _resolve and isinstance(args[0], dict):
        key = args[0].get("dedup_key") or args[0].get("id")
    answer = dict(verified=False, terminal=False, recovered=operation is _recover, reason="",
                  event_key=key if isinstance(key, str) else "", source_key="", status="", verdict="",
                  forge_status="", generation="", root="", kind="unknown", item="", revision="",
                  task_id="", agent_id="", unit_id="", review_id="", review_task_id="", subject_sha256="",
                  verification_id="", candidate_sha256="", key="", target="", result_sha="", refs=[])
    try:
        reader = reader or _Reader(base, read_limit=read_limit)
        found = operation(reader, *args)
        refs = reader.finish()
    except _Unresolved as exc:
        return dict(answer, reason=str(exc))
    except OSError:
        return dict(answer, reason="source_io_error")
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError, IndexError):
        return dict(answer, reason="invalid_source")
    answer.update(found, refs=refs)
    answer["unit_id"] = found.get("unit_id", answer["agent_id"])
    if found["kind"] == "signal":
        return answer
    if operation is _lookup:
        return dict(answer, verified=True, reason="target_verified")
    answer["key"] = _digest(found["root"], found["kind"], found["item"],
                            found["revision"], found["result_sha"])
    answer.update(verified=True, reason="receipt_verified")
    outcome = Outcome.read(answer)
    return dict(answer, terminal=outcome.can_finish_wait, **outcome.fields())


def lookup(base: Path, task_id: str, agent_id: str, *, read_limit=None) -> dict:
    """Identify a target. A critic references the entire bound review."""
    return _inspect(base, _lookup, task_id, agent_id, read_limit=read_limit)


def resolve(base: Path, event: dict) -> dict:
    """Verify an unmodified core.events row against local evidence."""
    return _inspect(base, _resolve, event)


def _wait_chain_open(reader, where, tid):
    """Follow only the selected branch. A refused restart leaves its parent parked."""
    seen = set()
    while where.name not in seen:
        seen.add(where.name)
        handoff, _ = reader.read(where / 'handoff.json', optional=True)
        if handoff.get('restart_requested') and handoff.get('state') in ('waiting', 'returned'):
            launch = handoff.get('wait_launch_id')
            refused, _ = reader.read(where / 'wait-restart-refused.json', optional=True)
            if not launch or refused.get('wait_launch_id') == launch:
                # A nested child may have subsequently been explicitly stopped.
                # A real result supersedes the earlier refusal for its parent.
                result, digest = reader.read(where / 'result.json', optional=True)
                if not digest or result.get('status') not in _STATUS:
                    return False
                _result_stop(reader, where, digest)
                return True
        if handoff.get('state') != 'waiting' or 'child_unit_id' not in handoff:
            return True
        child = handoff['child_unit_id']
        _check(_valid(child, _UNIT), 'invalid_unit_id')
        selected = where.parent / child
        request, _ = reader.read(selected / 'request.json')
        _check(request.get('id') == child and request.get('task_id') == tid
               and request.get('parent_unit_id') == where.name, 'wrong_wait_child')
        where = selected
    return False  # cyclic transfer cannot wake its root


def pending_can_wake(base, target, *, pause=True):
    """No result file does not imply a running assignment after a Stop.

    This read can only deny a proposed route. It is not a result receipt.
    Check every assigned member, even those after an unfinished one.
    """
    from forge_outcome import Execution, execution
    try:
        reader = _Reader(base)
        tid = target['task_id']
        current = _lookup(reader, tid, target['agent_id'])
        if not matches_target(target, current):
            return False
        review = current['kind'] == 'review'
        family = 'verifications' if current['kind'] == 'verify' else 'agents'
        units = (zip(current['members'], current['assignments'], strict=True) if review
                 else [(current['agent_id'], current['revision'])])
        for uid, version in units:
            if version is None:
                # The subscription can precede admission. Publication cannot:
                # a reservation or refused spawn may never acquire a request.
                return False
            where = reader.tasks / tid / family / uid
            raw = reader.raw(where / 'result.json', optional=True)
            _result_stop(reader, where, _sha(raw) if raw is not None else '')
            if raw is None:
                info, _ = reader.read(where / 'state.json', optional=True)
                if info.get('status') in ('unknown', 'lost', 'stopped', 'cancelled'):
                    return False
                if family == 'agents' and not _wait_chain_open(reader, where, tid):
                    return False
            elif not review:
                return False  # Result appeared during the check. Re-read it normally.
            else:
                state = execution(critic_object(raw).get('status'))
                if state == Execution.UNKNOWN or (pause and state == Execution.CANCELLED):
                    return False
        reader.finish()
        return True
    except (_Unresolved, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False


def recover(base: Path, task_id: str, agent_id: str, *, read_limit=None) -> dict:
    """Inspect a missing wake by exact saved wait coordinates. No delivery implied."""
    return _inspect(base, _recover, task_id, agent_id, read_limit=read_limit)


def _review_status(reader, tid, rid):
    _, record = reader.record(tid, rid)
    return _aggregate(reader, tid, rid, record["review_task_id"])


def review_status(base: Path, task_id: str, review_id: str, *, read_limit=None) -> dict:
    """Use the same marker and membership checks for manual review status."""
    return _inspect(base, _review_status, task_id, review_id, read_limit=read_limit)


def prepare_poll(base, tid, uid, tool):
    """Pin the receipt before Forge renders, then verify its actual projection."""
    reader = _Reader(base)
    fact, matches = _poll_snapshot(base, tid, uid, tool, reader)
    if tool == "coding_agent" and fact["reason"] == "missing_result":
        # Preserve the original assignment, including the observed absence of
        # result.json. Never use a different request as the basis for this poll.
        target = _inspect(base, _lookup, tid, uid, reader=reader)
        if target["verified"] and target["kind"] == "worker":
            fact["pending_worker"] = target
    return fact, matches


def worker_result_rendered(text):
    """Forge can read result.json after sampling status, or lose it in between."""
    body, divider, _ = text.partition("\n--- worker log ---\n")
    if not divider:
        return False  # Plain Forge refusal, no worker view.
    try:
        view = json.loads(body, object_pairs_hook=_unique)
        return (not isinstance(view, dict) or view.get("result_sha256") != ""
                or "result" in view or view.get("status") in _STATUS)
    except (_Unresolved, TypeError, ValueError, RecursionError):
        return True  # A malformed view must pass the same checks as a result.


def completed_worker_poll(base, tid, uid, pending):
    """Check a publication during render against the original unfinished assignment."""
    target = pending.get("pending_worker")
    if not target:
        return None
    fact, matches = _poll_snapshot(base, tid, uid, "coding_agent", _Reader(base))
    if fact["terminal"] and fact["kind"] == "worker" and matches_target(target, fact):
        return fact, matches
    return None


def _poll_snapshot(base, tid, uid, tool, reader):
    operation = _review_status if tool == "coding_review" else _recover
    fact = _inspect(base, operation, tid, uid, reader=reader)
    if tool == "coding_verify" and fact.get("reason") == "missing_report":
        # The exact terminal bytes may already have been presented by a poll.
        # Pin the absence as well, so a concurrent bind cannot change this read.
        fact = verify_exit(base, tid, uid, before_binding=True, reader=reader)

    def matches(text, *, preview=False):
        try:
            if not isinstance(text, str) or not fact["verified"]:
                return False
            if preview and tool != "coding_agent":
                return False
            if tool == "coding_review":
                view = json.loads(text, object_pairs_hook=_unique)
                result = dict(review_id=view["id"], subject_sha256=view["subject_sha256"],
                              critics=view["critics"], verdict=view["verdict"])
                valid = (fact["kind"] == "review" and view["task_id"] == tid
                         and view["review_task_id"] == fact["review_task_id"]
                         and _canonical(result) == fact["result_sha"])
            elif tool == "coding_agent" and fact["kind"] == "worker":
                where = reader.tasks / tid / "agents" / uid
                result, sha = reader.read(where / "result.json")
                _, request_sha = reader.read(where / "request.json")
                body, divider, _ = text.partition("\n--- worker log ---\n")
                view = json.loads(body, object_pairs_hook=_unique)
                # Forge overwrites these fields with live diagnostics. None
                # of those values can replace the worker's actual reply.
                metadata = {"progress", "continuation", "current_disposition", "liveness",
                            "parent_unit_id", "request_sha256", "result_sha256", "dispositions"}
                fields = result.keys() - metadata
                valid = (bool(divider) and view["agent_id"] == uid
                         and view["result_sha256"] == sha == fact["result_sha"]
                         and view["request_sha256"] == request_sha)
                if preview:
                    # The exact reply can fit even when the trace cannot. Bind
                    # any displayed result fields, but never certify a preview
                    # as presentation of the entire worker record.
                    valid = (valid and view.get("view_truncated") is True
                             and view["status"] == result["status"]
                             and ("result" not in view or "result" in result)
                             and all(_canonical(view[k]) == _canonical(result[k]) for k in fields & view.keys()))
                else:
                    valid = (valid and not view.get("view_truncated")
                             and ("result" in view) == ("result" in result)
                             and _canonical({k:view[k] for k in fields})
                             == _canonical({k:result[k] for k in fields}))
            elif tool == "coding_verify" and fact["kind"] == "verify":
                # For a pass, result_sha identifies the report, not result.json.
                # Both the report and terminal record were pinned before render.
                terminal, _ = reader.read(reader.tasks / tid / "verifications" / uid / "result.json")
                valid = text.startswith(json.dumps(terminal, ensure_ascii=False, indent=2) + "\n")
            else:
                # A single critic's poll never presents the whole review.
                return False
            reader.finish()
            return valid
        except (_Unresolved, OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError):
            return False

    return fact, matches
