"""Personal evidence is a separately typed citation, never a Forge Outcome.

The card owns the decision. Existing RunManager artifacts own the observed bytes
and the actual model exchanges. No speculative receipt is written to the card.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re

import run_manager
import run_resume
import tool_offerings
import work_lifecycle as work
import work_receipts as receipts
import work_return as ret

_check = work._check
_SHA = re.compile(r"[0-9a-f]{64}")
_ACTION = "coding_session"
_MAX_SOURCE = 8 * 1024 * 1024


@contextmanager
def _evidence():
    try:
        yield
    except work.Conflict:
        raise
    except (OSError, KeyError, ValueError, TypeError, IndexError, AttributeError,
            OverflowError, RecursionError, RuntimeError, run_manager.RunError,
            receipts._Unresolved, run_resume.ResumeEvidenceError) as exc:
        raise work.Conflict("personal evidence unavailable: cannot verify source, run or journal "
                            f"({type(exc).__name__}); inspect status and reopen the source") from exc


def requirements(value, criteria):
    _check(isinstance(value, list) and len(value) == len(criteria) and value,
           "requirements must cover all criteria in order")
    out = []
    for i, raw in enumerate(value, 1):
        _check(isinstance(raw, dict) and set(raw) <= {"kind", "sources"}
               and raw.get("kind") in ("research", "review", "verify", "worker"),
               f"invalid requirement #{i}")
        rule = tool_offerings.without_nulls(raw)
        if rule["kind"] != "research":
            _check(set(rule) == {"kind"}, f"requirement #{i}: only research accepts sources")
        else:
            sources = rule.get("sources")
            _check(isinstance(sources, list) and sources, f"research #{i}: missing approved sources")
            paths = set()
            normalized = []
            for raw_source in sources:
                _check(isinstance(raw_source, dict) and set(raw_source) <= {"path", "sha256", "start", "end"},
                       f"research #{i}: unexpected source field")
                s = tool_offerings.without_nulls(raw_source)
                if 'start' in s or 'end' in s:
                    _check(type(s.get('start')) is int and type(s.get('end')) is int and 0 <= s['start'] < s['end'],
                           f"research #{i}: specify a nonempty [start,end) or omit both")
                normalized.append(s)
                _check({"path", "sha256"} <= set(s)
                       and isinstance(s["path"], str) and 0 < len(s["path"]) <= 512
                       and "\\" not in s["path"] and ":" not in s["path"]
                       and all(p and not p.startswith(".") and p == p.strip()
                               and not p.endswith(".") and all(ord(c) >= 32 for c in p)
                               for p in s["path"].split("/"))
                       and isinstance(s["sha256"], str) and _SHA.fullmatch(s["sha256"])
                       and s["path"].casefold() not in paths,
                       f"research #{i}: need distinct visible relative paths and full lowercase SHA-256")
                paths.add(s["path"].casefold())
            rule["sources"] = normalized
        out.append(rule)
    return out


def _record(base, row):
    record = work.task(base, row["root_id"])
    proof = work._verified(record)
    _check(proof["seal"] == row["start_seal"] and proof["criteria"] == row["criteria"]
           and proof["goal"] == row["goal"] and proof["address"] == row["address"]
           and proof["origin"]["run_id"] == row["source_run"],
           "work acceptance or criteria changed")
    return record, proof


def policy(base, row):
    with _evidence():
        record, proof = _record(base, row)
        bindings = [e for e in row["history"] if e["action"] == "bind_legacy_requirements"]
        _check(len(bindings) <= 1 and not (bindings and "requirements" in proof),
               "conflicting criterion policies")
        source = bindings[0] if bindings else proof
        if bindings:
            _check(source["start_seal"] == proof["seal"] and source["criteria"] == row["criteria"]
                   and source["revision"] > 1, "legacy binding no longer matches acceptance")
        rules = source.get("requirements")
        _check(rules == row.get("requirements"), "criterion policy differs from its original binding")
        if rules is None:
            return None, None
        _check(source["workspace_root"] == record["root"], "workspace root changed")
        return requirements(rules, row["criteria"]), source["workspace_root"]


def bind_legacy(base, root, *, start_seal, revision, rules, reason):
    """Offline operator migration, not registered as a tool. Never resumes a run."""
    with _evidence(), work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        _check(work.enabled() and row and row["start_seal"] == start_seal
               and type(revision) is int and revision == row["revision"], "stale legacy work")
        record, proof = _record(base, row)
        prior = work.last_decision(row) or {}
        _check(row["author_phase"] in work.PAUSED and prior.get("action") in ("block", "defer")
               and not row.get("claim") and not row.get("reconciliation") and not row["waits"]
               and "requirements" not in proof and "requirements" not in row
               and not any(e["action"] == "bind_legacy_requirements" for e in row["history"]),
               "only an untyped paused card with no outstanding run, wait or hold can be bound once")
        row["requirements"] = requirements(rules, row["criteria"])
        return work._save(base, row, "bind_legacy_requirements", reason=work._text(reason),
                          start_seal=start_seal, workspace_root=record["root"],
                          criteria=row["criteria"], requirements=row["requirements"])["revision"]


def require_kind(rule, fact, index):
    expected = "worker" if rule["kind"] == "research" else rule["kind"]
    _check(fact["kind"] == expected, f"criterion #{index} requires {rule['kind']} evidence")
    with _evidence():
        if expected == "review":
            import forge_review
            status = forge_review.status(fact["root"], fact["review_id"])
            _check(status["current_eligibility"] == "current" and not status.get("stale_sources")
                   and status["verdict"] == "clear" and status["subject_sha256"] == fact["subject_sha256"]
                   and status["review_task_id"] == fact["review_task_id"]
                   and work.digest(status["critics"]) == fact["critic_evidence_sha256"],
                   "independent CLEAR is not current for this subject")
        elif expected == "verify":
            import forge_battery
            status = forge_battery.status(fact["root"], fact["review_id"])
            report = status.get("report") or {}
            _check(status.get("qualified") is True
                   and status["candidate_sha256"] == fact["candidate_sha256"]
                   and report.get("verification_id") == fact["verification_id"]
                   and report.get("verification_task_id") == fact["task_id"]
                   and report.get("result_sha256") == fact.get("terminal_sha"),
                   "verification requires a current bound report for the exact candidate")


    return status if expected in ('review','verify') else None


def typed_checks(row, rules, checks):
    _check(len(rules) == len(checks), 'criterion policy does not cover all checks')
    reviews, verified = [], []
    for i, (rule, check) in enumerate(zip(rules, checks), 1):
        if check['key'].startswith('personal:'):
            _check(rule['kind'] == 'research', 'personal proof cannot replace an independent result')
            continue
        fact = row['results'][check['key']]['fact']
        status = require_kind(rule, fact, i)
        if fact['kind'] == 'review':
            reviews.append(status)
        if fact['kind'] == 'verify':
            verified.append((fact['review_id'], status['candidate_sha256'], work.digest(status['report'])))
    if reviews and verified:
        for review in reviews:
            v = review.get('verification') or {}
            binding = (v.get('source_review_id'), v.get('candidate_sha256'), work.digest(v.get('report')))
            _check(review.get('tested_and_reviewed') is True and all(key == binding for key in verified),
                   'mandatory review and verification must bind the same tested candidate and report')


def _live(base, row, manager, ctx):
    claim = row.get("claim") or {}
    _check(ctx is not None and ctx.kind == "task_window" and ctx.scope == "owner"
           and ctx.principal_id == "praxis:self" and not ctx.origin_chat_id
           and not ctx.delivery_chat_id and work.admit(row, ctx) and manager is not None,
           "personal observation requires a private Praxis task_window")
    _check(row["author_phase"] == "active" and not row.get("reconciliation")
           and not claim.get("stop_requested") and not claim.get("run_unverified")
           and (not claim or claim["run_id"] == ctx.run_id),
           "personal observation paused, held or owned by another run")
    if claim:
        _check(claim["root"] == row["root_id"] and claim["goal"] == ctx.goal
               and claim["goal"] == f"forge-event: {row['root_id']} {work.digest(claim['bundle'])}"
               and claim.get("proof") and ret._shown_valid(manager, claim["proof"])
               and all(row["results"][k]["shown"] == claim["proof"]
                       and not row["results"][k]["muted"] for k in claim["keys"])
               and ret._current(base, row, claim["keys"]), "linked presentation or source changed")
    else:
        _check(not ret._LINKED_GOAL.fullmatch(ctx.goal or ""), "linked claim is missing")
    manifest = manager.manifest(ctx.run_id)
    _check(manifest["status"] == "running" and not (manifest.get("control") or {}).get("action")
           and manifest["context"]["goal"] == ctx.goal
           and ret._allow(base, row, manager, require_open=True),
           "run or source no longer permits personal work")


class _Journal:
    def __init__(self, manager, run_id):
        self.manager = manager
        self.run_id = run_id
        self.path = ret._dir_state(manager, run_id)
        manifest = manager.manifest(run_id)
        ctx = manifest["context"]
        _check(self.path and ctx["run_id"] == run_id and ctx["kind"] == "task_window"
               and ctx["scope"] == "owner" and ctx["principal_id"] == "praxis:self"
               and not ctx.get("origin_chat_id") and not ctx.get("delivery_chat_id"),
               "personal run identity changed")
        self.events = ret._complete_journal(manager, run_id, manifest)
        self.pairs = ret._calls(manager, run_id)
        self.starts = {}
        self.results = {}
        for e in self.events:
            if e["kind"] not in ("tool_started", "tool_result"):
                continue
            index = self.starts if e["kind"] == "tool_started" else self.results
            cid = e["call_id"]
            _check(isinstance(cid, str) and cid and cid not in index, "duplicate tool receipt")
            index[cid] = e

    def intent(self, cid, *, reading):
        import work_bridge
        start = self.starts.get(cid)
        _check(start and start["tool"] == _ACTION, "missing direct coding_session intent")
        output = next((e for e in reversed(self.events[:start["seq"]-1])
                       if e["kind"] == "model_output"), None)
        _check(output, "no model response preceding the tool")
        first, request, recorded = self.pairs[output["call_id"]]
        _check(recorded == output and first["seq"] <= request["seq"] < output["seq"] < start["seq"],
               "model/tool ordering changed")
        model_input, model_output = run_resume._model_pair(
            self.manager, self.run_id, output, self.events, max_result_bytes=64 * 1024 * 1024)
        _check(model_output["stop_reason"] == "tool_use", "observation requires a complete tool response")
        tools = model_input["tools"]
        _check(_ACTION in tool_offerings.local_function_names(tools), "coding_session was not offered directly")
        if reading:
            readers = [t for t in tools if t.get("name") == "fs_read" and "type" not in t]
            props = readers[0].get("input_schema", {}).get("properties", {}) if len(readers) == 1 else {}
            _check("fs_read" in tool_offerings.local_function_names(tools)
                   and all(isinstance(props.get(k), dict) and props[k].get("type") == "string"
                           for k in ("path", "task_id")),
                   "enable native fs_read(path, task_id) and coding_session in this personal window")
        block = work_bridge.direct_block(model_output, cid, _ACTION, start["args"])
        _check(block, "use a direct coding_session call, not call or h.hand")
        origin = dict(run_id=self.run_id, call_id=cid, tool=_ACTION,
                      call_key=work.digest([self.run_id, cid]),
                      request_sha256=work.digest(dict(tool=_ACTION, args=block["input"])))
        return start, origin, model_input, first["seq"], ret._receipt(self.path, self.run_id, request, output)

    def shown(self, cid, wire, finish_input, before):
        import run_resume
        event = self.results.get(cid)
        _check(event and self.starts[cid]["seq"] < event["seq"] < before
               and event["name"] == _ACTION, "observation has no completed prior tool result")
        metadata = event.get("metadata") or {}
        _check(metadata.get("schema") == run_resume.TOOL_RESULT_METADATA_SCHEMA
               and metadata.get("outcome") == "ok" and metadata.get("outbound") == []
               and not metadata.get("pending_hand"), "reading failed, was refused or has an unknown outcome")
        ref = event["result"]
        raw = wire.encode("utf-8")
        _check(ref.get("schema") == run_manager.RESULT_SCHEMA and ref["run_id"] == self.run_id
               and ref["call_id"] == cid and ref["size"] == len(raw)
               and ref["sha256"] == hashlib.sha256(raw).hexdigest()
               and re.fullmatch(r"result-[0-9]{4,12}", ref["result_id"])
               and re.fullmatch(r"results/[0-9]{4,12}-[A-Za-z0-9_.-]+\.log", ref["path"])
               and int(ref["result_id"][7:]) == int(ref["path"].split("/")[1].split("-")[0]),
               "observation ResultRef does not match the current source")
        _check(run_resume.read_full_result_bytes(self.manager, self.run_id, ref) == raw, "stored observation was replaced")
        import agent
        inline = ref.get("inline") or {}
        _check(inline.get("truncated") is False and inline.get("head") == wire
               and not inline.get("tail") and not inline.get("omitted_chars"),
               "observation preview is incomplete; reopen a shorter page")
        rendered = agent._result_for_model(ref)
        _check(ret._contains_tool(finish_input["messages"], cid,
                                  dict(marker=wire, response_sha256=work.digest(rendered))),
               "the finish request did not contain this exact successful reading; reopen a shorter page")
        return {k: ref[k] for k in ("run_id", "result_id", "call_id", "path", "size", "sha256")}


def _key(row, run_id, start):
    return "personal:" + work.digest(["praxis.observation.v1", row["root_id"], row["start_seal"],
                                     row["requirements"], run_id, start["call_id"], start["args"]])


def _page(row, rules, workspace, start, run_id, revision, readers):
    import forge
    args = start["args"]
    _check(set(args) == {"action", "task_id", "work"} and args["action"] == "work"
           and args["task_id"] == row["root_id"], "observation belongs to another task")
    choice = work._choice(args["work"])
    _check(set(choice) == {"action", "revision", "observation"} and choice["action"] == "observe"
           and type(choice["revision"]) is int and choice["revision"] == revision,
           "stale observation: check status and read again at the current revision")
    spec = choice["observation"]
    _check(isinstance(spec, dict) and set(spec) == {"criterion", "path", "offset", "limit"}
           and type(spec["criterion"]) is int and rules and 1 <= spec["criterion"] <= len(rules)
           and isinstance(spec["path"], str) and type(spec["offset"]) is int and spec["offset"] >= 0
           and type(spec["limit"]) is int and 1 <= spec["limit"] <= 1000,
           "observe needs a research criterion (1-based), approved path, offset >= 0 and limit 1..1000")
    i, name, offset = spec["criterion"], spec["path"], spec["offset"]
    rule = rules[i-1]
    _check(rule["kind"] == "research", f"criterion #{i} requires {rule['kind']}, not personal evidence")
    approved = next((s for s in rule["sources"] if s["path"] == name), None)
    _check(approved, f"source not authorized for criterion #{i}")
    record, root, error = forge._task_root(row["root_id"])
    _check(not error and root and record["id"] == row["root_id"]
           and record.get("scope") in (None, "", "local", "self")
           and not record.get("source_update") and not record.get("self_review")
           and not record.get("coordinator_task_id") and not record.get("coordinator_review_id")
           and record["root"] == workspace and Path(workspace).is_absolute()
           and Path(workspace) == root and root.resolve(strict=True) == root
           and (record.get("linked_work") or {}).get("seal") == row["start_seal"],
           "only the accepted local Forge workspace is eligible")
    path, canonical = forge._visible_workspace_file(root, name)
    _check(canonical == name, "use the exact approved workspace path")
    if name not in readers:
        reader = receipts._Reader(root, read_limit=lambda size: size <= _MAX_SOURCE)
        raw = reader.raw(path)
        reader.finish()
        _check(b"\0" not in raw, "binary source is not an observation")
        readers[name] = (reader, raw.decode("utf-8"), hashlib.sha256(raw).hexdigest())
    reader, text, sha = readers[name]
    _check(sha == approved["sha256"], f"source revision changed: {name}; do not reuse this observation")
    fragment = text[offset:offset+spec["limit"]]
    low, high = approved.get('start', 0), approved.get('end', len(text))
    _check(high <= len(text) and text[low:high].strip() and fragment and offset < high and offset + len(fragment) > low,
           "empty or irrelevant selection; read the agreed nonblank source range")
    page = dict(schema="praxis.observation.v1", key=_key(row, run_id, start), root=row["root_id"],
                revision=revision, criterion=i, criterion_sha256=work.digest(row["criteria"][i-1]),
                path=name, sha256=sha, offset=offset, next_offset=offset+len(fragment),
                total_chars=len(text), text=fragment)
    wire = json.dumps(page, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return page, wire


def observe(base, root, execution, ctx, choice, manager):
    _check(work.enabled(), "linked work is off")
    args = dict(action="work", task_id=root, work=choice)
    origin = work._identity(execution, ctx, _ACTION, args)
    with _evidence(), work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        _check(row and work.admit(row, ctx), "no linked work in this run")
        _live(base, row, manager, ctx)
        rules, workspace = policy(base, row)
        _check(rules, "no research policy on this card; use Forge proof or request explicit legacy binding")
        journal = _Journal(manager, ctx.run_id)
        start, saved, _, _, _ = journal.intent(origin["call_id"], reading=True)
        _check(saved == origin and work.digest(start["args"]) == work.digest(args),
               "observation request differs from the direct model call")
        readers = {}
        _, wire = _page(row, rules, workspace, start, ctx.run_id, row["revision"], readers)
        for reader, _, _ in readers.values():
            reader.finish()
        _live(base, row, manager, ctx)
        return wire


def prove(base, row, manager, origin, checks, personal, rules, workspace, *, ctx=None, revision=None):
    """Verify on the active decision or replay the very same citations for end_turn."""
    with _evidence():
        if ctx is not None:
            _live(base, row, manager, ctx)
            revision = row["revision"]
        _check(manager is not None and type(revision) is int and revision > 0, "missing evidence context")
        journal = _Journal(manager, origin["run_id"])
        finish, direct, model_input, before, answer = journal.intent(origin["call_id"], reading=False)
        args = finish["args"]
        decision = work._choice(args["work"])
        _check(direct == origin and set(args) == {"action", "task_id", "work"}
               and args["task_id"] == row["root_id"] and args["action"] == "work"
               and decision["action"] == "finish" and type(decision["revision"]) is int
               and decision["revision"] == revision and work.digest(decision.get("checks")) == work.digest(checks),
               "finish is not the direct answer to the observed work")
        candidates = {_key(row, journal.run_id, e): e for e in journal.starts.values()
                      if e["tool"] == _ACTION and e["seq"] < before
                      and isinstance(e.get("args"), dict) and isinstance(e["args"].get("work"), dict)
                      and e["args"]["work"].get("action") == "observe"}
        readers, used, proofs = {}, set(), []
        for i, keys in personal.items():
            _check(rules and rules[i-1]["kind"] == "research", f"no personal authority for criterion #{i}")
            paths = set()
            ranges = set()
            for key in keys:
                _check(key not in used, "duplicate personal observation")
                used.add(key)
                candidate = candidates.get(key)
                _check(candidate, f"criterion #{i}: unknown personal key in this run; reopen the source")
                cid = candidate["call_id"]
                start, read_origin, _, _, requested = journal.intent(cid, reading=True)
                page, wire = _page(row, rules, workspace, start, journal.run_id, revision, readers)
                _check(page["criterion"] == i and page["key"] == key,
                       f"personal evidence belongs to another criterion, expected #{i}")
                signature = (page["path"], page["offset"], page["next_offset"])
                _check(signature not in ranges, "duplicate personal range")
                ranges.add(signature)
                paths.add(page["path"])
                ref = journal.shown(cid, wire, model_input, before)
                proofs.append(dict(page={k: v for k, v in page.items() if k != "text"},
                                   origin=read_origin, request=requested, result=ref, shown=answer))
            missing = {s["path"] for s in rules[i-1]["sources"]} - paths
            _check(not missing, f"criterion #{i}: missing personal readings for {sorted(missing)}")
            for spec in rules[i-1]['sources']:
                name = spec['path']
                cursor = spec.get('start', 0)
                stop = spec.get('end', len(readers[name][1]))
                for path, low, high in sorted(ranges):
                    if path == name and low <= cursor:
                        cursor = max(cursor, high)
                _check(cursor >= stop, f"criterion #{i}: unread range in {name} at Unicode offset {cursor}")
        for reader, _, _ in readers.values():
            reader.finish()
        if ctx is not None:
            _live(base, row, manager, ctx)
        return proofs


def recheck(base, row, manager, entry):
    """For the closing gate, under the card lock; no dispatch, state change or model call."""
    with _evidence():
        _check(entry["action"] == "finish" and work._authored(row, entry, _ACTION)
               and entry["revision"] <= row["revision"]
               and row["history"][entry["revision"]-1] == entry,
               "unverified observation decision")
        rules, workspace = policy(base, row)
        checks = entry["checks"]
        _check(len(checks) == len(row["criteria"]), "criterion count changed")
        personal = {i: [check["key"]] + (check.get("also") or [])
                    for i, check in enumerate(checks, 1) if check["key"].startswith("personal:")}
        _check(personal and entry.get("personal_proofs"), "missing saved personal proofs")
        restored = prove(base, row, manager, entry["origin"], checks, personal, rules, workspace,
                         revision=entry["revision"]-1)
        _check(work.digest(restored) == work.digest(entry["personal_proofs"]),
               "saved personal observation evidence changed")
        return True
