"""Semantics shared by Forge producers and readers of durable work evidence.

A status observation alone never grants any right. The receipt reader validates
the assignment, source bytes and (for reviews) publication before binding it.
The dictionary on disk stays JSON-compatible with linked pilot v2.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import json
from typing import Mapping


class Execution(str, Enum):
    PENDING = "pending"
    UNKNOWN = "unknown"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LOST = "lost"


class Artifact(str, Enum):
    ABSENT = "absent"
    PARTIAL = "partial"
    COMPLETE = "complete"


WORKER_STATUS = {"done": "succeeded", "stalled": "failed", "error": "failed",
                 "failed": "failed", "stopped": "cancelled", "timed_out": "timeout"}


def execution(status: str) -> Execution:
    if status in ("done", "succeeded", "passed"):
        return Execution.SUCCEEDED
    if status in ("failed", "stalled", "error", "timeout", "timed_out", "stale", "passed_with_skips"):
        return Execution.FAILED
    if status in ("stopped", "cancelled"):
        return Execution.CANCELLED
    if status == "lost":
        return Execution.LOST
    if status in ("starting", "running", "queued", "waiting", "pending", "reserved"):
        return Execution.PENDING
    return Execution.UNKNOWN


def review_execution(states) -> Execution:
    states = {execution(s) for s in states}
    if not states:
        return Execution.UNKNOWN
    for category in (Execution.UNKNOWN, Execution.PENDING, Execution.CANCELLED,
                     Execution.LOST, Execution.FAILED):
        if category in states:
            return category
    return Execution.SUCCEEDED


@dataclass(frozen=True)
class Outcome:
    execution: Execution
    verified: bool
    artifact: Artifact
    kind: str
    verdict: str = ""

    @property
    def terminal(self) -> bool:
        return self.execution not in (Execution.UNKNOWN, Execution.PENDING)

    @property
    def can_finish_wait(self) -> bool:
        return self.verified and self.terminal

    @property
    def can_prove_criterion(self) -> bool:
        return (self.can_finish_wait and self.execution == Execution.SUCCEEDED
                and self.artifact == Artifact.COMPLETE
                and (self.kind in ("worker", "verify")
                     or self.kind == "review" and self.verdict == "clear"))

    @property
    def can_release_pause(self) -> bool:
        return self.can_finish_wait and self.execution != Execution.CANCELLED

    @classmethod
    def review(cls, critics, verdict: str, *, verified=False) -> Outcome:
        state = review_execution(row["execution"] for row in critics)
        complete = state == Execution.SUCCEEDED and all("report" in row for row in critics)
        return cls(state, verified, Artifact.COMPLETE if complete else Artifact.PARTIAL,
                   "review", verdict)

    @classmethod
    def read(cls, fact: Mapping) -> Outcome:
        """Recompute permissions even on a historical receipt. Never trust cached rights."""
        kind = fact.get("kind", "unknown")
        status = fact.get("status", "")
        bound = fact.get("verified") is True and bool(fact.get("key") and fact.get("target"))
        if fact.get("reason") == "target_verified" and not status:
            return cls(Execution.PENDING, False, Artifact.ABSENT, kind)
        if kind == "review":
            # Pre-Outcome aggregates must be re-read from their exact marker.
            states = fact.get("executions", ())
            state = review_execution(states)
            complete = state == Execution.SUCCEEDED and fact.get("reports_complete") is True
            return cls(state, bound and status == "observed",
                       Artifact.COMPLETE if complete else Artifact.PARTIAL, kind, fact.get("verdict", ""))
        if kind == "loss":
            return cls(Execution.LOST, bound, Artifact.ABSENT, kind)
        if kind not in ("worker", "verify") or not status:
            return cls(Execution.UNKNOWN, False, Artifact.ABSENT, kind)
        if kind == "verify" and status == "passed_unbound":
            return cls(Execution.SUCCEEDED, bound, Artifact.PARTIAL, kind)
        state = execution(status)
        if kind == "verify" and status == "error":
            artifact = Artifact.ABSENT
        elif state == Execution.SUCCEEDED:
            artifact = (Artifact.COMPLETE if kind == "verify" or fact.get("reply_complete") is True
                        else Artifact.PARTIAL)
        else:
            artifact = Artifact.PARTIAL
        return cls(state, bound, artifact, kind)

    def fields(self) -> dict:
        return dict(execution=self.execution.value, artifact=self.artifact.value,
                    can_finish_wait=self.can_finish_wait, can_prove_criterion=self.can_prove_criterion,
                    can_release_pause=self.can_release_pause)


def result_stop_issue(requested, stop, sha):
    """Both readers require the Stop receipt for these exact result bytes."""
    if not requested and stop is None:
        return ""
    if not stop or stop.get("state") != "settled":
        return "stop_unconfirmed"
    if not sha or stop.get("result_sha256") != sha:
        return "stop_result_changed"
    return ""


def critic_version(request, unit, checkpoint=None):
    """Pin the authored request independently of supervisor/queue transitions."""
    from forge_runtime import request_identity
    if request.get("status") == "queued":
        request = dict(request, queued_reason="")
        request.pop('queued_for_memory', None)  # Cleared before launch, not an assignment field.
    version = request_identity(request)
    if unit.get("assignment_sha256", version) != version:
        raise ValueError("critic assignment changed since admission")
    if checkpoint is not None and (
            checkpoint.get("task_id") != request["task_id"]
            or checkpoint.get("unit_id") != request["id"]
            or checkpoint.get("request_sha256") != version):
        raise ValueError("critic assignment differs from checkpoint")
    return version


def critic_assignment(child, request, uid):
    meta = child.get("self_review")
    return (isinstance(meta, dict) and meta.get("schema") == 1
            and meta.get("root") and meta["root"] == child.get("root") == request.get("root")
            and request.get("task_id") == child["id"] and request.get("id") == uid
            and not (request.get("source_update") or child.get("source_update") or request.get("parent_unit_id"))
            and request.get("role") == "reviewer" and request.get("self_review") == meta)


def critic_identity(child, uid, subject, result):
    # Older native adapters stamped the subject but omitted the two outer
    # ids. Their exact owner and role still have to come from the assignment.
    done = result.get("status") == "done"
    tid = child["id"]
    bound = done and child["self_review"].get("result_identity")
    return (result.get("task_id", None if bound else tid) == tid
            and result.get("agent_id", None if bound else uid) == uid
            and result.get("subject_sha256", None if done else subject) == subject
            and (not done or result.get("self_review") is True))


def critic_object(raw):
    """One unambiguous JSON object. Keep errors local to the affected critic."""
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("duplicate critic field")
        return value

    def invalid_number(_):
        raise ValueError("non-finite critic number")

    value = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_number)
    if not isinstance(value, dict):
        raise ValueError("invalid critic report")
    # Reject lone surrogates and numbers overflowing a finite JSON value before
    # the publisher hashes the entire group, including unrelated findings.
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    return value


def critic_report(uid, execution, sha, result, subject_sha, expected, read_evidence):
    """Shared projection after the caller's own identity and custody checks."""
    row = dict(unit_id=uid, execution=execution, result_sha256=sha, verdict="insufficient")
    if execution != "done":
        partial = result.get("partial_review")
        if isinstance(partial, dict) and partial.get("subject_sha256") == subject_sha:
            # Diagnostic only. Neither a final report nor proof of coverage.
            row.update(unverified_notes=partial, stop_reason=result.get("stop_reason"))
        return row
    try:
        report = critic_object(result.get("result", ""))
        coverage = report.get("coverage", [])
        if not isinstance(coverage, list) or not all(isinstance(n, str) for n in coverage):
            raise ValueError("invalid critic report")
        if report.get("subject_sha256") != subject_sha:
            raise ValueError("critic subject mismatch")
        if report.get("verdict") not in ("clear", "findings", "insufficient"):
            raise ValueError("invalid critic verdict")
        if report["verdict"] == "clear":
            findings = report.get("findings", [])
            if not isinstance(findings, list) or findings:
                # Keep the original report visible, even with incomplete reads.
                # A contradictory clear never grants a positive verdict.
                row.update(report=report, error="clear report has inconsistent findings")
                if isinstance(findings, list):
                    row["verdict"] = "findings"
                return row
            if 'review_chain_sha256' not in result:
                row['legacy_unconfirmed'] = True
            if (set(report) != {"subject_sha256", "verdict", "summary", "findings", "coverage"}
                    or not isinstance(report["summary"], str) or not report["summary"].strip()
                    or len(coverage) != len(set(coverage)) or set(coverage) != expected
                    or not result.get("review_chain_sha256")):
                raise ValueError("clear requires an exact complete staged review report")
            book = read_evidence()
            if book.get("protocol") not in ("forge-review-windows-v1", "forge-review-windows-v2",
                                            "forge-review-windows-v3", "forge-review-windows-v4",
                                            "forge-review-windows-v5", "forge-review-windows-v6"):
                raise ValueError("legacy dispatch receipts do not prove review")
            if book["findings"]:
                row.update(report=report, verdict="findings", retained_findings=book["findings"],
                           error="clear contradicts retained findings")
                return row
            if (book["questions"] or book["awaiting_note"] or book.get("protocol_error")
                    or book["protocol"] != "forge-review-windows-v1" and book.get("verdict_due") is not True):
                raise ValueError("clear has unanswered questions or an unassessed window")
            reads = book["reads"]
            if "mandatory" in book and book["protocol"] in ("forge-review-windows-v5", "forge-review-windows-v6"):
                if set(book["mandatory"]) != expected:
                    raise ValueError("mandatory review set changed")
                reads = {name: row for name, row in reads.items() if name in expected}
            if (set(reads) != expected or any(
                    reads[name]["ranges"] != [[0, reads[name]["length_chars"]]]
                    or reads[name].get("complete") is not True for name in expected)):
                raise ValueError("clear lacks complete, answered, exact source ranges")
        row.update(report=report, verdict=report["verdict"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError,
            RecursionError, OverflowError) as exc:
        row["error"] = str(exc)
    return row


def review_result(record, critics):
    verdicts = {row["verdict"] for row in critics}
    verdict = "findings" if "findings" in verdicts else "clear" if verdicts == {"clear"} else "insufficient"
    return dict(review_id=record["id"], subject_sha256=record["subject_sha256"],
                critics=critics, verdict=verdict)
