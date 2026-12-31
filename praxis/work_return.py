"""Consume verified linked outcomes through the single Forge pump.

One immutable result per identity. A transport key is retired only after proven
presentation in a done run, or an explicitly silent, durably retained observation.
The per-root file lock spans run admission. A second process cannot create a
second run during the gap between reservation and RunManager.create.

A result of the same work that arrives while the reserved run is still between
two model calls joins that SAME run as a supplement: a separate record bound to
one model call, saved before that call's input and carried by it as one new line
after the untouched prefix. The original bundle, wakes, first input and checkpoint
never change, and each result keeps the proof of its own presentation.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import os
from pathlib import Path
import stat
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import NamedTuple

import run_context
import work_lifecycle as work
import work_barrier as barrier
import work_receipts
from forge_outcome import Outcome
from work_receipts import _writer_free

log = logging.getLogger(__name__)
KINDS = {"subagent_result", "forge_review_result"}
MARK = "[linked Forge receipts v1] "
SUPPLEMENT_MARK = "[linked Forge receipts v1 supplement] "
# A claim field each supplement may carry; none is free text or model output.
SUPPLEMENT_REQUIRED = frozenset({"call_id", "keys", "events", "wakes", "bundle", "revision"})
SUPPLEMENT_OPTIONAL = frozenset({"proof", "presented"})
SUPPLEMENT_PAGE = 50
# Publications observed at a supplement boundary of the current process, by root.
# The pass that ran the turn retires them with its own observations; a later pass
# finds them again in the journal, so nothing depends on this memory.
_SUPPLIED = {}
_next_scan = {}
_EVIDENCE = ContextVar("linked_return_evidence", default=None)


@contextmanager
def _evidence_cache():
    if _EVIDENCE.get() is not None:
        yield
        return
    token = _EVIDENCE.set({})
    try:
        yield
    finally:
        _EVIDENCE.reset(token)


def _cached_evidence(function):
    @wraps(function)
    def inner(*args, **kwargs):
        with _evidence_cache():
            return function(*args, **kwargs)
    return inner


def _journal(manager, run_id):
    cache = _EVIDENCE.get()
    if cache is None:
        return manager.iter_events(run_id, strict=True)
    key = ("journal", id(manager), run_id)
    if key not in cache:
        cache[key] = list(manager.iter_events(run_id, strict=True))
    return cache[key]


def request_scan(base):
    """A ready card may have no pending publication. This is only a local hint."""
    _next_scan.pop(str(base), None)


def scan_due(base):
    # A busy or debounced tick may never enter the pump. Don't spend the
    # idle scan interval on that check while there are cards to inspect.
    if not work.enabled() or time.monotonic() < _next_scan.get(str(base), 0):
        return False
    if work.roots(base):
        return True
    _next_scan[str(base)] = time.monotonic() + 60
    return False


class TemporarilyStopped(work.Conflict):
    """External switch closed before the first effect of a claimed resume."""


def _switches_open(base, control):
    from core import events
    try:
        value = json.loads(control.read_bytes())
    except FileNotFoundError:
        if control.is_symlink():
            return False
    else:
        if not isinstance(value, dict) or value.get("action") != "resume":
            return False
    # A dangling marker still expresses a stop. Only proven absence permits entry.
    memory = Path(base) / "memory"
    for marker in (memory / ".panic", memory / ".control/autonomy-paused.json"):
        try:
            marker.lstat()
        except FileNotFoundError:
            if marker.parent.is_symlink():
                return False
            continue
        except OSError:
            return False
        return False
    return work.enabled() and events.enabled()


def _allow(base, row, manager, *, require_open=False):
    root = row["root_id"]
    if row.get("reconciliation"):
        return False
    if row["durable_source"]:
        original = manager.manifest(row["source_run"])
        ctx = original["context"]
        if (ctx["run_id"] != row["source_run"] or ctx["scope"] != row["address"]["scope"]
                or str(ctx.get("origin_chat_id") or "") != row["address"]["chat"]
                or original.get("status") not in work.run_manager.TERMINAL_STATUSES):
            return False
    # The sealed link may disappear or be replaced independently of the projection.
    if work._verified(work.task(base, root))["seal"] != row["start_seal"]:
        return False
    control = Path(base) / "memory/.forge/tasks" / root / "control.json"
    if not _switches_open(base, control):
        if require_open:
            raise TemporarilyStopped("linked return stopped at admission")
        return False
    return True


def _dir_state(manager, run_id):
    """An absent manifest in a present directory is NEVER proof of absence."""
    manager._validate_id(run_id)
    hits = []
    try:
        buckets = list(manager.root.iterdir())
    except FileNotFoundError:
        # A new RunManager can legitimately have no history yet.
        work._check(manager.base.is_dir() and not manager.root.is_symlink(), "run store unavailable")
        buckets = []
    for bucket in buckets:
        if not stat.S_ISDIR(bucket.stat().st_mode):
            continue
        path = bucket / run_id
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        work._check(stat.S_ISDIR(info.st_mode), "untrusted run directory")
        hits.append(path)
    work._check(len(hits) <= 1, "duplicate run directory")
    return hits[0] if hits else None


def _verify_membership(claim, row):
    """Bind every reserved key to its immutable line and publication, in order."""
    from agent import forge_wake_key

    def check(part, version):
        keys = part["keys"]
        events = part["events"]
        wakes = part["wakes"]
        bundle = json.loads(part["bundle"])
        work._check(isinstance(bundle, dict) and bundle.get("root") == row["root_id"] == claim["root"]
                    and bundle.get("work_id") == row["id"] and bundle.get("run_id") == claim["run_id"]
                    and type(version) is int and version >= 1 and bundle.get("revision_at_claim") == version
                    and isinstance(keys, list) and keys and all(type(k) is str and k for k in keys)
                    and len(set(keys)) == len(keys) and bundle.get("keys") == keys
                    and part.get("presented", keys) == keys
                    and isinstance(events, list) and isinstance(wakes, list)
                    and len(events) == len(wakes) == len(set(wakes)) == len(keys)
                    and isinstance(bundle.get("outcomes"), list) and len(bundle["outcomes"]) == len(keys),
                    "linked reservation membership changed")
        expected = barrier.bundle_fields(row, keys)
        work._check(bundle.get("barrier_id") == expected.get("barrier_id")
                    and all(bundle.get(k) == v for k, v in expected.items()), "barrier scope changed")
        for key, event, wake, outcome in zip(keys, events, wakes, bundle["outcomes"]):
            item = row["results"][key]
            fact = item["fact"]
            # A later publication may be added or sort before the one claimed.
            # Use the original ID, including the pre-publication recovery ID.
            publication = event["id"]
            work._check(fact["key"] == key and isinstance(outcome, dict)
                        and (not item.get("barrier_id") or outcome == _outcome(item))
                        and outcome.get("sha256") == fact["result_sha"] and outcome.get("item") == fact["item"]
                        and event == dict(_event(item), id=publication)
                        and (publication == "recovered-" + key or publication in item["publications"])
                        and wake == forge_wake_key(event), "linked publication changed")

    check(claim, claim["version"])
    work._check(claim["goal"] == "forge-event: " + claim["root"] + " " + work.digest(claim["bundle"]),
                "linked claim identity changed")
    for supplement in _supplements(claim):
        check(supplement, supplement["revision"])


def _matching(manager, root, claim, row):
    _verify_membership(claim, row)
    run_id = claim["run_id"]
    path = _dir_state(manager, run_id)
    if path is None:
        return None, None
    work._check(stat.S_ISREG((path / "manifest.json").lstat().st_mode), "missing manifest")
    manifest = manager.manifest(run_id)
    ctx = manifest["context"]
    work._check(ctx["run_id"] == run_id and ctx["kind"] == "task_window"
                and ctx["principal_id"] == "praxis:self" and ctx["scope"] == "owner"
                and not ctx.get("origin_chat_id") and not ctx.get("delivery_chat_id")
                and ctx["goal"] == claim["goal"] and claim["root"] == root,
                "wrong run owner or bundle")
    return path, manifest


def _text(v):
    if isinstance(v, list):
        return "\n".join(map(_text, v))
    if isinstance(v, dict):
        return _text(v.get("text") or v.get("content"))
    return v if isinstance(v, str) else ""


def _artifact(path, event):
    ref = event["result"]
    source = (path / ref["path"]).resolve(strict=True)
    work._check(path.resolve() in source.parents, "model artifact escaped run")
    cache = _EVIDENCE.get()
    key = ("artifact", source, ref["sha256"])
    if cache is not None and key in cache:
        return cache[key]
    raw = source.read_bytes()
    work._check(hashlib.sha256(raw).hexdigest() == ref["sha256"], "model artifact changed")
    value = json.loads(raw)
    work._check(isinstance(value, dict), "invalid model artifact")
    if cache is not None:
        cache[key] = value
    return value


def _calls(manager, run_id):
    """Match durable outputs to effective requests, in journal order.

    Preparation, progress and an unrelated completion are not responses.
    KEAT may replace the prepared request just before dispatch.
    """
    calls = {}
    started, failed = set(), set()
    for entry in _journal(manager, run_id):
        kind = entry.get("kind")
        if kind not in {"model_input", "model_input_fallback", "model_started", "model_output", "model_failed"}:
            continue
        cid = entry.get("call_id")
        work._check(isinstance(cid, str) and cid, "unbound model evidence")
        if kind == "model_input":
            work._check(cid not in calls, "duplicate model request")
            calls[cid] = [entry, entry, None]
            continue
        work._check(cid in calls, "model evidence without request")
        turn = calls[cid]
        work._check(turn[2] is None and cid not in failed, "conflicting model response")
        if kind == "model_started":
            work._check(cid not in started and entry.get("role", "voice") == "voice",
                        "invalid model start")
            started.add(cid)
            continue
        work._check(cid in started, "model evidence without matching start")
        if kind == "model_input_fallback":
            work._check(turn[0] is turn[1] and entry.get("name") == "model-input-fallback",
                        "ambiguous model fallback")
            path = _dir_state(manager, run_id)
            original, fallback = _artifact(path, turn[0]), _artifact(path, entry)
            legacy = original.get("keat_economy_legacy_messages", original["messages"])
            keat = original.get("keat")
            work._check(isinstance(keat, dict) and keat.get("served") is True
                        and fallback.get("reason") == "keat_final_revocation"
                        and isinstance(legacy, list) and fallback.get("messages") == legacy
                        and isinstance(fallback.get("tools"), list) and fallback["tools"] == original["tools"]
                        and fallback["system"] in (original["system"],
                                                  original.get("frame_v6_live_system", original["system"])),
                        "invalid model fallback")
            turn[1] = entry
        elif kind == "model_failed":
            failed.add(cid)
        else:
            turn[2] = entry
    return calls


def _receipt(path, run_id, request, output):
    _artifact(path, output)
    return dict(run_id=run_id, call_id=request["call_id"], sha256=request["result"]["sha256"],
                output_sha256=output["result"]["sha256"])


def _exact_bundle(messages, claim):
    """Only a complete user text line can present the reservation. No tool blocks."""
    def texts(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, list):
            for part in value:
                if isinstance(part, str):
                    yield part
                elif (isinstance(part, dict) and part.get("type") in {"text", "input_text"}
                      and isinstance(part.get("text"), str)):
                    yield part["text"]
    # current_user_message quotes each line of the seed with "> ".
    lines = (line.removeprefix("> ") for m in messages
             if isinstance(m, dict) and m.get("role") == "user"
             for text in texts(m.get("content")) for line in text.split("\n"))
    return [line for line in lines if line.startswith(MARK)] == [MARK + claim["bundle"]]


def _texts(value):
    """User text only: a plain string or text blocks. Tool blocks never count."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for part in value:
            if isinstance(part, str):
                yield part
            elif (isinstance(part, dict) and part.get("type") in {"text", "input_text"}
                  and isinstance(part.get("text"), str)):
                yield part["text"]


def _lines(messages, mark):
    """Complete user text lines that start with `mark`, in tape order."""
    return [line for message in messages if isinstance(message, dict) and message.get("role") == "user"
            for text in _texts(message.get("content"))
            for line in (part.removeprefix("> ") for part in text.split("\n"))
            if line.startswith(mark)]


def _supplements(claim):
    """Validated supplement records in issue order. A claim may carry none."""
    stored = claim.get("supplements", [])
    work._check(isinstance(stored, list), "invalid linked supplement")
    seen, out = set(claim["keys"]), []
    for item in stored:
        work._check(isinstance(item, dict) and SUPPLEMENT_REQUIRED <= set(item)
                    and set(item) <= SUPPLEMENT_REQUIRED | SUPPLEMENT_OPTIONAL
                    and type(item.get("call_id")) is str and item["call_id"]
                    and type(item.get("keys")) is list and item["keys"]
                    and all(type(k) is str and k for k in item["keys"])
                    and len(set(item["keys"])) == len(item["keys"])
                    and not seen.intersection(item["keys"])
                    and type(item.get("events")) is list and type(item.get("wakes")) is list
                    and len(item["events"]) == len(item["wakes"]) == len(item["keys"])
                    and all(type(w) is str and w for w in item["wakes"])
                    and len(set(item["wakes"])) == len(item["wakes"])
                    and type(item.get("bundle")) is str
                    and type(item.get("revision")) is int and item["revision"] >= 1
                    and (not item.get("proof") or type(item["proof"]) is dict)
                    and ("presented" not in item or item["presented"] == item["keys"]),
                    "invalid linked supplement")
        try:
            bundle = json.loads(item["bundle"])
        except ValueError:
            raise work.Conflict("invalid linked supplement") from None
        work._check(type(bundle) is dict and bundle.get("keys") == item["keys"]
                    and bundle.get("root") == claim["root"]
                    and bundle.get("run_id") == claim["run_id"]
                    and bundle.get("revision_at_claim") == item["revision"]
                    and all(type(e) is dict and type(e.get("payload")) is dict
                            and e["payload"].get("work_result") == key
                            for e, key in zip(item["events"], item["keys"])),
                    "invalid linked supplement")
        seen.update(item["keys"])
        out.append(item)
    return out


def _due(claim, calls, call_id):
    """Supplements whose line the input of `call_id` must carry, in issue order.

    A supplement belongs to the history of its run from the moment its call's
    input exists: that input and every later one carry it. Inputs saved before
    it stay valid without it. A call that never left for the provider is no
    history: its supplement is bound again to the call that does.
    """
    supplements = _supplements(claim)
    if not supplements:
        return []
    order = {cid: index for index, cid in enumerate(calls)}
    at = order.get(call_id, len(order))
    return [s for s in supplements
            if s["call_id"] == call_id or order.get(s["call_id"], len(order)) < at]


def _exact_supplements(messages, due):
    """Exactly the due supplement lines, in issue order. An older input carries none."""
    return _lines(messages, SUPPLEMENT_MARK) == [SUPPLEMENT_MARK + s["bundle"] for s in due]


def _input_exact(path, claim, calls, call_id, captured=None):
    """The saved input of one call presents exactly what the claim issued by then."""
    first, request, output = calls[call_id]
    payload = _artifact(path, request)
    messages = payload["messages"]
    if captured is not None:
        captured.update(messages=messages, seq=request["seq"], tools=payload.get("tools"), request=request)
    if not _exact_bundle(messages, claim) or json.loads(claim["bundle"]).get("keys") != claim["keys"]:
        return False
    due = _due(claim, calls, call_id)
    if not _exact_supplements(messages, due):
        return False
    wakes = (first.get("metadata") or {}).get("wake_keys_v1")
    work._check(isinstance(wakes, list) and sorted(wakes) == sorted(
        claim["wakes"] + [wake for s in due for wake in s["wakes"]]),
        "different publication set")
    return True


def _proof(manager, path, claim, *, preparing=None, captured=None):
    calls = _calls(manager, claim["run_id"])
    for call_id, (first, request, output) in calls.items():
        if preparing and call_id != preparing:
            continue
        if not output and not preparing:
            continue
        if not _input_exact(path, claim, calls, call_id, captured):
            return None
        if output:
            return _receipt(path, claim["run_id"], request, output)
        if preparing:
            return True  # admission only, never persisted as presentation
    return None


def _supplement_receipt(manager, path, claim, supplement, calls=None):
    """Receipt of the call that presents this supplement; None until it has output.

    That call's saved input must still carry exactly this supplement. A recorded
    proof can never be replaced by a different response.
    """
    calls = _calls(manager, claim["run_id"]) if calls is None else calls
    call_id = supplement["call_id"]
    if call_id not in calls:
        return None
    first, request, output = calls[call_id]
    work._check(_input_exact(path, claim, calls, call_id), "supplement input changed")
    if output is None:
        return None
    receipt = _receipt(path, claim["run_id"], request, output)
    work._check(not supplement.get("proof") or supplement["proof"] == receipt,
                "supplement input changed")
    return receipt


def _issued(manager, claim):
    """Keys of supplements that already left for the provider in this run."""
    supplements = _supplements(claim)
    started = _started_calls(manager, claim, supplements) if supplements else set()
    return {key for s in supplements if s["call_id"] in started for key in s["keys"]}


def _presenting_claim(row, run_id):
    """The claim of `run_id`: still live, or the one a finished run left in history."""
    claim = row.get("claim")
    if isinstance(claim, dict) and claim.get("run_id") == run_id:
        return claim
    claim = (row.get("reconciliation") or {}).get("reconciled_run")
    if isinstance(claim, dict) and claim.get("run_id") == run_id:
        return claim
    for entry in reversed(row["history"]):
        prior = entry.get("claim")
        if not isinstance(prior, dict):
            prior = (entry.get("problem") or {}).get("reconciled_run")
        if isinstance(prior, dict) and prior.get("run_id") == run_id:
            return prior
    return None


@_cached_evidence
def presentation_valid(manager, row, key):
    """`key`'s recorded proof is an intact call whose saved input presents `key`.

    A result presented by a supplement must keep the proof of the supplement's
    own call. Every other result keeps its previous check.
    """
    item = (row.get("results") or {}).get(key) or {}
    shown = item.get("shown")
    if not shown:
        return False
    try:
        _complete_journal(manager, shown["run_id"], manager.manifest(shown["run_id"]))
    except (OSError, KeyError, TypeError, ValueError, work.run_manager.RunError):
        return False
    claim = _presenting_claim(row, shown.get("run_id"))
    if not isinstance(claim, dict) or "keys" not in claim:
        try:
            return _shown_poll(manager, key, item, shown)
        except (OSError, KeyError, TypeError, ValueError, work.run_manager.RunError):
            return False
    try:
        path, _ = _matching(manager, row["root_id"], claim, row)
        supplement = next((s for s in _supplements(claim) if key in s["keys"]), None)
    except (OSError, KeyError, TypeError, ValueError, work.run_manager.RunError):
        return False
    if supplement is None:
        if key not in claim["keys"]:
            try:
                return _shown_poll(manager, key, item, shown)
            except (OSError, KeyError, TypeError, ValueError, work.run_manager.RunError):
                return False
        try:
            return claim.get("proof") == shown and path is not None and \
                _proof(manager, path, claim) == shown
        except (OSError, KeyError, TypeError, ValueError, work.run_manager.RunError):
            return False
    try:
        return supplement.get("proof") == shown and path is not None and \
            _supplement_receipt(manager, path, claim, supplement) == shown
    except (OSError, KeyError, TypeError, ValueError, work.run_manager.RunError):
        return False


def _withheld(manager, run_id):
    """Calls whose only dispatch was a proven local refusal before the provider."""
    return _local_refusals(_journal(manager, run_id))


def _record_supplements(row, claim, manager, path):
    """Write each newly proven supplement presentation to its own results.

    A supplement whose request provably never reached the provider has nothing
    to prove: whatever became of its saved input, it presented nothing.
    """
    supplements = _supplements(claim)
    started = _started_calls(manager, claim, supplements)
    withheld = _withheld(manager, claim["run_id"])
    calls = _calls(manager, claim["run_id"])
    fresh = []
    for supplement in supplements:
        if supplement["call_id"] not in started or supplement["call_id"] in withheld:
            continue
        prior = supplement.get("proof")
        if prior:
            work._check(all(row["results"][key]["shown"] == prior for key in supplement["keys"]),
                        "different original response")
            continue
        shown = _supplement_receipt(manager, path, claim, supplement, calls)
        if not shown:
            continue
        supplement["proof"] = shown
        supplement["presented"] = list(supplement["keys"])
        for key in supplement["keys"]:
            prior = row["results"][key]["shown"]
            work._check(not prior or prior == shown, "different original response")
            row["results"][key]["shown"] = shown
        fresh.append(supplement)
    return fresh


def _finish_claim(row, claim, proof, *, manager, path):
    """Settle what a terminal run provably presented, each result with its own proof.

    Returns the results whose presentation is unknown: a request that crossed
    the provider boundary without a saved output may have been seen. Their claim
    then stays reserved, so neither a new run nor a replay presents them again.
    """
    calls = _calls(manager, claim["run_id"])
    supplements = _supplements(claim)
    if proof:
        claim["proof"] = proof
        claim["presented"] = list(claim["keys"])
    started = _started_calls(manager, claim, supplements)
    withheld = _withheld(manager, claim["run_id"])
    joined, unknown = [], []
    for supplement in supplements:
        call_id = supplement["call_id"]
        if call_id not in started or call_id in withheld:
            # Proven absent from every provider request: the result was never
            # presented here and keeps its ordinary separate path.
            continue
        shown = _supplement_receipt(manager, path, claim, supplement, calls)
        if shown:
            work._check(not supplement.get("proof") or supplement["proof"] == shown,
                        "different original response")
            supplement["proof"] = shown
            supplement["presented"] = list(supplement["keys"])
            joined.extend((key, shown) for key in supplement["keys"])
        else:
            unknown.extend(supplement["keys"])
    started_calls = _effective_started(_journal(manager, claim["run_id"]))
    for call_id, (_, request, output) in calls.items():
        if output is not None or call_id not in started_calls or call_id in withheld:
            continue
        # A later failed request carries the complete tape. Only an inline
        # result *first* presented here is uncertain. Compare the exact poll
        # receipt, not just the result key or the card's mutable settled flag.
        for key, inline in _inline_results(
                row, _artifact(path, request)["messages"], manager, claim["run_id"],
                before=request["seq"], covered=work.claim_keys(claim)):
            fact = row["results"][key]["fact"]
            if inline.get("preview_only"):
                if _answered_projection(manager, inline, fact, calls, request):
                    continue
            elif _poll_proof(manager, inline, fact=fact, calls=calls, before=request["seq"]):
                continue
            if key not in unknown:
                unknown.append(key)
    for key, shown in [(key, proof) for key in claim["keys"]] + joined:
        item = row["results"][key]
        work._check(not item["shown"] or item["shown"] == shown, "different original response")
        item.update(shown=shown, settled=claim["run_id"])
        if not item["decision"]:
            row.setdefault("unresolved_since", work.work_store._now())
    if not unknown:
        row["claim"] = None
    return unknown


def _shown_valid(manager, shown):
    if not shown or not shown.get("output_sha256"):
        return False
    run_id = shown["run_id"]
    path = _dir_state(manager, run_id)
    pair = _calls(manager, run_id).get(shown["call_id"])
    if path is None or not pair or not pair[2]:
        return False
    _artifact(path, pair[1])
    return _receipt(path, run_id, pair[1], pair[2]) == shown


def _uncertain(base, row, reason, keys=()):
    prior = row.get("reconciliation")
    keys = keys or work.claim_keys(row.get("claim"))
    work.hold(row, reason, keys)
    if prior != row["reconciliation"]:
        work._save(base, row, "delivery_held", problem=row["reconciliation"])


def _complete_journal(manager, run_id, manifest):
    """A truncated log is not evidence of the absence of output or tools."""
    events = list(_journal(manager, run_id))
    work._check(events and events[0]["kind"] == "run_created"
                and type(manifest["event_seq"]) is int and len(events) == manifest["event_seq"]
                and all(e["run_id"] == run_id and type(e["seq"]) is int and e["seq"] == i
                        for i, e in enumerate(events, 1)),
                "incomplete run journal")
    return events


def _terminal_evidence(manager, claim, manifest):
    run_id = claim["run_id"]
    events = _complete_journal(manager, run_id, manifest)
    changes = [e for e in events if e["kind"] == "status_changed"]
    work._check(changes and changes[-1]["to_status"] == manifest["status"]
                and manifest["terminal"]["status"] == manifest["status"]
                and not manager.outstanding_tools(run_id), "incomplete terminal journal")
    return events


def _before_response(manager, claim, manifest):
    events = _terminal_evidence(manager, claim, manifest)
    if manifest["status"] not in ("failed", "cancelled") or claim.get("proof") or claim.get("presented"):
        return False
    return _no_dispatch(events)


def _no_dispatch(events):
    # A complete journal can prove that preparation never reached dispatch.
    # After a model intent, require a positive, call-bound local refusal.
    # Neither transport failure nor missing output proves non-admission.
    prepared, started, withheld = set(), set(), set()
    for event in events:
        kind, cid = event["kind"], event.get("call_id")
        if kind in ("hand_requested", "forge_event_dispatch") or kind.startswith("tool_"):
            return False
        if not kind.startswith("model_") or kind == "model_preparation_timing":
            continue
        if not isinstance(cid, str) or not cid or cid in withheld:
            return False
        if kind == "model_input" and cid not in prepared:
            prepared.add(cid)
        elif kind == "model_started" and cid in prepared and cid not in started:
            started.add(cid)
        elif kind == "model_input_fallback" and cid in started:
            continue
        elif kind == "model_failed" and cid in started and event.get("linked_not_dispatched") is True:
            withheld.add(cid)
        else:
            return False
    # The adapter cannot be entered until the strict model_started write.
    # A crash after persisting only model_input leaves no dispatch intent.
    # Every started call, including any earlier attempt, still needs proof.
    return started == withheld


@_cached_evidence
def reconcile(base, row, manager, selected):
    """Explicit CAS repair inside the work decision lock. No calls or external effects."""
    try:
        _reconcile(base, row, manager, selected)
    except work.Conflict:
        raise
    except (OSError, KeyError, TypeError, ValueError, work.run_manager.RunError) as exc:
        raise work.Conflict("reconciliation evidence unavailable") from exc


def _reconcile(base, row, manager, selected):
    from work_bridge import verify
    root = row["root_id"]
    problem = row["reconciliation"]
    work._check(work._verified(work.task(base, root))["seal"] == row["start_seal"],
                "work link changed")
    work._check(isinstance(selected, list) and all(isinstance(k, str) for k in selected)
                and len(set(selected)) == len(selected), "invalid selection")
    claim = row["claim"]
    unresolved = False
    if not claim and problem.get("attempt"):
        claim = next((e["claim"] for e in reversed(row["history"])
                      if e.get("claim", {}).get("run_id") == problem["attempt"]), None)
        work._check(claim, "missing failed attempt")
    if claim:
        path, manifest = _matching(manager, root, claim, row)
        if not manifest:
            work._check(not claim.get("created") and not claim.get("presented")
                        and not claim.get("run_unverified") and not problem.get("attempt"),
                        "created run missing")
            row["claim"] = None
        else:
            proof = _proof(manager, path, claim)
            work._check(not claim.get("proof") or proof == claim["proof"], "input changed")
            if manifest["status"] in ("paused", "running", "blocked", "pending"):
                # The existing manager alone may resume a nonterminal run.
                work._check(not (manifest['status'] == 'paused' and claim.get('run_unverified') and any(
                    e['kind'] == 'tool_reconciled' for e in _journal(manager, claim['run_id']))),
                    'close the reconciled run before releasing its work')
                work._check(not problem.get("attempt") and not selected, "run still active")
                claim["created"] = True
            elif manifest["status"] in work.run_manager.TERMINAL_STATUSES and proof:
                _terminal_evidence(manager, claim, manifest)
                unknown = _finish_claim(row, claim, proof, manager=manager, path=path)
                if unknown:
                    # What is proven is settled and stays so. What may have reached
                    # her without a saved response stays reserved: never replayed.
                    work.hold(row, "unconfirmed supplement presentation", unknown)
                    claim["run_unverified"] = True
                    unresolved = True
            else:
                work._check(_before_response(manager, claim, manifest), "run outcome still unknown")
                row["claim"] = None
        problem["reconciled_run"] = dict(claim)
    reserved = work.claim_keys(claim)
    groups = {}
    for key, item in row["results"].items():
        if not item.get("superseded"):
            groups.setdefault((item["fact"]["target"], bool(item.get("report_for"))), []).append(key)
    chosen = set()
    for keys in groups.values():
        if not set(keys).intersection(problem["keys"]) and not (claim and set(keys).intersection(reserved)):
            continue
        winner = keys[0]
        if len(keys) > 1:
            matches = set(keys).intersection(selected)
            work._check(len(matches) == 1, "select the exact current result per conflict")
            winner, = matches
            chosen.add(winner)
        active = row["results"][winner]
        fresh = verify(base, active["fact"])
        work._check(Outcome.read(fresh).can_finish_wait and fresh["key"] == winner
                    and fresh["root"] == root and work_receipts.matches_target(active["fact"], fresh),
                    "result evidence not restored")
        if active["shown"]:
            work._check(presentation_valid(manager, row, winner), "original presentation unavailable")
        elif _foreign_pending(manager, row, winner):
            work.hold(row, "unconfirmed cross-task poll", [winner])
            unresolved = True
        for k in keys:
            if k == winner:
                continue
            old = row["results"][k]
            work._check(not old.get("barrier_id") or not row["return_barrier"]["ready_revision"],
                        "cannot replace a ready barrier member")
            if not work.replaceable(row, k):
                # A closed card can record a correction of the same assignment
                # without reopening it. Neither its old proof nor the author's
                # decision transfers to the corrected bytes.
                proof = old.get("shown")
                work._check(k not in work.claim_keys(row.get("claim"))
                            and proof and old.get("settled") == proof.get("run_id")
                            and work_receipts.matches_target(old["fact"], fresh)
                            and (row["author_phase"] in work.CLOSED
                                 or work_receipts.refines(base, old["fact"], fresh))
                            and presentation_valid(manager, row, k),
                            "cannot replace a possible presentation")
            work.supersede(row, old, winner)
            if old["expected"]:
                work._check(work_receipts.matches_target(old["fact"], fresh), "assignment changed")
                paused = row["author_phase"] in work.PAUSED
                if old.get("barrier_id"):
                    active.update(barrier_id=old["barrier_id"], muted=True)
                    paused = True
                active.update(expected=True, wait_goal=old["wait_goal"], paused=paused,
                              muted=bool(paused or row["author_phase"] in work.CLOSED or active.get("quiet")))
        if len(keys) > 1 and active.get("expected") and work.satisfy_condition(row, fresh):
            active["via_condition"] = True
    work._check(chosen == set(selected), "unexpected reconciliation selection")
    if not unresolved:
        row.pop("reconciliation")
        barrier.refresh(base, row)


@_cached_evidence
def capture(base, root, manager, expected_id):
    """Reconcile on restart, before a decision, or after a turn. Never call the model."""
    with work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        claim = row.get("claim")
        if not claim or claim["run_id"] != expected_id:
            return "changed"
        if row.get("reconciliation"):
            return "uncertain"
        try:
            path, manifest = _matching(manager, root, claim, row)
            if not manifest:
                work._check(not claim.get("created") and not claim.get("presented"),
                            "previously created run disappeared")
                if row["phase"] in work.STOPPED or claim.get("stop_requested"):
                    # No run ever created. Release only the reservation, keep the facts.
                    if row["phase"] != "uncertain":
                        row["claim"] = None
                        # A resume may already have released the held results.
                        if row["phase"] in work.STOPPED:
                            for k in claim["keys"]:
                                row["results"][k]["muted"] = True
                        work._save(base, row, "withheld", run_id=expected_id)
                    return "withheld"
                return "reserved"
            created_now = not claim.get("created")
            claim["created"] = True
            proof = _proof(manager, path, claim)
            state = manifest["status"]
            if state in ("failed", "cancelled") and not proof:
                work._check(_before_response(manager, claim, manifest), "unconfirmed presentation")
                row["claim"] = None
                work.hold(row, "failed_before_presentation", work.claim_keys(claim),
                          state="retryable", attempt=expected_id)
                work._save(base, row, "failed_before_presentation", claim=claim, status=state)
                return "retryable"
            work._check(state not in ("in_doubt", "aborted"), "run requires reconciliation")
            if state in work.run_manager.TERMINAL_STATUSES:
                _terminal_evidence(manager, claim, manifest)
            work._check(state != "done" or proof, "no confirmed first input")
            work._check(not claim.get("proof") or claim["proof"] == proof, "input changed")
            # A matching response establishes presentation, not continuing
            # authority over the source. It may change during this run.
            new_proof = proof and not claim.get("proof")
            if proof:
                claim["presented"] = list(claim["keys"])
                claim["proof"] = proof
                for k in claim["keys"]:
                    prior = row["results"][k]["shown"]
                    work._check(not prior or prior == proof, "original response changed")
                    row["results"][k]["shown"] = proof
                if not _current(base, row, claim["keys"]):
                    if new_proof and not row.get("reconciliation"):
                        work._save(base, row, "input", run_id=expected_id, proof=proof)
                    return "uncertain"
            # Each supplement settles only against the response to its own call.
            # The original proof above is never rewritten by a later result.
            presented = _record_supplements(row, claim, manager, path)
            if presented and not _current(base, row, [k for s in presented for k in s["keys"]]):
                if not row.get("reconciliation"):
                    work._save(base, row, "supplement_input", run_id=expected_id)
                return "uncertain"
            if state in work.run_manager.TERMINAL_STATUSES:
                # A response survives a later failure. Keep its original pair pinned.
                unknown = _finish_claim(row, claim, proof, manager=manager, path=path)
                if unknown:
                    # A direct read with no wait need not belong to the bundle.
                    # Name it in the hold as well as the reserved results.
                    claim["run_unverified"] = True
                    _uncertain(base, row, "unconfirmed supplement presentation",
                               work.claim_keys(claim) + unknown)
                    return "uncertain"
        except Exception as exc:
            claim["run_unverified"] = True
            _uncertain(base, row, str(exc) if isinstance(exc, work.Conflict)
                       else "run evidence unavailable", work.claim_keys(claim))
            return "uncertain"
        if state in work.run_manager.TERMINAL_STATUSES:
            work._save(base, row, "run_done" if state == "done" else "run_ended_after_response",
                       claim=claim, status=state)
        elif created_now or new_proof or presented:
            work._save(base, row, "input" if proof else "created", run_id=expected_id, proof=proof,
                       **({"supplements": [s["call_id"] for s in presented]} if presented else {}))
        return state


def _event(item):
    # Reconstruct from verified machine fields only, never copy untrusted free text.
    fact = item["fact"]
    payload = {k: fact[k] for k in ("task_id", "agent_id", "review_id", "review_task_id",
                                     "subject_sha256", "status", "verdict", "forge_status",
                                     "verification_id", "candidate_sha256") if fact.get(k)}
    payload.update(schema="praxis.linked-result.v1", result_sha=fact["result_sha"],
                   work_result=fact["key"], role=fact["kind"])
    return {"dedup_key": fact["source_key"] or ("linked:" + fact["key"]),
            "id": next(iter(item["publications"]), "recovered-" + fact["key"]),
            "payload": payload}


def _source_state(base, row, key):
    """Re-open the source of one receipt. True: current. None: read again later."""
    from work_bridge import verify
    fact = row["results"][key]["fact"]
    fresh = verify(base, fact)
    if work_receipts.provisional(base, fact):
        return None  # v2 provisional publication, still awaiting final critics
    if fresh.get("reason") == "source_io_error":
        return None  # Retry the same evidence on a later pass.
    return bool(Outcome.read(fresh).can_finish_wait
                and fresh.get("root") == row["root_id"] and fresh.get("key") == key
                and (not row["results"][key].get("barrier_id")
                     or (Outcome.read(fresh) == Outcome.read(fact)
                         and bool(fresh.get("quiet")) == bool(fact.get("quiet"))))
                and work_receipts.matches_target(fact, fresh)
                and all(fresh.get(k) == fact.get(k) for k in
                        ("kind", "target", "revision", "result_sha", "status", "verdict")))


def _current(base, row, keys):
    """Re-open the source of each receipt, including a recovered reservation."""
    for key in keys:
        state = _source_state(base, row, key)
        if state is None:
            return False
        if not state:
            _uncertain(base, row, "result evidence changed before delivery", keys)
            return False
    return True


def _unchanged(base, row, keys):
    """The same source check without holding the card.

    A result that changed or cannot be read right now is not supplemented. It
    keeps its ordinary separate path, exactly as before this call.
    """
    return all(_source_state(base, row, key) is True for key in keys)


def _outcome(item):
    fact = item["fact"]
    return {"item": fact["item"], "wait_goal": item.get("wait_goal", ""), "status": fact["status"],
            **({"stand": fact["task_id"], "review_id": fact["review_id"],
                "candidate_sha256": fact["candidate_sha256"]}
               if fact["status"] == "passed_unbound" else {}),
            **Outcome.read(fact).fields(), "sha256": fact["result_sha"]}


def _bundle(row, root, run_id, keys, version):
    """One reservation line: machine identity and the authored scope of the card."""
    return json.dumps({"root": root, "run_id": run_id, "keys": keys,
                       "work_id": row["id"], "revision_at_claim": version,
                       **barrier.bundle_fields(row, keys),
                       **({"report_required": row["report"]["delivery"]["state"] == "owed"}
                          if row.get("report") else {}),
                       "last_decision": work.last_decision(row),
                       "author": {k:row[k] for k in ("goal", "criteria", "bounds", "next_move", "reason")},
                       "outcomes": [_outcome(row["results"][k]) for k in keys]},
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def reserve(base, root, manager, wake_key):
    import work_exit
    import work_reporting
    with work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        if row["phase"] in work.STOPPED or not _allow(base, row, manager):
            return None
        claim = row.get("claim")
        if not claim:
            eligible = barrier.page(row, [k for k, i in row["results"].items() if work.eligible(i)])
            if not eligible:
                return None
        if work_exit.enabled() or (not claim and work_reporting.pending(row)):
            import agent
            if not agent.linked_report_available():
                # A reservation can survive a profile change before run creation.
                # Keep it (or the unclaimed event) intact until explicit restoration.
                return None
        if claim:
            return claim
        # The general pump uses a page of 50. Leave overflow pending for the next run.
        keys = barrier.page(row, [k for k in eligible if not _record_poll(base, row, k, manager)])
        if not keys or row["phase"] in work.STOPPED or not _current(base, row, keys):
            return None
        events = [_event(row["results"][k]) for k in keys]
        run_id = run_context.new_run_id()
        # Private run only. Carry authored scope, never a sibling's prose or delivery address.
        bundle = _bundle(row, root, run_id, keys, row["revision"] + 1)
        claim = dict(run_id=run_id, root=root, keys=keys, bundle=bundle, events=events,
                     goal="forge-event: " + root + " " + work.digest(bundle),
                     wakes=[wake_key(e) for e in events], version=row["revision"] + 1)
        row["private"] = True
        row["claim"] = claim
        work._save(base, row, "reserve", run_id=run_id, keys=keys)
        return claim


def created(base, root, manager, run_id):
    """Recheck after creating the run. The provider has its own admission check."""
    state = capture(base, root, manager, run_id)
    with work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        claim = row.get("claim") or {}
        work._check(state == "running" and claim.get("run_id") == run_id
                    and row["phase"] not in work.STOPPED and _allow(base, row, manager)
                    and not claim.get("stop_requested") and _current(base, row, claim["keys"]),
                    "work stopped or receipt changed")


SUPPLEMENT_NOTE = (
    "\nПока этот личный ход шёл, пришёл ещё один результат, который ты явно ждала по этому же "
    "делу. Это дополнение к началу того же хода: он входит сюда один раз, отдельного хода по "
    "нему не будет. Сверь его исход и границы так же, как первый. Завершение хода не закрывает "
    "дело. Если меняется договорённость, сначала обсуди её с Егором. Решение можно изменить "
    "через coding_session с action=work. Статус и актуальная ревизия доступны через status. "
    "Потеря исполнителя не означает успеха.\n")


def _supplement_text(supplement):
    """One supplement message: the same machine receipts as the first bundle."""
    payloads = [e.get("payload") or {} for e in supplement["events"]]
    note = SUPPLEMENT_NOTE
    if json.loads(supplement["bundle"]).get("barrier_id"):
        note = ("\nСобраны все результаты, которых ты ждала для этого шага. Сверь каждый исход. "
                "Они входят в этот личный ход один раз. Решение по делу остаётся за тобой.\n")
    from core.subagents import review_line
    note += ''.join(line + '\n' for p in payloads if (line := review_line(p)))
    return (note + "[receipts Forge events: schema in each record]\n"
            + json.dumps(payloads, ensure_ascii=False, separators=(",", ":"))
            + "\n" + SUPPLEMENT_MARK + supplement["bundle"])


def _local_refusals(events):
    # A contradictory output or transport failure must never authorize a retry.
    # _calls also rejects such journals as positive evidence.
    refused, possible = set(), set()
    for event in events:
        kind, cid = event.get("kind"), event.get("call_id")
        if kind == "model_failed" and event.get("linked_not_dispatched") is True:
            refused.add(cid)
        elif kind in ("model_output", "model_failed"):
            possible.add(cid)
    return refused - possible


def _effective_started(events):
    """Provider intents not followed by a proven local refusal."""
    events = list(events)
    return {e["call_id"] for e in events if e.get("kind") == "model_started"
            and e.get("call_id")} - _local_refusals(events)


def _started_calls(manager, claim, supplements):
    """Calls of these supplements that wrote their intent to enter the provider.

    A saved input alone is not that intent: a crash right after it resumes from
    the preceding checkpoint, where the supplement has to be joined again.
    """
    wanted = {s["call_id"] for s in supplements}
    return _effective_started(_journal(manager, claim["run_id"])) & wanted


def _joinable(base, row, ctx, manager, root):
    """Only the active run of an admitted, unpaused claim may take a supplement.

    Every refusal here also refuses the model call itself. The first presentation
    must be proven: a supplement never joins before it or instead of it.
    """
    claim = row.get("claim") or {}
    if not (claim.get("run_id") == ctx.run_id and claim.get("created")
            and row["author_phase"] == "active" and row["phase"] not in work.STOPPED
            and not row.get("reconciliation") and not claim.get("stop_requested")
            and not claim.get("run_unverified") and "close_only" not in claim):
        return False
    try:
        path, manifest = _matching(manager, root, claim, row)
        return bool(manifest and manifest["status"] == "running"
                    and not (manifest.get("control") or {}).get("action")
                    and _allow(base, row, manager, require_open=True)
                    and (claim.get("proof") or _proof(manager, path, claim)))
    except work.Conflict:
        return False  # a closed switch, a changed link or input: never joined


def _arrivals_possible(row, reserved):
    """A result is awaited only through a wait or an eligible, unclaimed record."""
    return bool(row["waits"]) or any(
        key not in reserved and work.eligible(item) for key, item in row["results"].items())


def _observe_arrivals(base, root, row, wake_key):
    """Awaited results that reached the journal or the disk while the turn ran.

    Only the first result of an awaited target is taken here. A barrier may
    also finish with a confirmed loss. Leave other signals to the ordinary pass.
    """
    from core import events
    observed = {}

    def contested(fact):
        """Another live result for the same assignment: the ordinary pass decides."""
        return any(key != fact["key"] and other["fact"]["target"] == fact["target"]
                   and not other.get("superseded") for key, other in row["results"].items())

    def accept(fact):
        # Only a first result of an awaited target is taken here.
        wait = (row["waits"] or {}).get(fact["target"])
        if fact["key"] in row["results"]:
            return not row["results"][fact["key"]]["publications"]  # repaired: needs its publication
        return bool(wait and work_receipts.matches_target(wait, fact)) and not contested(fact)

    def take(event):
        try:
            fact = work_receipts.resolve(base, event)
            if (fact.get("reason") == "lost"
                    and row["waits"].get(fact.get("target"), {}).get("barrier_id")):
                fact = confirmed_loss(base, event) or fact
            if (fact.get("kind") == "signal" or fact.get("root") != root
                    or not Outcome.read(fact).can_finish_wait or not accept(fact)):
                return
            if work.observe(base, fact, publication=event["id"], wake=wake_key(event)) is not None:
                observed[event["id"]] = (event, fact["key"])
        except Exception:
            log.debug("arrival left for the ordinary pass [%s]", root, exc_info=True)

    def journal():
        return [e for e in events.forge_publications(set())
                if (e.get("payload") or {}).get("task_id") == root]

    for event in journal():
        take(event)

    def awaited(wait):
        # The first half of repair(): an exact outstanding target only. Refining
        # an older review is not an arrival and stays with the ordinary pass.
        try:
            fact = work_receipts.recover(base, wait["task_id"], wait["agent_id"])
            if wait["kind"] == "verify" and fact.get("reason") == "missing_report":
                fact = work_receipts.verify_exit(base, wait["task_id"], wait["agent_id"],
                                                 before_binding=True)
            if (fact["key"] not in row["results"] and not contested(fact)
                    and Outcome.read(fact).can_finish_wait and work_receipts.matches_target(wait, fact)):
                work.observe(base, fact)
        except Exception:
            log.debug("wait left for the ordinary pass [%s]", root, exc_info=True)

    for wait in list((row["waits"] or {}).values()):
        awaited(wait)
    row = work.read(base, root)  # a wait that arrived is no longer registered
    for event in journal():
        take(event)
    return observed


def _exact_projection(saved, inline, fact, messages, before):
    origin = inline["origin"]
    call = origin["call_id"]
    return (saved is not None and (before is None or saved.seq < before)
            and origin.get("call_key") == work.digest([origin["run_id"], call])
            and (not inline.get("return_root") or saved.binding == dict(root=fact["root"], key=fact["key"]))
            and work.digest(saved.body) == inline["response_sha256"]
            and _tool_blocks(messages, call) == [saved.rendered])


def _answered_projection(manager, inline, fact, calls, request):
    """Was this exact rendering already in an answered input of this run?

    Only uncertainty about a repeated block is resolved here. A preview can
    never prove presentation of the worker's reply or settle a supplement.
    """
    origin = inline["origin"]
    run_id = origin["run_id"]
    path = _dir_state(manager, run_id)
    saved = _poll_artifact(manager, origin)

    def matches(entry):
        return _exact_projection(saved, inline, fact, _artifact(path, entry)["messages"], entry["seq"])

    if not matches(request):
        return False
    for _, earlier, output in calls.values():
        if output is not None and output["seq"] < request["seq"] and matches(earlier):
            _receipt(path, run_id, earlier, output)
            return True
    return False


def _review_preview(saved, inline, fact):
    return (inline['origin']['tool'] == 'coding_review' and fact['kind'] == 'review'
            and saved is not None and saved.ref['inline']['truncated'])


def _inline_results(row, messages, manager, run_id, *, before=None, covered=None):
    """For admission and uncertainty, include every read in this tape, even a reread."""
    for key, item in row["results"].items():
        for inline in item.get("polls", ()):
            origin = inline["origin"]
            call = origin["call_id"]
            if origin["run_id"] != run_id or not _tool_blocks(messages, call):
                continue
            if item["fact"].get("key") == key and _contains_tool(
                    messages, call, inline, fact=item["fact"], manager=manager, before=before):
                yield key, inline
            elif covered is not None:
                # Full evidence from a bundle never authorizes different tool
                # bytes. An explicit Forge preview is admissible on its own,
                # but neither partial form proves a full poll.
                saved = _poll_artifact(manager, origin)
                preview = inline.get("preview_only")
                # The host can shorten a valid full review *after* poll() has
                # recorded it. Admit just that exact ResultRef as a preview,
                # never as a complete read. Keep the durable poll unchanged.
                if key not in covered and _review_preview(saved, inline, item['fact']):
                    preview = True
                    inline = dict(inline, preview_only=True)
                work._check(item["fact"]["key"] == key and item["fact"]["root"] == row["root_id"]
                            and _exact_projection(saved, inline, item["fact"], messages, before)
                            and (preview or (key in covered and saved.ref["inline"]["truncated"])),
                            "unverified linked poll projection")
                if preview:
                    yield key, inline


def _inline_keys(row, messages, manager, run_id, **options):
    return {key for key, _ in _inline_results(row, messages, manager, run_id, **options)}


def _allow_inline(row, item, *, closing_repeat=False):
    # Opting into a wake is optional for an explicit read. A real withdrawal
    # or stop must still veto the request, even if no wake was ever requested.
    if item.get("quiet") or item.get("paused") or item.get("superseded"):
        return False
    return not item["muted"] or (item.get("expected") is False and (
        row["author_phase"] == "active" or closing_repeat))


def _join(base, row, ctx, manager, call_id, root, wake_key, messages=None):
    """Bind what this call presents and save it before the call's input exists.

    A saved supplement whose call never left for the provider is reused, never
    duplicated. What is forbidden now is dropped while no request carries it.
    """
    claim = row["claim"]
    supplements = _supplements(claim)
    started = _started_calls(manager, claim, supplements)
    inline = _inline_keys(row, messages or [], manager, ctx.run_id)
    kept, dropped, retained = [], [], []
    for supplement in supplements:
        if supplement["call_id"] in started:
            retained.append(supplement)  # already part of this run's history
            continue
        valid = [key for key in supplement["keys"] if key not in inline
                 and work.eligible(row["results"][key]) and not _foreign_pending(manager, row, key)
                 and _unchanged(base, row, [key])]
        valid = barrier.page(row, valid)
        dropped.extend(key for key in supplement["keys"] if key not in valid)
        if not valid:
            continue
        if len(valid) == len(supplement["keys"]):
            current = supplement
        else:
            positions = {key: index for index, key in enumerate(supplement["keys"])}
            revision = row["revision"] + 1
            current = dict(call_id=call_id, keys=valid,
                           events=[supplement["events"][positions[key]] for key in valid],
                           wakes=[supplement["wakes"][positions[key]] for key in valid],
                           bundle=_bundle(row, root, claim["run_id"], valid, revision),
                           revision=revision)
        kept.append(current)
        retained.append(current)
    claim["supplements"] = retained
    reserved = set(work.claim_keys(claim))
    candidates = [key for key, item in row["results"].items()
                  if key not in reserved and key not in inline and work.eligible(item)]
    if row.get("return_barrier"):
        candidates = barrier.page(row, candidates, len(candidates))
    fresh = []
    for key in candidates:
        if len(fresh) >= SUPPLEMENT_PAGE:
            break
        if not _foreign_pending(manager, row, key) and _unchanged(base, row, [key]):
            fresh.append(key)
    fresh = barrier.page(row, fresh, SUPPLEMENT_PAGE)
    added = []
    if fresh:
        events = [_event(row["results"][key]) for key in fresh]
        added.append(dict(call_id=call_id, keys=fresh, events=events,
                          wakes=[wake_key(e) for e in events],
                          bundle=_bundle(row, root, claim["run_id"], fresh, row["revision"] + 1),
                          revision=row["revision"] + 1))
    joined = kept + added
    wakes = _issued_wakes(supplements, started)
    if not joined and not dropped:
        return {"messages": [], "wakes": wakes}
    claim["supplements"] = retained + added
    for supplement in kept:
        # The earlier call never reached the provider: this call carries it instead.
        supplement["call_id"] = call_id
    work._save(base, row, "supplement", run_id=ctx.run_id, call_id=call_id,
               keys=[key for s in joined for key in s["keys"]], new=fresh, reused=len(kept),
               dropped=dropped)
    wakes += [wake for s in joined for wake in s["wakes"]]
    return {"messages": [{"role": "user", "content": [{"type": "text", "text": _supplement_text(s)}]}
                         for s in joined],
            "wakes": wakes}


def _issued_wakes(supplements, started):
    """Publication wakes of the supplements already carried by this run."""
    return [wake for s in supplements if s["call_id"] in started for wake in s["wakes"]]


def before_input(base, ctx, manager, call_id, wake_key, messages=None):
    """The supplement boundary of one linked model call, before its input is saved.

    Returns the messages to append and the publication wakes they present, or
    None. The card records every supplement first; the caller then appends each
    as one new line after the untouched prefix, so the saved model input carries
    exactly what the card says. A crash before the request left for the
    provider re-enters here and reuses the saved record instead of creating
    another.
    """
    match = _LINKED_GOAL.fullmatch(getattr(ctx, "goal", "") or "")
    if not match:
        return None
    root, digest = match.groups()
    location = work._location(base, root)

    def mine(row):
        """The claim belongs to this run: same id, same goal, same original bundle."""
        claim = (row or {}).get("claim") or {}
        if claim.get("run_id") == ctx.run_id and claim.get("goal") == ctx.goal \
                and work.digest(claim["bundle"]) == digest:
            return claim
        return {}

    try:
        with work.work_store._Lock(location):
            row = work.read(base, root)
            claim = mine(row)
            if not claim:
                return None
            supplements = _supplements(claim)
            possible = _arrivals_possible(row, work.claim_keys(claim))
            started = _started_calls(manager, claim, supplements) if supplements else set()
            # Supplements already in this run's history are named by every later
            # input, so their wakes ride along even when nothing new may join.
            settled = {"messages": [], "wakes": _issued_wakes(supplements, started)}
            settled = settled if settled["wakes"] else None
            if not possible and all(s["call_id"] in started for s in supplements):
                return settled
            if not _joinable(base, row, ctx, manager, root):
                return settled
        observed = _observe_arrivals(base, root, row, wake_key) if possible else {}
        if observed:
            _SUPPLIED.setdefault((str(base), root), {}).update(observed)
        with work.work_store._Lock(location):
            row = work.read(base, root)
            if not mine(row):
                return None
            if not _joinable(base, row, ctx, manager, root):
                return settled
            return _join(base, row, ctx, manager, call_id, root, wake_key, messages=messages)
    except work.Conflict:
        # Stopped, paused or changed since the call began. Admission of the model
        # call is checked again from the card after its input is saved.
        log.debug("linked supplement not admitted [%s]", root, exc_info=True)
        return None
    except Exception:
        log.exception("linked supplement withheld [%s]", root)
        return None


_LINKED_GOAL = re.compile(r"forge-event: (code-[0-9a-f]{8}) ([0-9a-f]{64})")


def checked_narration_origin(base, ctx, task_id, resolved):
    """Bind explicit narration for this return to its sealed origin, including topic."""
    match = _LINKED_GOAL.fullmatch(getattr(ctx, "goal", "") or "")
    if not match or task_id != match[1]:
        return None
    row = work.read(base, task_id)
    record = work.task(base, task_id)
    proof = work._verified(record)
    work._check(row and row["start_seal"] == proof["seal"] and resolved
                and resolved == record.get("origin_chat") == proof["address"]["chat"]
                and proof["address"] == row["address"], "linked narration address changed")
    return resolved


def parked(goal):
    from core import events
    return bool(_LINKED_GOAL.fullmatch(goal) and (not work.enabled() or not events.enabled()))


def before_model(base, ctx, manager, call_id):
    _admit_run(base, ctx, manager, preparing=call_id)


def before_resume(base, ctx, manager, *, checkpoint=None, plan=None):
    """The lease, its recheck and bind all validate the same durable plan."""
    return _admit_run(base, ctx, manager, checkpoint=checkpoint, plan=plan)


def _checkpoint_matches(path, journal, claim, checkpoint):
    # Compare the actual saved control as well as the provider input.
    latest = next((e for e in reversed(journal) if e["kind"] == "run_checkpoint"), None)
    work._check(latest and isinstance(checkpoint, dict), "missing linked checkpoint")
    saved = _artifact(path, latest)
    work._check(all(saved.get(k) == checkpoint.get(k) for k in
                    ("schema", "iteration", "messages", "system", "tools")),
                "linked checkpoint differs from resume plan")
    if checkpoint.get("work_loop") != saved.get("work_loop"):
        # Only the planner's deterministic consumption of an authored wait
        # can change loop control. A process-recovery pause grants no change.
        import run_resume
        pause = run_resume._landed_wait(journal, latest["seq"])
        wake = run_resume._her_word_wait(pause)
        work._check(wake is not None and run_resume._checkpoint_control(saved)
                    == pause["details"].get("task_control")
                    and checkpoint.get("work_loop") ==
                    run_resume._checkpoint_after_her_word(
                        saved, wake, str(pause.get("at") or "")).get("work_loop"),
                    "linked checkpoint control changed")
    keys = (latest.get("metadata") or {}).get("wake_keys_v1")
    if keys is not None or latest.get("call_id") == "checkpoint-initial":
        work._check(isinstance(keys, list) and sorted(keys) == sorted(claim["wakes"]),
                    "linked checkpoint publications changed")
    work._check(_exact_bundle(saved["messages"], claim),
                "linked checkpoint missing exact reserved bundle")
    _checkpoint_supplements(saved, journal, claim, latest["seq"])


def _checkpoint_supplements(saved, journal, claim, seq):
    """A saved continuation point carries the supplements issued before it, no other.

    Only a supplement whose request left for the provider before this checkpoint
    belongs to its tape. One that came after it (an interrupted request) is
    absent by design: the next model boundary joins it again, or never does, if
    that request may already have reached the provider.
    """
    issued = _effective_started(e for e in journal if e["seq"] < seq)
    work._check(_exact_supplements(saved["messages"],
                                   [s for s in _supplements(claim) if s["call_id"] in issued]),
                "linked checkpoint supplements changed")


def before_outbox(base, ctx, manager, identity):
    """A transport pause authorizes only the exact outstanding intent."""
    _admit_run(base, ctx, manager, tool=True, outbox=identity)


def before_tool(base, ctx, manager, *, commit=None, closing=None, started=False, finish=None, reporting=None, operation=None):
    """Only direct native end_turn can carry closing evidence. RPC commit is separate."""
    work._check(finish is None or (closing is not None and started and commit is None),
                "missing linked closing invocation")
    return _admit_run(base, ctx, manager, tool=True, commit=commit, closing=closing,
                      started=started, finish=finish, reporting=reporting, operation=operation)


def before_finish(base, ctx, manager):
    """Verify a closing receipt without replay, model access or transport."""
    return _admit_run(base, ctx, manager, landing=True)


def control_after_batch(base, ctx, manager):
    """Restore a completed task_control before writing the replay checkpoint."""
    return _admit_run(base, ctx, manager, restored_batch=True)


def _poll_sources(base, manager, run_id):
    """Index the cards from the tool journal, never text from the model."""
    sources, starts = {}, {}
    last_output = 0
    for event in _journal(manager, run_id):
        if event["kind"] == "model_output":
            last_output = event["seq"]
        if event["kind"] == "tool_started":
            name, args = event.get("tool"), event.get("args") or {}
            if name in ("coding_agent", "coding_verify", "coding_review") and isinstance(args, dict):
                action = "status" if name == "coding_review" else "poll"
                if (args.get("action") or "status") == action:
                    starts[event["call_id"]] = args.get("task_id")
        if event["kind"] != "tool_result":
            continue
        binding = (event.get("metadata") or {}).get("linked_poll")
        if binding is not None:
            root, key = binding["root"], binding["key"]
            work._check(work.ROOT.fullmatch(root) and isinstance(key, str), "invalid linked poll binding")
            sources.setdefault(root, []).append((event["call_id"], key, event["seq"], binding.get('reread')))
            starts.pop(event["call_id"], None)
    # Old journals had only the target of the start. A missing index on a
    # newer read must not make its card invisible to the final gate either.
    for tid in starts.values():
        if isinstance(tid, str) and work.ROOT.fullmatch(tid):
            try:
                root = work.task(base, tid).get("coordinator_task_id") or tid
            except FileNotFoundError:
                root = tid
            if (work._location(base, root) / "TASK.md").is_file():
                sources.setdefault(root, [])
    return sources, last_output


@_cached_evidence
def manual_repeat(base, row, manager, fact, raw):
    """A manual wait is not a withdrawal. Only repeat an answered full read."""
    import work_closing
    import work_exit
    last = work.last_decision(row) or {}
    item = row['results'].get(fact['key'])
    if (not work_exit.enabled() or last.get('condition') != 'manual' or row.get('claim')
            or row['author_phase'] != 'deferred' or not item or not item.get('settled')
            or item['fact']['key'] != fact['key'] or not work_receipts.matches_target(item['fact'], fact)
            or item.get('decision') or not _allow_inline(row, item, closing_repeat=True)
            or not _unchanged(base, row, [fact['key']]) or not presentation_valid(manager, row, fact['key'])):
        return False
    entry = row['history'][last['revision'] - 1]
    rid = entry['origin']['run_id']
    manifest = manager.manifest(rid)
    if manifest['status'] != 'done' or (manifest.get('control') or {}).get('action'):
        return False
    journal = _terminal_evidence(manager, {'run_id': rid}, manifest)
    answer, _ = work_closing._decision_result(manager, row, entry, journal)
    # Order different runs by release on this card, never by journal seq.
    released = {e['claim']['run_id'] for e in row['history'][:last['revision'] - 1]
                if e['action'] == 'run_done' and e['status'] == 'done'}
    # An addressed alarm has no Forge claim to release. Its acknowledged
    # continue on this same card orders a preceding read before the pause.
    choices = {e['origin']['run_id']: e for e in row['history'][:last['revision'] - 1]
               if e['action'] == 'continue' and work._authored(row, e, 'coding_session')}
    for previous in item['polls']:
        reader = previous['origin']['run_id']
        if previous.get('preview_only') or (reader != rid and reader not in released and reader not in choices):
            continue
        from work_bridge import poll_response
        before = answer['seq'] + 1 if reader == rid else None
        if reader != rid:
            prior = manager.manifest(reader)
            if prior['status'] != 'done' or (prior.get('control') or {}).get('action'):
                continue
            evidence = _terminal_evidence(manager, {'run_id': reader}, prior)
            if reader not in released:
                decision, _ = work_closing._decision_result(manager, row, choices[reader], evidence)
                before = decision['seq'] + 1
        if (work.digest(poll_response(previous['origin'], fact, raw)[1]) == previous['response_sha256']
                and _poll_proof(manager, previous, fact=fact, calls=_calls(manager, reader),
                                before=before)):
            return _allow(base, row, manager)
    return False


def _check_poll_sources(base, ctx, manager, row, captured, covered, sources, last_output, *, closing_entry=None):
    """Validate the reads against the locked cards. No cross-task supplements."""
    root = row["root_id"]
    for target in {root, *sources}:
        source = row if target == root else work.read(base, target)
        work._check(source, "missing poll source")
        for call, key, seq, repeat in sources.get(target, ()):
            if not _tool_blocks(captured["messages"], call):
                work._check(seq < last_output, "missing linked poll block")
                continue
            if repeat is not None:
                fact = source['results'][key]['fact']
                origin = repeat['origin']
                work._check(target != root and work.admit(source, ctx) and repeat.get('return_root') == root
                            and origin['run_id'] == ctx.run_id and origin['call_id'] == call
                            and _contains_tool(captured['messages'], call, repeat, fact=fact,
                                               manager=manager, before=captured['seq']), 'invalid paused read')
                raw = _poll_artifact(manager, origin).body.rpartition('\n' + repeat['marker'] + '\n')[0]
                work._check(manual_repeat(base, source, manager, fact, raw), 'paused read changed')
                continue
            matches = [p for p in source["results"][key]["polls"]
                       if p.get("return_root") == root and p["origin"]["run_id"] == ctx.run_id
                       and p["origin"]["call_id"] == call]
            work._check(len(matches) == 1, "linked poll source changed")
        keys = set()
        for key, inline in _inline_results(source, captured['messages'], manager, ctx.run_id,
                                           before=captured['seq'], covered=covered if target == root else ()):
            item = source['results'][key]
            # After our own sealed choice, the closing input can still contain
            # a previously answered direct read without a wake subscription.
            # Never admit a new read, another root or a withdrawn result here.
            if not _allow_inline(source, item):
                work._check(target == root and closing_entry and _allow_inline(source, item, closing_repeat=True)
                            and _answered_projection(manager, inline, item['fact'], _calls(manager, ctx.run_id),
                                                     captured['request']), 'linked return paused')
            keys.add(key)
        if target == root:
            covered.extend(k for k in keys if k not in covered)
        elif keys:
            work._check(work.admit(source, ctx) and source["phase"] not in work.STOPPED
                        and not keys.intersection(work.claim_keys(source.get("claim")))
                        and _current(base, source, keys) and _allow(base, source, manager),
                        "linked poll source changed, stopped or reserved")


@_cached_evidence
def _admit_run(base, ctx, manager, *, preparing=None, checkpoint=None, tool=False, outbox=None,
               commit=None, closing=None, started=False, finish=None, plan=None, landing=False,
               restored_batch=False, reporting=None, operation=None):
    import work_closing
    match = _LINKED_GOAL.fullmatch(ctx.goal)
    if not match:
        work._check(commit is None and closing is None and finish is None and reporting is None
                    and not work_closing.linked(ctx), "unrecognized linked invocation")
        return
    root, digest = match.groups()
    if landing or closing or preparing or plan is not None:
        import work_reporting
        current = work.read(base, root)
        if current and (current.get("claim") or {}).get("run_id") == ctx.run_id:
            work_reporting.refresh(base, current)
    sources, last_output = _poll_sources(base, manager, ctx.run_id) if preparing else ({}, 0)
    with ExitStack() as locks:
        # Two simultaneous reads A→B and B→A acquire the cards in the same order.
        for target in sorted({root, *sources}):
            locks.enter_context(work.work_store._Lock(work._location(base, target)))
        row = work.read(base, root)
        claim = (row or {}).get("claim") or {}
        work._check(claim.get("run_id") == ctx.run_id and claim.get("goal") == ctx.goal
                    and work.digest(claim["bundle"]) == digest, "linked run changed")
        path, manifest = _matching(manager, root, claim, row)
        allowed = {"running"} if preparing or landing or (tool and outbox is None) else {"running", "paused"}
        work._check(manifest and manifest["status"] in allowed
                    and not (manifest.get("control") or {}).get("action")
                    and _allow(base, row, manager, require_open=True), "linked run not admitted")
        if outbox is not None:
            work._check(not (manifest.get("control") or {}).get("action"), "run control pending")
        if outbox and manifest["status"] == "paused":
            last = next((e for e in manager.iter_events(ctx.run_id, reverse=True, strict=True)
                         if e["kind"] == "status_changed"), {})
            work._check(last.get("to_status") == "paused"
                        and last.get("reason") == f"durable {outbox['tool']} intent awaits Telegram acceptance"
                        and last.get("details") == {"call_id": outbox["call_id"],
                                                   "idempotency_key": outbox["key"]},
                        "unrelated pause cannot release linked transport")
        # A choice authored in this very run can still be followed by its final
        # reply. A stop from a different run must not be bypassed on retry.
        closed = (row["phase"] in work.STOPPED or claim.get("stop_requested")
                  or "close_only" in claim)
        import work_reporting
        if work_reporting.pending(row) and operation and operation[0] == "task_control":
            work._check(operation[1].get("action") == "wait" and not closed,
                        "task_control cannot discharge a promised report")
        if plan is not None and closed and len(plan.tool_calls) == 1:
            call = plan.tool_calls[0]
            reporting = work_reporting.request(call.name, call.input, call.call_id)
            if reporting:
                work._check(not plan.outbound and plan.kind in ("replay_model_tool_response", "continue_checkpoint"),
                            "invalid reporting recovery")
                # bind() verifies again after replay persisted the exact ResultRef.
                started = call.state == "outstanding" and call.call_id in manager.outstanding_tools(ctx.run_id)
        work._check(not reporting or (closed and not closing and not landing), "report needs a final decision")
        entry = None
        if closed:
            # Never reinterpret a generic tool gate (including RPC or outbox)
            # as permission for a closing operation.
            work._check(outbox is None and commit is None and (not tool or closing is not None or reporting is not None),
                        "linked return paused")
            entry = work_closing.owner(base, row, claim, ctx, manager)
            work._check(_proof(manager, path, claim) == claim["proof"], "linked input changed")
        else:
            work._check(all(not row["results"][k]["muted"] for k in claim["keys"]),
                        "linked return paused")
        word = None
        if preparing:
            work._check(all(not row["results"][k]["muted"] for k in work.claim_keys(claim)),
                        "linked return paused")
            journal = _complete_journal(manager, ctx.run_id, manifest)
            if entry and entry.get("report_required"):
                # One report, an optional correction or receipt readback, and closing.
                _, decision_result = work_closing._decision_result(manager, row, entry, journal)
                work._check(sum(e["kind"] == "model_input" and e["seq"] > decision_result["seq"]
                                for e in journal) <= 3, "linked report needs reconciliation")
            import run_resume
            for event in journal:
                if event["kind"] == "tool_result" and event.get("name") == "task_control":
                    meta = event.get("metadata") or {}
                    work._check(meta.get("outcome") != "refused" or run_resume._inert_closing_refusal(meta),
                                "linked control refusal has unresolved effects")
        captured = {} if preparing else None
        proof = _proof(manager, path, claim, preparing=preparing, captured=captured)
        if not preparing:
            if checkpoint is not None:
                journal = _complete_journal(manager, ctx.run_id, manifest)
                _checkpoint_matches(path, journal, claim, checkpoint)
                # A saved input does not prove a transport failure happened
                # locally. Check the tail even after earlier successful calls.
                answered = {e["call_id"] for e in journal if e["kind"] == "model_output"}
                pending = [e for e in journal if e["kind"].startswith("model_")
                           and e.get("call_id") not in answered] if answered else journal
                if not _no_dispatch(pending):
                    _uncertain(base, row, "checkpoint has an unconfirmed model request",
                               work.claim_keys(claim))
                    raise work.Conflict("cannot replay an unconfirmed model request")
                if not answered and not claim.get("proof"):
                    proof = True
            work._check(not claim.get("proof") or claim["proof"] == proof, "linked input changed")
        keys = list(claim["keys"])
        if entry:
            keys.extend(key for key in entry["results"] if key not in keys)
        # A supplement already carried by this run's history reserves its results
        # exactly like the first bundle: their source may not change either.
        keys.extend(key for key in _issued(manager, claim) if key not in keys)
        if preparing:
            import work_exit
            if (not closed and work_exit.enabled()) or work_reporting.pending(row):
                import agent
                work._check(agent.linked_tools_available(captured["tools"], reporting_only=closed),
                            "promised return needs direct coding_session" if closed or not work_exit.enabled()
                            else "linked decision needs direct coding_session and remind_self")
            _check_poll_sources(base, ctx, manager, row, captured, keys, sources, last_output, closing_entry=entry)
        work._check(proof and _current(base, row, keys), "linked input or source changed")
        import work_loop
        expected_control = (work_loop.taken(ctx.run_id) if landing else
                            ((checkpoint or {}).get("work_loop") or {}).get("control"))
        # A checkpoint also covers refused controls. A missing accepted word
        # does not certify that the completed hand was inert.
        saved_control = (plan is not None and plan.kind == "continue_checkpoint"
                         and any(call.name == "task_control" for call in plan.tool_calls))
        verify_control = not closed and (restored_batch or saved_control or bool(expected_control))
        check_end = (closing is not None or landing or verify_control
                     or (plan is not None and (closed or any(
                         call.name == "end_turn" for call in plan.tool_calls))))
        saved_decision = (plan is not None and entry and entry.get("report_required")
                          and len(plan.tool_calls) == 1 and plan.kind == "replay_model_tool_response"
                          and not plan.outbound and call.state == "outstanding"
                          and work_reporting.final_action(call.name, call.input)
                          and call.call_id in manager.outstanding_tools(ctx.run_id))
        if saved_decision:
            journal = _complete_journal(manager, ctx.run_id, manifest)
            word = {"committed_decision": work_reporting.prove_started_decision(
                manager, row, entry, journal, call)}
        elif reporting:
            journal = _complete_journal(manager, ctx.run_id, manifest)
            work_reporting.guard(manager, row, claim, entry, journal, reporting,
                                 started=started, resume=plan is not None)
        elif check_end:
            journal = _complete_journal(manager, ctx.run_id, manifest)
            answered = {e["call_id"] for e in journal if e["kind"] == "model_output"}
            unanswered = [e for e in journal if e["kind"].startswith("model_")
                          and e.get("call_id") not in answered]
            work._check(_no_dispatch(unanswered), "unconfirmed linked model invocation")
            word = work_closing.examine(manager, row, claim, journal, entry=entry,
                                        closing=closing, started=started, plan=plan, landing=landing,
                                        control=verify_control)
            if verify_control and work_reporting.pending(row) and word:
                work._check(word.get("task_control", {}).get("action") == "wait",
                            "promised report still pending")
            if verify_control and expected_control:
                work._check(word == {"task_control": expected_control},
                            "linked control differs from the completed invocation")
            elif saved_control and verify_control:
                # A wait already consumed by resume must not be landed twice.
                word = None
        elif closed:
            work._check(manager.status(ctx.run_id)["terminalizable"],
                        "linked decision has an outstanding tool")
        # External switches and Forge control do not share the card lock.
        # Read them after the potentially slow artifact and source checks.
        work._check(_allow(base, row, manager, require_open=True), "linked turn no longer admitted")
        if outbox is not None or closed or check_end:
            current = manager.manifest(ctx.run_id)
            work._check(current["status"] == manifest["status"]
                        and current["revision"] == manifest["revision"]
                        and not (current.get("control") or {}).get("action"), "run control changed")
        control = Path(base) / "memory/.forge/tasks" / root / "control.json"
        if finish is not None:
            return manager.commit_linked_end(ctx.run_id, manifest, control, finish)
        if commit is not None:
            return commit(control)
        return word


def dispatch(base, root, manager, wake_key, turn):
    """Single writer, including simultaneous service ticks from distinct processes."""
    folder = work._location(base, root)
    fd = os.open(folder / ".dispatch", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not work.run_manager._try_advisory_lock(fd):
            return False
        current = work.read(base, root)["claim"]
        if current:
            if capture(base, root, manager, current["run_id"]) not in ("reserved", "done"):
                return False
        claim = reserve(base, root, manager, wake_key)
        if not claim or not _allow(base, work.read(base, root), manager):
            return False
        if capture(base, root, manager, claim["run_id"]) != "reserved":
            return False
        try:
            if not _preflight(base, root, manager, claim):
                return False
            turn(claim["events"], linked=claim)
        finally:
            capture(base, root, manager, claim["run_id"])
        return True
    finally:
        os.close(fd)


def _foreign_pending(manager, row, key):
    """The source card has no claim in the reading run. Its own poll record
    and that run's journal still fence both early and late subscriptions."""
    item = row["results"][key]
    for inline in item.get("polls", ()):
        if inline.get("return_root") == row["root_id"]:
            continue
        origin = inline["origin"]
        run_id = origin["run_id"]
        if "return_root" not in inline and _dir_state(manager, run_id) is None:
            continue
        manifest = manager.manifest(run_id)
        if "return_root" not in inline:
            match = _LINKED_GOAL.fullmatch(manifest["context"].get("goal") or "")
            if not match or match[1] == row["root_id"]:
                continue
        events = _complete_journal(manager, run_id, manifest)
        started = _effective_started(events)
        path = _dir_state(manager, run_id)
        calls = _calls(manager, run_id)
        for cid, (_, request, output) in calls.items():
            if output is None and cid in started and _tool_blocks(
                    _artifact(path, request)["messages"], origin["call_id"]):
                preview = inline.get('preview_only') or _review_preview(_poll_artifact(manager, origin), inline, item['fact'])
                if preview and _answered_projection(manager, inline, item["fact"], calls, request):
                    continue
                # A concurrent pump must wait for the result. Do not leave
                # a permanent problem on a healthy, still active request.
                return "active" if manifest["status"] == "running" else "unconfirmed"
    return None


def _record_poll(base, row, key, manager, *, release=False):
    item = row["results"][key]
    shown = item.get("shown")
    for inline in item.get("polls", ()):
        work._check(item["fact"]["key"] == key, "poll result changed")
        proof = _poll_proof(manager, inline, shown, fact=item["fact"])
        if proof:
            # The input was seen even if the worker file is temporarily unreadable.
            # Pin this exact response before checking that the source still matches.
            if release:
                # _preflight proved no run exists. Persist release and the
                # winning proof together, before any fallible source I/O.
                row["claim"] = None
            if not shown or release:
                item["shown"] = proof
                work._save(base, row, "poll_shown", result=key, proof=proof)
            if not _current(base, row, [key]):
                return True
            item["settled"] = proof["run_id"]
            work._save(base, row, "poll_input", result=key, proof=proof)
            return True
    pending = None if shown else _foreign_pending(manager, row, key)
    if pending:
        if pending == "unconfirmed":
            if release:
                row["claim"] = None
            _uncertain(base, row, "unconfirmed cross-task poll", [key])
        return True
    if shown and release:
        # Old snapshots may already pin a poll while retaining its uncreated
        # bundle. Never redial that member if the original proof is now gone.
        row["claim"] = None
        work._save(base, row, "poll_release", result=key)
    return bool(shown)


def _preflight(base, root, manager, claim):
    """A confirmed poll can win the race up to admission under ONE_MIND."""
    with work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        if (row["claim"] != claim or row["phase"] in work.STOPPED or claim.get("stop_requested")
                or not _allow(base, row, manager)):
            return False
        if _dir_state(manager, claim["run_id"]) is not None:
            return False
        for key in claim["keys"]:
            item = row["results"][key]
            if not item.get("expected") or item["muted"]:
                return False
            if _record_poll(base, row, key, manager, release=True):
                return False
        return _current(base, row, claim["keys"])


def confirmed_loss(base, event):
    """Require a durable worker event plus current, independent custody evidence."""
    import forge
    signal = work_receipts.resolve(base, event)
    if signal.get("kind") != "signal" or signal.get("reason") != "lost":
        return None
    p = event["payload"]
    tid, uid = p["task_id"], p["agent_id"]
    observed = work_receipts.lookup(base, tid, uid)
    if (not observed["verified"] or observed["kind"] != "worker" or not event.get("id")
            or not p.get("started_at") or p.get("status") != "failed"
            or event.get("dedup_key") != f"forge:{tid}:{uid}"):
        return None
    unit = Path(base) / "memory/.forge/tasks" / tid / "agents" / uid
    state = forge._unit_state(unit)
    if (state.get("status") != "lost" or state.get("id") != uid or state.get("task_id") != tid
            or state.get("created") != p["started_at"] or state.get("role") != p.get("role")
            or not (state.get("custody_recovered") or
                    (state.get("supervisor_pid") and state.get("supervisor_started_at")))):
        return None
    if not work_receipts.branch_closed(forge, unit, tid, uid, state, writer_free=_writer_free):
        return None
    for name in ("result.json", "stop.json", "stop-request.json"):
        try:
            (unit/name).lstat()
        except FileNotFoundError:
            continue
        if name == "result.json" or not state.get("custody_recovered"):
            return None
    if work_receipts.lookup(base, tid, uid).get("target") != observed["target"]:
        return None
    compact = {k:event[k] for k in ("id", "kind", "source", "dedup_key")}
    compact["payload"] = {k:p[k] for k in ("task_id", "agent_id", "status", "role",
                                          "forge_status", "schema", "started_at")}
    digest = work.digest(["loss", observed["target"], p["started_at"]])
    loss = dict(observed, terminal=True, kind="loss", status="failed", forge_status="lost",
                reason="worker_lost_without_result", result_sha=digest, key=digest,
                source_key=event["dedup_key"], loss_event=compact)
    return dict(loss, **Outcome.read(loss).fields())


def repair(base, root):
    """Check exact outstanding targets only. No fabricated event on signal or failure."""
    row = work.read(base, root)
    if work.closing(row):
        return
    for target, wait in row["waits"].items():
        fact = work_receipts.recover(base, wait["task_id"], wait["agent_id"])
        if wait["kind"] == "verify" and fact.get("reason") == "missing_report":
            fact = work_receipts.verify_exit(base, wait["task_id"], wait["agent_id"], before_binding=True)
        if Outcome.read(fact).can_finish_wait and work_receipts.matches_target(wait, fact):
            work.observe(base, fact)


    for item in row["results"].values():
        old = item["fact"]
        if old["kind"] == "review" and not item.get("superseded") and not old.get("executions"):
            fresh = work_receipts.review_status(base, root, old["review_id"])
            if (Outcome.read(fresh).can_finish_wait and
                    (fresh["key"] == old["key"] or work_receipts.refines(base, old, fresh))):
                work.observe(base, fresh)


    # A transient read error may have held the last member. Never wake on partial bytes.
    b = row.get("return_barrier")
    if b and row["waits"].keys().isdisjoint(b["targets"]) and (not b["ready_revision"] or row.get("resume_barrier")):
        with work.work_store._Lock(work._location(base, root)):
            current = work.read(base, root)
            if not work.closing(current) and barrier.refresh(base, current):
                work._save(base, current, "barrier_recheck")


def ordinary_page(base, excluded):
    """New journal rows may arrive while a private turn is running."""
    from core import events
    skipped = set(excluded)
    while True:
        page = events.undelivered(KINDS, exclude_keys=skipped)
        if not page:
            return []
        # Read ownership AFTER fetching the page. Stamping precedes publication.
        linked = set(work.roots(base))
        eligible = []
        for event in page:
            root = (event.get("payload") or {}).get("task_id")
            if isinstance(root, str) and work.ROOT.fullmatch(root):
                if root not in linked:
                    try:
                        if work.task(base, root).get("linked_work"):
                            linked.add(root)
                    except FileNotFoundError:
                        pass
                    except Exception:
                        linked.add(root)
                        log.exception("could not check private owner [%s]", root)
                if root in linked:
                    skipped.add(event.get("dedup_key") or event["id"])
                    continue
            eligible.append(event)
        if eligible:
            return eligible


def pump(base, manager, selected, turn, wake_key):
    """Standalone linked reconciliation, returning the set of owned keys."""
    return pump_pass(base, manager, selected, turn, wake_key)[0]


def pump_pass(base, manager, selected, turn, wake_key, prefer_ordinary=False):
    """Return owned keys and whether this pass entered a linked turn."""
    from core import events
    import forge
    if not events.enabled():
        return set(), False
    _next_scan[str(base)] = time.monotonic() + 60
    roots = set(work.roots(base))
    # Keep failures scoped to one linked root. An unreadable bound card is
    # not evidence that its publication belongs to a new ordinary run.
    active = work.enabled()
    held, owned, damaged = set(), {}, set()
    if not active and not roots:
        return held, False
    # One logical key may carry a provisional loss, a later result and retries.
    # The general pump excludes the whole key, but we retire only exact publications.
    losses, observed, older_reviews = [], {}, {}
    for event in events.forge_publications(set(selected)):
        observed[event["id"]] = event
        key = event.get("dedup_key") or event["id"]
        p = event["payload"]
        root = p.get("task_id")
        if not isinstance(root, str) or not work.ROOT.fullmatch(root):
            continue
        if root in damaged:
            held.add(key)
            continue
        try:
            if not active or not work.enabled() or not events.enabled():
                if root in roots:
                    held.add(key)
                continue
            if root not in roots:
                try:
                    if not work.task(base, root).get("linked_work"):
                        continue
                except FileNotFoundError:
                    continue
                work.materialize(base, root)
                roots.add(root)
            held.add(key)
            fact = work_receipts.resolve(base, event)
            if fact.get("kind") == "signal":
                loss = confirmed_loss(base, event)
                if loss is None:
                    if fact.get("reason") == "lost" and fact.get("target"):
                        losses.append((event["id"], root, fact["target"]))
                    continue
                fact = loss
            if not Outcome.read(fact).can_finish_wait or fact["root"] != root:
                if event.get("kind") == "forge_review_result":
                    older_reviews.setdefault(root, []).append(event)
                continue
            # Only the verified result can attest a stop or prior inline delivery.
            if not work.enabled() or not events.enabled():
                continue
            if work.observe(base, fact, publication=event["id"], wake=wake_key(event)) is not None:
                owned[event["id"]] = (root, fact["key"])
        except work.AssignmentChanged:
            # Retain this publication without blocking unrelated waits on the same root.
            continue
        except Exception:
            held.add(key)
            damaged.add(root)
            log.exception("publication retained for reconciliation [%s]", root)
    if not active or not work.enabled() or not events.enabled():
        return held, False
    # Rotate priority after a private turn. A busy ordinary queue must
    # get a chance even with several linked roots or a multi-page batch.
    yield_to_ordinary = prefer_ordinary and bool(ordinary_page(base, set(selected) | held))
    entered = False

    def one_turn(*args, **kwargs):
        nonlocal entered
        # Charge before calling. Either the turn or capture in its finally
        # block can fail after the request reached the model.
        entered = True
        return turn(*args, **kwargs)

    queue = []
    for root in roots - damaged:
        try:
            row = work.read(base, root)
            queue.append((row["updated_at"], root, row["claim"]["run_id"] if work.closing(row) else None))
        except Exception:
            damaged.add(root)
            log.exception("linked card unavailable [%s]", root)
    for _, root, closing_run in sorted(queue):
        if not work.enabled() or not events.enabled():
            break
        try:
            # A surviving named timer retains ownership through cancelled-claim recovery.
            if any(key.startswith("forge:" + root + ":") for key in selected):
                continue
            if closing_run and capture(base, root, manager, closing_run) != "done":
                continue
            sync_polls(base, root, manager)
            repair(base, root)
            if not entered and not yield_to_ordinary:
                dispatch(base, root, manager, wake_key, one_turn)
        except Exception:
            log.exception("linked outcome retained for reconciliation [%s]", root)
    # Keep the card stable across the journal transaction, including retries.
    # Do not let a failure on one root acknowledge another or block ordinary work.
    # Results observed at a supplement boundary of the turn just run retire with
    # the same proof rules; their root may have had no publication of its own here.
    here = str(base)
    supplied_roots = {root for (owner, root) in _SUPPLIED if owner == here}
    for root in supplied_roots & damaged:
        _SUPPLIED.pop((here, root), None)  # a damaged root is not acknowledged
    for root in ({r for r, _ in owned.values()} | supplied_roots | set(older_reviews)) - damaged:
        try:
            with work.work_store._Lock(work._location(base, root)):
                current = work.read(base, root)
                supplied = _SUPPLIED.pop((here, root), {})
                if current is None or current.get("reconciliation") or work.closing(current):
                    continue
                def can_retire(item):
                    return item.get("settled") or (
                        item["muted"] and work.enabled() and events.enabled()
                        and not _foreign_pending(manager, current, item["fact"]["key"]))

                ready = {}
                bridge, workers = set(), set()
                for publication, (owner, key, event) in {
                        **{p: (o, k, None) for p, (o, k) in owned.items()},
                        **{p: (root, k, e) for p, (e, k) in supplied.items()}}.items():
                    if root != owner:
                        continue
                    item = current["results"][key]
                    if publication not in item["publications"] or not can_retire(item):
                        continue
                    if event is not None:
                        observed.setdefault(publication, event)
                    ready[publication] = key
                    fact = item["fact"]
                    if fact["kind"] == "worker":
                        workers.add(fact["target"])
                    if fact["kind"] in {"worker", "loss"}:
                        bridge.add(root + ":" + fact["agent_id"])
                for event in older_reviews.get(root, ()):
                    for key, item in current["results"].items():
                        if (item["fact"]["kind"] == "review" and not item.get("superseded")
                                and can_retire(item)
                                and work_receipts.superseded_publication(base, event, item["fact"])):
                            ready[event["id"]] = key
                if not ready:
                    continue
                retire = list(ready) + [uid for uid, owner, target in losses
                                        if owner == root and target in workers]
                @_cached_evidence
                def validate():
                    # Turning the source off prevents new calls. A confirmed
                    # in-flight response must still be retired exactly once.
                    if work._verified(work.task(base, root))["seal"] != current["start_seal"]:
                        return False
                    for event in older_reviews.get(root, ()):
                        if event["id"] in ready:
                            current_fact = current["results"][ready[event["id"]]]["fact"]
                            if not work_receipts.superseded_publication(base, event, current_fact):
                                return False
                    for key in set(ready.values()):
                        item = current["results"][key]
                        if item.get("settled"):
                            proof = item.get("shown") or {}
                            if item["settled"] != proof.get("run_id"):
                                return False
                            if not presentation_valid(manager, current, key):
                                return False
                    return (_current(base, current, set(ready.values()))
                            and all(can_retire(current["results"][k]) for k in set(ready.values())))
                if events.mark_forge_publications(retire, validate=validate, observed=observed) and bridge:
                    forge.mark_seen(sorted(bridge))
        except Exception:
            log.exception("receipt changed or ack unavailable [%s]", root)
    return held, entered


def _tool_blocks(messages, call):
    hits = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if msg.get("role") == "tool" and msg.get("tool_call_id") == call:
            hits.append(content)
        elif msg.get("role") == "user" and isinstance(content, list):
            for block in content:
                if (isinstance(block, dict) and block.get("type") == "tool_result"
                        and block.get("tool_use_id") == call):
                    hits.append(None if block.get("is_error") else block.get("content"))
    return hits


class _PollArtifact(NamedTuple):
    seq: int
    ref: dict
    body: str
    rendered: str
    binding: dict | None


def _poll_artifact(manager, origin):
    """The one journalled tool result for this invocation, never a ref parsed from prose."""
    import run_resume
    run_id, call = origin["run_id"], origin["call_id"]
    cache = _EVIDENCE.get()
    key = ("poll", id(manager), run_id, call, origin["tool"], origin["request_sha256"])
    if cache is not None and key in cache:
        return cache[key]
    import work_bridge
    journal = list(_journal(manager, run_id))
    events = [e for e in journal if e.get("call_id") == call]
    starts = [e for e in events if e["kind"] == "tool_started"]
    rows = [e for e in events if e["kind"] == "tool_result"]
    work._check(not any(e["kind"] == "tool_uncertain_error" for e in events), "uncertain poll")
    if not starts and not rows:
        return None  # Legacy direct hand with no tool journal, only exact unwrapped text.
    work._check(len(starts) == len(rows) == 1, "ambiguous poll invocation")
    start, event = starts[0], rows[0]
    meta = event.get("metadata") or {}
    work._check(start["seq"] < event["seq"] and start.get("tool") == event.get("name") == origin["tool"]
                and isinstance(meta, dict) and meta.get("outcome") in (None, "unknown", "ok")
                and not meta.get("pending_hand"), "conflicting poll execution")
    output = next((e for e in reversed(journal)
                   if e["kind"] == "model_output" and e["seq"] < start["seq"]), None)
    work._check(output, "missing direct poll request")
    answer = _artifact(_dir_state(manager, run_id), output)
    block = work_bridge.direct_block(answer, call, origin["tool"], start.get("args"))
    work._check(answer.get("stop_reason") == "tool_use" and block
                and origin["request_sha256"] == work.digest(dict(tool=origin["tool"], args=block["input"])),
                "poll intent differs from direct request")
    ref = event["result"]
    work._check(ref.get("call_id", call) == call and ref.get("encoding") == "utf-8", "different poll")
    # Validates id, run, path, actual bytes, sha256, size, lines and both inline slices.
    body = run_resume.read_full_result_bytes(manager, run_id, ref).decode("utf-8")
    binding = meta.get('linked_poll')
    if binding and 'reread' in binding:
        binding = {k: v for k, v in binding.items() if k != 'reread'}
    result = _PollArtifact(event["seq"], ref, body, work.run_manager.result_for_model(ref), binding)
    if cache is not None:
        cache[key] = result
    return result


def _contains_tool(messages, call, inline, *, fact=None, manager=None, before=None):
    """Match one real block. A ResultRef is part of the exact representation."""
    if inline.get("preview_only") or not isinstance(messages, list) or not inline.get("response_sha256"):
        return False
    hits = _tool_blocks(messages, call)
    if len(hits) != 1:
        return False
    value = hits[0]
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
        value = value[0].get("text") if value[0].get("type") in ("text", "input_text") else None
    if not isinstance(value, str):
        return False
    marker = inline["marker"]
    origin = inline.get("origin")
    if not origin:
        # Generic observation: its digest already covers the complete page and ref.
        return fact is None and marker in value.split("\n") and work.digest(value) == inline["response_sha256"]
    if origin["call_id"] != call or origin.get("call_key") != work.digest([origin["run_id"], call]):
        return False
    if manager is None:
        import agent
        manager = agent._runs()
    saved = _poll_artifact(manager, origin)
    if saved is None:
        if inline.get("return_root"):
            return False
        body = value
    else:
        seq, ref, body, expected, binding = saved
        if fact and inline.get("return_root") and binding != dict(root=fact["root"], key=fact["key"]):
            return False
        if value != expected or (before is not None and seq >= before):
            return False
        if ref["inline"]["truncated"]:
            # Only an auxiliary worker log may be elided. Both the complete
            # worker response and the marker with its summary must be visible.
            head, tail = ref["inline"]["head"], ref["inline"]["tail"]
            if (origin["tool"] != "coding_agent" or "\n--- worker log ---\n" not in head
                    or "\n" + marker + "\n" not in tail):
                return False
    if marker not in body.split("\n") or work.digest(body) != inline["response_sha256"]:
        return False
    if fact is None:
        return True
    from work_bridge import poll_response
    raw, separator, _ = body.rpartition("\n" + marker + "\n")
    return bool(separator and poll_response(origin, fact, raw) == (marker, body))


@_cached_evidence
def needs_decision(manager, item, origin, row, page=None, *, preview=False):
    """Only new content of this version invalidates an authored continue.

    A shown bundle or a preview can be only a summary. Keep all poll receipts
    for admission; deduplicate only the obligation to reconsider a continue.
    """
    import work_closing
    # Never reopen a sealed decision for a historical read. A manual pause
    # has its own stricter admission check before the projection is returned.
    if row['author_phase'] in work.CLOSED or row['phase'] == 'reporting':
        return False
    last = work.last_decision(row) or {}
    if not last or last.get('unverified'):
        return True
    fact = item['fact']
    spans = []
    checked = set()
    for entry in reversed(row['history'][:last['revision']]):
        if entry['action'] not in ('continue', 'defer', 'block') or not work._authored(row, entry, 'coding_session'):
            continue
        rid = entry['origin']['run_id']
        if rid in checked:
            continue
        checked.add(rid)
        # Compare positions only inside the run that made the choice. A
        # completed bundle, consumed key or exhausted turn isn't a full read.
        try:
            manifest = manager.manifest(rid)
            if rid != origin['run_id']:
                if manifest['status'] != 'done' or (manifest.get('control') or {}).get('action'):
                    continue
                journal = _terminal_evidence(manager, {'run_id': rid}, manifest)
            else:
                journal = _complete_journal(manager, rid, manifest)
            output, _ = work_closing._decision_result(manager, row, entry, journal)
            before = output['seq'] + 1
            calls = _calls(manager, rid)
            if any(_poll_proof(manager, p, fact=fact, calls=calls, before=before)
                   for p in item.get('polls', ()) if p['origin']['run_id'] == rid and p['origin'] != origin):
                return False
            for span in _read_spans(manager, rid, calls, row, fact, before, preview=preview):
                if span is None:  # Same short answer, without a claim about page coverage.
                    return False
                spans.append(span)
        except (work.Conflict, work.run_manager.RunError, OSError, ValueError, KeyError):
            return True  # Missing prior evidence cannot excuse a fresh choice.
    cursor = page['offset'] if page else 0
    for start, end, total in sorted(spans):
        if start > cursor:
            break
        cursor = max(cursor, end)
        if cursor >= (page['offset'] + len(page['text']) if page else total):
            return False
    return True


def _read_spans(manager, rid, calls, row, fact, before, *, preview=False):
    """Different partitions of the same version may cover the same text."""
    for e in _journal(manager, rid):
        answer = preview and e['kind'] == 'work_exit_answer'
        if ((not answer and e['kind'] != 'work_exit_page') or e['seq'] >= before or e['result_key'] != fact['key']
                or e['subject'] != row['root_id'] or e['origin']['run_id'] != rid):
            continue
        saved = _poll_artifact(manager, e['origin'])
        if not saved:
            continue
        inline = saved.ref['inline']
        # A complete answer before the divider survives clipping of the log.
        # A clipped page, on the other hand, never proves its range.
        if inline['truncated'] and not (answer and '\n--- worker log ---\n' in inline['head']):
            continue
        value = json.loads(saved.body.partition('\n--- worker log ---\n')[0] if answer else saved.body)
        if value['result_sha256' if answer else 'sha256'] != fact['result_sha']:
            continue
        path = _dir_state(manager, rid)
        for _, request, output in calls.values():
            if output and saved.seq < request['seq'] < output['seq'] < before and _tool_blocks(
                    _artifact(path, request)['messages'], e['origin']['call_id']) == [saved.rendered]:
                _receipt(path, rid, request, output)
                if answer:
                    # Only compared for a repeated short answer, never a full poll or payload page.
                    if 'result' in value:
                        yield None
                else:
                    yield value['offset'], value['offset'] + len(value['text']), value['total_chars']
                break


def _shown_poll(manager, key, item, shown):
    return item["fact"]["key"] == key and any(
        _poll_proof(manager, inline, shown, fact=item["fact"]) == shown
        for inline in item.get("polls", ()))


def _poll_proof(manager, inline, shown=None, *, fact=None, calls=None, before=None):
    if inline.get("preview_only"):
        return None
    origin = inline["origin"]
    run_id = origin["run_id"]
    path = _dir_state(manager, run_id)
    if path is None:
        return None
    if calls is None:
        _complete_journal(manager, run_id, manager.manifest(run_id))
        calls = _calls(manager, run_id)
    for _, request, output in calls.values():
        if shown and (run_id != shown["run_id"] or request["call_id"] != shown["call_id"]):
            continue
        if output is None or (before is not None and output["seq"] >= before):
            continue
        if _contains_tool(_artifact(path, request)["messages"], origin["call_id"], inline,
                          fact=fact, manager=manager, before=request["seq"]):
            proof = _receipt(path, run_id, request, output)
            return proof if not shown or proof == shown else None
    return None


@_cached_evidence
def sync_polls(base, root, manager, *, deciding=False):
    with work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        if work.closing(row):
            return
        reserved = work.claim_keys(row.get("claim"))
        for key, item in row["results"].items():
            if key in reserved or item.get("settled") or not item.get("polls"):
                continue
            # A previously shown result is reverified by decide itself. Retrying
            # its transport receipt here would invalidate the caller's revision.
            if deciding and item.get("shown"):
                continue
            if item.get("decision") and not item.get("shown"):
                continue
            _record_poll(base, row, key, manager)
