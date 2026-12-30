"""Durable, audience-bound admitted dossier versions for local FIRST inputs.

Selection is still the person's transport binding, not everybody in the archive.
Once admitted, a rendered version retains its bytes/order until a fold or an
incompatible admission boundary. Old private snapshots are never re-admitted by
loading this cache in a different audience. This store grants no permissions.
"""
from __future__ import annotations
import copy
import hashlib
import json
from pathlib import Path

import frame_continuation as continuation
import frame_layout
import frame_language
import frame_epoch
import people

OPEN = '<helene_context_evidence>\n# Admitted dossier snapshot\n'
CLOSE = '\n</helene_context_evidence>'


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
        if entry.get('rendered_section') and line.startswith('{"label":'):
            # PRAXIS_FRAME_FORM=old: one JSON object, escaped body lines.
            packet = json.loads(line)
            packet['content'] = '\n'.join(filter(keep, packet['content'].split('\n')))
            lines[i] = json.dumps(packet, ensure_ascii=False, separators=(',', ':'))
        elif not keep(line.removeprefix('> ')):
            lines[i] = None
    return dict(message, content='\n'.join(line for line in lines if line is not None))


def _sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode('utf-8')).hexdigest()


def collect(source, body):
    """Called only after the existing dossier source-admission/rendering rules."""
    if not continuation.source_bound():
        return False
    additions = list(frame_layout.snapshot().get('dossier_additions') or [])
    additions.append({'source': str(source), 'body_sha256': _sha(body),
                      'message': {'role': 'user', 'content': OPEN + body + CLOSE}})
    frame_layout.stash(dossier_additions=additions)
    return True


def newly_admitted_messages(previous, current):
    seen = {_sha(m) for m in previous}
    return [copy.deepcopy(m) for m in current[:-1]
            if m.get('role') == 'user' and isinstance(m.get('content'), str)
            and m['content'].startswith(OPEN) and _sha(m) not in seen]


def project(*, ctx, messages, additions, private_in_rooms):
    selected = continuation.source_selection()
    if not selected or not messages:
        return messages
    # Include policy and exact audience/principal, not only chat id. Re-admission
    # after restart/revocation starts solely from freshly permitted additions.
    key = {'source': selected['source'], 'generation': selected['generation'],
           'frame_language': frame_language.fingerprint(),
           'audience': continuation.audience_key(ctx),
           'admission': selected.get('admission'), 'private_in_rooms': bool(private_in_rooms)}
    # Desk's hot_bounds is a tuple, which JSON reopens as a list. Compare
    # the persisted form, or each turn forgets prior versions and revocations.
    key = json.loads(continuation._json(key))
    # Separate immutable admission boundaries keep prior private snapshots
    # addressable without even loading them in a newly admitted audience.
    path = Path(selected['cache_root']) / (_sha(selected['chat']) + '.dossiers.' + _sha(key) + '.json')
    with continuation._LOCK:
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
            if saved.get('checksum') != continuation._sha({k:v for k,v in saved.items() if k != 'checksum'}):
                raise ValueError('dossier accumulator checksum mismatch')
        except FileNotFoundError:
            saved = {}
        # Corruption is not a new blank memory; leave the original and fail the
        # current preparation explicitly. No silent fallback destroys admissions.
        state = ({k: copy.deepcopy(v) for k, v in saved.items() if k != 'checksum'}
                 if saved.get('key') == key else {'schema': 'helene.dossiers.v1', 'key': key, 'entries': [], 'revoked_sources': []})
        revoked = [entry['source'] for entry in state['entries']
                   if entry.get('source_present') and not (Path(selected['source']) / entry['source']).is_file()]
        if revoked:
            state.setdefault('retired_entries', []).extend(dict(copy.deepcopy(entry), retired_reason='source_deleted')
                for entry in state['entries'] if entry['source'] in revoked)
            state['entries'] = [entry for entry in state['entries'] if entry['source'] not in revoked]
            state['revoked_sources'] = sorted(set(state.get('revoked_sources', [])) | set(revoked))
        frame_layout.stash(dossier_revocations=state.get('revoked_sources', []))
        seen = {entry['identity'] for entry in state['entries']}
        for addition in additions:
            identity = _sha([addition['source'], addition['body_sha256']])
            if identity not in seen:
                state['entries'].append(dict(copy.deepcopy(addition), identity=identity,
                    source_present=(Path(selected['source']) / addition['source']).is_file()))
                seen.add(identity)
        if state != {k:v for k,v in saved.items() if k != 'checksum'}:
            continuation._write(path, state)
    # Preserve the edition's FIRST admission order. Retire only rows whose
    # exact source is no longer authorized, never rewrite stored evidence.
    visible = _visible(state['entries'], (not ctx.is_dm and private_in_rooms) or ctx.owner_audience)
    return (copy.deepcopy(messages[:-1])
            + [copy.deepcopy(message) for _, message in visible]
            + copy.deepcopy(messages[-1:]))


def _visible(entries, private):
    wanted = {cid for e in entries for cid in people.CLAIM_ADDRESS.findall(e['message']['content'])}
    allowed, shown, result = {}, set(), []
    for entry in entries:
        message = _project_message(entry, allowed, private, wanted)
        key = (entry['source'], message['content'])
        if key not in shown:
            shown.add(key)
            result.append((entry, message))
    return result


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


def project_epoch(*, ctx, messages, additions, private_in_rooms, prefix_len=1):
    """Insert previously admitted evidence at its original append position.

    Only the source-complete group accumulator participates. The last current
    situation packet stays replaceable. Dossier material does not live in it.
    Older detached wakes can read their frontier but cannot roll storage back.
    """
    selected = frame_epoch.bound_tape(ctx.chat_id)
    if ctx.is_dm or not selected or len(messages) < 2:
        return messages
    frame_epoch.require_servable(selected)
    key = dict(generation=generation(selected), private_in_rooms=bool(private_in_rooms),
               audience=str(ctx.scope), frame_language=frame_language.fingerprint())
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
                         at=len(history), frontier=frontier, rendered_section=True)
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
    buckets = {}
    for entry, message in _visible(visible, private_in_rooms):
        buckets.setdefault(_insertion_point(history, entry['at']), []).append(message)
    projected = copy.deepcopy(messages[:prefix_len])
    for i in range(len(history) + 1):
        projected.extend(copy.deepcopy(buckets.get(i, [])))
        if i < len(history):
            projected.append(copy.deepcopy(history[i]))
    projected.append(copy.deepcopy(messages[-1]))
    return projected
