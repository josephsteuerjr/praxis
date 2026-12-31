"""The desktop Telegram mirror is mutable and partitioned by topic.

Use life for current revisions, coverage and the summary. Join the *edition's*
archive by the native address; it is not the append-only peer file used by the
standalone MTProto runner. A missing mirror write and a folded event are not
interchangeable. Only life can supply an event ID for a compact.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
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
        direct = _ACCOUNT.fullmatch(str(wake)) is not None
        if (not _ACCOUNT.fullmatch(str(account)) or rooms.account != account
                or not (direct or _GROUP.fullmatch(str(wake)))
                or freeze.blocked(rooms.tree, wake, account=account)):
            raise ValueError('botapi_group_unavailable')
        revisions = telegram_revisions.peer_status(rooms.tree, account, wake)
        if direct:
            revisions.update(owner_id=str(rooms.owner_id), blocked=set())
            yield revisions
            return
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


def _file_cut(life, account, wake, revisions):
    """The file reader still has the durable peer correction and topic gates."""
    if _ACCOUNT.fullmatch(wake):
        return (account, wake, revisions['owner_id'],
                {mid: state for mid, state in revisions.items() if mid.isdecimal() and any(state)})
    scope, _ = life.group_compact_scope(wake, botapi_account=account)
    proof = (account, wake, life.place_key(wake), revisions['owner_id'], sorted(revisions['blocked']),
             scope.whole_room, scope.thread_word, sorted(str(v) for v in scope.members or ()),
             {mid: state for mid, state in revisions.items() if mid.isdecimal()})
    return hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()


def direct_cut(rooms, wake, revisions):
    """Under archive_guard: identity of a DM shown directly or as a companion.

    This is not a group epoch. It carries no words, action rights or members.
    """
    life, account = rooms._life, rooms.account
    cut = life.botapi_store_cut(wake, account, revisions) if hasattr(life, 'botapi_store_cut') else None
    return dict(desk=True, chat=wake, botapi_account=account, botapi_store_cut=cut,
                botapi_file_cut=_file_cut(life, account, wake, revisions) if cut is None else None)


class _FirstRequest:
    """One detached desktop selection, not the standalone MTProto archive."""
    def __init__(self, rooms, tape, previews):
        self.rooms = rooms
        self.previews = tuple(previews)
        self.account = tape['botapi_account']
        self.wake = tape['chat']
        self.cut = tape.get('botapi_store_cut')
        self.file_cut = tape.get('botapi_file_cut')
        self.dm_frame = dict(tape) if self.cut is not None and _ACCOUNT.fullmatch(self.wake) else None
        self.profile_retry = False
        self.sent = False

    def presented(self, run_id='', *, check_profile=None):
        if self.sent:
            return
        self.profile_retry = True
        # Archive lock before Store lock, as in prepare() and Rooms.record.
        # Never keep either lock across a model request. A sibling preview is
        # not necessarily part of the current topic's compact scope.
        with archive_guard(self.rooms, self.account, self.wake) as revisions:
            if self.cut is None:
                changed = _file_cut(self.rooms._life, self.account, self.wake, revisions) != self.file_cut
            else:
                changed = self.rooms._life.botapi_store_cut(self.wake, self.account, revisions) != self.cut
            if changed:
                raise RuntimeError('group memory changed before provider request')
            for key, mid, state, generation in self.previews:
                if (revisions.get(mid) != state or freeze.blocked(self.rooms.tree, key,
                        account=self.account, generation=generation)):
                    raise RuntimeError('group preview changed before provider request')
        if check_profile is not None:
            check_profile()
        self.profile_retry = False
        self.sent = True


@contextmanager
def first_request(agent, rooms, tape, *, previews=()):
    gate = getattr(agent, '_TURN_ADDRESSED_INBOUND', None)
    if gate is None:  # Retained releases have neither this hook nor the SQL cut.
        if tape.get('botapi_store_cut') is not None:
            raise RuntimeError('botapi_source_guard_unavailable')
        yield
        return
    token = gate.set(_FirstRequest(rooms, tape, previews))
    try:
        yield
    finally:
        gate.reset(token)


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
                if ((source == 'botapi' or value.get('telegram_account'))
                        and value.get('telegram_account', '') != account):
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
            if (row.get('meta') or {}).get('telegram_account',
                '' if row.get('source') == 'botapi' else account) == account}
    records, media = [], {}
    exact = set(snapshot['botapi_event_ids'])
    for row in snapshot['hot']:
        origin, source, native = address = _identity(row)
        if origin not in keys or not _audience(row, origin, owner):
            continue
        if (row.get('meta') or {}).get('telegram_account', account) != account:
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
            if source == 'botapi' and row.get('direction') == 'in':
                row = dict(row, sender_id=archive[address].get('sender_id'))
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
                            id=None, unprovable=True, archive_only=True,
                            sender_id=item.get('sender_id'), revision=item.get('revision'), meta={}))
        if origin == wake:
            media[address] = item
    # Telegram timestamps are second-resolution; local sends can have a
    # fractional timestamp within the same second. Never move a local journal
    # line, revision or placeholder across the original Telegram messages.
    def order(row):
        native = _identity(row)[2]
        return life._epoch(row.get('ts')), int(native) if native.isdecimal() else 0
    records.sort(key=order)
    if wake.startswith('-100'):
        from itertools import groupby

        def second(row):
            if (row.get('source') == 'botapi' and not row.get('state_residual')
                    and not row.get('revision') and not row.get('archive_only')
                    and re.fullmatch(r'[1-9][0-9]{0,18}', str(row.get('source_id') or ''))):
                stamp = life._epoch(row.get('ts'))
                if 0 < stamp < float('inf'):
                    return int(stamp)

        ordered = []
        for key, group in groupby(records, second):
            ordered.extend(group if key is None else sorted(group, key=lambda row: int(row['source_id'])))
        records = ordered
    return records, [media[key] for key in archive if key in media]


def speech(tape, observed, ctx):
    """Only this wake's exact, original mirror input can stand in for a missed Life write."""
    active = []
    for row, record in zip(tape['rows'], observed['rows'], strict=True):
        if row.get('archive_only'):
            if not (getattr(ctx, 'telegram_group_source', '') == 'botapi:' + tape['botapi_account']
                    and record.get('source') == 'botapi' and record.get('direction') == 'in'
                    and record.get('chat') == tape['chat'] and not record.get('revision')
                    and str(record['source_id']) == str(getattr(ctx, 'origin_message_id', None))
                    and record.get('sender_id') and str(record['sender_id']) == str(ctx.principal_id)):
                continue
            row.pop('archive_only')  # detached tape; no new native compact address
        active.append(record)
    return dict(observed, rows=active)


def prepare(life, rooms, wake, *, numbered):
    """One exact source for dialogue, durable origin, media and guide."""
    if not _GROUP.fullmatch(str(wake)):
        raise ValueError('botapi_group_unavailable')
    account, owner = rooms.account, str(rooms.owner_id)
    with life.botapi_archive_guard(account, wake) as revisions:
        snapshot = life.epoch_snapshot(wake, botapi_account=account, revisions=revisions)
        file_cut = (_file_cut(life, account, wake, revisions)
                    if snapshot.get('botapi_store_cut') is None else None)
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
    rows = [dict(self=r['direction'] == 'out' and not r.get('archive_only'),
                 archive_only=bool(r.get('archive_only')), line=r['line'], role_line=r['line'],
                 sender_id=r.get('sender_id'),
                 source={k: r.get(k) for k in ('id', 'source_id', 'chat', 'unprovable', 'state_residual')})
            for r in records]
    selection = dict(desk=True, chat=wake, botapi_account=account, rows=rows,
                     scope=sorted(keys), summary=snapshot['summary'], boundary=snapshot['boundary'],
                     compact_ids={str(mid): r['id'] for mid, r in elected.items() if r['id'] in ids})
    # The account and revision gates already removed ineligible records. Do
    # not suggest that the database was scanned outside this admitted scope.
    selection['hot_scope'] = dict(policy='desk_selection_v1',
                                  selected_rows=sum(not r['archive_only'] for r in rows),
                                  archive_rows=sum(r['archive_only'] for r in rows))
    selection['botapi_store_cut'] = snapshot.get('botapi_store_cut')
    if file_cut is not None:
        selection['botapi_file_cut'] = file_cut
    return selection, records, media
