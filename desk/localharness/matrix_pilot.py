"""Opt-in Matrix text pilot for a single, already joined private room.

The network thread owns polling and writes. Only the edition's ordinary single
consumer may run the model, one decision per tick. This is deliberately a
separate, room-only tape: no owner frame, generic tool dispatch or fallback to
Telegram/window delivery. A claimed decision or uncertain PUT never auto-replays.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import http.client
import json
import logging
import os
from pathlib import Path
import re
import stat
import threading
import time
from urllib.parse import quote, urlencode, urlsplit

from deskd import freeze, matrix_auth, matrix_store as store

log = logging.getLogger(__name__)
_MXID = re.compile(r'@[^\s/:]+:[^\s/]+')


class RateLimited(OSError):
    """A Matrix server explicitly rejected this PUT before accepting an event."""


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Ambiguous Matrix response')
    return result


@dataclass(frozen=True)
class Config:
    server: str
    user: str
    device: str
    room: str
    senders: frozenset[str]
    token: str = field(repr=False)
    revision: tuple

    @classmethod
    def read(cls, tree, config_path):
        path = store.pilot_config(tree)
        try:
            meta = path.lstat()
        except FileNotFoundError:
            return None
        if (not stat.S_ISREG(meta.st_mode) or meta.st_size > 16384
                or (os.name == 'posix' and (meta.st_uid != os.geteuid() or meta.st_mode & 0o077))):
            raise PermissionError('Matrix configuration is not private')
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if data.get('enabled') is not True:
            return None
        profile = Path(data['profile'])
        if not profile.is_absolute() or profile.resolve() != Path(config_path).resolve():
            raise PermissionError('Matrix profile changed')
        server = matrix_auth.origin(data['homeserver'])
        parsed = urlsplit(server)
        if ('@' in server or '%' in server or not server.isprintable()
                or parsed.port == 0 or not server.isascii()):
            raise ValueError('Invalid Matrix homeserver')
        device, user, room = data['device_id'], data['user_id'], data['room_id']
        senders, token = data['allowed_senders'], data['access_token']
        if (not isinstance(senders, list) or not senders or user in senders
                or not all(_MXID.fullmatch(s) and s.isprintable() for s in [user, *senders])
                or not isinstance(device, str) or not device.strip() or not device.isprintable()
                or not re.fullmatch('[!-~]+', token) or not room.isprintable()):
            raise ValueError('Invalid Matrix account, device, token or participant list')
        store.room_key('', room)
        return cls(server, user, device, room, frozenset(senders), token,
                   (meta.st_ino, meta.st_mtime_ns, meta.st_size))


class Client:
    """Direct HTTPS only, fixed origin, no redirects, cookies, proxies or automatic retries."""
    def __init__(self, cfg, guard):
        self.cfg, self.guard = cfg, guard
        self.room_url = '/_matrix/client/v3/rooms/' + quote(cfg.room, safe='')

    def request(self, path, body=None, *, before_write=None):
        self.guard()
        host = urlsplit(self.cfg.server)
        conn = http.client.HTTPSConnection(host.hostname, host.port, timeout=12)
        try:
            headers = {'Authorization': 'Bearer ' + self.cfg.token}
            payload = None
            if body is not None:
                headers['Content-Type'] = 'application/json'
                payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
            conn.connect()
            self.guard()
            if before_write is not None:
                before_write()
            conn.request('GET' if payload is None else 'PUT', path, payload, headers)
            response = conn.getresponse()
            limited = response.status == 429 and before_write is not None
            if response.status != 200 and not limited:
                raise OSError('Matrix HTTP ' + str(response.status))
            data = response.read(8 * 1024 * 1024 + 1)
            if len(data) > 8 * 1024 * 1024 or self.cfg.token.encode() in data:
                raise ValueError('Invalid Matrix response')
            payload = json.loads(data, object_pairs_hook=_unique_fields)
            if self.cfg.token in json.dumps(payload, ensure_ascii=False):
                raise ValueError('Unexpected credential in Matrix response')
            if limited:
                wait = payload.get('retry_after_ms', 0)
                seconds = response.getheader('Retry-After', '0')
                if (payload.get('errcode') != 'M_LIMIT_EXCEEDED' or 'event_id' in payload
                        or type(wait) is not int or not 0 <= wait <= 2**53
                        or not re.fullmatch('[0-9]{1,12}', seconds)):
                    raise ValueError('Unconfirmed Matrix rejection')
                raise RateLimited(max(30, wait / 1000, int(seconds)))
            return payload
        finally:
            conn.close()

    def whoami(self):
        return self.request('/_matrix/client/v3/account/whoami')

    def state(self):
        return self.request(self.room_url + '/state')

    def sync(self, since):
        query = {'timeout': 3500 if since else 0, 'set_presence': 'offline',
                 'filter': json.dumps({'room': {'rooms': [self.cfg.room]}})}
        if since:
            query['since'] = since
        return self.request('/_matrix/client/v3/sync?' + urlencode(query))

    def backfill(self, account, room, token, limit):
        if room != self.cfg.room:
            raise PermissionError('Foreign Matrix room')
        return self.request(self.room_url + '/messages?' + urlencode(
            {'dir': 'b', 'from': token, 'limit': limit}))

    def put(self, account, path, body, *, before_write):
        if not path.startswith(self.room_url + '/send/m.room.message/helene-'):
            raise PermissionError('Foreign Matrix route')
        return self.request(path, body, before_write=before_write)


def verify_room(cfg, events):
    if not isinstance(events, list):
        raise ValueError('Missing Matrix room state')
    current = {}
    for event in events:
        kind = event['type']
        if (kind in ('m.room.encryption', 'm.room.encrypted')
                or event.get('room_id', cfg.room) != cfg.room):
            raise PermissionError('Matrix room encrypted or changed')
        if ((kind == 'm.room.member' and event.get('state_key') == cfg.user)
                or (kind in ('m.room.join_rules', 'm.room.history_visibility')
                    and event.get('state_key') == '')):
            if kind in current or not isinstance(event.get('content'), dict):
                raise ValueError('Ambiguous Matrix room state')
            current[kind] = event['content']
    if (current['m.room.member'].get('membership') != 'join'
            or current['m.room.join_rules'].get('join_rule') != 'invite'
            or ('m.room.history_visibility' in current and current['m.room.history_visibility'].get(
                'history_visibility') not in ('joined', 'invited', 'shared'))):
        raise PermissionError('Matrix room is not private or not joined')


def decide(agent, name, messages, guard):
    """No generic tool execution: validate one complete typed decision or hold."""
    import model_watch
    from core.secrets import credential_floor
    llm, language = agent.llm, agent.frame_language

    def interrupted():
        try:
            guard()
        except Exception as exc:
            return exc
        return None

    with language.pin(), llm.single_provider_attempt(), llm.bind_provider_admission(lambda *_: guard()):
        tools = [dict(name=key, description=language.text(caption), input_schema={
            'type': 'object', 'additionalProperties': False, 'required': list(props), 'properties': props})
            for key, caption, props in (('reply', 'matrix.pilot.reply', {'text': {'type': 'string'}}),
                                        ('stay_silent', 'matrix.pilot.silent', {}))]
        system = language.text('matrix.pilot.turn', name=name)
        guard()
        response = model_watch.call_with_stop(
            lambda: llm.chat('voice', system=system, messages=messages, tools=tools, allow_fallback=False),
            interrupted, on_abandon=llm.abandon_call, on_settle=llm.settle_call)
    calls = [b for b in response.blocks if b['type'] in ('tool_use', 'tool_use_fragment')]
    if (response.stop_reason != 'tool_use' or response.final_seen is False or len(calls) != 1
            or calls[0]['type'] != 'tool_use'):
        raise ValueError('No complete Matrix decision')
    call = calls[0]
    if call['name'] == 'stay_silent' and call['input'] == {}:
        return ''
    if call['name'] != 'reply' or set(call['input']) != {'text'}:
        raise ValueError('Not a Matrix text reply')
    text = call['input']['text']
    if (not isinstance(text, str) or not text.strip() or len(text.encode()) > 32768
            or credential_floor(text)):
        raise PermissionError('Matrix reply held')
    return text


class Pilot:
    def __init__(self, runner, config_path, tree, notify, cfg):
        self.runner, self.profile, self.tree, self.notify = runner, config_path, tree, notify
        self.cfg = cfg
        self.a = store.digest(cfg.server, cfg.user)
        self.k = store.room_key(self.a, cfg.room)
        self.closed = threading.Event()
        self.ready = threading.Event()
        self.client = Client(cfg, self.guard)
        self.scope = None
        self.verified = None
        self.registered = False

    def close(self):
        self.closed.set()  # Never wait for a slow network operation on Stop.

    def guard(self, scope=None):
        if self.closed.is_set() or Config.read(self.tree, self.profile) != self.cfg:
            self.close()
            raise PermissionError('Matrix settings changed')
        self.runner.owner_stop.require_admission()
        if freeze.blocked(self.tree, self.k):
            raise PermissionError('Matrix room frozen')
        if scope is not None and self._scope() != scope:
            raise PermissionError('Matrix admission changed')

    def _scope(self):
        epoch = store.digest(self.cfg.device, sorted(self.cfg.senders), self.cfg.revision,
                             freeze.generation(self.tree, self.k), self.runner.owner_stop.pause_generation(self.tree))
        return store.PilotScope(self.k, epoch, self.cfg.device, self.cfg.senders)

    def _verify(self):
        who = self.client.whoami()
        if (who.get('user_id') != self.cfg.user or who.get('device_id') != self.cfg.device
                or who.get('is_guest', False) is not False):
            raise PermissionError('Unconfirmed Matrix account or device')
        verify_room(self.cfg, self.client.state())

    def encryption(self, account, room):
        if account != self.a or room != self.cfg.room:
            raise PermissionError('Matrix route changed')
        self._verify()
        return False

    def _source(self, c, scope, e, state):
        if store.account(c, self.a)['device'] != scope.device:
            raise PermissionError('Matrix account changed')
        row = c.execute('''SELECT events.*, t.source, t.answer FROM pilot.turns t JOIN events USING(k,e)
            JOIN rooms USING(k) WHERE k=? AND e=? AND t.epoch=? AND t.state=? AND decision='new'
            AND rooms.kind='join' AND NOT locked AND rooms.a=? AND rooms.r=?
            AND NOT EXISTS(SELECT 1 FROM events x WHERE x.k=t.k AND x.target=t.e AND x.sender=events.sender
                           AND x.decision='edit')''', (scope.k, e, scope.epoch, state, self.a, self.cfg.room)).fetchone()
        if (not row or row['sender'] not in scope.senders or store.source_hash(row) != row['source']
                or len(row['body'].encode()) > 32768 or (row['thread'] and not store.event_id(row['thread']))):
            raise PermissionError('Matrix source not verified')
        return row

    def _guard_source(self, scope, e, state):
        self.guard(scope)
        if self.verified is None or time.monotonic() - self.verified > 45:
            raise PermissionError('Matrix policy no longer current')
        with store.db(self.tree, pilot=True) as c:
            self._source(c, scope, e, state)

    def _history(self, c, scope, row):
        def message(item):
            return dict(role='user',content=f"[Matrix · {item['sender']} · {item['e']}]\n{item['body']}")
        messages = [message(row)]
        chars = 0
        earlier = c.execute('''SELECT events.*, t.source, t.answer, echo.body AS utterance
            FROM pilot.turns t JOIN events USING(k,e)
            LEFT JOIN events echo ON echo.k=t.k AND echo.e=t.accepted AND echo.decision IN ('echo','sent')
                AND echo.sender=? AND NOT EXISTS(SELECT 1 FROM events x WHERE x.k=t.k AND x.target=t.accepted
                                                AND x.sender=echo.sender AND x.decision='edit')
            WHERE t.k=? AND t.epoch=? AND t.state IN ('accepted','silent') AND events.decision='new'
            AND NOT EXISTS(SELECT 1 FROM events x WHERE x.k=t.k AND x.target=t.e AND x.sender=events.sender
                           AND x.decision='edit')
            ORDER BY t.rowid DESC LIMIT 20''', (self.cfg.user,scope.k,scope.epoch))
        for item in earlier:
            if item['sender'] not in scope.senders or store.source_hash(item) != item['source']:
                continue
            reply = item['utterance'] or ''
            chars += len(item['body']) + len(reply)
            if chars > 16000:
                break
            if reply and store.digest(reply) == item['answer']:
                messages.append(dict(role='assistant', content=reply))
            messages.append(message(item))
        return list(reversed(messages))

    def _finish(self, scope, e, old, new, answer=''):
        with store.db(self.tree, write=True, pilot=True) as c:
            return c.execute('UPDATE pilot.turns SET state=?,answer=? WHERE k=? AND e=? AND epoch=? AND state=?',
                             (new,answer,scope.k,e,scope.epoch,old)).rowcount == 1

    def _claim(self, scope, state, claim):
        self.guard(scope)
        with store.db(self.tree, write=True, pilot=True) as c:
            item = c.execute('''SELECT e,state FROM pilot.turns WHERE k=? AND epoch=?
                AND state IN ('queued','thinking','prepared','sending') ORDER BY rowid LIMIT 1''',
                (scope.k,scope.epoch)).fetchone()
            if not item or item['state'] != state:
                return None
            e = item['e']
            try:
                row = self._source(c, scope, e, state)
                if state == 'prepared' and c.execute('''SELECT 1 FROM pilot.attempts
                        WHERE k=? AND e=? AND retry_at>?''',(scope.k,e,time.time())).fetchone():
                    return None
            except PermissionError:
                c.execute("UPDATE pilot.turns SET state='held',answer='' WHERE k=? AND e=?",(scope.k,e))
                return None
            tape = self._history(c, scope, row) if state == 'queued' else None
            if claim is not None:
                c.execute('UPDATE pilot.turns SET state=? WHERE k=? AND e=?', (claim,scope.k,e))
            return row,tape

    def tick(self):
        if not self.ready.is_set() or self.closed.is_set():
            return
        scope = self.scope
        try:
            if not self.runner._brain_ready() or self.verified is None:
                return
            self.ready.clear()
            claimed = self._claim(scope, 'queued', 'thinking')
            if not claimed:
                return
            row, messages = claimed
            e = row['e']
            try:
                self.runner._set_busy(True, chat_id=scope.k, source_id=e)
                check = lambda: self._guard_source(scope, e, 'thinking')
                if self.cfg.token in json.dumps(messages, ensure_ascii=False):
                    raise PermissionError('Matrix credential in input')
                answer = decide(self.runner._agent, self.runner._agent_name, messages, check)
                check()
                if self.cfg.token in answer:
                    raise PermissionError('Matrix credential in output')
                self._finish(scope, e, 'thinking', 'prepared' if answer else 'silent', answer)
            except Exception:
                self._finish(scope, e, 'thinking', 'held')
                raise
            finally:
                self.runner._set_busy(False)
        except Exception as exc:
            log.warning('Matrix decision held (%s)', type(exc).__name__)

    def _send_one(self, scope):
        # Do not consume the prepared decision during preflight or TLS connect.
        # The final guarded write-ahead marker belongs at Client.before_write.
        claimed = self._claim(scope, 'prepared', None)
        if not claimed:
            return
        row, _ = claimed
        e = row['e']
        # A rejection only permits retry once its deadline and the transition
        # back to prepared have *both* committed. Rollback leaves a send marker.
        try:
            self._deliver_or_defer(scope, row)
        except Exception as exc:
            if not self._finish(scope, e, 'sending', 'unknown'):
                # Transient preflight failures leave the exact intent in place.
                # Invalid local references or an altered ledger must not block
                # every later turn in this room indefinitely.
                if isinstance(exc, store.DeliveryConflict):
                    self._finish(scope, e, 'prepared', 'held')
            raise

    def _deliver_or_defer(self, scope, row):
        e = row['e']
        try:
            intent = store.pilot_intent(self.a, scope.k, e)
            store.deliver(self.tree, self.a, self.cfg.room, intent, intent, row['answer'],
                          reply=e, thread=row['thread'], transport=self, pilot=scope,
                          guard=lambda: self._guard_source(scope, e, 'prepared'))
        except RateLimited as exc:
            with store.db(self.tree, write=True, pilot=True) as c:
                if (not c.execute("""UPDATE pilot.turns SET state='prepared' WHERE k=? AND e=?
                        AND epoch=? AND state='sending' AND answer=?""",(scope.k,e,scope.epoch,row['answer'])).rowcount
                        or not c.execute('UPDATE pilot.attempts SET retry_at=? WHERE k=? AND e=? AND retry_at=0',
                                         (time.time()+exc.args[0],scope.k,e)).rowcount):
                    raise ValueError('Matrix rejection no longer matches the attempt')

    def put(self, account, path, body):
        e = body['m.relates_to']['m.in_reply_to']['event_id']
        scope = self.scope

        def before_write():
            self.guard(scope)
            with store.db(self.tree, write=True, pilot=True) as c:
                row = self._source(c, scope, e, 'prepared')
                if self.verified is None or time.monotonic() - self.verified > 45:
                    raise PermissionError('Matrix policy no longer current')
                store.mark_attempt(c, account, scope, row, body['body'])
            self.guard(scope)

        return self.client.put(account, path, body, before_write=before_write)

    def sync_once(self):
        try:
            self._sync_once()
        except Exception:
            self.verified = None
            raise

    def _sync_once(self):
        self.guard()
        if not self.registered:
            self._verify()
            self.guard()
            store.register(self.tree, self.cfg.server, self.cfg.user, self.cfg.device)
            with store.db(self.tree, write=True, pilot=True) as c:
                # One runner owns this tree. Crash after a claim or before the
                # receipt is a reason to inspect, not a license to pay or send twice.
                c.execute("UPDATE pilot.turns SET state='held' WHERE state='thinking'")
                c.execute("UPDATE pilot.turns SET state='unknown',answer='' WHERE state='sending'")
            self.registered = True
        scope = self._scope()
        since = store.pilot_cursor(self.tree, self.a, scope)
        raw = self.client.sync(since)
        self.guard(scope)
        self._verify()
        self.guard(scope)
        rooms = raw.get('rooms', {})
        rid = self.cfg.room
        if rid in rooms.get('leave', {}) or rid in rooms.get('invite', {}):
            raise PermissionError('Matrix membership changed')
        room = rooms.get('join', {}).get(rid, {})
        if room.get('timeline', {}).get('limited') and since and raw['next_batch'] == since:
            raise ValueError('Matrix gap did not advance')
        payload = {'next_batch': raw['next_batch'], 'rooms': {'join': {rid: room}}}
        store.sync_page(self.tree, self.a, since, payload, pilot=scope,
                        guard=lambda: self.guard(scope), backfill=self.client.backfill)
        self.scope, self.verified = scope, time.monotonic()
        self._send_one(scope)
        with store.db(self.tree, pilot=True) as c:
            if c.execute("SELECT 1 FROM pilot.turns WHERE k=? AND epoch=? AND state='queued' LIMIT 1",
                         (scope.k,scope.epoch)).fetchone():
                self.ready.set()
                self.notify()

    def poll(self):
        delay = 1
        while not self.closed.is_set():
            try:
                self.sync_once()
                delay = 1
                self.closed.wait(0.5)
            except Exception as exc:
                if delay == 1:
                    log.warning('Matrix polling suspended (%s)', type(exc).__name__)
                self.closed.wait(delay)
                delay = min(delay * 2, 30)


def start(runner, config_path, tree, notify):
    """Called after the runner has claimed its tree; off unless explicitly configured."""
    try:
        cfg = Config.read(tree, config_path)
        if cfg is None:
            if store.pilot_path(tree).is_file():
                with store.db(tree, write=True, pilot=True) as c:
                    c.execute('DELETE FROM pilot.session')
                    c.execute("UPDATE pilot.turns SET state='held',answer='' WHERE state IN ('queued','thinking','prepared')")
                    c.execute("UPDATE pilot.turns SET state='unknown',answer='' WHERE state='sending'")
            return None
        pilot = Pilot(runner, config_path, tree, notify, cfg)
        with store.db(tree, write=True, pilot=True) as c:
            c.execute('INSERT OR IGNORE INTO pilot.session VALUES(1,?,?,NULL,0)', (pilot.k,''))
            c.execute('UPDATE pilot.session SET verified=0')
        threading.Thread(target=pilot.poll, name='matrix-pilot', daemon=True).start()
        return pilot
    except Exception as exc:
        log.warning('Matrix unavailable (%s)', type(exc).__name__)
        return None
