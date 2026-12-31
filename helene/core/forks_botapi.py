"""Desk's mutable Bot API mirrors do not belong to the MTProto archive.

The caller holds the Rooms archive guard (including freeze and outstanding
revision checks), then the Store gate. Never reuse MTProto's opener inference,
number-only joins or peer-wide visibility for the edition's account-scoped tape.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar

import forks_events
import forks_folds
import memory_life as life


_DISPATCH = ContextVar('life_botapi_dispatch', default=('', ''))


@contextmanager
def dispatch(ctx, chat, dm_account):
    """The dispatcher, never a tool argument or indexed text, binds the account."""
    source = getattr(ctx, 'telegram_group_source', '') or ''
    account = (dm_account if chat.isdecimal() else source.partition(':')[2]
               if source.startswith('botapi:') and life._GROUP_KEY.fullmatch(chat) else '')
    token = _DISPATCH.set((chat, account))
    try:
        yield
    finally:
        _DISPATCH.reset(token)


def requested(chat):
    wake, account = _DISPATCH.get()
    return account if wake == chat else ''


def present(db, place):
    return bool(db.execute("SELECT 1 FROM ev WHERE place=? AND peer GLOB 'botapi:*' LIMIT 1",
                           (place,)).fetchone())


def history_ids(store, chat, account, revisions, *, fold=False):
    """Covered and hot originals share the mirror proof. No archive-only hit."""
    if not re.fullmatch(r'[1-9][0-9]{0,19}', account):
        raise ValueError('Bot API history account required')
    place = store.resolve(chat)
    peer = 'botapi:' + account + ':' + chat.partition('__topic__')[0]
    events = {eid: json.loads(raw) for eid, raw in store.db.execute('''
        SELECT e.id,e.body FROM ev e WHERE e.place=? AND e.peer=? AND e.current=1 AND e.unprovable=0
        AND (? OR EXISTS(SELECT 1 FROM history_item h WHERE h.eid=e.id))''', (place, peer, fold))}
    if chat.isdecimal():
        def includes(origin, mid):
            return origin == chat
    else:
        _, includes = life.group_compact_scope(chat, botapi_account=account)
    return life._botapi_ids(chat, account, revisions,
                            dict(events=events, current_event_ids=events.keys()), includes, fold=fold)


def cut(store, wake, account, revisions):
    peer = wake.partition('__topic__')[0]
    scope = None if wake.isdecimal() else life.group_compact_scope(wake, botapi_account=account)[0]
    # Peer revision status includes edits not yet joined to Life. An ordinary
    # append, or new coverage without retirement, does not retract a quote.
    corrections = {k: v for k, v in revisions.items()
                   if k not in ('blocked', 'owner_id') and any(v)}
    data = [store.incarnation, store.retirement(peer), wake, store.resolve(wake),
            account, revisions['owner_id'], sorted(revisions['blocked']), corrections,
            [scope.whole_room, sorted(str(v) for v in scope.members or ()), scope.thread_word]
            if scope is not None else 'dm']
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _frontier(db, place, eligible):
    # A parent can span accounts or topics. Reject it on any failed leaf,
    # without also suppressing an eligible child of that hidden parent.
    rows = db.execute('''WITH RECURSIVE blocked(id) AS (
        SELECT x.parent FROM fold f CROSS JOIN fold_edge x ON x.parent=f.id
            WHERE f.place=? AND f.presentable=1 AND x.kind='event'
            AND x.source NOT IN (SELECT value FROM json_each(?))
        UNION
        SELECT x.parent FROM blocked b CROSS JOIN fold_edge x
            ON x.kind='fold' AND x.source=b.id
    ), visible(id) AS MATERIALIZED (
        SELECT id FROM fold WHERE place=? AND presentable=1 AND id NOT IN blocked
    )
    SELECT b.meta,b.recap FROM visible v JOIN fold_body b ON b.id=v.id
        WHERE NOT EXISTS (SELECT 1 FROM fold_edge x JOIN visible p ON p.id=x.parent
                          WHERE x.source=v.id AND x.kind='fold')''',
                      (place, json.dumps(sorted(eligible)), place))
    return {meta['id']: (meta, text) for raw, text in rows if (meta := json.loads(raw))}


def snapshot(store, wake, account, revisions, budget, *, presentable=None):
    """One indexed partition; retain original identifiers for the mirror join."""
    store.check(wake)
    place = store.resolve(wake)
    _, includes = life.group_compact_scope(wake, botapi_account=account)
    events, hot, covered, current, candidates = [], [], set(), set(), {}
    for raw, winner, folded, flag in store.db.execute('''SELECT body,current,covered,unprovable
            FROM ev INDEXED BY ev_conversation WHERE place=? ORDER BY ts,id''', (place,)):
        event = json.loads(raw)
        origin, eid = event['chat_id'], event['id']
        if origin in revisions['blocked'] or not includes(origin, None):
            continue
        if event['source'] == 'botapi' and event['meta'].get('telegram_account') != account:
            continue
        # All versions — including superseded and covered originals — suppress
        # fallback from a stale mirror. Only the identity is needed there.
        events.append({k: event[k] for k in ('chat_id', 'source', 'source_id', 'meta', 'id')})
        if folded:
            covered.add(eid)
        if winner:
            current.add(eid)
            if not flag:
                candidates[eid] = event
            if not folded and flag != 2:
                hot.append(forks_events.hot_row(event, flag))
    eligible = life._botapi_ids(wake, account, revisions,
                                dict(events=candidates, current_event_ids=candidates.keys()), includes, fold=True)
    visible = _frontier(store.db, place, eligible)
    if presentable is not None:
        presentable.update(visible)
    return dict(place=place, events=events, hot=hot, covered_event_ids=sorted(covered),
                current_event_ids=sorted(current), botapi_event_ids=sorted(eid for eid in eligible
                    if not candidates[eid]['source_id'].endswith(':delete')),
                botapi_origin=(wake, account), botapi_store_cut=cut(store, wake, account, revisions),
                boundary=forks_folds.boundary(store.db, place),
                summary=life.render_context_summary(visible, max_chars=budget))


def view(store, wake, place, account, revisions):
    import forks_compact
    visible = {}
    data = snapshot(store, wake, account, revisions, 0, presentable=visible)
    if data['place'] != place:
        raise ValueError('room scope changed')
    rows = life.group_compact_rows(wake, data, botapi_account=account, revisions=revisions)
    scope, _ = life.group_compact_scope(wake, botapi_account=account)
    tip = life._latest_frontier_compact([meta for meta, text in visible.values()])
    previous = forks_compact.predecessor(store, place, tip['id']) if tip else None
    return rows, previous, scope, len(data['hot'])
