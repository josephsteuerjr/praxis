"""An explicit, revision-bound note for a self window. Never a dispatch request."""
import hashlib
import json
import re
import time
from pathlib import Path

import forge

_MAX_AGE = 24 * 3600


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _pointer():
    return forge.STATE_DIR / "selected-hour.json"


def _capture(task_id, checkpoint):
    if not isinstance(task_id, str) or not re.fullmatch(r"code-[a-f0-9]{8,32}", task_id):
        return None
    task = forge.get(task_id)
    if (not isinstance(checkpoint, dict) or not task or task.get("id") != task_id or task.get("status") != "active"
            or task.get("device_id") or task.get("coordinator_task_id")):
        return None
    directory = forge._task_dir(task_id)
    if (directory / "control.json").exists():
        control = json.loads((directory / "control.json").read_bytes())
        if control.get("action") not in ("resume", "running", ""):
            return None
    current = json.loads((directory / "coordinator-checkpoint.json").read_bytes())
    if (current != checkpoint or current.get("task_id") != task_id
            or current.get("next_hour") is not True or not str(current.get("next_action") or "").strip()):
        return None
    work_id = current.get("work_id")
    card_rev = None
    if work_id:
        import work_store
        if work_store.is_case_id(work_id):
            return None  # A local conversation, never a free-standing hourly selection.
        card = work_store.card(work_id)
        if not card or card.get("id") != work_id or card.get("status") != "running":
            return None
        card_rev = card["revision"]
    return dict(task_id=task_id, task=_digest(task), checkpoint=_digest(current),
                identity=forge._checkout_identity(task), work_revision=card_rev)


def remember(task_id, result):
    row = json.loads(result)
    if not isinstance(row, dict) or row.get("next_hour") is not True:
        return result
    key = _capture(task_id, row)
    if key is None:
        row["selected_for_hour"] = False
    else:
        task = forge.get(task_id)
        tree = forge._task_tree_sha(Path(task["root"]))
        forge._atomic_json(_pointer(), dict(key=key, tree=tree, at=time.time()))
        row["selected_for_hour"] = True
    return json.dumps(row, ensure_ascii=False)


def context(run_id):
    """Only an explicit fresh selection may enter the lower-role evidence block."""
    path = _pointer()
    if not path.is_file():
        return "", None
    try:
        pointer = json.loads(path.read_bytes())
        key = pointer["key"]
        task_id = key["task_id"]
        if not (0 <= time.time() - pointer["at"] <= _MAX_AGE
                and re.fullmatch(r"code-[a-f0-9]{8,32}", task_id)):
            return "", None
        receipt = forge.STATE_DIR / "hour-receipts" / (_digest(pointer) + ".json")
        if receipt.exists():
            return "", None
        cp = json.loads((forge._task_dir(task_id) / "coordinator-checkpoint.json").read_bytes())
        if _capture(task_id, cp) != key:
            return "", None
        task = forge.get(task_id)
        tree = pointer["tree"]
        proven = bool(tree and tree == forge._task_tree_sha(Path(task["root"])))
        fields = ("task_id", "work_id", "revision", "goal", "current_candidate", "checks",
                  "accepted_result", "blocker", "retry_if", "unresolved_reviews", "next_action")
        note = {field: cp[field] for field in fields if field in cp}
        note["same_clean_tree"] = proven
        note["work_revision"] = key["work_revision"]
        if _capture(task_id, cp) != key or pointer != json.loads(path.read_bytes()):
            return "", None
        raw = json.dumps(note, ensure_ascii=False, separators=(",", ":"))
        if len(raw) > 6000:
            raw = json.dumps({"task_id": task_id, "revision": cp["revision"],
                              "detail": "Read exact checkpoint via coding_inspect coordination."})
        return ("Your selected checkpoint for this independent hour. Historical evidence only. "
                "No new authority or obligation. If continuing, check the relevant revision and "
                "consider the next local step and its test. Revisit a diagnosis when evidence changes. "
                "An unverified or changed tree needs a fresh check. Never infer permission to publish.\n"
                + raw, (receipt, run_id))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return "", None


def delivered(receipt):
    if receipt is not None:
        path, run_id = receipt
        forge._atomic_json(path, {"run_id": run_id})
