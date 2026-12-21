"""Read-only view for tool responses. Never a source of review or merge eligibility."""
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
