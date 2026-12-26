"""Bounded, observational census of durable runs needing reconciliation.

The manifest is the published state. A contiguous WAL suffix can also record a
transition before its manifest replacement. Neither is permission to resend,
change a run, or claim that a particular tool call did or did not take effect.
"""
from __future__ import annotations

import os
from pathlib import Path

from run_context import RUN_STATUSES
from run_manager import EVENT_SCHEMA, SCHEMA, TERMINAL_STATUSES, RunError, RunManager, _scan_file
from work_overview import _json, _mapping, _matches, _stamp

# Per call, independent of the total retained WAL/result bytes. The parent
# shares its aggregate evidence budget via _Files.charge().
_MAX_RUNS = 32_768
_MAX_BUCKETS = 256
_MAX_BYTES = 96 * 1024 * 1024
_MAX_MANIFEST = 128 * 1024
_MAX_WAL_TAIL = 16 * 1024
# RunManager permits imported IDs and buckets that don't encode a date.
_NAME = r"(?!\.{1,2}$)[A-Za-z0-9_.-]{1,255}"
_ALARM = r"[0-9a-f]{8}"


class _Budget:
    def __init__(self, fs):
        self.fs = fs
        self.remaining = _MAX_BYTES

    def read(self, stream, size):
        if size > self.remaining or not self.fs.charge(size):
            raise OverflowError("run evidence budget")
        self.remaining -= size
        data = stream.read(size)
        if len(data) != size:
            raise RunError("short run evidence read")
        return data


def _paths(fs, prefix='', referenced=()):
    """List all buckets, without a recency threshold; flag an incomplete census."""
    root = Path("runs")
    paths = {}
    buckets = fs.ids(root, _NAME, "runs_inventory")
    if len(buckets) > _MAX_BUCKETS:
        fs.warn("runs_inventory", "overflow")
    for bucket in buckets[:_MAX_BUCKETS]:
        for rid in fs.ids(root / bucket, _NAME, "runs_inventory", required=True, max_entries=65536):
            if (prefix is None or not rid.startswith(prefix)) and rid not in referenced:
                continue
            paths.setdefault(os.path.normcase(rid), []).append((rid, root / bucket / rid))
    # Check duplicate identities before truncating. A filter narrows the
    # standalone census, not the prerequisites of other agenda sources.
    ordered = sorted(paths, key=lambda rid: rid not in referenced)
    result, count = {}, 0
    for rid in ordered:
        count += len(paths[rid])
        if count > _MAX_RUNS:
            fs.warn('runs_inventory', 'overflow')
            break
        result[rid] = paths[rid]
    return result


def _stat(path):
    # The same read-only stat/open helpers used by RunManager's unlocked scan,
    # without invoking that scan (which hashes historic WALs and can write tags).
    return RunManager._file_signature(path)


def _wal_rows(raw, *, clipped, rid, known):
    """The complete, contiguous rows after the published cursor, newest first."""
    lines = raw.split(b"\n")
    torn = bool(lines.pop())  # Ignore an incomplete final append; disclose it.
    if clipped:
        lines = lines[1:]  # May begin in the middle of old JSON.
    if not lines and known == 0 and not clipped:
        return [], torn
    updates = []
    expect = None
    for line in reversed(lines):
        event = _json(line)
        if not isinstance(event, dict):
            raise ValueError("bad WAL row")
        seq, kind = event.get("seq"), event.get("kind")
        if (event.get("schema") != EVENT_SCHEMA or event.get("run_id") != rid
                or type(seq) is not int or seq < 1 or not isinstance(kind, str)
                or (expect is not None and expect != seq) or seq < known):
            raise ValueError("WAL cursor or identity mismatch")
        if seq == known:
            return updates, torn
        # Retain only fields that project run state. No tool arguments, reasons,
        # call IDs or evidence bodies enter the agenda.
        updates.append((kind, event.get("from_status"), event.get("to_status"),
                        event.get("previous_status"), _stamp(event.get("at"))))
        if seq == known + 1:
            return updates, torn
        expect = seq - 1
    if clipped:
        raise OverflowError("run WAL tail exceeds the read window")
    raise ValueError("missing WAL cursor")


def _project(budget, directory, rid, manifest, status, at):
    """Read only a bounded crash tail; fall back to a named published observation."""
    fs = budget.fs
    known = manifest.get("event_seq")
    try:
        if type(known) is not int or known < 0:
            raise ValueError("bad manifest cursor")
        path = fs.safe(directory / "events.jsonl")
        signature = _stat(path)
        size = signature[1]
        take = min(size, _MAX_WAL_TAIL)
        with _scan_file(path, signature) as stream:
            stream.seek(size - take)
            raw = budget.read(stream, take)
        updates, torn = _wal_rows(raw, clipped=size > take, rid=rid, known=known)
        effective, effective_at, source = status, at, "manifest"
        for kind, before, after, prior, when in reversed(updates):
            if kind == "status_changed":
                if before != effective or not isinstance(after, str) or after not in RUN_STATUSES:
                    raise ValueError("inconsistent WAL transition")
                effective, effective_at, source = after, when or effective_at, "wal_tail"
            elif kind == "resume_stale_reopened":
                if effective != "cancelled":
                    raise ValueError("inconsistent WAL reopen")
                effective, effective_at, source = "paused", when or effective_at, "wal_tail"
            elif kind in ("resume_stale_closed", "resume_stale_attention"):
                if prior != effective:
                    raise ValueError("inconsistent WAL guard")
                if kind == "resume_stale_closed":
                    effective, effective_at, source = "cancelled", when or effective_at, "wal_tail"
        if torn:
            fs.warn("runs_wal", "torn")
        return effective, effective_at, source, torn
    except FileNotFoundError:
        fs.warn("runs_wal", "absent")
    except OverflowError:
        fs.warn("runs_wal", "overflow")
    except (OSError, ValueError, RecursionError, RunError):
        fs.warn("runs_wal")
    return status, at, "manifest", True


def _inspect(budget, rid, directory, statuses):
    fs = budget.fs
    try:
        path = fs.safe(directory / "manifest.json")
        signature = _stat(path)
        if signature[1] > _MAX_MANIFEST:
            raise OverflowError("oversized run manifest")
        with _scan_file(path, signature) as stream:
            manifest = _json(budget.read(stream, signature[1]))
        context = _mapping(_mapping(manifest).get("context"))
        status = _mapping(manifest).get("status")
        if (not isinstance(status, str) or status not in RUN_STATUSES
                or manifest.get("schema") != SCHEMA or context.get("run_id") != rid):
            raise ValueError("bad manifest identity or state")
        # Published terminals absorb later events except stale-guard cancellation.
        # This is the common path: one small manifest read, zero historic WAL I/O.
        reversible = (status == "cancelled" and
                      _mapping(manifest.get("resume_stale_guard")).get("phase") == "closed")
        if status in TERMINAL_STATUSES and not reversible:
            statuses[rid] = status
            return None
        at = _stamp(manifest.get("updated_at")) or _stamp(manifest.get("created_at"))
        state, at, source, partial = _project(budget, directory, rid, manifest, status, at)
        # Check that the manifest read before the WAL scan is still the same
        # publication. A race gives a gap, not a joined or current run fact.
        if _stat(fs.safe(directory / "manifest.json")) != signature:
            fs.warn("runs_manifest", "changed")
            return None
        statuses[rid] = state if not partial else 'unknown'
        if state != "in_doubt":
            return None
        item = dict(kind="run", id=rid, group="reconciliation", state=state,
                    reason="Нужна сверка исхода через reconcile_run по id; не повторяй прежнее действие.",
                    status_source=source, partial=partial, executions=[])
        if at is not None:
            item["at"] = at.isoformat()
        return item, context
    except FileNotFoundError:
        fs.warn("runs_manifest", "absent")
    except OverflowError:
        fs.warn("runs_manifest", "overflow")
    except (OSError, ValueError, RecursionError, RunError):
        fs.warn("runs_manifest")
    return None


def _owner_matches(owner_id, owner, context):
    kind = owner.get("kind")
    if (context.get("scope") != "owner" or context.get("principal_id") != "praxis:self"
            or context.get("origin_chat_id") is not None or context.get("delivery_chat_id") is not None):
        return False
    if kind == 'forge':
        return (context.get('kind') == 'task_window' and owner.get('_claim_goal')
                and context.get('goal') == owner['_claim_goal'])
    if kind not in ('case', 'card') or context.get('work_id') != owner_id:
        return False
    alarm = context.get("work_alarm_id")
    if kind == "case":
        return context.get("kind") == "task_window" and alarm in (None, "")
    return context.get("kind") in ("task_window", "coding_window") and _matches(_ALARM, alarm)


def collect(fs, now, owners, *, prefix='', statuses=None):
    """Return standalone reconciliation rows; put proven executors on their owner.

    ``owners`` supplies a private ``run_ids`` list of executing runs for each
    validated owner (never source runs). The caller must not publish that list.
    The census is time-independent; ``now`` is the enclosing agenda clock.
    """
    if statuses is None:
        statuses = {}
    referenced = {rid for owner in owners.values() if prefix is None or owner.get('group') != 'closed'
                  for rid in [*owner.get('run_ids', ()), owner.get('source_run')] if _matches(_NAME, rid)}
    paths = _paths(fs, prefix, referenced)
    complete = not any(name.startswith("runs_inventory.") for name in fs.problems)
    claims = {}
    for owner_id, owner in owners.items():
        for rid in set(rid for rid in owner.get("run_ids", ()) if _matches(_NAME, rid)):
            claims.setdefault(rid, []).append((owner_id, owner))
    standalone, budget = [], _Budget(fs)
    for matches in paths.values():
        if len(matches) != 1:
            fs.warn("runs_manifest", "duplicate")
            continue
        if not budget.remaining or not fs.remaining:
            fs.warn("runs_inventory", "overflow")
            break
        rid, directory = matches[0]
        observed = _inspect(budget, rid, directory, statuses)
        if observed is None or (prefix is not None and not rid.startswith(prefix)):
            continue
        item, context = observed
        candidates = claims.get(rid, ())
        if complete and len(candidates) == 1 and _owner_matches(*candidates[0], context):
            owner = candidates[0][1]
            owner["reconciliation_required"] = True
            owner.setdefault("executions", []).append(item)
        else:
            if candidates and complete:
                fs.warn("runs_owner", "unproven")
            standalone.append(item)
    return standalone
