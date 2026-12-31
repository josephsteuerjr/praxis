"""Outstanding Telegram inputs, not a historical done-ID ledger.

A pending record precedes archive publication. Recognition is a separate
receipt. Only the core's checkpoint-before-ACK boundary retires admitted input.
There is one runner consumer and the existing transport receiver; no scheduler
or second Telegram client is introduced.
"""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
import datetime as dt
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import uuid

import owner_stop
import queue_scan

log = logging.getLogger("helene.telegram-inputs")
SCHEMA = "helene.telegram-pending.v1"
LIMIT = 32
BYTE_LIMIT = 512 * 1024
RECORD_LIMIT = 256 * 1024
ROOM = re.compile(r"-?\d+(?:__topic__\d+)?\Z")
PRINCIPAL = re.compile(r"[1-9]\d*\Z")
NIGHT_POLICY = ContextVar('telegram_night_policy', default=None)
NIGHT_NOMINEE = ContextVar('telegram_night_nominee', default=None)


def identity(record):
    key = record["room"] + ":" + record["message_id"]
    if record.get('account_qualified'):
        return key + ':' + record['row']['telegram_account']
    return key


def marker(record):
    return ("[Telegram input " + identity(record) + "; sender "
            + record["sender_id"] + "; receipt " + record["nonce"] + "]\n")


def origin_fields(item):
    """The selected durable input, never the most recent room-buffer row."""
    record=item['record']
    message_id=int(record['message_id'])
    if message_id <= 0:raise ValueError('Invalid Telegram origin message id')
    content=item['message']['content']
    prefix=marker(record)
    if not isinstance(content,str) or not content.startswith(prefix):
        raise ValueError('Selected Telegram origin does not match its input receipt')
    return {'origin_message_id':message_id,'origin_text':content[len(prefix):]}


def included(record, messages):
    prefix = marker(record)
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = (content[0].get("text", "")
                       if content and isinstance(content[0], dict)
                       and content[0].get("type") == "text" else "")
        if isinstance(content, str) and content.startswith(prefix):
            return True
    return False


def audio(record):
    row = record["row"]
    original = row.get("media_source") or {}
    return row.get("media_kind") == "audio" or any(
        kind in original for kind in ("voice", "audio"))


def source_path(tree, record):
    relative = str(record["row"].get("media_path") or "")
    if not relative:
        raise ValueError("Original Telegram audio is still downloading")
    tree = Path(tree).resolve()
    root = (tree / "memory/telegram-media").resolve()
    source = (tree / relative).resolve()
    if root not in source.parents or not source.is_file():
        raise ValueError("Original Telegram audio is unavailable")
    return source


def digest(source):
    with Path(source).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class PendingInputs:
    """An in-memory view of outstanding-only, individually atomic records.

    Loading is once per transport start. Selection is count/byte bounded.
    A rotating view prevents failed heads from starving independent later input.
    """
    def __init__(self, tree, *, rooms=None):
        self.tree = Path(tree)
        self.root = self.tree / "memory/.state/telegram-input-pending"
        self.lock = threading.RLock()
        self.items = {}
        self.rooms = rooms
        self.cursors = {}  # independent global maintenance and room selection scans
        self.last_tick = 0.0
        for path in sorted([*self.root.glob('*.json'), *(self.root / 'qualified').glob('*.json')]):
            raw = path.read_bytes()
            if len(raw) > RECORD_LIMIT:
                raise ValueError("Telegram pending record exceeds its format limit")
            value = json.loads(raw)
            self._validate(value)
            if path != self.path(identity(value)):
                raise ValueError("Telegram pending identity/path mismatch")
            self.items[identity(value)] = value

    def path(self, key):
        directory = self.root / 'qualified' if key.count(':') == 2 else self.root
        return directory / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")

    def key(self, room, message_id, account):
        # Keep the existing identity for outstanding bindings and checkpoints.
        # Only a genuinely different account reusing that address needs a
        # second path. Never overwrite the old nonce or stall the poll cursor.
        base = f'{room}:{message_id}'
        with self.lock:
            old = self.items.get(base)
            qualified = f'{base}:{account}'
            if account and (qualified in self.items or old is not None
                            and old['row'].get('telegram_account', '') != account):
                return qualified
            return base

    @staticmethod
    def _validate(value):
        if (not isinstance(value, dict) or value.get("schema") != SCHEMA
                or not ROOM.fullmatch(str(value.get("room") or ""))
                or not PRINCIPAL.fullmatch(str(value.get("message_id") or ""))
                or not PRINCIPAL.fullmatch(str(value.get("sender_id") or ""))
                or not re.fullmatch(r"[0-9a-f]{32}", str(value.get("nonce") or ""))
                or not isinstance(value.get("row"), dict)
                or value.get('account_qualified') and not PRINCIPAL.fullmatch(
                    str(value['row'].get('telegram_account') or ''))
                or value["row"].get("outgoing")
                or str(value["row"].get("source_message_id") or "") != value["message_id"]):
            raise ValueError("Invalid Telegram pending record")

    def _save(self, value):
        self._validate(value)
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
        if len(raw) > RECORD_LIMIT:
            raise ValueError("Telegram pending record exceeds its format limit")
        target = self.path(identity(value))
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("wb") as sink:
                sink.write(raw)
                sink.flush()
                os.fsync(sink.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        self.items[identity(value)] = deepcopy(value)

    def get(self, key):
        with self.lock:
            value = self.items.get(key)
            return deepcopy(value) if value is not None else None

    def capture(self, row, *, room, sender_id, owner_id, is_dm, title, input_text,
                telegram_group=False):
        """Called under Rooms' source-ID decision, BEFORE its archive write."""
        with owner_stop.LOCK:
            if owner_stop.paused():
                return None
            value = {
                "schema": SCHEMA, "room": str(room),
                "message_id": str(row.get("source_message_id") or ""),
                "sender_id": str(sender_id), "owner_id": str(owner_id),
                "is_dm": bool(is_dm), "title": str(title),
                "telegram_group": bool(telegram_group),
                "input_text": str(input_text), "row": deepcopy(row),
                "nonce": uuid.uuid4().hex, "created_at": time.time(),
                "published": False, "run_id": "", "run_path": "",
                "speech_sha256": "",
            }
            with self.lock:
                account = row.get('telegram_account', '')
                if self.key(room, value['message_id'], account) != identity(value):
                    value['account_qualified'] = True
                old = self.items.get(identity(value))
                if old is None:
                    self._save(value)
                elif old['row'].get('telegram_account', '') != row.get('telegram_account', ''):
                    # The pending path predates account binding. Never mark the
                    # other account's source published or borrow its nonce.
                    raise ValueError('telegram_pending_account_conflict')
                else:
                    value = deepcopy(old)
            key, nonce = identity(value), value["nonce"]
            return lambda: self.published(key, nonce)

    def published(self, key, nonce):
        with self.lock:
            value = self.items.get(key)
            if value is None or value["nonce"] != nonce:
                return
            value = deepcopy(value)
            value["published"] = True
            self._save(value)

    def media_update(self, room, message_id, expected, payload, *, account=''):
        """Pending source first, archive second; stale edits cannot swap originals."""
        with self.lock:
            key = self.key(room, message_id, account)
            old = self.items.get(key)
            if (old is None or old['row'].get('telegram_account', '') != account
                    or old["row"].get("media_source") != expected):
                return None
            value = deepcopy(old)
            value["row"].pop("media_error", None)
            value["row"].update(payload)
            value["published"] = False
            self._save(value)
            nonce = value["nonce"]
        return lambda: self.published(key, nonce)

    def _retire_frozen(self,value):
        if value.get("run_id"):
            return False
        if self.rooms is not None and value['row'].get('telegram_account', '') != self.rooms.account:
            return False  # A different profile is not evidence this input was revoked.
        from deskd import freeze
        if not freeze.blocked(self.tree, value["room"], when=value["created_at"],
                              account=value["row"].get("telegram_account")):
            return False
        with self.lock:
            key = identity(value)
            live = self.items.get(key)
            if live and not live.get("run_id") and live["nonce"] == value["nonce"]:
                self.path(key).unlink(missing_ok=True)
                self.items.pop(key,None)
        return True

    def recover_archive(self, rooms):
        """Finish capture->archive publication before accepting new ingress."""
        with self.lock:
            self.rooms = rooms
            values = deepcopy(list(self.items.values()))
        for value in values:
            # Before getMe the receiver has no account. A captured message
            # must not be replayed as unscoped legacy Life (or into a new
            # account with a coincidentally equal peer and message id).
            if (value["published"] or value['row'].get('telegram_account', '') != rooms.account
                    or (rooms.account and value['owner_id'] != str(rooms.owner_id))
                    or self._retire_frozen(value)):
                continue
            row = value["row"]
            rooms.describe(value["room"], title=value["title"], is_dm=value["is_dm"],
                           sender=(str(row.get("sender_name") or "?"), value["sender_id"]))
            timestamp = dt.datetime.fromisoformat(
                str(row["timestamp"]).replace("Z", "+00:00")).timestamp()
            # The canonical saved row also preserves reply/media metadata.
            rooms.record(
                value["room"], str(row.get("text") or ""), outgoing=False,
                sender=str(row.get("sender_name") or "?"),
                sender_id=value["sender_id"], source_id=value["message_id"],
                source=str(row.get("source") or "botapi"), ts=timestamp,
                media=deepcopy(row))
            self.published(identity(value), value["nonce"])

    def batch(self, *, room=None, principal=None, run_id=None, rotate=False):
        def order(value):
            return value['created_at'], identity(value)

        def weight(value):
            return len(json.dumps(value, ensure_ascii=False).encode('utf-8'))

        with self.lock:
            values = sorted(self.items.values(), key=order)
            # A different profile is not a room freeze. Keep its outstanding
            # records untouched until that profile's own recovery can run.
            if self.rooms is not None:
                values = [v for v in values if v['row'].get('telegram_account', '') == self.rooms.account]
            if room is not None:
                values = [v for v in values if v["room"] == str(room)]
            if principal is not None:
                values = [v for v in values if v["sender_id"] == str(principal)]
            if run_id is not None:
                values = [v for v in values if v["run_id"] in ("", str(run_id))]
                values.sort(key=lambda v: (v["run_id"] != str(run_id),
                                           v["created_at"], identity(v)))
            elif rotate:
                if room is None and self.cursors:
                    # ACKs also happen outside select(), e.g. on run recovery.
                    live = {v['room'] for v in values}
                    self.cursors = {k: v for k, v in self.cursors.items()
                                    if k[0] is None or k[0] in live}
                scope = (room, principal)
                batch, cursor = queue_scan.page(values, self.cursors.pop(scope, None), LIMIT,
                    key=order, byte_limit=BYTE_LIMIT, weight=weight)
                if cursor is not None:
                    self.cursors[scope] = cursor
                return [deepcopy(v) for v in batch if not self._retire_frozen(v)]
            result, size = [], 0
            for value in values:
                if self._retire_frozen(value): continue
                count = weight(value)
                if result and size + count > BYTE_LIMIT:
                    break
                result.append(deepcopy(value))
                size += count
                if len(result) == LIMIT:
                    break
            return result

    def bind(self, prepared, current, *, late=False, owner_direct=False):
        old = prepared["record"]
        if self._retire_frozen(old) or not self.current_input(old):
            raise ValueError("Frozen or superseded before binding")
        with self.lock:
            value = self.items.get(identity(old))
            if value is None or value["nonce"] != old["nonce"]:
                raise ValueError("Telegram input changed before binding")
            if value["run_id"] not in ("", current.run_id):
                raise ValueError("Telegram input belongs to another run")
            if owner_direct:
                if (not value["is_dm"] or value["room"] != value["owner_id"]
                        or value["sender_id"] != value["owner_id"]):
                    raise ValueError("Owner-directed Telegram input is not the owner's DM")
            elif (str(current.delivery_chat_id) != value["room"]
                    or str(current.origin_chat_id) != value["room"]
                    or (not late and str(current.principal_id) != value["sender_id"])):
                raise ValueError("Telegram run changed room or principal")
            month = dt.datetime.fromisoformat(
                str(current.created_at).replace("Z", "+00:00")).strftime("%Y-%m")
            value = deepcopy(value)
            value.update(run_id=current.run_id, bound_principal_id=str(current.principal_id), late=bool(late),
                         owner_direct=bool(owner_direct),
                         run_path=month + "/" + current.run_id,
                         speech_sha256=prepared.get("speech_sha256") or "")
            self._save(value)
            return value

    def unbind(self, key, run_id):
        with self.lock:
            old = self.items.get(key)
            if old is None or old["run_id"] != run_id:
                return
            value = deepcopy(old)
            value.update(run_id="", run_path="", speech_sha256="")
            self._save(value)

    def ack(self, key, nonce, run_id):
        with self.lock:
            value = self.items.get(key)
            if value is None:
                return
            if value["nonce"] != nonce or value["run_id"] != run_id:
                raise ValueError("Telegram ACK differs from the exact input binding")
            self.path(key).unlink(missing_ok=True)
            self.items.pop(key, None)

    def current_input(self, value):
        """Revision identity is independent of group-folding eligibility.

        Edits don't create wakes. A completed revision replaces the original
        in room history; a pending one holds admission until recovery finishes.
        Already bound messages remain the run checkpoint's responsibility.
        """
        from deskd import telegram_revisions
        state = telegram_revisions.status(self.tree, value['row'].get('telegram_account', ''),
                                          value['room'], value['message_id'])
        if state is None or state == (0, 0):
            return True
        if not state[1] and not value.get('run_id'):
            with self.lock:
                key = identity(value)
                live = self.items.get(key)
                if live and not live.get('run_id') and live['nonce'] == value['nonce']:
                    self.path(key).unlink(missing_ok=True)
                    self.items.pop(key, None)
        return False

    def discard_unbound(self):
        """Resume explicitly retires old automatic wakes, not existing runs."""
        with self.lock:
            self.cursors.clear()
            for key, value in list(self.items.items()):
                if not value["run_id"]:
                    self.path(key).unlink(missing_ok=True)
                    self.items.pop(key, None)


def permitted(bot, record, *, reconcile_only=False):
    # Changing the local Telegram owner must not inherit an old owner's inputs.
    account = record['row'].get('telegram_account', '')
    if account != getattr(getattr(bot, 'rooms', None), 'account', ''):
        return False
    # The room queue is a hint; the saved sender and audience decide whether
    # this exact input may use a borrowed night turn, including late inputs.
    policy = NIGHT_POLICY.get()
    if policy in ('owner', 'dm') and not record['is_dm']:
        return False
    if policy == 'owner' and not (record['room'] == record['sender_id'] == record['owner_id']):
        return False
    if not reconcile_only and not bot.inputs.current_input(record):
        return False
    return (str(bot.owner_id) == record["owner_id"]
            and bot.is_allowed(record["sender_id"]))


def prepare(runner, record, *, bound=False):
    body = str(record["input_text"])
    speech_sha = ""
    if audio(record):
        source = source_path(runner._tree, record)
        if not bound:
            from localharness.speech_input import TELEGRAM_DM
            dm = (record["is_dm"] and record["room"] == record["owner_id"]
                  and record["sender_id"] == record["owner_id"]
                  and "voice" in (record["row"].get("media_source") or {}))
            token = TELEGRAM_DM.set(bool(dm))
            try:
                runner._transcribe_path(source)
            finally:
                TELEGRAM_DM.reset(token)
        receipt = runner.voice_admission.state(source)
        speech_sha = digest(source)
        notice = receipt.get("notice") if receipt.get("status") == "error" else None
        if ((not notice and (receipt.get("status") != "ready" or not str(receipt.get("transcript") or "").strip()))
                or receipt.get("sha256") != speech_sha
                or (bound and speech_sha != record.get("speech_sha256"))):
            raise runner.voice_admission.VoicePending(
                "Bound original has no matching recognized-speech receipt")
        body = (body + "\n" + (notice or "[Транскрипт голосового]: " + str(receipt["transcript"]))).strip()
    if not body.strip():
        raise ValueError("Telegram input has no admissible words")
    return {
        "record": record, "speech_sha256": speech_sha,
        "message": {"role": "user", "content": marker(record) + body},
    }


def select(runner, room):
    """Choose ready IDs, not whichever sender/row most recently changed RAM."""
    owner_stop.require_admission()
    ready, principal = [], None
    store = runner._bot.inputs
    if NIGHT_POLICY.get() == 'ask':
        # Only the exact nominated original can start this turn. Normal late
        # inputs still use collect() and its durable checkpoint/ACK boundary.
        nominee = NIGHT_NOMINEE.get()
        if (not nominee or nominee['room'] != room or store.get(identity(nominee)) != nominee
                or store._retire_frozen(nominee)):
            return []
        records = (nominee,)
    else:
        records = store.batch(room=room, rotate=True)
    for record in records:
        if record["run_id"] or not record["published"] or not permitted(runner._bot, record):
            continue
        if principal is not None and record["sender_id"] != principal:
            continue
        try:
            item = prepare(runner, record)
        except (runner.voice_admission.VoicePending, OSError, ValueError):
            continue
        principal = record["sender_id"]
        ready.append(item)
    return ready


@contextmanager
def activation(runner, batch):
    if runner._continuity is None:
        raise RuntimeError("Telegram source admission requires durable continuity")
    def before(current):
        if current.kind != "chat_turn":
            raise ValueError("Telegram activation attempted a different run kind")
        for item in batch:
            if not permitted(runner._bot, item["record"]):
                raise ValueError("Telegram sender policy changed before activation")
            runner._bot.inputs.bind(item, current)
    records = [item['record'] for item in batch]
    source = (runner._continuity.telegram_input(*records)
              if records and records[0]['row'].get('telegram_account') else nullcontext())
    with runner._continuity.activation(before), source:
        yield


def collect(runner, current, messages, *, source_room=None, owner_direct=False, bound_only=False):
    """The existing core hook checkpoints returned additions before calling ACK."""
    if current is None or runner._bot is None:
        return [], lambda: None
    room = str(source_room if source_room is not None else current.delivery_chat_id or "")
    store = runner._bot.inputs
    if owner_stop.paused():
        return [], lambda: None
    ready, additions = [], []
    late_taken = False
    for record in store.batch(room=room, run_id=current.run_id):
        bound = record['run_id'] == current.run_id
        if not record["published"] or not permitted(runner._bot, record):
            if bound:
                from telegram_retry import DeliveryCancelled
                raise DeliveryCancelled('Bound Telegram input changed before checkpoint')
            continue
        if bound and included(record, messages):
            ready.append(record)  # Exact checkpoint replay: do not recognize again.
            continue
        if bound_only and not bound:
            continue  # finish an earlier handoff; fresh owner DMs wait for their own turn
        # Late media belongs to a normal media-aware pass, not a text marker.
        # It remains durably pending and cannot be covered by later text IDs.
        media = bool(record['row'].get('media_kind') or record['row'].get('media_source')
                     or record['row'].get('media_path'))
        if not bound and (media or late_taken):
            continue
        try:
            item = prepare(runner, record, bound=bound)
        except (runner.voice_admission.VoicePending, OSError, ValueError):
            if bound:
                # Initial selected work must not silently vanish before model input.
                raise runner.voice_admission.VoicePending(
                    "A bound Telegram original is not recoverable yet")
            continue  # Independent failed input cannot veto ready text/voice.
        if not bound:
            if record['row'].get('telegram_account'):
                # Do not strand fresh input in a run whose checkpoint has
                # already lost its source (even after the FIFO was ACKed).
                import telegram_recovery
                guard = telegram_recovery.live_guard(runner._bot, current.run_id)
                if guard is not None:
                    guard()
            with owner_stop.LOCK:
                owner_stop.require_admission()
                if not permitted(runner._bot, record):
                    continue
                record = store.bind(item, current, late=True, owner_direct=owner_direct)
                late_taken = True
        message = item["message"]
        if owner_direct:
            if __package__:
                from .owner_direct import mark
            else:
                from owner_direct import mark
            message = mark(
                message, room=room, current=current, source="telegram",
                message_id=record["message_id"])
        ready.append(record)
        additions.append(message)
        observation = getattr(getattr(runner, '_agent', None), 'addressed_replies', None)
        if observation is not None and not media:
            observation.stage([message], [record['message_id']])

    # The original batch belongs to the immutable authority snapshot. Late
    # inputs must survive ACK too: journal only their exact source, not text.
    for record in ready:
        if record.get('late') and record['row'].get('telegram_account'):
            import telegram_recovery
            telegram_recovery.record_late(runner._agent, current, record)

    def check_ready():
        if not all(permitted(runner._bot, record) for record in ready):
            from telegram_retry import DeliveryCancelled
            raise DeliveryCancelled('Telegram input changed during collection')

    check_ready()
    def acknowledge():
        check_ready()
        for record in ready:
            store.ack(identity(record), record["nonce"], current.run_id)
    return additions, acknowledge


def _checkpoint(agent, manager, current):
    """Read an exact hash-verified checkpoint of THIS run, never a history scan."""
    import run_resume
    for event in manager.iter_events(current.run_id, reverse=True, strict=True):
        if event.get("kind") == "run_checkpoint":
            value = run_resume._checkpoint_value(
                manager, current.run_id, event, max_result_bytes=64 * 1024 * 1024)
            return value["messages"]
    return []


def reconcile(runner, records):
    """Unknown ACK stays bound until exact checkpoint/core orphan evidence exists."""
    manager = runner._agent._runs()
    evidence = {}
    for record in records:
        run_id = record["run_id"]
        if not run_id or not permitted(runner._bot, record, reconcile_only=True):
            continue
        try:
            if run_id not in evidence:
                from run_manager import RunNotFound
                try:
                    current = manager.context(run_id)
                except RunNotFound:
                    # Before manager.create: only the exact intended directory
                    # can prove that creation never began. Partial/unreadable
                    # run evidence is a hold, not success or permission to replay.
                    relative = Path(record["run_path"])
                    if (len(relative.parts) != 2
                            or relative.parts[1] != run_id
                            or not re.fullmatch(r"\d{4}-\d{2}", relative.parts[0])):
                        raise ValueError("Invalid intended Telegram run path")
                    intended = manager.root / relative
                    try:
                        intended.stat()
                    except FileNotFoundError:
                        evidence[run_id] = ("absent", None, None)
                    else:
                        raise ValueError("Partial Telegram run retained for inspection")
                else:
                    channel, _snapshot = runner._agent._load_exact_run_channel(manager, current)
                    if record.get("owner_direct"):
                        if (record["room"] != str(runner._bot.owner_id)
                                or record["sender_id"] != str(runner._bot.owner_id)
                                or not record["is_dm"]):
                            raise ValueError("Owner-directed Telegram binding is not the owner's DM")
                    elif (str(current.delivery_chat_id) != record["room"]
                            or str(current.origin_chat_id) != record["room"]
                            or str(current.principal_id) != record.get('bound_principal_id', record['sender_id'])
                            or bool(channel.is_dm) != record["is_dm"]
                            or bool(channel.owner) != (
                                record.get('bound_principal_id', record['sender_id']) == str(runner._bot.owner_id))):
                        raise ValueError("Telegram pending/run authority differs")
                    evidence[run_id] = (
                        "present", current, _checkpoint(runner._agent, manager, current))
            kind, current, messages = evidence[run_id]
            if kind == "absent":
                runner._bot.inputs.unbind(identity(record), run_id)
            elif included(record, messages):
                runner._bot.inputs.ack(identity(record), record["nonce"], run_id)
            elif runner._continuity.closed_without_effects(run_id):
                runner._bot.inputs.unbind(identity(record), run_id)
            # Otherwise core resume/control owns this run. Even done/failed is
            # not proof that this exact input reached a checkpoint.
        except Exception:
            log.exception("Telegram input binding retained [%s]", identity(record))


def tick(runner):
    """Called once per outer runner tick, never recursively in pop_pending()."""
    if runner._bot is None or runner._continuity is None or owner_stop.paused():
        return
    store = runner._bot.inputs
    now = time.monotonic()
    if now - store.last_tick < 2:
        return
    store.last_tick = now
    records = store.batch(rotate=True)
    reconcile(runner, [record for record in records if record["run_id"]])
    # Re-read these exact IDs because reconciliation may have unbound/ACKed them.
    for old in records:
        record = store.get(identity(old))
        if (record is not None and not record["run_id"] and record["published"]
                and permitted(runner._bot, record)):
            runner._bot._enqueue(record["room"])
    # Failed ASR may be reconsidered at a later outer tick; voice_admission's
    # source/signature/error receipt prevents repeating failed inference.


def original_kind(tree, relative, source):
    """Authorize status/retry only for exact originals behind the existing route."""
    tree, source = Path(tree).resolve(), Path(source).resolve()
    try:
        canonical = source.relative_to(tree).as_posix()
    except ValueError:
        return ""
    if canonical != str(relative):
        return ""
    window = (tree / "memory/.control/desk_inbox/attachments").resolve()
    if window in source.parents:
        return "window"
    telegram = (tree / "memory/telegram-media").resolve()
    if telegram not in source.parents:
        return ""
    # A separate HTTP process reads current outstanding records, not the
    # receiver's RAM and not an archive-sized message history.
    store = PendingInputs(tree)
    with store.lock:
        for record in store.items.values():
            if audio(record) and record["row"].get("media_path") == canonical:
                return "telegram"
    return ""
