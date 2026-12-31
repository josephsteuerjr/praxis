"""On-demand owner observations, not a scheduler or delivery receipt.

The channel can run separately from the engine. Do not import code from a
profile, instantiate MediaSpool (repairs on open), or use locked RunManager
reads (WAL replay can replace a manifest). Only the three named stores are
scanned, independently. A total counts visible observations, not skipped rows.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat

from . import readers, rooms
from .readers import _RUN_ID_RE

_RUNS = Path('memory/runs')
_WORK = Path('memory/work')
_LEDGER = Path('workspace/media/outbox-ledger')
_CASE = re.compile(r'case-[a-f0-9]{32}')
_LINKED = re.compile(r'linked-(code-[a-f0-9]{8})')
_TERMINAL = ('done', 'cancelled', 'failed')
_OPEN = ('ready', 'waiting', 'blocked', 'running', 'inbox', 'verifying')
_RUN_STATES = ('pending', 'running', 'paused', 'blocked', 'in_doubt', *_TERMINAL)
_BAD = (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError, RecursionError)


def _check(condition):
    if not condition:
        raise ValueError('invalid observation')


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        _check(key not in result)
        result[key] = value
    return result


def _json(data):
    return json.loads(data, object_pairs_hook=_pairs, parse_constant=lambda _: _check(False))


def _hash(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _stamp(value):
    if not value:
        return ''
    if type(value) in (int, float):
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    _check(isinstance(value, str) and len(value) <= 48)
    at = datetime.fromisoformat(value.replace('Z', '+00:00'))
    _check(at.tzinfo is not None)
    return at.astimezone(timezone.utc).isoformat()


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


class _ProfileError(ValueError):
    """Withhold even the room, raw reason and case ID of a previous owner."""


class _Scan:
    """No caller-supplied file selectors. Reject links, unstable and oversized reads."""
    def __init__(self, tree):
        self.base = Path(tree).resolve(strict=True)
        self.issues = Counter()
        self.remaining = 96 * 1024 * 1024
        self.entries = 32768
        self.owner = None

    def require_owner(self, expected, *, fresh=False):
        _check(isinstance(expected, str) and re.fullmatch('[0-9a-f]{64}', expected))
        try:
            if fresh or self.owner is None:
                self.owner = rooms.owner_stamp(readers.config_path())
        except _BAD as exc:
            raise _ProfileError('profile_unavailable') from exc
        if self.owner != expected:
            raise _ProfileError('profile')

    def path(self, rel, *, directory=False):
        path = self.base
        for part in rel.parts:
            path = path / part
            info = path.lstat()
            _check(not stat.S_ISLNK(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 1024)
        _check(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        return path, _signature(info)

    def names(self, rel, pattern, *, optional=True):
        try:
            folder, before = self.path(rel, directory=True)
        except FileNotFoundError:
            if not optional:
                self.issues['missing'] += 1
            return []
        except _BAD:
            self.issues['unreadable'] += 1
            return []
        result = []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not self.entries:
                        self.issues['limit'] += 1
                        break
                    self.entries -= 1
                    if re.fullmatch(pattern, entry.name):
                        result.append(entry.name)
                    elif rel == _WORK / 'linked' and entry.name == '.pilot-start':
                        continue  # work_bridge's start receipts are not card directories.
                    elif (rel != _LEDGER and not entry.name.startswith('run-app-server-')
                          and entry.is_dir(follow_symlinks=False)):
                        # Imported runs may have IDs that the desktop's run
                        # detail endpoint cannot address. Don't imply coverage.
                        self.issues['unsupported'] += 1
            if self.path(rel, directory=True)[1] != before:
                self.issues['changed'] += 1
        except _BAD:
            self.issues['unreadable'] += 1
        return sorted(result)

    def read(self, rel, cap, *, tail=False):
        path, stamp = self.path(rel)
        size = stamp[2]
        take = min(size, cap) if tail else size
        if take > min(cap, self.remaining):
            raise OverflowError()
        self.remaining -= take
        with path.open('rb') as stream:
            _check(_signature(os.fstat(stream.fileno())) == stamp)
            stream.seek(size - take)
            raw = stream.read(take)
            _check(len(raw) == take and _signature(os.fstat(stream.fileno())) == stamp)
        _check(self.path(rel)[1] == stamp)
        return raw, stamp


def _run_id(value):
    return value if isinstance(value, str) and len(value) <= 64 and _RUN_ID_RE.fullmatch(value) else ''


def _chat(value):
    key = str(value or '')
    if key == rooms.ROOM_LEGACY:
        return rooms.ROOM_DEFAULT
    if (key == rooms.ROOM_DEFAULT or rooms.ROOM_PATTERN.fullmatch(key)
            or re.fullmatch(r'mx-[a-f0-9]{64}|-?[1-9][0-9]{0,18}(?:__topic__[0-9]{1,19})?', key)):
        return key
    return ''


def _source(chat, personal):
    if chat:
        return 'window' if rooms.is_room(chat) else 'matrix' if chat.startswith('mx-') else 'telegram'
    return 'personal' if personal else ''


def _manifest(scan, folder):
    raw, stamp = scan.read(folder / 'manifest.json', 128 * 1024)
    row = _json(raw)
    _check(row['schema'] == 'praxis.run.v1' and row['context']['run_id'] == folder.name
           and row['status'] in _RUN_STATES)
    return row, stamp


def _wal(scan, folder, row, at):
    # Same published-cursor rule as RunManager._manifest_locked. Read back
    # only to the first unpublished seq. Never expose event payloads or reasons.
    known = row['event_seq']
    _check(type(known) is int and known >= 0)
    raw, stamp = scan.read(folder / 'events.jsonl', 65536, tail=True)
    lines = raw.split(b'\n')
    torn = bool(lines.pop())
    if len(raw) < stamp[2]:
        lines = lines[1:]
    updates = []
    for line in reversed(lines):
        event = _json(line)
        seq = event['seq']
        _check(event['schema'] == 'praxis.run.event.v1' and event['run_id'] == folder.name
               and type(seq) is int and seq > 0 and seq >= known and isinstance(event['kind'], str)
               and (not updates or updates[-1]['seq'] == seq + 1))
        if seq == known:
            break
        updates.append(event)
        if seq == known + 1:
            break
    else:
        _check(not known and not lines and len(raw) == stamp[2])
    status, source = row['status'], 'manifest'
    for event in reversed(updates):
        kind = event['kind']
        if kind == 'status_changed':
            _check(event['from_status'] == status and event['to_status'] in _RUN_STATES and status not in _TERMINAL)
            status = event['to_status']
        elif kind == 'resume_stale_reopened':
            _check(status == 'cancelled')
            status = 'paused'
        elif kind in ('resume_stale_closed', 'resume_stale_attention'):
            _check(event['previous_status'] == status)
            if kind == 'resume_stale_attention':
                continue
            status = 'cancelled'
        else:
            continue
        at, source = _stamp(event.get('at')) or at, 'wal_tail'
    return status, at, source, torn


def _run_observation(scan, folder):
    row, stamp = _manifest(scan, folder)
    status = row['status']
    if status in _TERMINAL and not (status == 'cancelled' and
            (row.get('resume_stale_guard') or {}).get('phase') == 'closed'):
        return row, status, '', 'manifest', False
    at = _stamp(row.get('updated_at') or row.get('created_at'))
    try:
        status, at, source, partial = _wal(scan, folder, row, at)
    except _BAD:
        source, partial = 'manifest', True
    if partial:
        scan.issues['wal'] += 1
    _check(scan.path(folder / 'manifest.json')[1] == stamp)
    return row, status, at, source, partial


def _runs(scan):
    result = []
    for bucket in reversed(scan.names(_RUNS, r'[0-9]{4}-[0-9]{2}')):
        for rid in reversed(scan.names(_RUNS / bucket, _RUN_ID_RE, optional=False)):
            try:
                _check(_run_id(rid) and bucket == rid[4:8] + '-' + rid[8:10])
                folder = _RUNS / bucket / rid
                row, status, at, source, partial = _run_observation(scan, folder)
                if status == 'in_doubt':
                    ctx = row['context']
                    work = ctx.get('work_id') or ''
                    if _CASE.fullmatch(work):
                        # A task_window can be self-addressed. Its scope alone is
                        # not evidence about the human who accepted the case.
                        card = _header(scan, _WORK / 'tasks' / work / 'TASK.md')
                        chat = _case_room(scan, card, work)
                        _check(ctx['scope'] == 'owner' and ctx['kind'] == 'task_window'
                               and ctx['principal_id'] == 'praxis:self' and isinstance(card['run_ids'], list))
                        _check(rid in card['run_ids'] or card['continuity']['claim'].get('run_id') == rid)
                        result.append(dict(kind='case', id='ref-' + _hash(rid)[:16], status=status, redacted=False,
                                           updated_at=at, chat_id=chat, partial=partial))
                        continue
                    visible = ctx.get('scope') == 'owner'
                    chat = _chat(ctx.get('origin_chat_id')) if visible else ''
                    result.append(dict(id=rid, status=status, updated_at=at, chat_id=chat,
                                       status_source=source, partial=partial, redacted=not visible))
            except _ProfileError as exc:
                scan.issues[str(exc)] += 1
            except OverflowError:
                scan.issues['limit'] += 1
            except _BAD:
                scan.issues['manifest'] += 1
    return result


def _header(scan, path):
    raw, _ = scan.read(path, 4 * 1024 * 1024)
    lines = raw.replace(b'\r\n', b'\n').split(b'\n')
    _check(lines[0] == b'---' and b'---' in lines[1:])
    fields = [line.partition(b':') for line in lines[1:lines.index(b'---', 1)] if line.strip()]
    row = _pairs((key.decode().strip(), _json(value)) for key, _, value in fields)
    _check(type(row['revision']) is int and row['revision'] > 0)
    return row


def _legacy_source(scan, row):
    # A numeric principal alone can be a visitor. The first run has the
    # original scope; later returns may be personal even for another sender.
    principal = row.get('origin', '')
    runs = row.get('run_ids', [])
    _check(isinstance(runs, list))
    rid = _run_id(runs[0]) if runs else ''
    if principal in ('praxis:self', 'work_engine'):
        return True, '', rid, True
    if rid:
        try:
            manifest, _ = _manifest(scan, _RUNS / (rid[4:8] + '-' + rid[8:10]) / rid)
            ctx = manifest['context']
            if ctx['scope'] == 'owner' and ctx['principal_id'] == principal:
                return True, _chat(ctx.get('origin_chat_id')), rid, False
        except _BAD:
            scan.issues['origin'] += 1
    return False, '', '', False


def _desires(scan):
    # Operational cards keep a copy of the goal, not the current next move.
    raw, _ = scan.read(Path('memory/desires/events.jsonl'), 16 * 1024 * 1024)
    latest = {}
    for line in raw.split(b'\n'):
        if line.strip():
            event = _json(line)
            _check(event['schema'] == 'praxis.desire.event.v1')
            state = event['state']
            latest[event['desire_id']] = (state['statement'], state.get('next_move', ''))
    return latest


def _local_note(value, room):
    suffix = '' if room == rooms.ROOM_DEFAULT else '__to__' + room
    return isinstance(value, str) and re.fullmatch(r'note:[0-9]{8}T[0-9]{12}Z' + suffix, value)


def _window_source(src):
    room = src['chat_id']
    _check(src['scope'] == 'owner' and src['kind'] == 'chat_turn' and src['principal_id'] == 'unknown'
           and _run_id(src['run_id']) and src['message_ids'] == [] and rooms.is_room(room)
           and _chat(room) == room and _local_note(src['ingress_id'], room))
    return room


def _case_room(scan, row, key):
    case = row['continuity']
    src = case['source']
    room = _window_source(src)
    _check(_CASE.fullmatch(key) and row['schema'] == 'praxis.work.card.v1' and row['id'] == key
           and row['kind'] == 'continuity' and case.get('personal', False) is False
           and isinstance(case['slot'], str)
           and _local_note(case['cursor'], room) and case['cursor'] >= src['ingress_id'])
    # Same canonical bytes as work_cases._address; unlike the linked-card
    # seal, slot text is ASCII-escaped. A copied stamp alone must not suffice.
    address = json.dumps([src['owner_stamp'], room, src['ingress_id'], case['slot']], separators=(',', ':'))
    _check(key == 'case-' + hashlib.sha256(address.encode()).hexdigest()[:32])
    scan.require_owner(src['owner_stamp'])
    return room


def _case(scan, row, key):
    """Project only the owner's next decision. No report draft, event, run or technical blocker."""
    room = _case_room(scan, row, key)
    case, status = row['continuity'], row['status']
    goal, move = row['goal'], case['next_move']
    _check(all(isinstance(x, str) and x.strip() and x.encode() for x in (goal, move)))
    mode, rule = case['wait_for'], case.get('time_rule', '')
    is_input = mode in ('message', 'document')
    _check((is_input or mode in ('ready', 'manual', 'time', 'forge', 'all'))
           and (rule == '' or (is_input and rule in ('both', 'either')))
           and (status != 'waiting' or mode != 'ready'))
    when = ''
    if rule or mode == 'time':
        _check(type(case['when']) in (int, float))
        when = datetime.fromtimestamp(case['when'], timezone.utc).isoformat()
    event = case['event']
    _check(isinstance(event, dict))
    if mode in ('forge', 'all'):
        workers = case['workers'] if mode == 'all' else [case]
        _check(isinstance(workers, list) and len(workers) >= (2 if mode == 'all' else 1))
        targets = {(w['forge_task'], w['forge_agent']) for w in workers}
        _check(len(targets) == len(workers) and all(re.fullmatch('code-[a-f0-9]{8}', task)
               and re.fullmatch('agent-[a-f0-9]{8}', agent) for task, agent in targets))
        receipts = (event['receipts'] if mode == 'all' else [event]) if event else []
        _check(isinstance(receipts, list) and len(receipts) <= len(workers))
        observed = {(r['task_id'], r['agent_id']) for r in receipts}
        _check(observed <= targets and len(observed) == len(receipts))
    elif event:
        _check(is_input and event['chat_id'] == room and _local_note(event['ingress_id'], room)
               and event['ingress_id'] > case['cursor']
               and (mode != 'document' or (isinstance(event['documents'], list) and event['documents'])))
    report, required = case['report'], case['report_required']
    _check(type(required) is bool and isinstance(report, dict))
    state = 'owed' if required else ''
    if report:
        state = report['state']
        _check(required and state in ('ready', 'queued', 'unknown', 'refused'))
    notice = 'notice_revision' in report
    _check(not notice or type(report['notice_revision']) is int)
    waiting = status == 'waiting' or notice
    help_needed = waiting and not event and (mode == 'manual' or (is_input and rule != 'either'))
    attention = help_needed or status == 'blocked' or state in ('unknown', 'refused')
    hold = {}
    if status == 'blocked':
        # Only stable dispatcher codes are observations; arbitrary prose stays private.
        reason = row.get('blocker')
        hold['hold'] = ('cancelled' if reason == 'case_run_cancelled' else
                        'uncertain' if reason in ('lost_worker', 'case_without_decision', 'superseded_return',
                                                  'case_document_changed', 'forge_conflict') else 'blocked')
    return dict(id=key, kind='case', redacted=False, goal=goal[:1000], next_move=move[:1000],
                **hold,
                **({'revision':row['revision']} if state == 'unknown' else {}),
                **({'workers':len(workers),'reserved_receipts':len(receipts)} if mode in ('forge','all') else {}),
                status=status, chat_id=room, updated_at=_stamp(row['updated_at']),
                waiting_for=[mode] if waiting and mode != 'ready' else [],
                when_at=when if waiting else '', time_rule=rule if waiting else '',
                received=bool(event), report=state, notice=notice, attention=attention,
                truncated=len(goal) > 1000 or len(move) > 1000)


def _linked_report(scan, row):
    """Check the sealed card's own promise and decision, not the runner's authority."""
    report, address = row['report'], row['address']
    promise = report['promise']
    src = promise['source']
    room = _window_source(src)
    _check(row['reporting_choice'] is True and promise['schema'] == 'helene.linked-report.v1'
           and address['scope'] == 'owner' and address['channel'] == 'window'
           and room == address['chat'] == address['delivery_chat'] and not address['messages']
           and not address['reply_to'] and src['run_id'] == row['source_run']
           and promise['call_key'] == row['history'][0]['origin']['call_key']
           and next((e['report_snapshot'] for e in reversed(row['history']) if 'report_snapshot' in e), None) == report)
    scan.require_owner(src['owner_stamp'])
    state, rev = report['delivery']['state'], report['decision_revision']
    if rev is None:
        _check(state == 'owed' and row['phase'] != 'reporting')
        return '', False
    _check(type(rev) is int and 0 < rev <= row['revision'] and state in ('ready', 'unknown', 'accepted')
           and (row['phase'] == 'reporting') == (state in ('ready', 'unknown')))
    entry = row['history'][rev - 1]
    origin = entry['origin']
    call = row['calls'][origin['call_key']]
    token = 'forge-report:' + _hash([row['root_id'], row['start_seal'], promise, rev, report['text']])
    _check(entry['revision'] == rev and entry['action'] in ('block', 'drop', 'finish')
           and entry['report_required'] is True and entry['report_snapshot']['text'] == report['text']
           and origin['tool'] == 'coding_session' and origin['call_key'] == _hash([origin['run_id'], origin['call_id']])
           and origin == call['origin'] and token == entry['report_key'] == call['receipt']['report_key'])
    return token, entry['action'] == 'block'


def check_archive(tree, key, revision, *, evidence=False):
    """Inspect one owner's uncertain report; no repairs, markers or draft text."""
    def unavailable(reason='unavailable'):
        return dict(archive='unavailable', **({'reason': reason} if evidence else {}))

    try:
        linked = _LINKED.fullmatch(key)
        _check((linked or _CASE.fullmatch(key)) and type(revision) is int and revision > 0)
        scan = _Scan(tree)
        directory = _WORK / 'linked' / linked[1] if linked else _WORK / 'tasks' / key
        path = directory / 'TASK.md'
        row = _header(scan, path)
        if linked:
            _linked_seal(row, linked[1])
            token, _ = _linked_report(scan, row)
            report = row['report']
            room = row['address']['chat']
            if row['revision'] != revision:
                return unavailable('changed')
            _check(row['phase'] == 'reporting' and report['delivery']['state'] == 'unknown'
                   and 'receipt' not in report['delivery'])
        else:
            room = _case_room(scan, row, key)
            if row['revision'] != revision:
                return unavailable('changed')
            case = row['continuity']
            report = case['report']
            _check(row['status'] == 'verifying' and row['phase'] == 'deliver'
                   and case['report_required'] is True and case['claim'] == {}
                   and report['state'] == 'unknown' and 'receipt' not in report)
            token = 'continuity-report:' + key
            if 'notice_revision' in report:
                _check(type(report['notice_revision']) is int and 0 < report['notice_revision'] <= revision)
                token += ':notice:' + str(report['notice_revision'])
                _check(token not in case.get('notices', {}))
            _check(report['delivery_key'] == token)
        _check(isinstance(report['text'], str) and report['text'].strip() and '\0' not in report['text']
               and len(report['text'].encode('utf-16-le')) <= 7600)
        archive = Path('memory/groups') / (room + '.jsonl')
        data, stamp = scan.read(archive, 32 * 1024 * 1024)
        result, entry = rooms.inspect_report(BytesIO(data), room, token, report['text'])
        if _header(scan, path) != row or scan.path(archive)[1] != stamp:
            return unavailable('changed')
        scan.require_owner(scan.owner, fresh=True)
        if evidence and result == 'match':
            return dict(archive=result, message_id=entry['message_id'], timestamp=entry['timestamp'])
        return {'archive': result}
    except _ProfileError:
        return unavailable('profile')
    except _BAD:
        return unavailable()


def _linked_seal(row, root):
    clean = dict(row)
    seal = clean.pop('state_sha256')
    _check(row['schema'] == 'praxis.work.linked.pilot.v2' and row['root_id'] == root
           and row['id'] == 'linked-' + root and row['revision'] == len(row['history'])
           and _hash(clean) == seal)


def _linked_report_held(scan, row):
    # linked_delivery requires both runs to finish successfully. A ready
    # draft survives either failure; do not turn it into a delivery attempt.
    source = row['source_run']
    author = row['history'][row['report']['decision_revision'] - 1]['origin']['run_id']
    for rid in ((source,) if source == author else (source, author)):
        try:
            _check(_run_id(rid))
            manifest, status, *_ = _run_observation(scan, _RUNS / (rid[4:8] + '-' + rid[8:10]) / rid)
            _check(manifest['context']['scope'] == 'owner')
            if status in ('failed', 'cancelled'):
                return True
        except _BAD:
            scan.issues['origin'] += 1
    return False


def _card(scan, row, key, linked, desires):
    goal, move = row['goal'], row.get('next_move', '')
    blocker = report = root = ''
    waits = []
    personal = False
    details = {}
    if linked:
        root = key
        _linked_seal(row, root)
        kind, status = 'linked', row['phase']
        _check(status in ('active', 'ready', 'waiting', 'blocked', 'uncertain', 'deferred', 'done', 'dropped', 'reporting'))
        _check(row.get('report') or (status != 'reporting' and row.get('reporting_choice') is not True))
        if row.get('report'):
            report = row['report']['delivery']['state']
        if status in ('done', 'dropped') and report not in ('owed', 'ready', 'queued', 'unknown'):
            return None
        if row.get('report'):
            _, notice = _linked_report(scan, row)
            details['notice'] = notice
            if report == 'unknown':
                details['revision'] = row['revision']
        src = row['address']
        visible, chat, rid = src['scope'] == 'owner', _chat(src.get('chat')), _run_id(row['source_run'])
        if status == 'blocked':
            blocker = row['reason']
        for wait in row['waits'].values():
            waits.append(wait.get('wait_goal') or wait['item'])
    else:
        status = row['status']
        _check(row['schema'] == 'praxis.work.card.v1' and row['id'] == key and status in (*_TERMINAL, *_OPEN))
        if status in _TERMINAL:
            return None
        if status == 'blocked':
            blocker = row.get('blocker', '')
        if row.get('kind') == 'continuity' or _CASE.fullmatch(key):
            return _case(scan, row, key)
        else:
            kind = 'card'
            visible, chat, rid, personal = _legacy_source(scan, row)
            if visible and row.get('desire_id'):
                if not desires:
                    try:
                        desires.append(_desires(scan))
                    except _BAD:
                        desires.append({})
                if row['desire_id'] in desires[0]:
                    goal, move = desires[0][row['desire_id']]
                else:
                    scan.issues['desire'] += 1
            if status == 'waiting' and row.get('wake', {}).get('wake_on'):
                waits.append(row['wake']['wake_on'])
    _check(report in ('', 'owed', 'ready', 'queued', 'unknown', 'accepted', 'refused', 'withdrawn'))
    attention = (status in ('blocked', 'uncertain') or bool(row.get('reconciliation')) or report == 'unknown'
                 or (linked and report == 'ready' and _linked_report_held(scan, row)))
    if not visible:
        goal = move = blocker = chat = rid = root = report = ''
        waits = []
        personal = False
    _check(all(isinstance(x, str) for x in (goal, move, blocker, *waits)))
    for text in (goal, move, blocker, *waits):
        text.encode('utf-8')
    clipped = len(goal) > 1000 or len(move) > 1000 or len(blocker) > 500 or len(waits) > 8 or any(len(w) > 200 for w in waits)
    return dict(id=row['id'] if visible else 'ref-' + _hash(row['id'])[:16], kind=kind, status=status,
                goal=goal[:1000], next_move=move[:1000], blocker=blocker[:500], root_id=root,
                waiting_for=[w[:200] for w in waits[:8]], report=report, source_run=rid,
                source=_source(chat, personal), chat_id=chat, updated_at=_stamp(row.get('updated_at')),
                attention=attention, truncated=clipped, redacted=not visible, **details)


def _cards(scan):
    result, desires = [], []
    for store, pattern in [('tasks', r'[a-z0-9][a-z0-9-]{0,63}'), ('linked', r'code-[a-f0-9]{8}')]:
        for key in scan.names(_WORK / store, pattern):
            try:
                row = _header(scan, _WORK / store / key / 'TASK.md')
                card = _card(scan, row, key, store == 'linked', desires)
                if card:
                    result.append(card)
            except _ProfileError as exc:
                scan.issues[str(exc)] += 1
            except OverflowError:
                scan.issues['limit'] += 1
            except _BAD:
                scan.issues[store] += 1
    return result


def _files(scan):
    result = []
    for name in scan.names(_LEDGER, r'.+\.json'):
        try:
            raw, _ = scan.read(_LEDGER / name, 256 * 1024)
            row = _json(raw)
            key, state, item = row['queue_id'], row['state'], row['item']
            _check(row['schema'] == 'praxis.media.outbox.v1' and re.fullmatch('[a-zA-Z0-9_-]{1,128}', key)
                   and key + '.json' == name and item['queue_id'] == key)
            if state == 'pending':
                status = row.get('media_reason', '')
                if status in ('', 'cooldown'):
                    continue
                _check(status in ('unconfirmed', 'sending', 'channel_unavailable', 'authority', 'control', 'waiting_text'))
            elif state == 'delivered':
                # An old tombstone may simply mean the sender dropped the file.
                receipt = row.get('result') or {}
                mid = receipt.get('message_id')
                room = _chat(item.get('target_chat_id'))
                pattern = r'helene-[0-9a-f]{24}' if rooms.is_room(room) else r'[1-9][0-9]*'
                if (room and receipt.get('status') == state and not receipt.get('policy')
                        and re.fullmatch(pattern, str(mid or ''))):
                    continue
                status = 'unconfirmed'
            else:
                _check(state in ('failed', 'expired'))
                status = state
            visible = item.get('scope') == 'owner'
            kind = item.get('kind')
            result.append(dict(id=key if visible else 'ref-' + _hash(key)[:16], status=status,
                               updated_at=_stamp(row.get('updated_at')), redacted=not visible,
                               kind=kind if visible and kind in ('document', 'photo', 'audio') else '',
                               run_id=_run_id(item.get('run_id')) if visible else '',
                               target_chat_id=_chat(item.get('target_chat_id')) if visible else ''))
        except OverflowError:
            scan.issues['limit'] += 1
        except _BAD:
            scan.issues['ledger'] += 1
    return result


SECTIONS = {'cards': _cards, 'runs': _runs, 'files': _files}


def snapshot(tree, pages, limit):
    result = {}
    for name, (offset, previous) in pages.items():
        try:
            scan = _Scan(tree)
            if name != 'files':
                scan.path(Path('memory'), directory=True)
            rows = SECTIONS[name](scan)
            if scan.owner is not None:
                scan.require_owner(scan.owner, fresh=True)
            issues = dict(scan.issues)
        except _ProfileError:
            rows, issues = [], {'profile_unavailable': 1}
        except _BAD:
            rows, issues = [], {'unavailable': 1}
        rows.sort(key=lambda row: (not row.get('attention', True), row['updated_at'], row['id']))
        revision = _hash([name, issues, rows])
        stale = bool(previous and previous != revision) or offset > len(rows)
        if stale:
            offset = 0
        end = offset + limit
        result[name] = dict(items=rows[offset:end], total=len(rows), offset=offset,
                            next_offset=end if end < len(rows) else None, revision=revision,
                            incomplete=bool(issues), issues=issues, stale=stale)
    return result
