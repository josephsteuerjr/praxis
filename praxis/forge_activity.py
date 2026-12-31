"""Activity for tools and the idle check. Never a source of review or merge eligibility."""
from __future__ import annotations

import json
import re

import forge
import forge_review as review


def _value(value, pattern):
    if value is not None and (not isinstance(value, str) or not re.fullmatch(pattern, value)):
        raise ValueError("invalid verification field")
    return value


def _receipt(unit, task_id, root):
    """Use the ordinary custody projection, including unresolved Stop and recovery."""
    if unit.is_symlink() or any((unit/name).is_symlink() for name in (
            "request.json", "state.json", "result.json", "stop.json", "stop-request.json")):
        raise ValueError("redirected unit")
    req = forge._read_json(unit/"request.json")
    if (not isinstance(req, dict) or req.get("task_id") != task_id
            or req.get("id") != unit.name or req.get("root") != root):
        raise ValueError("verification identity mismatch")
    state = forge._unit_state(unit)
    timestamp = r"[0-9T:Z.+-]{10,40}"
    if any(type(state.get(k)) not in (int, type(None)) for k in ("passed", "failed")):
        raise ValueError("invalid verification counts")
    if type(state.get("tree_changed_during_checks")) not in (bool, type(None)):
        raise ValueError("invalid tree change flag")
    return {"verification_id": unit.name,
            "status": _value(state.get("status") or "unknown", r"[a-z_]{1,48}"),
            "created": _value(req.get("created"), timestamp),
            "finished": _value(state.get("finished"), timestamp),
            "requested_tree_sha": _value(req.get("tree_sha") or None, r"[a-f0-9]{40,64}"),
            "tree_changed_during_checks": state.get("tree_changed_during_checks"),
            "passed": state.get("passed"), "failed": state.get("failed")}


def _latest(task_id, root):
    base = forge._task_dir(task_id)/"verifications"
    if base.is_symlink():
        raise ValueError("redirected verifications")
    if not base.exists():
        return {"runs": 0, "latest": None}
    rows = [_receipt(unit, task_id, root) for unit in base.iterdir()
            if re.fullmatch(r"verify-[0-9a-f]{8}", unit.name)]
    rows.sort(key=lambda r: (r["created"] or "", r["verification_id"]), reverse=True)
    return {"runs": len(rows), "latest": rows[0] if rows else None}


_UNAVAILABLE = (ValueError, KeyError, TypeError, OSError, AttributeError, RuntimeError)


def _linked_units(task_id, folder, record):
    """Follow only mutual links to the frozen subject, merger or verification stand."""
    for key, kind in (('review_task_id', 'agents'), ('merge_task_id', 'agents'), ('verification', 'verifications')):
        try:
            plan = record.get('verification') or {}
            tid = plan.get('task_id') if key == 'verification' else record.get(key)
            if not tid or tid == task_id or not re.fullmatch(r'code-[0-9a-f]{8}', tid):
                continue
            child_dir = forge._task_dir(tid)
            if any(path.is_symlink() for path in (child_dir, child_dir/'task.json', child_dir/kind)):
                continue
            child = forge.get(tid)
            root = str(folder/'verification'/'work') if key == 'verification' else str(folder)
            if (not child or child['id'] != tid or child['root'] != root or
                    child['coordinator_task_id'] != task_id or child['coordinator_review_id'] != record['id']):
                continue
            if key == 'review_task_id':
                if record['kind'] != 'review' or child['self_review']['subject_sha256'] != record['subject_sha256']:
                    continue
                units = [u['id'] for u in record['units']]
            elif key == 'merge_task_id':
                if record['kind'] != 'merge' or child['source_update']['input_sha256'] != record['input_sha256']:
                    continue
                units = [record['unit_id']]
            else:
                if plan['root'] != root:
                    continue
                units = [u.name for u in (child_dir/kind).glob('verify-*')]
            for uid in units:
                if not re.fullmatch(('verify' if kind == 'verifications' else 'agent') + '-[a-f0-9]{8}', uid):
                    continue
                unit = child_dir/kind/uid
                if unit.is_symlink() or (unit/'request.json').is_symlink():
                    continue
                req = forge._read_json(unit/'request.json')
                if not isinstance(req, dict) or (req.get('task_id'), req.get('root'), req.get('id')) != (tid, root, uid):
                    continue
                if key == 'review_task_id' and not review.critic_assignment(child, req, uid):
                    continue
                if key == 'merge_task_id' and req.get('source_update') != child['source_update']:
                    continue
                yield unit, req
        except _UNAVAILABLE:
            continue


def review_trace(task_id, now):
    # Neither a repaired completion marker nor the child's own lost event
    # constitutes work. Do not validate a whole tree just to date a trace.
    latest = 0.0
    for path in (forge._task_dir(task_id)/'reviews').glob('*/record.json'):
        try:
            if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
                continue
            folder, record = review._record(task_id, path.parent.name)
            latest = max(latest, path.stat().st_mtime)
            report = folder/'verification'/'report.json'
            if record.get('verification') and not report.parent.is_symlink() and not report.is_symlink() and report.is_file():
                latest = max(latest, report.stat().st_mtime)
            for unit, req in _linked_units(task_id, folder, record):
                # The child can publish while the parent lock is held. Inspect
                # the durable traces after, not before, observing its exit.
                if (not (unit/'result.json').exists() and req.get('supervisor_pid')
                        and forge._unit_state(unit).get('status') == 'running'):
                    return now
                latest = max(latest, forge._unit_last_trace(unit))
                if now - latest < forge.TASK_ABANDONED_SEC:
                    return latest
        except _UNAVAILABLE:
            continue
    return latest


def _stand(task_id, review_id):
    """Check both directions and the fixed export root. Never prepare or bind a plan."""
    try:
        if (review._directory(task_id, review_id)/"record.json").is_symlink():
            raise ValueError("redirected record")
        folder, record = review._record(task_id, review_id)
        plan = record.get("verification")
        if not plan:
            return None
        child = plan["task_id"]
        if not re.fullmatch(r"code-[0-9a-f]{8}", child) or child == task_id:
            raise ValueError("invalid verification task")
        directory = forge._task_dir(child)
        if directory.is_symlink() or (directory/"task.json").is_symlink():
            raise ValueError("redirected task")
        task = forge.get(child)
        root = str(folder/"verification"/"work")
        if (not task or task["id"] != child or task.get("coordinator_task_id") != task_id
                or task.get("coordinator_review_id") != review_id
                or task["root"] != plan["root"] or plan["root"] != root):
            raise ValueError("unverified stand link")
        return {"review_id": review_id, "task_id": child,
                "export_candidate_sha256": _value(plan["candidate_sha256"], r"[a-f0-9]{64}"),
                **_latest(child, root)}
    except _UNAVAILABLE:
        return {"review_id": review_id, "unavailable": True}


def for_status(task_id, review_id, value):
    """Put the small view before potentially very large manifests in the inline head."""
    try:
        parent = _latest(task_id, forge.get(task_id)["root"])
    except _UNAVAILABLE:
        parent = {"unavailable": True}
    view = {"parent": {"task_id": task_id, **parent}, "stand": _stand(task_id, review_id)}
    if value["kind"] == "review":
        v = value.get("verification") or {}
        disposition = value.get("author_disposition")
        view["frozen_subject"] = {
            "subject_sha256": value["subject_sha256"], "verification_state": v.get("state"),
            "qualified": v.get("qualified"), "source_review_id": v.get("source_review_id"),
            "verdict": value["verdict"],
            "author_decision": disposition.get("decision") if isinstance(disposition, dict) else None,
            "current_eligibility": value["current_eligibility"],
            "tested_and_reviewed": value["tested_and_reviewed"]}
    view["hint"] = ("Runs do not grant eligibility. Use coding_verify poll with the matching "
                    "task_id and verification_id. verification_plan can create a stand.")
    if value.get('review_leads'):
        view['review_note_count'] = sum(len(row.get('review_findings', []))
                                        for row in value['review_leads'].values())
        view['rejected_note_finding_count'] = sum(len(row.get('retry_findings', []))
                                                  for row in value['review_leads'].values())
        view['hint'] = ('Check review_leads against the source before repeating a review. '
                        'These are leads, not confirmed defects or CLEAR. ' + view['hint'])
    return {"verification_activity": view, **{k: v for k, v in value.items() if k != "verification_activity"}}


def linked_stands(task_id):
    """Bound the cross-links. Do not revalidate snapshots or follow untrusted source paths."""
    try:
        folder = review._task_directory(task_id)/"reviews"
        if not folder.is_dir():
            return []
        ids = sorted((p.name for p in folder.iterdir()
                      if re.fullmatch(r"(?:review|merge)-[0-9a-f]{16}", p.name)),
                     key=lambda rid: (folder/rid).lstat().st_mtime_ns, reverse=True)
        lines = []
        for rid in ids[:12]:
            item = _stand(task_id, rid)
            if item is not None:
                lines.append("review stand " + json.dumps(item, ensure_ascii=False))
        if len(ids) > 12:
            lines.append("Only 12 recently modified review folders checked. Use coding_review list for all IDs.")
        return lines
    except _UNAVAILABLE:
        return ["Review stand links unavailable."]
