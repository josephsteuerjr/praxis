"""Admission of a previously assembled Telegram group input, not a second tape.

A saved request is evidence of what Praxis saw. It is not proof that its
quotation, route or profile is still current. Reuse across ordinary appends and
new compacts, never across retirement. The same proof travels with each exact
model input and checkpoint, including the profile-0 checkpoint before a tool.
"""
from __future__ import annotations
import frame_language

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json

import forks_runtime


@dataclass
class Frame:
    chat: str
    stamp: dict | None
    first: bool
    members: set[str] = field(default_factory=set)
    presenting: dict = field(default_factory=dict)
    botapi_account: str = ''


_BOUND = ContextVar('forks_group_frame', default=None)


@contextmanager
def bind(ctx, *, saved=None, desk_account='', dm_cut=''):
    chat = str(ctx.chat_id)
    stamp = (saved or {}).get('forks_frame')
    frame = None
    if stamp is not None or forks_runtime.active() is not None:
        if stamp is not None and stamp.get('chat') != chat:
            raise ValueError('foreign group frame')
        source = getattr(ctx, 'telegram_group_source', '') or ''
        account = source.removeprefix('botapi:') if source.startswith('botapi:') else desk_account
        if stamp is not None and stamp.get('botapi_account', '') != account:
            raise ValueError('foreign group account')
        if dm_cut:
            if not (saved is None and chat.isdecimal() and account and forks_runtime.active() is not None):
                raise ValueError('invalid Desk DM source')
            # DM has no group profile. Freeze the detached input itself, not
            # a later snapshot taken after an edit or inbox acknowledgment.
            stamp = dict(chat=chat, botapi_account=account, botapi_store_cut=dm_cut, claims={})
        frame = Frame(chat, stamp, saved is None, botapi_account=account)
        if saved is not None:
            # Old checkpoints have no evidence of other tape members.
            mid = ctx.origin_message_id or ctx.address_message_id
            frame.members.update(saved.get('forks_members', [f'm:{mid}'] if mid else []))
    token = _BOUND.set(frame)
    try:
        yield
    finally:
        _BOUND.reset(token)


def desk_bound():
    frame = _BOUND.get()
    return bool(frame and frame.botapi_account)


def evidence():
    frame = _BOUND.get()
    if not frame or not frame.stamp:
        return {}
    return {'forks_frame': frame.stamp, 'forks_members': sorted(frame.members)}


def _addressed_rows(tape):
    """Stable identities, not row positions or a largest Telegram id. The
    elected Life addresses and archive receipts come from this exact cut.
    """
    mids = {eid: f'm:{mid}' for mid, eid in tape['compact_ids'].items()}
    archive = {(r['offset'], r['sha256']): r['row'].get('message_id')
               for r in tape['residuals'] if 'row' in r}
    for row in tape['rows']:
        source = row.get('source') or {}
        if eid := source.get('id'):
            yield mids.get(eid, 'e:' + eid), row
        elif selection := row.get('archive_maintenance_compact'):
            yield 'compact:' + selection, row
        elif ref := row.get('archive_occurrence'):
            mid = archive.get((ref['offset'], ref['sha256']))
            yield f'm:{mid}' if mid else 'a:' + ref['sha256'], row


def offered(inbound):
    """The request, not the coverage watermark, owns its FIFO additions.
    Late media may have been offered as text without advancing coverage.
    """
    frame = _BOUND.get()
    if frame:
        frame.presenting = inbound.presenting_sources()
        frame.members.update(f'm:{mid}' for mid in frame.presenting)


def _route(chat):
    import telegram_routes
    import telegram_topics
    route = telegram_topics.route_from_conversation_id(chat)
    scope = telegram_routes.read_scope(route.peer_id, route.topic_id)
    return dict(peer_id=route.peer_id, topic_id=route.topic_id, whole_room=scope.whole_room,
                members=(sorted(scope.members, key=lambda n: (n is not None, n))
                         if scope.members is not None else None), thread_word=scope.thread_word)


def _stamp(chat, *, tape=None, profile=None, revisions=None):
    import forks_archive
    import forks_documents
    import forks_selection
    store = forks_runtime.active()
    if store is None:
        raise RuntimeError('saved group frame requires its Store')
    frame = _BOUND.get()
    if frame and frame.botapi_account:
        import memory_life
        account = frame.botapi_account
        # Rooms archives are mutable and account-scoped, unlike the MTProto
        # archive. Always enter the archive guard BEFORE taking a Store lock.
        if revisions is None:
            if memory_life.botapi_archive_guard is None:
                raise RuntimeError('Bot API archive guard unavailable')
            with memory_life.botapi_archive_guard(account, chat) as current:
                return _stamp(chat, tape=tape, profile=profile, revisions=current)
        with store.lock:
            cut = memory_life.botapi_store_cut(chat, account, revisions)
            if not cut or (tape is not None and (not tape.get('desk') or tape.get('chat') != chat
                    or tape.get('botapi_account') != account or tape.get('botapi_store_cut') != cut)):
                raise RuntimeError('Bot API group memory changed before provider request')
            if chat.isdecimal():
                return dict(chat=chat, botapi_account=account, botapi_store_cut=cut, claims={})
            doc = profile or forks_documents.snapshot(store, chat)
            return dict(chat=chat, botapi_account=account, botapi_store_cut=cut,
                        profile=doc.version, claims={}, budget=store.hint_budget)
    if tape is not None and tape.get('desk'):
        raise RuntimeError('Bot API group input requires a verified account')
    scope = _route(chat)
    peer = scope['peer_id']
    with store.lock:
        place = store.resolve(chat)
        # A revoke could have reached the ledger but not its SQL commit.
        forks_selection._check(store, place)
        if tape is not None and (tape.get('chat') != chat or tape.get('scope') != scope
                or tape.get('store_cut') != forks_archive.store_cut(store, chat, peer)):
            raise RuntimeError('group memory changed before provider request')
        doc = profile or forks_documents.snapshot(store, chat)
        return dict(chat=chat, place=place, scope=scope, incarnation=store.incarnation, claims={},
                    retirement=store.retirement(peer), profile=doc.version, budget=store.hint_budget)


def rendered(tape, profile):
    frame = _BOUND.get()
    if frame:
        if not tape:
            raise RuntimeError('projected group frame lacks its source tape')
        frame.stamp = _stamp(frame.chat, tape=tape, profile=profile)
        if frame.first and not frame.botapi_account:
            frame.members.update(key for key, _ in _addressed_rows(tape))
            # Only the very same witnessed original may remain a trigger
            # across a profile refresh or a durable continuation.
            if trigger := tape.get('archive_trigger'):
                frame.members.add('trigger:' + trigger['sha256'])


def _claim_version(meta):
    return hashlib.sha256(json.dumps(meta, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def note_claim(meta):
    """A presented dossier may depend on evidence in a different room."""
    frame = _BOUND.get()
    if frame and frame.stamp is not None:
        # A change during rendering must not silently bless the earlier copy.
        frame.stamp['claims'].setdefault(meta['id'], _claim_version(meta))


def stale(*, revisions=None):
    frame = _BOUND.get()
    if frame is None:
        return False
    now = _stamp(frame.chat, revisions=revisions)
    if frame.stamp and frame.stamp.get('claims'):
        import forks_proof
        store = forks_runtime.active()
        for cid in frame.stamp['claims']:
            meta = forks_proof.person_claim(store, cid)
            if not meta:
                return True
            now['claims'][cid] = _claim_version(meta)
    return frame.stamp != now


def continuing():
    frame = _BOUND.get()
    return frame is not None and not frame.first


def admit():
    frame = _BOUND.get()
    if frame and frame.presenting:
        # Life can have committed an edit before the runner updates the FIFO.
        # Never append the stale frozen query to a freshly reselected tape.
        store = forks_runtime.active()
        with store.lock:
            peer = frame.stamp['scope']['peer_id']
            for mid, source in frame.presenting.items():
                row = store.db.execute('SELECT body FROM ev INDEXED BY ev_winner '
                                       'WHERE peer=? AND mid=? AND current=1', (peer, mid)).fetchone()
                if row and json.loads(row[0])['source_id'] != source:
                    raise RuntimeError('address changed before provider request')
    if stale():
        raise RuntimeError('group memory changed before provider request')
    if frame:
        frame.first = False


def turn_tape(store, chat, tape):
    """A handoff note can repeat profile prose and automatic hints too."""
    import forks_documents
    doc = forks_documents.snapshot(store, chat)
    if tape.get('desk'):
        if tape.get('chat') != chat or not tape.get('botapi_store_cut') or not tape.get('botapi_account'):
            raise RuntimeError('missing Bot API turn cut')
        return dict(tape, complete=True, store_cut=['botapi', tape['botapi_account'],
                    tape['botapi_store_cut'], doc.version, store.hint_budget])
    return dict(tape, store_cut=[*tape['store_cut'], doc.version, store.hint_budget])


def reselect(chat, summary_max_chars, *, inbound=None):
    """Refresh the original presentation, not a later ambient room snapshot."""
    if _BOUND.get() and _BOUND.get().botapi_account:
        # The desktop owns a different mirror, account and edition-specific
        # revision ledger. Never substitute a standalone Telegram tape.
        raise RuntimeError('retired Bot API frame requires a fresh room selection')
    import dialogue_projection
    import frame_epoch
    if not frame_epoch.room_enabled(chat):
        raise RuntimeError('cannot refresh a projected room without its epoch')
    tape = frame_epoch.prepare_tape(chat, **_route(chat), summary_max_chars=summary_max_chars,
                                    for_wake=True)
    frame_epoch.require_servable(tape)
    # Do not import another authority's wake or a newly committed message on
    # its way to the FIFO. A re-opened edit also belongs to take(), not here.
    frame = _BOUND.get()
    if not frame or frame.chat != chat:
        raise RuntimeError('cannot refresh an unbound room')
    members = frame.members.copy()
    if inbound is not None:
        members.difference_update(f'm:{mid}' for mid in inbound.pending_ids())
    rows = [row for key, row in _addressed_rows(tape) if key in members]
    if len(rows) != len(tape['rows']):
        # The original scope no longer describes the narrowed wake.
        tape.pop('hot_scope', None)
    tape['rows'] = rows
    tape['compact_ids'] = {mid: eid for mid, eid in tape['compact_ids'].items() if f'm:{mid}' in members}
    refs = {(ref['offset'], ref['sha256']) for row in rows if (ref := row.get('archive_occurrence'))}
    tape['residuals'] = [r for r in tape['residuals'] if (r['offset'], r['sha256']) in refs]
    # A saved digest identifies an occurrence, not its continued eligibility.
    # A different Life row may now own this address.
    for receipt in tape['residuals']:
        raw = receipt.get('row')
        if raw and 'trigger:' + receipt['sha256'] in members:
            import group_context
            signature = group_context.epoch_life_signature(raw)
            selected = dialogue_projection.bind_trigger(
                tape, raw['message_id'], raw['sender_id'],
                signature[0] if signature else str(raw['message_id']))
            if selected.get('archive_trigger') == dict(offset=receipt['offset'], sha256=receipt['sha256']):
                tape = selected
                break
    rows = dialogue_projection.presentation_rows(tape)
    history, current = dialogue_projection.epoch_dialogue(rows)
    if not history:
        current = '\n'.join(row['line'] for row in dialogue_projection.epoch_rows(rows))
    return tape, history, current


def continuity(manager, run_id, mid):
    """No stale free text through model echoes, FIFO, media or tool results.

    Read only this run's existing receipts on replacement, never all Life or
    other runs. An outcome is not a success inference; raw bytes stay on disk.
    """
    rows = []
    for row in manager.iter_events(run_id, strict=True):
        if row['kind'] == 'tool_result':
            result = row['result']
            rows.append(dict(tool=row['name'], result_id=result['result_id'],
                             outcome=(row.get('metadata') or {}).get('outcome') or 'recorded'))
    return (frame_language.text('life.renewed') + '\n'
            + json.dumps(dict(run_id=run_id, message_id=mid, receipts=rows), ensure_ascii=False))


def refuse_pending(manager, run_id, call_id, name, args, prior=None):
    """A not-yet-started action belongs to an obsolete request. Never claim
    a past effect did not happen. Only an inert refusal may finish as one.
    """
    key = f'forks-retired:{run_id}:{call_id}'
    if prior and prior.get('idempotency_key') == key and prior.get('side_effect') is False:
        pass  # crash between the inert start and its refusal receipt
    elif not stale():
        return None
    elif prior:
        raise RuntimeError('retired group request: reconcile outstanding effect before continuing')
    else:
        manager.start_tool(run_id, call_id, name, args, side_effect=False, idempotency_key=key)
    return manager.store_result(
        run_id, frame_language.text('life.refused'),
        call_id=call_id, name=name, idempotent=True,
        metadata={'schema': 'praxis.tool-result.metadata.v1', 'outbound': [], 'outcome': 'refused'})
