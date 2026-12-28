"""Append admitted dossiers to the room accumulator until its explicit boundary.

Stored material is evidence, never a Telegram message or a refreshed state packet.
Its bytes and insertion point survive later turns, restarts and roster changes.
Formation rows are conditional on their exact proof at each presentation.
The existing epoch JSON and writer lock own this state; no parallel memory store.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import frame_epoch
import people

OPEN = '<praxis_context_evidence>\n# Dossier snapshot in room accumulator\n'
CLOSE = '\n</praxis_context_evidence>'


def accumulator_sizes(messages):
    """Physical user envelopes at model input, not offers or unique files.

    Count after filtering, replay and continuation. Quotes in the ordinary
    dialogue use a gutter and are not separate accumulator messages.
    """
    count = chars = nbytes = 0
    for message in messages:
        text = message.get('content')
        if (message.get('role') == 'user' and isinstance(text, str)
                and text.startswith(OPEN) and text.endswith(CLOSE)):
            count += 1
            chars += len(text)
            nbytes += len(text.encode('utf-8'))
    return dict(messages=count, chars=chars, bytes=nbytes)


def managed(text):
    import forks_runtime
    return bool(people.CLAIM_MARKER.search(text) and forks_runtime.active() is not None)


def _project_message(entry, allowed, private, wanted):
    """Intersect this snapshot's formation rows with the present proof.

    Never refresh an old snapshot with *new* words. Only the exact uncut row
    (or its renderer-owned plain form) can survive. The rest of the snapshot
    is independent of claim retirement, including after a roster change.
    """
    import frame_layout
    message = entry['message']
    text = message['content']
    if not managed(text):
        return message
    slug = Path(entry['source']).stem
    if slug not in allowed:
        rows = set()
        body = people.prompt_dossier(slug, people.read_text(slug), wanted=wanted)
        for line in body.splitlines():
            if people.CLAIM_MARKER.search(line) and (private or not line.startswith('- [private]')):
                rows.update((line, frame_layout.plain_body(line)))
        allowed[slug] = rows

    def keep(line):
        return not people.CLAIM_MARKER.search(line) or line in allowed[slug]

    lines = text.split('\n')
    for i, line in enumerate(lines):
        if not people.CLAIM_MARKER.search(line):
            continue
        if line.startswith('{"label":'):
            # PRAXIS_FRAME_FORM=old: one JSON object, escaped body lines.
            packet = json.loads(line)
            packet['content'] = '\n'.join(filter(keep, packet['content'].split('\n')))
            lines[i] = json.dumps(packet, ensure_ascii=False, separators=(',', ':'))
        elif not keep(line.removeprefix('> ')):
            lines[i] = None
    return dict(message, content='\n'.join(line for line in lines if line is not None))


def newly_admitted_messages(previous, current):
    """Carry new document admissions into exact-input append continuation.

    These envelopes are emitted only by the dossier builder. Ordinary chat text
    is quoted by frame_layout and cannot masquerade as an admission envelope.
    """
    seen = {_sha(m) for m in previous}
    result = []
    for message in current[:-1]:
        content = message.get('content')
        identity = _sha(message)
        if (message.get('role') == 'user' and isinstance(content, str)
                and content.startswith(OPEN) and identity not in seen):
            result.append(copy.deepcopy(message));seen.add(identity)
    return result


def _sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def generation(selection):
    return {k: selection.get(k) for k in
            ('n', 'boundary', 'scope', 'flip_id', 'summary_policy')}


def _insertion_point(history, at):
    # A previous rendering (e.g. before TAPE_HANDS was enabled) can leave
    # an offset inside a reply/receipt pair. Move only this projection.
    at = min(at, len(history))
    while at < len(history):
        content = history[at].get('content')
        if not (isinstance(content, list) and any(
                isinstance(block, dict) and block.get('type') == 'tool_result' for block in content)):
            break
        at += 1
    return at


def project(*, ctx, messages, additions, private_in_rooms, prefix_len=1):
    """Insert previously admitted evidence at its original append position.

    Only the source-complete group accumulator participates. The last current
    situation packet stays replaceable. Dossier material does not live in it.
    Older detached wakes can read their frontier but cannot roll storage back.
    """
    selected = frame_epoch.bound_tape(ctx.chat_id)
    if ctx.is_dm or not selected or len(messages) < 2:
        return messages
    frame_epoch.require_servable(selected)
    key = dict(generation=generation(selected), private_in_rooms=bool(private_in_rooms))
    # Offsets count rendered dialogue only. The optional archive witness
    # can appear or disappear without changing the accumulator generation.
    history = messages[prefix_len:-1]
    frontier = len(selected['rows'])
    with frame_epoch.tape_store_guard(ctx.chat_id):
        saved, receipt_hit = frame_epoch._read_for_prepare(ctx.chat_id)
        current = saved.get('tape') or {}
        existing = saved.get('dossier_accumulator') or {}
        state = (copy.deepcopy(existing) if existing.get('key') == key else
                 dict(version=1, key=key, entries=[]))
        # A wake from a prior boundary must use its detached material snapshot.
        if generation(current) != generation(selected):
            detached = selected.get('dossier_accumulator') or {}
            state = (copy.deepcopy(detached) if detached.get('key') == key else
                     dict(version=1, key=key, entries=[]))
        visible = [e for e in state['entries'] if e['frontier'] <= frontier]
        seen = {e['identity'] for e in visible}
        for addition in additions:
            identity = _sha([addition['source'], addition['body_sha256']])
            if identity in seen:
                continue
            entry = dict(identity=identity, source=addition['source'],
                         body_sha256=addition['body_sha256'],
                         message=copy.deepcopy(addition['message']),
                         at=len(history), frontier=frontier)
            state['entries'].append(entry)
            visible.append(entry)
            seen.add(identity)
        # Only a current frontier can extend the canonical accumulator. Failed
        # writes propagate: silently losing durable knowledge is not a fallback.
        writable = (generation(current) == generation(selected)
                    and all(e['frontier'] <= frontier for e in existing.get('entries', [])
                            if existing.get('key') == key))
        if writable and state != existing:
            saved['dossier_accumulator'] = state
            frame_epoch._save_envelope(frame_epoch.path_for(ctx.chat_id), saved, receipt_hit)
    buckets, allowed, shown = {}, {}, set()
    wanted = {cid for entry in visible for cid in people.CLAIM_ADDRESS.findall(entry['message']['content'])}
    for entry in visible:
        # If canonical repair shortens history, preserve all admitted knowledge;
        # its provenance is the file snapshot, never a fabricated chat event.
        message = _project_message(entry, allowed, private_in_rooms, wanted)
        # A revision may now differ from its predecessor only by a retired row.
        key = (entry['source'], message['content'])
        if key not in shown:
            buckets.setdefault(_insertion_point(history, entry['at']), []).append(message)
            shown.add(key)
    projected = copy.deepcopy(messages[:prefix_len])
    for i in range(len(history) + 1):
        projected.extend(copy.deepcopy(buckets.get(i, [])))
        if i < len(history):
            projected.append(copy.deepcopy(history[i]))
    projected.append(copy.deepcopy(messages[-1]))
    return projected
