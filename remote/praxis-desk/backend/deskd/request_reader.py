"""Read the canonical model_input (or the last-mile replacement) of ONE call.

No shadow, replay, reconstructed context, provider traffic, config or chat lookups.
The phone is limited to its existing reader for run results. The owner has
the existing, larger frame budget. Both get only a filtered model projection.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
import stat

from . import readers

CALL = re.compile(r"model-[a-f0-9]{32}")
KINDS = ("model_input", "model_input_fallback")
NAMES = ("model-input", "model-input-fallback")
LIMIT = 12 * 1024 * 1024
INVALID = (ValueError, OSError, KeyError, TypeError, OverflowError, AttributeError, RecursionError)
HIDDEN = "‹скрыто›"
PRIVATE = re.compile(r"(?i)(?:^|[_\-.])(?:authorization|password|passphrase|passwd|api[_-]?key|private[_-]?key|"
                     r"access[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|secret|credential|cookie|token|signature|thinking|reasoning|encrypted_content|"
                     r"raw_body|base64|session_id|x-api-key)s?$")
SENSITIVE = re.compile(
    r"(?i)-----BEGIN [^-\r\n]{0,70}PRIVATE KEY-----[\s\S]*?(?:-----END [^-\r\n]{0,70}PRIVATE KEY-----|\Z)"
    r"|(?:https?://[^\s<>]+(?:\?|#|@)[^\s<>]+)"
    r"|(?:\b(?:bearer|basic)\s+[\w+~./=-]{6,})"
    r"|(?:\b(?:authorization|cookie|password|passwd|api[_-]?key|secret|access[_-]?token|refresh[_-]?token|token|пароль|"
    r"токен|session_id)\b[\\\x22'\s]{0,6}[:=][^\n\r]{1,1024})"
    r"|\b(?:sk[-_]|dk-|gh[pousr]_|github_pat_|xox[baprs]-|AIza|AKIA)[a-z0-9_-]{9,}"
    r"|\b\d{7,12}:[a-z0-9_-]{30,}"
    r"|\b\d{4,16}\.\d{9,12}\.[\w-]+\.[a-f0-9]{32}\b"
    r"|\b[a-z0-9_-]{18,}\.[a-z0-9_-]{10,}\.[a-z0-9_-]{20,}"
    r"|[a-z0-9+/=_-]{120,}")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError()
    return obj


def _reject(_):
    raise ValueError()


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_reject)


def _file(p):
    s = p.lstat()
    if not stat.S_ISREG(s.st_mode) or p.resolve() != p.absolute():
        raise ValueError()
    return s.st_ino, s.st_size, s.st_mtime_ns


def _events(run, device, legacy=False, *, coverage=None):
    if not readers._RUN_ID_RE.fullmatch(run):
        raise ValueError()
    folder = readers.run_dir(run)
    if folder is None or folder.resolve() != folder.absolute():
        raise ValueError()
    manifest = folder / "manifest.json"
    _file(manifest)
    ctx = _json(manifest.read_bytes()).get("context") or {}
    if (not legacy or "run_id" in ctx) and ctx.get("run_id") != run:
        raise ValueError()
    if not legacy and readers._operator(ctx):
        raise ValueError()
    path = folder / "events.jsonl"
    stamp = _file(path)
    rows = {}
    seen = set()
    for line in readers.tail_lines(path, 4000 if device else 8000,
                                   max_bytes=16_000_000 if device else 64*1024*1024):
        ev = _json(line)
        if coverage is not None and "partial" not in coverage:
            coverage["partial"] = ev.get("seq") != 1
        kind = ev.get("kind")
        call = ev.get("call_id")
        if not isinstance(call, str) or (not legacy and not CALL.fullmatch(call)):
            continue
        if kind not in (*KINDS, "model_started", "model_completed", "model_failed", "model_progress"):
            continue
        if ev.get("run_id", run if legacy else "") != run:
            raise ValueError()
        item = rows.setdefault(call, {})
        if not legacy and kind == "model_started" and kind in item:
            raise ValueError("ambiguous model attempt")
        if kind in KINDS:
            ref = ev["result"]
            rid = ref["result_id"]
            if (kind in item or rid in seen or not readers._RESULT_ID_RE.fullmatch(rid)
                    or ref.get("run_id", run if legacy else "") != run
                    or ev.get("name") != NAMES[KINDS.index(kind)]):
                raise ValueError()
            seen.add(rid)
        if kind != "model_progress" or kind not in item:
            item[kind] = ev
    if _file(path) != stamp:
        raise BlockingIOError()
    return folder, rows, stamp


def _choose(pair):
    primary = pair.get("model_input")
    fallback = pair.get("model_input_fallback")
    if fallback and primary and (type(fallback["seq"]) is not int or type(primary["seq"]) is not int
                                 or fallback["seq"] <= primary["seq"]):
        raise ValueError()
    return fallback or primary


def _describe(item):
    ev = _choose(item)
    ref = ev["result"]
    n = ref.get("size")
    if type(n) is not int or n < 0:
        raise ValueError()
    at = dt.datetime.fromisoformat(ev["at"]).isoformat()
    status = ("failed" if "model_failed" in item else "completed" if "model_completed" in item
              else "started" if "model_started" in item else "prepared")
    return dict(call=ev["call_id"], at=at, bytes=n, fallback=ev["kind"]==KINDS[1], status=status)


def _number(value):
    return value if type(value) is int and 0 <= value <= 2**53-1 else None


def _label(value):
    # Only short labels already available via /api/runs. No message bodies,
    # output previews, paths or unfiltered error descriptions in the index.
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if (SENSITIVE.search(text) or re.search(r"(?i)https?://|[\w-]{39,}|"
            r"(?:key|код доступа|пароль|ключ|cookie|токен|token|secret|auth)\s*[:=]", text)):
        return ""
    return re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", text)[:112]


def _run_row(item):
    kind = item.get("kind")
    if kind not in {"chat_turn", "heartbeat", "task_window", "wake", "background", "scheduler"}:
        kind = "work"
    row = dict(id=item["id"], kind=kind)
    if kind == "chat_turn":
        row.update(title=_label(item.get("goal_head")), room=_label(item.get("run_label")))
    elif kind == "task_window":
        task = item.get("forge_task_id")
        if isinstance(task, str) and re.fullmatch(r"(?:code|work|task|review)-[a-f0-9]{8,24}",task):
            row["title"] = task
    return row


def _step(item, device):
    # One position per model attempt. A replacement corrects the input of that
    # attempt, never creates a new step, even when its seq follows model_started.
    chosen = _choose(item)
    start = item.get("model_started", {})
    end = item.get("model_completed", {})
    marker = start or item.get("model_input") or next(iter(item.values()))
    seq = _number(marker.get("seq"))
    if seq is None:
        raise ValueError()
    if chosen:
        row = _describe(item)
        if row["bytes"] > (readers.RESULT_READ_MAX if device else LIMIT):
            row["reason"] = "large"
        row["input_seq"] = _number(chosen.get("seq"))
    else:
        row = dict(call=marker["call_id"], reason="missing", fallback=False, status="missing")
    row.update(seq=seq, at=dt.datetime.fromisoformat(marker["at"]).isoformat(),
               messages=_number(start.get("message_count")), uses=_number(end.get("tool_calls")),
               output=_number(end.get("text_chars")), duration=_number(end.get("duration_ms")))
    model = end.get("model")
    if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,78}",model):
        row["model"] = _label(model)
    return row


def catalog(run, device, before=""):
    if not run:
        if before and not readers._RUN_ID_RE.fullmatch(before):
            raise ValueError()
        page = readers.list_runs(49, before=before, with_titles=True, audience="work")
        recent = [_run_row(item) for item in page[:48] if readers._RUN_ID_RE.fullmatch(item["id"])]
        return dict(runs=recent, before=recent[-1]["id"] if recent and len(page)>48 else "")
    coverage = {}
    _, rows, _ = _events(run, device, coverage=coverage)
    steps = sorted((_step(item, device) for item in rows.values()), key=lambda s: s["seq"])
    if len({s["seq"] for s in steps}) != len(steps):
        raise ValueError()
    partial = coverage.get("partial", False)
    for number, step in enumerate(steps, 1):
        step["step"] = None if partial else number
    # The v1 client lists only readable references. Keep its response contract.
    return dict(run=run, steps=steps, partial=partial,
                calls=[_describe(row) for row in rows.values() if _choose(row)])


def _projection(data):
    """Discard private sidecars, hidden reasoning and multimedia BEFORE serialization."""
    hidden = 0
    def clean(obj, depth=0):
        nonlocal hidden
        if depth > 48:
            raise ValueError()
        if isinstance(obj, str):
            text, count = SENSITIVE.subn(HIDDEN, obj)
            hidden += count
            return text
        if isinstance(obj, list):
            return [clean(v, depth+1) for v in obj]
        if isinstance(obj, dict):
            kind = obj.get("type")
            if kind in ("image", "input_image", "image_url", "document", "input_file",
                        "audio", "input_audio", "video", "file", "base64"):
                hidden += 1
                return {"type":kind,"omitted":True}
            if kind in ("thinking", "redacted_thinking", "reasoning", "analysis", "encrypted_reasoning"):
                hidden += 1
                return {"type":"omitted"}
            out = {}
            for k, v in obj.items():
                key = clean(k, depth+1)
                if PRIVATE.search(k) or k.lower() in ("signature_delta","encrypted","auth","apikey","reasoning_content"):
                    hidden += 1
                    out[key] = HIDDEN
                else:
                    out[key] = clean(v, depth+1)
            return out
        if isinstance(obj, float) and not math.isfinite(obj):
            raise ValueError()
        return obj
    if (not isinstance(data.get("system"), (str,list,type(None))) or "system" not in data
            or not isinstance(data.get("messages"),list) or not isinstance(data.get("tools",[]),list)):
        raise ValueError()
    out = dict(system=clean(data["system"]), messages=clean(data["messages"]), tools=clean(data.get("tools",[])))
    # Reject unpaired UTF-16 surrogates, including those encoded inside JSON escapes.
    json.dumps(out, ensure_ascii=False,allow_nan=False).encode("utf-8")
    return dict(out, hidden=hidden, omitted=data.get("signed_thinking_omitted") is True)


def read(run, call, device, *, legacy=False):
    if not call or (not legacy and not CALL.fullmatch(call)):
        return None
    out = dict(run=run, call_id=call, available=False)
    try:
        folder, rows, stamp = _events(run, device, legacy)
        item = rows.get(call)
        if not item or not (ev := _choose(item)):
            return None
        ref = ev["result"]
        meta = _describe(item)
        out.update(at=meta["at"], fallback=meta["fallback"], status=meta["status"],
                   recorded_bytes=meta["bytes"], result_id=ref["result_id"])
        rel=ref["path"]
        filename = r"results/\d{4,8}-" + NAMES[KINDS.index(ev["kind"])] + r"\.log"
        if not re.fullmatch(filename, rel) and not (legacy and rel=="results/model-input.json" and not meta["fallback"]):
            return dict(out,reason="missing")
        target = folder / rel
        before = _file(target)
        if before[1] > (readers.RESULT_READ_MAX if device else LIMIT):
            return dict(out,reason="large")
        if device:
            # Reuse the paired device's established run/result authority, limits and completeness check.
            payload = readers.run_result(run, ref["result_id"])
            if (not payload.get("complete") or payload.get("run_id") != run
                    or payload.get("result_id") != ref["result_id"]):
                return dict(out,reason="integrity")
            raw = payload["text"].encode("utf-8")
        else:
            with target.open("rb") as f:
                raw = f.read(LIMIT+1)
        checksum = hashlib.sha256(raw).hexdigest()
        if (len(raw)!=before[1] or len(raw)!=meta["bytes"] or checksum!=ref["sha256"] or before!=_file(target)):
            return dict(out,reason="integrity",verified=False)
        data = _json(raw.decode("utf-8"))
        projected = _projection(data)
        if _file(folder/"events.jsonl")!=stamp:
            # Progress can append during a large read. Recheck the pointer, especially a late fallback.
            _, newer, _ = _events(run,device,legacy)
            current = newer[call]
            if _choose(current)["result"] != ref:
                return dict(out,reason="changing")
            out["status"] = _describe(current)["status"]
        if legacy:
            from .praxis_window import _frame_meta
            out["frame"] = _frame_meta(ev.get("metadata"))
        return dict(out,available=True,verified=True,sha256=checksum,bytes=len(raw),**projected)
    except BlockingIOError:
        return dict(out,reason="changing")
    except FileNotFoundError:
        return dict(out,reason="missing")
    except INVALID:
        return dict(out,reason="format")


def routes(Route,live_frame):
    import asyncio
    from aiohttp import web

    async def index(c):
        if c.role not in ("owner", "device"):
            raise web.HTTPForbidden()
        if c.query.get("watch")=="1":
            head=await asyncio.to_thread(live_frame)
            safe={"state":head["state"]}
            if (head["state"]=="live" and readers._RUN_ID_RE.fullmatch(head.get("run",""))
                    and CALL.fullmatch(head.get("call","")) and (head.get("input") or head.get("fallback"))):
                safe.update(run=head["run"],call=head["call"],fallback=bool(head.get("fallback")))
            return safe
        try:
            return await asyncio.to_thread(catalog,c.query.get("run",""),c.role=="device",
                                           c.query.get("before",""))
        except INVALID:
            raise web.HTTPConflict(text="Не удалось сверить журнал хода")

    async def entry(c):
        if c.role not in ("owner", "device"):
            raise web.HTTPForbidden()
        result=await asyncio.to_thread(read,c.match["run_id"],c.query.get("call",""),c.role=="device")
        if result is None:
            raise web.HTTPNotFound(text="Запись не найдена")
        return result

    return (Route("GET","/api/run/requests/index",index,private=True),
            Route("GET","/api/run/{run_id}/request",entry,private=True))
