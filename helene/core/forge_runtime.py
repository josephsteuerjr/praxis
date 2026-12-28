"""Durable facts for one existing Forge agents/<unit> directory, not a task store.

The OS-held writer.lock serializes the worker and, after proven exit, the
coordinator appending a reconstructed child-wait result. Checkpoints contain the full
model transcript, including route-bound protocol sidecars. Immutable UTF-8 payloads
hold complete tool arguments/results; events record their order. Readers never
infer process liveness from a phase or silently discard damaged journal records.
Only the core coordinator authorizes continuation after proving old-writer exit.
"""
from __future__ import annotations

import codecs
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import uuid
import time


class ContinuationRefused(ValueError):
    """Recorded work cannot safely be repeated or continued automatically."""


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")


def _sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_json(path: Path, value: dict) -> None:
    _atomic_bytes(path, _json_bytes(value))


def _replace_durable(source: Path, target: Path) -> None:
    # Stage once, keep the old record and retry only short Windows sharing denials.
    deadline = time.monotonic() + 2.5
    delay = .01
    while True:
        try:
            os.replace(source, target)
            break
        except PermissionError as error:
            remaining = deadline - time.monotonic()
            if getattr(error, 'winerror', None) not in (5, 32, 33) or remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, .05)
    _sync_directory(target.parent)


def _atomic_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        _replace_durable(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read(path: Path, default=None):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return default
    return json.loads(raw.decode("utf-8"))


def _payload_path(directory: Path, sha256: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", str(sha256)):
        raise ValueError("invalid payload SHA-256")
    root = Path(directory).resolve()
    path = root / "payloads" / (sha256 + ".txt")
    if path.resolve().parent != root / "payloads" or (root / "payloads").is_symlink():
        raise ValueError("payload outside unit directory")
    return path


def _read_utf8_slice(path: Path, sha256: str, offset: int, limit: int) -> dict:
    digest = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")()
    selected = []
    total = size = 0
    requested_end = offset + limit
    with path.open("rb") as stream:
        while True:
            data = stream.read(64 * 1024)
            digest.update(data)
            size += len(data)
            text = decoder.decode(data, final=not data)
            upto = total + len(text)
            if upto > offset and total < requested_end:
                selected.append(text[max(0, offset - total):requested_end - total])
            total = upto
            if not data:
                break
    if digest.hexdigest() != sha256:
        raise ValueError("record SHA-256 changed; refresh exact SHA")
    if not 0 <= offset <= total:
        raise ValueError("record offset outside source")
    return {"sha256": sha256, "size_bytes": size, "total_chars": total, "offset": offset,
            "text": "".join(selected), "next_offset": requested_end if requested_end < total else None}


def read_payload(directory, sha256: str, offset: int = 0, limit: int = 8000) -> dict:
    return _read_utf8_slice(_payload_path(Path(directory), sha256), sha256,
                            max(0, int(offset)), max(1, min(8000, int(limit))))


def read_progress(directory) -> dict:
    value = _read(Path(directory) / "progress.json", {})
    if not isinstance(value, dict):
        raise ValueError("invalid worker progress")
    return value


def read_record(directory,sha256,kind='payload',offset=0,limit=8000):
    if not isinstance(sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', sha256):
        raise ValueError('payload_sha256 must contain the exact 64-character SHA-256; use the hash from poll')
    if kind=='payload':return read_payload(directory,sha256,offset,limit)
    if kind not in {'result','request'}:raise ValueError('unsupported worker record kind')
    return _read_utf8_slice(Path(directory) / (kind + '.json'), sha256,
                            int(offset), max(1, min(8000, int(limit))))


def _event_records(directory: Path, *, allow_torn_tail: bool = False):
    prior = 0
    try:
        stream = (directory / "events.jsonl").open("rb")
    except FileNotFoundError:
        return
    with stream:
        for raw in stream:
            if not raw.endswith(b"\n"):
                if allow_torn_tail:
                    yield None, raw
                    return
                raise ValueError("incomplete worker event record")
            row = json.loads(raw.decode("utf-8"))
            seq = row.get("seq") if isinstance(row, dict) else None
            if type(seq) is not int or seq != prior + 1:
                raise ValueError("worker event sequence damaged")
            prior = seq
            yield row, raw


def read_events(directory, after_seq: int = 0, limit: int = 100) -> dict:
    after_seq, limit = max(0, int(after_seq)), max(1, min(500, int(limit)))
    rows, more = [], False
    for row, _ in _event_records(Path(directory)):
        if row["seq"] <= after_seq:
            continue
        if len(rows) == limit:
            more = True
            break
        rows.append(row)
    return {"events": rows, "next_after_seq": rows[-1]["seq"] if rows else after_seq,
            "has_more": more}


def _events(directory):
    for row, _ in _event_records(Path(directory)):
        yield row


def request_identity(request: dict) -> str:
    # Core adds PID/birth/status after spawning; none changes the assignment.
    stable = {k: v for k, v in request.items() if k not in {
        "supervisor_pid", "supervisor_started_at", "process_identity", "status", "_verified_request_path",
        "wait_launch_id", "supervisor_publication_required"}}
    return hashlib.sha256(_json_bytes(stable)).hexdigest()


def tool_input(call: dict) -> dict:
    # Nullable fields of the shared schema are absent at dispatch. Preserve
    # every other field in the journal, including irrelevant paging defaults.
    return {k: v for k, v in (call.get('input') or {}).items() if v is not None}


def is_delegate_wait(call: dict) -> bool:
    return (call.get('name') == 'delegate'
            and str(tool_input(call).get('action', '')).strip().lower() == 'wait')


def _recover_result(directory: Path, checkpoint: dict, *, allow_torn_tail: bool = False) -> dict:
    """Close only the result->checkpoint crash window, NEVER repeat a call."""
    if checkpoint.get("next_boundary") in {"model_in_flight", "summary_in_flight"}:
        return _recover_model_result(directory, checkpoint, allow_torn_tail=allow_torn_tail)
    if checkpoint.get("next_boundary") != "tool_in_flight":
        return checkpoint
    pending = checkpoint.get("pending") or {}
    index = int(pending.get("next_call", 0))
    calls = pending.get("calls") or []
    if index >= len(calls):
        raise ValueError("invalid checkpoint tool cursor")
    call = calls[index]
    args = tool_input(call)
    raw = json.dumps(args, ensure_ascii=False, sort_keys=True).encode("utf-8")
    expected_input = {"sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw), "encoding": "utf-8"}
    call_events = []
    for event in _events(directory):
        if (event["seq"] > checkpoint["event_seq"]
                and event.get("generation") == checkpoint.get("generation")
                and event.get("iteration") == checkpoint.get("iteration")
                and event.get("call_id") == call["id"] and event.get("tool") == call["name"]):
            call_events.append(event)
    if ([event["kind"] for event in call_events] == ["tool_start", "tool_dispatch", "tool_not_admitted"]
            and call_events[0].get("input_ref") == expected_input
            and call_events[-1].get("input_ref") == expected_input):
        return {**checkpoint, "next_boundary": "tools_ready"}
    results = [event for event in call_events if event["kind"] == "tool_result"
               and event.get("input_ref") == expected_input]
    if len(results) != 1:
        return checkpoint
    found = results[0]
    output = read_payload_full(directory, found["output_ref"])
    state = json.loads(json.dumps(checkpoint))
    state["pending"]["results"].append({"type": "tool_result", "tool_use_id": call["id"],
                                         "content": output})
    state["trace"].append({"tool": call["name"], "input_ref": found["input_ref"],
                            "output_ref": found["output_ref"], "call_id": call["id"],
                            "iteration": state["iteration"], "at": found["at"]})
    state["pending"]["next_call"] += 1
    state["next_boundary"] = "tools_ready"
    return state


def _migrate_legacy_route(state: dict, initial: dict) -> None:
    """Only untouched requests can bind a route absent from the source checkpoint."""
    if "route_identity" in state or not initial.get("route_identity"):
        return
    if (not state.get("provider_binding") and state.get("next_boundary") == "model_ready"
            and state.get("iteration") == 0):
        state["route_identity"] = initial.get("route_identity")
        return
    raise ContinuationRefused("legacy checkpoint does not identify the original endpoint and account")


def read_payload_full(directory, reference: dict) -> str:
    raw = _payload_path(Path(directory), reference["sha256"]).read_bytes()
    if (hashlib.sha256(raw).hexdigest() != reference["sha256"]
            or len(raw) != reference["size_bytes"]):
        raise ValueError("immutable worker payload changed")
    return raw.decode("utf-8")


def read_model_result(directory: Path, reference: dict) -> dict:
    answer = json.loads(read_payload_full(directory, reference))
    if not isinstance(answer, dict):
        raise ContinuationRefused("invalid recorded model response")
    assistant, blocks = answer.get("assistant"), answer.get("blocks")
    if (not isinstance(answer.get("text"), str) or not isinstance(answer.get("stop_reason"), str)
            or answer["stop_reason"] in {"", "error", "max_tokens"} or not isinstance(answer.get("model"), str)
            or not isinstance(assistant, dict) or assistant.get("role") != "assistant"
            or not isinstance(assistant.get("content"), list) or not isinstance(blocks, list)
            or any(not isinstance(block, dict) for block in blocks)):
        raise ContinuationRefused("invalid recorded model response")
    if answer["stop_reason"] == "tool_use":
        calls = [block for block in blocks if block.get("type") == "tool_use"]
        if not calls or any(not call.get("id") or not call.get("name") for call in calls):
            raise ContinuationRefused("recorded model response has no complete tool call")
    return answer


def response_matches_route(state, answer):
    binding = state.get("provider_binding") or {}
    if binding:
        if binding.get("schema") == 2:
            protocol = binding.get("protocol")
            if (not binding.get("slot") or protocol not in ("openai", "anthropic")
                    or not binding.get("route_identity")
                    or binding["route_identity"] != state.get("route_identity")):
                return False
        elif "schema" not in binding:
            # No reconstruction of legacy aliases from today's settings.
            protocol = binding.get("framework")
        else:
            return False
        if answer.get("framework") != protocol or answer.get("model") != binding.get("model"):
            return False
    observed = answer.get("provider_observation") or {}
    return "served_model" not in observed or observed["served_model"] == answer["model"]


def _recover_model_result(directory: Path, state: dict, *, allow_torn_tail: bool) -> dict:
    import forge_usage

    summary = state["next_boundary"] == "summary_in_flight"
    generation, iteration, attempt = state.get("generation"), state.get("iteration"), state.get("model_attempt")
    unit = state.get("unit_id")
    if type(iteration) is not int or type(attempt) is not int or unit != directory.name:
        return state
    candidates = []
    for event, raw in _event_records(directory, allow_torn_tail=allow_torn_tail):
        if event is None:
            try:
                tail = json.loads(raw)
            except (ValueError, UnicodeError):
                break
            if not isinstance(tail, dict) or tail.get("kind") != "model_result":
                break
            event = tail
        if (event["seq"] < state["event_seq"]
                or (event["seq"] == state["event_seq"] and event.get("kind") != "model_start")
                or event.get("kind") in _AFTER_CHECKPOINT_OBSERVATIONS):
            continue
        candidates.append(event)
    kinds = [event.get("kind") for event in candidates]
    if kinds not in (["model_start"], ["model_start", "model_result"]):
        return state
    start = candidates[0]
    result = candidates[1] if len(candidates) == 2 else None
    if (any(event.get("generation") != generation or event.get("iteration") != iteration
            or event.get("summary") is not summary for event in candidates)
            or start.get("attempt") != attempt or (result and result.get("attempt", attempt) != attempt)):
        return state
    call_id = f'{iteration}:{"summary" if summary else "model"}'
    try:
        task_dir = directory.parent.parent
        with forge_usage._lock(task_dir):
            receipts = [row for row in forge_usage.rows(task_dir)
                        if row.get("unit_id") == unit and row.get("generation") == generation
                        and row.get("call_id") == call_id and row.get("attempt", 0) == attempt
                        and row.get("kind") in {"model_start", "model_result",
                                                "transport_refused", "transport_unknown"}]
        if len(receipts) != 2 or receipts[0]["kind"] != "model_start":
            return state
        usage = receipts[1]
        recovery = usage.get("retry_recovery")
        if result is None and isinstance(recovery, dict):
            if recovery.get("attempt") != attempt + 1 or recovery.get("summary") is not summary:
                return state
            restored = {**state, "next_boundary": "model_retry_ready", "model_recovery": recovery}
            _model_recovery_info(directory, restored)
            return restored
        if usage["kind"] != "model_result" or recovery is not None:
            return state
        reference = usage.get("response_ref")
        answer = read_model_result(directory, reference)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ContinuationRefused(f"model response evidence is unavailable: {exc}") from exc
    if ((summary and answer["stop_reason"] == "tool_use") or usage.get("model") != answer["model"]
            or usage.get("framework") != answer.get("framework") or usage.get("usage") != answer.get("usage")
            or (result and (result.get("output_ref") != reference or result.get("model") != answer["model"]
                or result.get("usage_event_id", usage["event_id"]) != usage["event_id"]))):
        return state
    if not response_matches_route(state, answer):
        raise ContinuationRefused("recorded model response differs from the admitted route")
    messages = list(state["messages"])
    if hint := (state.get("model_recovery") or {}).get("hint"):
        messages.append({"role": "user", "content": hint})
    return {**state, "messages": messages, "next_boundary": "model_received",
            "received_model": {"output_ref": reference, "summary": summary}}


def _model_recovery_info(directory, state):
    recovery = state.get("model_recovery")
    if not isinstance(recovery, dict):
        raise ContinuationRefused("missing model recovery checkpoint")
    reason = recovery.get("reason")
    attempt, retries = recovery.get("attempt"), recovery.get("max_retries")
    ready_at, hint = recovery.get("ready_at"), recovery.get("hint")
    if (reason not in ("empty_response", "provider_refused", "provider_blocked", "torn_response", "max_tokens")
            or type(attempt) is not int or type(retries) is not int or not 0 <= attempt <= retries + 1 <= 10
            or type(ready_at) not in (int, float) or not 0 <= ready_at < 2**53
            or type(recovery.get("operator_required")) is not bool or type(recovery.get("summary")) is not bool
            or not isinstance(recovery.get("error"), str) or (hint is not None and not isinstance(hint, str))):
        raise ContinuationRefused("invalid model recovery checkpoint")
    for key in ("output_ref", "visible_output_ref"):
        if recovery.get(key) is None:
            continue
        try:
            read_payload_full(directory, recovery[key])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ContinuationRefused("model recovery payload missing or changed") from exc
    return {"reason": reason, "attempts": attempt, "max_attempts": retries + 1,
            "ready_at": ready_at, "operator_required": recovery["operator_required"]}


_READY_BOUNDARIES = {"model_ready", "model_retry_ready", "model_received", "tools_ready", "summary_ready", "finalize"}
_AFTER_CHECKPOINT_OBSERVATIONS = {
    "model_response_truncated", "model_transport_error", "model_recovery_stopped",
    "control_stopped", "worker_error",
}


def continuation_info(directory, *, allow_torn_tail: bool = False) -> dict:
    directory = Path(directory)
    path = directory / "checkpoint.json"
    if not path.exists():
        return {"safe": False, "reason": "checkpoint missing"}
    raw = path.read_bytes()
    checkpoint = json.loads(raw.decode("utf-8"))
    if not isinstance(checkpoint, dict):
        raise ContinuationRefused("invalid worker checkpoint")
    committed = checkpoint.get("event_seq")
    if type(committed) is not int or committed < 1:
        raise ContinuationRefused("invalid committed event sequence")
    last_seq = prefix_size = 0
    digest = hashlib.sha256()
    torn = b""
    extra_kinds = set()
    try:
        for event, line in _event_records(directory, allow_torn_tail=allow_torn_tail):
            if event is None:
                torn = line
                break
            digest.update(line)
            prefix_size += len(line)
            last_seq = event["seq"]
            if last_seq == committed:
                if ("event_sha256" in checkpoint and checkpoint["event_sha256"] != digest.hexdigest()
                        or event.get("generation") != checkpoint.get("generation")):
                    raise ValueError("committed journal prefix changed")
            elif last_seq > committed:
                extra_kinds.add(event.get("kind"))
    except (OSError, ValueError, TypeError) as exc:
        raise ContinuationRefused(f"source event journal is invalid: {exc}") from exc
    if last_seq < committed:
        raise ContinuationRefused('source event journal is shorter than the committed checkpoint')
    if torn and checkpoint.get("next_boundary") == "tool_in_flight":
        raise ContinuationRefused("source event journal has a torn tail during a tool call")
    recovered = _recover_result(directory, checkpoint, allow_torn_tail=allow_torn_tail)
    boundary = recovered.get("next_boundary")
    if torn:
        try:
            uncommitted = json.loads(torn)
        except (ValueError, UnicodeError):
            uncommitted = None
        observations = _AFTER_CHECKPOINT_OBSERVATIONS
        if boundary == "model_received" and boundary != checkpoint.get("next_boundary"):
            observations = observations | {"model_start", "model_result"}
        recovered_model = boundary == "model_received" and boundary != checkpoint.get("next_boundary")
        if (not torn.startswith(b"{") or boundary not in _READY_BOUNDARIES
                or not extra_kinds <= observations
                or (uncommitted is not None and (not isinstance(uncommitted, dict)
                    or uncommitted.get("seq") != last_seq + 1
                    or (uncommitted.get("kind") not in _AFTER_CHECKPOINT_OBSERVATIONS
                        and not (recovered_model and uncommitted.get("kind") == "model_result"))))):
            raise ContinuationRefused("source event journal cannot prove a safe boundary before its torn tail")
    proof = {"last_seq": last_seq, "prefix_size": prefix_size, "prefix_sha256": digest.hexdigest()}
    if torn:
        proof.update(torn_size=len(torn), torn_sha256=hashlib.sha256(torn).hexdigest())
    if boundary == "model_received":
        read_model_result(directory, recovered["received_model"]["output_ref"])
    recovery = _model_recovery_info(directory, recovered) if boundary == "model_retry_ready" else None
    safe = recovery is not None or boundary in _READY_BOUNDARIES
    return {"checkpoint_sha256": hashlib.sha256(raw).hexdigest(),
            "generation": checkpoint.get("generation"), "next_boundary": boundary, "journal": proof,
            **({"model_recovery": recovery} if recovery is not None else {}),
            "safe": safe, "reason": "settled boundary" if safe else
            "in-flight outcome unknown or terminal; no automatic replay"}


def unstarted_continuation(directory: Path, source: dict) -> dict:
    """Prove that a dead replacement never crossed its first execution boundary."""
    pending = directory / "resume.json"
    archived = list(directory.glob("resume-consumed-*.json"))
    if (directory / "checkpoint.json").exists() or (directory / "progress.json").exists():
        raise ContinuationRefused("replacement already published a checkpoint or progress")
    candidates = ([pending] if pending.is_file() else []) + archived
    if len(candidates) != 1 or candidates[0].is_symlink():
        raise ContinuationRefused("one bound continuation receipt is required")
    receipt = _read(candidates[0])
    if not isinstance(receipt, dict) or "wait_event_sha256" in receipt:
        raise ContinuationRefused("ordinary continuation receipt required")
    for event, _ in _event_records(
            directory, allow_torn_tail=candidates[0] == pending and isinstance(receipt.get("journal"), dict)):
        if event is None:
            break  # a pending receipt cannot have admitted effects
        started = event.get("continued_from")
        if (event["seq"] != 1 or event.get("kind") != "generation_started"
                or not isinstance(started, dict) or started.get("unit_id") != Path(source["unit_dir"]).name
                or any(started.get(key) != source.get(key) for key in ("generation", "checkpoint_sha256"))):
            raise ContinuationRefused("replacement journal contains execution evidence")
    return receipt


def _unconsumed_wait_source(directory: Path, current: dict) -> bytes | None:
    admission = current.get("wait_admission")
    if not isinstance(admission, dict) or current.get("next_boundary") != "tools_ready":
        return None
    receipt = _read(directory / "resume.json", {})
    if (not isinstance(receipt, dict) or not admission.get("wait_launch_id")
            or any(receipt.get(key) != admission.get(key)
                   for key in ("wait_launch_id", "wait_event_sha256", "checkpoint_sha256"))
            or receipt.get("generation") != current.get("previous_generation")):
        return None
    digest = hashlib.sha256()
    last = {}
    for event, raw in _event_records(directory):
        digest.update(raw)
        last = event
    if (last.get("kind") != "generation_started" or last.get("generation") != current.get("generation")
            or last.get("seq") != current.get("event_seq")
            or digest.hexdigest() != current.get("event_sha256")):
        return None
    raw = read_payload_full(directory, admission["source_ref"]).encode("utf-8")
    if hashlib.sha256(raw).hexdigest() == receipt["checkpoint_sha256"]:
        return raw
    return None


def restore_unconsumed_wait_checkpoint(directory: Path, binding: dict) -> None:
    """Reinstate the exact input after a replacement died before releasing its receipt."""
    path = directory / "checkpoint.json"
    raw = _unconsumed_wait_source(directory, _read(path, {}))
    if raw is not None and hashlib.sha256(raw).hexdigest() == binding["checkpoint_sha256"]:
        _atomic_bytes(path, raw)


def wait_checkpoint(directory: Path, request: dict, child: str) -> tuple[dict, dict] | None:
    """The only in-flight tool with a coordinator-owned result reconstruction."""
    try:
        raw = (directory / "checkpoint.json").read_bytes()
        state = json.loads(raw)
        if source := _unconsumed_wait_source(directory, state):
            raw, state = source, json.loads(source)
        pending = state["pending"]
        call = pending["calls"][pending["next_call"]]
        if (state.get("next_boundary") == "tool_in_flight"
                and state.get("request_sha256") == request_identity(request)
                and state.get("task_id") == request["task_id"]
                and state.get("unit_id") == request["id"] == directory.name
                and state.get("generation") and call.get("id")
                and is_delegate_wait(call) and tool_input(call).get('agent_id') == child):
            return state, {"schema": 1, "checkpoint_sha256": hashlib.sha256(raw).hexdigest(),
                           "generation": state["generation"], "call_id": call["id"]}
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        pass
    return None


def _wait_events(directory, state: dict, binding: dict) -> tuple[dict, ...]:
    return tuple(row for row in _events(directory)
                 if row["seq"] > state["event_seq"] and row.get("generation") == state["generation"]
                 and row.get("iteration") == state["iteration"] and row.get("call_id") == binding["call_id"])


def settle_wait(journal, state: dict, binding: dict, output: str, child: str, *, child_lost=False, withdrawn=False) -> str:
    """Use the ordinary result->checkpoint recovery lane without dispatching a tool."""
    pending = state['pending']
    call = pending['calls'][pending['next_call']]
    args = tool_input(call)
    events = _wait_events(journal.directory, state, binding)
    kinds = tuple(row.get("kind") for row in events)
    if (kinds not in {("tool_start", "tool_dispatch"), ("tool_start", "tool_dispatch", "tool_result")}
            or any(row.get("tool", "delegate") != "delegate" for row in events)
            or not is_delegate_wait(call) or args.get('agent_id') != child
            or read_payload_full(journal.directory, events[0]["input_ref"])
                != json.dumps(args, ensure_ascii=False, sort_keys=True)):
        return ""
    if kinds[-1] == "tool_result":
        event = events[-1]
        # Do not contradict what the old worker durably returned, including unknown.
        if (event.get("input_ref") != events[0]["input_ref"]
                or read_payload_full(journal.directory, event["output_ref"]) != output):
            return ""
    else:
        journal.state = state
        event = journal.event("tool_result", call_id=binding["call_id"], tool="delegate",
                              input_ref=events[0]["input_ref"], output_ref=journal.payload(output),
                              executions=[], recovered_from=('forge_queue_observation' if withdrawn else
                                  'forge_child_exit' if child_lost else 'forge_child_result'))
    return hashlib.sha256(_json_bytes(event)).hexdigest()


def owns_wait_launch(directory: Path, receipt: dict) -> bool:
    import process_liveness
    declared = _read(directory / "request.json", {})
    handoff = _read(directory / "handoff.json", {})
    pid = os.getpid()
    if os.name == "nt" or not Path("/proc").exists():
        from hand_transport import process_pin
        with process_pin(pid) as (_, created, alive):
            birth = "native:" + repr(created) if alive() else ""
    else:
        birth = process_liveness.process_started_at(pid)
    launch_id = receipt.get("wait_launch_id")
    return (bool(launch_id and birth) and isinstance(declared, dict) and isinstance(handoff, dict)
            and handoff.get("wait_launch_id") == launch_id
            and declared.get("wait_launch_id") == launch_id and declared.get("status") == "running"
            and declared.get("supervisor_pid") == pid and declared.get("supervisor_started_at") == birth)


def _verify_wait_resume(directory, state: dict, receipt: dict) -> None:
    handoff = _read(directory / "handoff.json", {})
    events = _wait_events(directory, state, receipt)
    child = receipt["child_unit_id"]
    if (not owns_wait_launch(directory, receipt) or not re.fullmatch(r"agent-[A-Za-z0-9_.-]+", child)
            or handoff.get("child_unit_id") != child
            or handoff.get("state") != "returned" or handoff.get("restart_requested") is not True
            or tuple(row.get("kind") for row in events) != ("tool_start", "tool_dispatch", "tool_result")
            or hashlib.sha256(_json_bytes(events[-1])).hexdigest() != receipt["wait_event_sha256"]):
        raise ContinuationRefused("child wait launch or selected result no longer matches its receipt")
    output = read_payload_full(directory, events[-1]["output_ref"])
    target = directory.parent / child
    if 'withdrawn_reason' in receipt or 'withdrawn_reason' in handoff:
        import forge_capacity
        reason = receipt.get('withdrawn_reason')
        if (not isinstance(reason, str) or not reason.startswith(forge_capacity.PRESSURE)
                or reason != handoff.get('withdrawn_reason')
                or any(k in r for r in (receipt, handoff) for k in
                       ('result_sha256', 'child_result_sha256', 'lost_child_request_sha256'))
                or json.loads(output) != dict(status='queued', reason=reason, agent_id=child,
                                              observation='nonterminal')):
            raise ContinuationRefused('child queue observation changed')
    elif 'lost_child_request_sha256' in receipt:
        # This is an observation at handoff, not a result read. A later Stop
        # can publish a result but cannot change the exited assignment.
        answer = json.loads(output)
        revision = receipt['lost_child_request_sha256']
        if ('child_result_sha256' in receipt or 'result_sha256' in handoff
                or handoff.get('lost_child_request_sha256') != revision
                or hashlib.sha256((target / 'request.json').read_bytes()).hexdigest() != revision
                or answer.get('agent_id') != child or answer.get('status') != 'blocked'
                or answer.get('observation') != 'missing_result' or 'result' in answer or 'result_sha256' in answer
                or answer['blocked_descendant'] != handoff['blocked_descendant']):
            raise ContinuationRefused('child wait loss observation changed')
    elif ('lost_child_request_sha256' in handoff or handoff.get('result_sha256') != receipt['child_result_sha256']
          or hashlib.sha256((target / 'result.json').read_bytes()).hexdigest() != receipt['child_result_sha256']):
        raise ContinuationRefused('selected child result changed')


class Journal:
    """Lifetime writer lock plus checkpoint/event/payload operations for one unit."""

    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = (self.directory / "writer.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self._lock.seek(0)
                if self._lock.read(1) == b"":
                    self._lock.write(b"\0")
                    self._lock.flush()
                self._lock.seek(0)
                msvcrt.locking(self._lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._lock.close()
            raise ContinuationRefused("worker writer is still active") from exc
        self.seq = 0
        self._event_hash = hashlib.sha256()
        try:
            for event, raw in _event_records(self.directory):
                self._event_hash.update(raw)
                self.seq = event["seq"]
        except BaseException:
            self.close()
            raise
        self.state = {}

    def close(self):
        if not self._lock.closed:
            # Closing the descriptor releases flock/msvcrt even after a crash.
            self._lock.close()

    def payload(self, text: str) -> dict:
        raw = str(text).encode("utf-8")
        sha = hashlib.sha256(raw).hexdigest()
        path = _payload_path(self.directory, sha)
        directory_existed = path.parent.is_dir()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if path.read_bytes() != raw:
                raise ValueError("immutable worker payload damaged")
        else:
            _atomic_bytes(path, raw)
        if not directory_existed:
            _sync_directory(path.parent.parent)
        return {"sha256": sha, "size_bytes": len(raw), "encoding": "utf-8"}

    def event(self, kind: str, **fields) -> dict:
        row = {"schema": 1, "seq": self.seq + 1, "generation": self.state["generation"],
               "at": now(), "kind": kind, "iteration": self.state.get("iteration", 0), **fields}
        path = self.directory / "events.jsonl"
        raw = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        with path.open("ab") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        self.seq = row["seq"]
        self._event_hash.update(raw)
        return row

    def save(self, boundary: str, phase: str, **fields) -> None:
        self.state.update(next_boundary=boundary, **fields)
        self.state["event_seq"] = self.seq
        self.state["event_sha256"] = self._event_hash.hexdigest()
        atomic_json(self.directory / "checkpoint.json", self.state)
        self.progress(phase)

    def progress(self, phase: str, **fields) -> None:
        pending = self.state.get("pending") or {}
        index = int(pending.get("next_call", 0))
        calls = pending.get("calls") or []
        call = calls[index] if index < len(calls) else {}
        atomic_json(self.directory / "progress.json", {
            "schema": 1, "generation": self.state["generation"], "phase": phase,
            "iteration": self.state.get("iteration", 0), "model": self.state.get("model", ""),
            "tool": call.get("name", ""), "call_id": call.get("id", ""),
            "observed_at": now(), "seq": self.seq, "status": "observed", **fields})

    def start(self, request: dict, initial: dict) -> dict:
        receipt_path = self.directory / "resume.json"
        receipt = _read(receipt_path, {})
        if not isinstance(receipt, dict):
            raise ContinuationRefused("invalid continuation receipt")
        # A former explicit continuation retains its original provenance in
        # the request. A later same-ID wait receipt names this unit's checkpoint.
        source = None if "wait_event_sha256" in receipt else request.get("continuation_source")
        origin = self.directory
        if source:
            if not isinstance(source, dict):
                raise ContinuationRefused("invalid continuation source")
            origin = Path(source["unit_dir"]).resolve()
            if origin == self.directory or origin.parent != self.directory.parent:
                raise ContinuationRefused("continuation source is not another unit of this task")
            if (self.directory / "checkpoint.json").exists() or self.seq:
                raise ContinuationRefused("replacement already has its own execution records")
            original = _read(origin / "request.json")
            if (not isinstance(original, dict) or original.get("task_id") != request["task_id"]
                    or original.get("id") != origin.name
                    or any(original.get(key) != request.get(key) for key in
                           ("role", "root", "self_review", "source_update",'run_context','model'))):
                raise ContinuationRefused("continuation source identity/authority mismatch")
        path = origin / "checkpoint.json"
        continuing = path.exists()
        if continuing:
            bound_journal = receipt.get("journal")
            info = continuation_info(origin, allow_torn_tail=bool(source and bound_journal))
            if not all(receipt.get(key) is True for key in (
                    "authorized", "old_writer_ended", "task_control_permits")):
                raise ContinuationRefused("explicit coordinator continuation receipt required")
            if (receipt.get("checkpoint_sha256") != info["checkpoint_sha256"]
                    or receipt.get("generation") != info["generation"]):
                raise ContinuationRefused("continuation checkpoint changed")
            if source and (source.get("checkpoint_sha256") != info["checkpoint_sha256"]
                           or source.get("generation") != info["generation"]):
                raise ContinuationRefused("source checkpoint changed")
            if source and (bound_journal is not None or "journal" in source):
                if bound_journal != info["journal"] or source.get("journal") != bound_journal:
                    raise ContinuationRefused("source event journal changed")
            if not info["safe"]:
                raise ContinuationRefused(info["reason"])
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != info["checkpoint_sha256"]:
                raise ContinuationRefused("continuation checkpoint changed during admission")
            old_state = json.loads(raw)
            if old_state.get("request_sha256") != request_identity(original if source else request):
                raise ContinuationRefused("worker assignment changed since the checkpoint")
            if "wait_event_sha256" in receipt:
                try:
                    _verify_wait_resume(origin, old_state, receipt)
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                    raise ContinuationRefused("child wait recovery evidence unavailable or changed") from exc
            state = _recover_result(origin, old_state, allow_torn_tail=bool(source and bound_journal))
            _migrate_legacy_route(state, initial)
            if state.get("ordinary_context_sha256") != initial.get("ordinary_context_sha256"):
                raise ContinuationRefused("ordinary worker assignment or source context changed")
            if any(state.get(key) != initial.get(key) for key in ("adapter_id", "tools", "call_options",'route_identity')):
                raise ContinuationRefused("execution adapter/route changed")
            if initial.get("review_policy") or state.get("review_policy"):
                # Never pool another critic's pages or transplant a legacy read flag.
                if (source or "wait_event_sha256" in receipt or not initial.get("review_policy")
                        or state.get("review_policy") != initial["review_policy"]
                        or state.get("system") != initial["system"]
                        or state.get("max_iters") != initial.get("max_iters")
                        or state.get("next_boundary") not in {"model_ready", "model_received", "finalize"}
                        or (origin / "result.json").exists()
                        or any((origin / name).exists() for name in ("stop-request.json", "stop.json"))):
                    raise ContinuationRefused("review continuation requires an unchanged, unpublished same-unit window")
                try:
                    import forge_review_chain
                    forge_review_chain.check_resume(origin, request, state)
                except (ValueError, KeyError, TypeError, OSError, AttributeError, IndexError,
                        RecursionError, OverflowError) as exc:
                    raise ContinuationRefused(f"review transcript cannot be replayed: {exc}") from exc
                state["review_parent"] = self.payload(raw.decode("utf-8"))
            if source:
                # Only content-addressed references actually carried by the transcript
                # are copied; neither profiles nor the entire previous worktree travel.
                for row in state.get("trace", []):
                    for key in ("input_ref", "output_ref"):
                        self.payload(read_payload_full(origin, row[key]))
                if state["next_boundary"] == "model_received":
                    self.payload(read_payload_full(origin, state["received_model"]["output_ref"]))
                if state["next_boundary"] == "model_retry_ready":
                    recovery = state["model_recovery"]
                    for key in ("output_ref", "visible_output_ref"):
                        if recovery.get(key) is not None:
                            self.payload(read_payload_full(origin, recovery[key]))
                    if recovery["operator_required"]:
                        # Explicit Resume starts a fresh bounded retry budget for
                        # this same logical step and leaves the old failure intact.
                        recovery.update(attempt=0, ready_at=0, operator_required=False)
                state["continued_from"] = {"unit_id": origin.name, **info}
            state["previous_generation"] = state.get("generation")
            if "wait_event_sha256" in receipt:
                state["wait_admission"] = {key: receipt[key] for key in
                                           ("wait_launch_id", "wait_event_sha256", "checkpoint_sha256")}
                state["wait_admission"]["source_ref"] = self.payload(raw.decode("utf-8"))
            self.state = state
        else:
            if source:
                raise ContinuationRefused("source checkpoint missing")
            if self.seq:
                raise ContinuationRefused("journal exists without checkpoint")
            self.state = initial
        self.state.update(schema=1, generation=uuid.uuid4().hex,
                          request_sha256=request_identity(request), task_id=request["task_id"], unit_id=request["id"])
        parent = self.state.get("review_parent")
        self.event("generation_started", continued_from=self.state.get("continued_from"),
                   **({"review_parent": parent} if parent is not None else {}))
        self.save(self.state["next_boundary"], "starting")
        if continuing:
            # First commit the state that can replace the source. Finalize the
            # single-use receipt before handing control to the execution loop.
            _replace_durable(receipt_path, self.directory / ("resume-consumed-" + uuid.uuid4().hex + ".json"))
            self.state.pop("wait_admission", None)
        return self.state

    def trace(self) -> list[dict]:
        return [{"tool": row["tool"], "input": json.loads(read_payload_full(self.directory, row["input_ref"])),
                 "output": read_payload_full(self.directory, row["output_ref"]), "at": row["at"],
                 "call_id": row["call_id"], "input_ref": row["input_ref"], "output_ref": row["output_ref"]}
                for row in self.state.get("trace", [])]
