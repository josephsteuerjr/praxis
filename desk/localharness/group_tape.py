"""The desktop Telegram mirror is mutable and partitioned by topic.

Use life for current revisions, coverage and the summary. Join the *edition's*
archive by the native address; it is not the append-only peer file used by the
standalone MTProto runner. A missing mirror write and a folded event are not
interchangeable. Only life can supply an event ID for a compact.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re

from deskd import freeze, telegram_revisions

_GROUP = re.compile(r'-[1-9][0-9]{0,19}(?:__topic__[1-9][0-9]{0,18})?')
_ACCOUNT = re.compile(r'[1-9][0-9]{0,19}')


def active(agent, life, bot, chat, is_dm):
    """Older, retained agent trees continue to receive their original call."""
    return (not is_dm and _GROUP.fullmatch(str(chat)) is not None
            and getattr(agent, 'group_compaction', None) is not None
            and callable(getattr(life, 'botapi_archive_guard', None))
            and bool(_ACCOUNT.fullmatch(str(getattr(getattr(bot, 'rooms', None), 'account', '')))))


@contextmanager
def archive_guard(rooms, account, wake):
    # Same order as Rooms.record/edit/delete: archive first, then life state.
    with rooms._record_lock:
        if (not _ACCOUNT.fullmatch(str(account)) or rooms.account != account
                or not _GROUP.fullmatch(str(wake))
                or freeze.blocked(rooms.tree, wake, account=account)):
            raise ValueError('botapi_group_unavailable')
        revisions = telegram_revisions.peer_status(rooms.tree, account, wake)
        scope, _ = rooms._life.group_compact_scope(wake, botapi_account=account)
        belongs = rooms._life._publication_belongs(rooms._life.place_key(wake))
        peer = wake.partition('__topic__')[0]
        blocked = set()
        for topic in scope.members or ():
            key = peer if topic is None else f'{peer}__topic__{topic}'
            if key != wake and (not _GROUP.fullmatch(key) or not belongs(key)
                                or freeze.blocked(rooms.tree, key, account=account)):
                blocked.add(key)
        revisions.update(owner_id=str(rooms.owner_id), blocked=blocked)
        yield revisions


def _audience(row, origin, owner):
    tag = row.get('source_audience') or (row.get('meta') or {}).get('source_audience')
    return not tag or (tag.get('chat') == origin and tag.get('is_dm') is False
                       and not tag.get('owner') and (not tag.get('owner_id') or tag['owner_id'] == owner))


def _archives(tree, keys, account, owner, revisions):
    """A row replaced in-place by Rooms is not a second occurrence."""
    rows = {}
    for key in sorted(keys):
        path = Path(tree) / 'memory/groups' / f'{key}.jsonl'
        if path.is_symlink():
            raise ValueError('telegram_archive_unavailable')
        try:
            lines = path.open(encoding='utf-8')
        except FileNotFoundError:
            continue
        with lines:
            for line in lines:
                if not line.strip():
                    continue
                value = json.loads(line)
                if value.get('system'):
                    continue
                source = value.get('source') or 'botapi'
                if source == 'botapi' and value.get('telegram_account', '') != account:
                    continue
                mid = str(value.get('source_message_id') or '')
                if not mid:
                    continue  # legacy, no stable join; life retains any such events
                valid = _audience(value, key, owner) and not value.get('deleted')
                if source == 'botapi':
                    revision = revisions.get(mid)
                    if revision and (revision[0] < 0 or revision[1] and revision[0] > 0
                                     or revision[0] != int(value.get('revision') or 0)):
                        valid = False
                address = key, source, mid
                rows[address] = value if valid and address not in rows else None
    return rows


def explicit_read(rooms, target, limit, *, source=''):
    """Explicit group recall can see covered messages, never revoked ones."""
    with rooms._record_lock:
        account = rooms.account
        if (not _GROUP.fullmatch(target) or not _ACCOUNT.fullmatch(account)
                or source and source != 'botapi:' + account
                or freeze.blocked(rooms.tree, target, account=account)):
            raise ValueError('botapi_group_unavailable')
        statuses = telegram_revisions.peer_status(rooms.tree, account, target)
        rows = _archives(rooms.tree, [target], account, str(rooms.owner_id), statuses)
    return '\n'.join(f"{r.get('sender_name') or '?'}: {r['text']}" for r in
                     [r for r in rows.values() if r and r.get('text')][-max(1, int(limit)):])


def _identity(row, *, event=False):
    source = row.get('source')
    native = str(row.get('source_id') or '')
    if source == 'botapi':
        native = native.partition(':')[0]
    return row.get('chat_id' if event else 'chat'), source, native


def _merge(life, snapshot, archive, keys, account, owner, revisions, wake):
    # Join to *all* life events (including covered, deleted or superseded).
    # If no event ever arrived, the surviving mirror row stays visible, but
    # cannot become numbered or covered by a coincidentally equal message.
    seen = {_identity(row, event=True) for row in snapshot['events']
            if row.get('source') != 'botapi' or (row.get('meta') or {}).get('telegram_account') == account}
    records, media = [], {}
    exact = set(snapshot['botapi_event_ids'])
    for row in snapshot['hot']:
        origin, source, native = address = _identity(row)
        if origin not in keys or not _audience(row, origin, owner):
            continue
        if source == 'botapi':
            if (row.get('meta') or {}).get('telegram_account') != account:
                continue
            state = revisions.get(native)
            if (str(row.get('source_id') or '').endswith(':delete')
                    or state and (state[0] < 0 or state[1] and state[0] > 0
                                  or state[0] != (row.get('meta') or {}).get('revision_order', 0))):
                continue
        if address in archive:
            if not archive[address]:
                continue
            if source == 'botapi' and (row['id'] not in exact or row.get('state_residual')):
                # Never present superseded life text as today's message, or
                # carry its event id onto a different mirror projection.
                continue
            if origin == wake:
                media[address] = archive[address]
        seen.add(address)
        if row['line'].strip():
            records.append(row)
    for address, item in archive.items():
        if not item or address in seen or not str(item.get('text') or '').strip():
            continue
        origin, source, native = address
        actor = item.get('sender_name') or '?'
        out = item.get('outgoing') is True
        records.append(dict(line=item['text'] if out else f"{actor}: {item['text']}",
                            direction='out' if out else 'in', actor=actor, chat=origin,
                            ts=item.get('timestamp'), source_id=native, source=source,
                            id=None, unprovable=True, meta={}))
        if origin == wake:
            media[address] = item
    # Several Telegram messages can have the same second. Life IDs contain a
    # random suffix; break these ties by native message number instead.
    def order(row):
        native = _identity(row)[2]
        return life._epoch(row.get('ts')), int(native) if native.isdecimal() else 0
    records.sort(key=order)
    return records, [media[key] for key in archive if key in media]


def prepare(life, rooms, wake, *, numbered):
    """One exact source for dialogue, durable origin, media and guide."""
    account, owner = rooms.account, str(rooms.owner_id)
    with life.botapi_archive_guard(account, wake) as revisions:
        snapshot = life.epoch_snapshot(wake, botapi_account=account, revisions=revisions)
        scope, includes = life.group_compact_scope(wake, botapi_account=account)
        peer = wake.partition('__topic__')[0]
        keys = {wake}
        for topic in scope.members or ():
            key = peer if topic is None else f'{peer}__topic__{topic}'
            if (key != wake and _GROUP.fullmatch(key) and includes(key, None)
                    and key not in revisions['blocked']):
                keys.add(key)
        archive = _archives(rooms.tree, keys, account, owner, revisions)
        records, media = _merge(life, snapshot, archive, keys, account, owner, revisions, wake)
        elected = life.group_compact_rows(wake, snapshot, botapi_account=account,
                                          revisions=revisions) if numbered else {}
    ids = {r.get('id') for r in records if r.get('id') and not r.get('unprovable')}
    # Unlike the standalone MTProto transport, Rooms never prefixes an
    # assistant message with her name and does not emit logical-send batches.
    rows = [dict(self=r['direction'] == 'out', line=r['line'], role_line=r['line'],
                 source={k: r.get(k) for k in ('id', 'source_id', 'chat', 'unprovable', 'state_residual')})
            for r in records]
    selection = dict(desk=True, chat=wake, botapi_account=account, rows=rows,
                     scope=sorted(keys), summary=snapshot['summary'], boundary=snapshot['boundary'],
                     compact_ids={str(mid): r['id'] for mid, r in elected.items() if r['id'] in ids})
    return selection, records, media
