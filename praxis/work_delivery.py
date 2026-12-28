"""One origin DM, one possible wire attempt per authored notice or final report.

TASK.md owns the authored draft and the wire door. The existing Telegram
outbox owns the exact intent, the attempt marker and the acceptance receipt.
Only a matching final receipt closes the case; recovering an unknown is read-only.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import logging
import re

import rooms
import run_manager
import telegram_outbox
import work_cases
import work_dispatch
import work_store
from core.secrets import credential_floor

PURPOSE = telegram_outbox.CONTINUITY_REPORT_PURPOSE
PREFIX = telegram_outbox.CONTINUITY_REPORT_PREFIX
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_LOG = logging.getLogger(__name__)


def owns(entry: dict) -> bool:
    # Either marker reserves the row for this path, even if a damaged row has
    # the other marker wrong. _match requires both before any transport.
    return entry.get("purpose") == PURPOSE or str(entry.get("key") or "").startswith(PREFIX)


def _key(work_id: str, notice_revision=None) -> str:
    if not isinstance(work_id, str) or not _ID.fullmatch(work_id):
        raise ValueError("invalid continuity work id")
    if notice_revision is not None:
        if type(notice_revision) is not int or notice_revision < 1:
            raise ValueError("invalid continuity notice revision")
        return f"{PREFIX}{work_id}:notice:{notice_revision}"
    return PREFIX + work_id


def _work_id(entry: dict) -> str:
    key = entry.get("key")
    if not isinstance(key, str) or not key.startswith(PREFIX):
        raise ValueError("invalid continuity report key")
    work_id, marker, suffix = key[len(PREFIX):].partition(":")
    _key(work_id)
    if marker and not re.fullmatch(r"notice:[1-9][0-9]*", suffix):
        raise ValueError("invalid continuity notice key")
    return work_id


def _report(row: dict, *statuses: str) -> dict:
    c = row.get("continuity") or {}
    report = c.get("report")
    if (row.get("kind") != "continuity" or row.get("status") not in statuses
            or c.get("report_required") is not True or not isinstance(report, dict)):
        raise ValueError("no authored continuity report")
    return report


def validate_text(text: str) -> None:
    if (not isinstance(text, str) or not text.strip() or "\0" in text
            or len(text.encode("utf-16-le")) > 7600):
        raise ValueError("report text must contain 1..3800 UTF-16 units and no NUL")
    if credential_floor(text):
        raise ValueError("continuity report refused by credential floor")


def _intent(row: dict) -> dict:
    report = _report(row, "verifying", "done")
    c = row["continuity"]
    source = c.get("source") or {}
    peer = source.get("chat_id")
    mids = source.get("message_ids")
    if (not isinstance(peer, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", peer)
            or int(peer) >= 1 << 63 or str(source.get("principal_id")) != peer
            or source.get("kind") != "chat_turn" or source.get("scope") not in {"owner", "family", "known"}
            or not source.get("run_id") or not isinstance(mids, list) or not mids
            or any(type(mid) is not int or mid <= 0 for mid in mids)):
        raise ValueError("report is not bound to a verified origin DM")
    text = report.get("text")
    validate_text(text)
    key = _key(row.get("id"), report.get("notice_revision"))
    return dict(key=key, kind="text", peer_id=int(peer), topic_id=None, reply_to=mids[-1],
                purpose=PURPOSE, run_id="schedule:" + key, call_id="report",
                random_id=telegram_outbox.stable_random_id(key), payload={"text": text})


def _match(row: dict, entry: dict) -> None:
    if (any(k not in entry or entry[k] != v for k, v in _intent(row).items())
            or "addressed_observed_message_id" in entry or "addressed_observed_message_ids" in entry):
        raise ValueError("continuity report outbox intent mismatch")


def _available(runner, row: dict) -> bool:
    # The report clock keeps ticking through intentional disconnects. A cached
    # peer is not evidence that the one possible send can start.
    if row.get('frozen_by_her') or not work_dispatch._open(runner) or runner._EXPECT_DISCONNECT.is_set():
        return False
    try:
        return runner.client.is_connected() is True
    except Exception as exc:
        raise ValueError('continuity transport status unavailable') from exc


class _AuthorHeld(ValueError):
    """A local control hold, not a delivery failure or an unknown send."""


def _check_author(row, runner, locks=None):
    import step_control
    # Run controls govern transmission, not the optional turn-exit protocol.
    # Switching that protocol off must not release a held draft on the next tick.
    # A return or a later DM can author the report. Neither the accepting
    # conversation nor the outbox's synthetic schedule id identifies that run.
    rid = row['continuity'].get('decided_by')
    if not isinstance(rid, str) or not rid:
        raise _AuthorHeld('missing report author; inspect work decisions')
    manager = runner.agent._runs()
    directory = manager.path(rid)
    cancel = manager.base / 'memory/.control/run-cancel' / (directory.name + '.json')
    if locks is not None:
        # Same order as linked close / owner RPC. No outbox lock, await or
        # second manager call inside: serialize only the local wire decision.
        locks.enter_context(manager._locked(directory))
        locks.enter_context(step_control.request_lock(cancel))
        manifest = manager._manifest_locked(directory)
    else:
        manifest = manager.manifest(rid)
    context = manifest.get('context')
    if not isinstance(context, dict) or context.get('run_id') != rid:
        raise _AuthorHeld('report author identity mismatch')
    status = manifest.get('status')
    if not isinstance(status, str) or status not in run_manager.RUN_STATUSES:
        raise _AuthorHeld(f'author {rid}: missing or invalid run status')
    if manifest.get('control') or status in ('paused', 'cancelled'):
        raise _AuthorHeld(f'author {rid}: {status}; inspect run control')
    try:
        cancel.lstat()  # Also hold an unreadable exact-run reset before ledger arbitration.
    except FileNotFoundError:
        return
    raise _AuthorHeld(f'author {rid}: run-cancel marker present')


def _check_destination(row: dict, intent: dict, runner) -> None:
    import agent
    peer = intent["peer_id"]
    src = row['continuity']['source']
    original = agent._runs().context(src['run_id'])
    if (original.kind != src['kind'] or original.scope != src['scope']
            or original.origin_chat_id != str(peer) or original.delivery_chat_id != str(peer)
            or original.principal_id != str(peer) or list(original.origin_message_ids) != src['message_ids']):
        raise ValueError('continuity source changed')
    if ((original.scope == 'owner' and runner._owner_dm()[0] != peer)
            or (original.scope == 'family' and not agent.social.is_family(str(peer)))
            or (original.scope == 'known' and agent.social.category(str(peer)) != 'known')):
        raise ValueError('continuity contact authority changed')
    if rooms.is_frozen(peer, strict=True):
        raise ValueError("continuity report conversation frozen")
    _check_author(row, runner)
    if not _available(runner, row):
        raise ValueError('continuity report delivery paused')


def _card(work_id: str) -> dict:
    row = work_store.card(work_id, include_body=False)
    if not row or row.get("id") != work_id or row.get("schema") != work_store.SCHEMA:
        raise ValueError("continuity card unavailable")
    return row


def _answered(row: dict) -> bool:
    c = row['continuity']
    report = c['report']
    if 'notice_revision' not in report or report.get('state') not in ('ready', 'queued'):
        return False
    try:
        return bool(work_dispatch._matches(c, c['event']))
    except (KeyError, TypeError) as exc:
        raise ValueError('invalid continuity notice input') from exc


def _archive_notice(row: dict, key: str) -> None:
    c = row['continuity']
    c.setdefault('notices', {})[key] = c['report']
    c['report'] = {}
    row.update(status='ready' if c['wait_for'] == 'ready' else 'waiting', phase='execute')


def withdraw_notice(row: dict, run_id: str, reason: str) -> None:
    """Under the card lock, revoke the sole authority to send this notice."""
    report = _report(row, 'verifying')
    if (report.get('state') not in ('ready', 'queued') or not report.get('notice_revision')
            or 'attempt_event_id' in report or 'receipt' in report):
        raise ValueError('notice is not withdrawable before wire admission')
    key = _key(row['id'], report['notice_revision'])
    if report['state'] == 'queued' and (report.get('outbox_key') != key
                                        or report.get('durable_wire') is not True):
        raise ValueError('cannot prove pre-wire notice; verify the outbox first')
    report.update(state='withdrawn', withdrawn_by=run_id, reason=reason)
    _archive_notice(row, key)


def _suppress(snapshot: dict, outbox) -> None:
    """The recorded input beat wire admission, even if resolution had started."""
    def suppress(row):
        report = _report(row, 'verifying')
        if (row != snapshot or report.get('notice_revision') is None or 'attempt_event_id' in report
                or 'receipt' in report or not _answered(row)):
            raise ValueError('continuity notice changed before suppression')
        key = _key(row['id'], report['notice_revision'])
        reason = 'Requested input received before wire admission'
        # Same card -> outbox lock order as claim_transport. Even a ready card
        # may have a prepared intent if the process died before saving queued.
        entry = outbox.get(key, verify_file=False, confirm_intent=True)
        if report['state'] == 'queued' and (not entry or report.get('outbox_key') != key
                                            or report.get('durable_wire') is not True or entry['attempts']):
            report.update(state='unknown', reason='Cannot prove notice was not sent; no resend')
            return
        if entry is not None:
            _match(row, entry)
            if entry['attempts'] == 0 and entry['state'] in ('pending', 'in_flight'):
                attempt = entry['attempt_event_id'] if entry['state'] == 'in_flight' else ''
                entry = outbox.dead_letter(key, reason, expected_attempt=attempt)
            # Restart after retirement but before the card replacement is safe.
            if entry['state'] != 'dead_letter' or entry['last_error'] != reason or entry['attempts']:
                raise ValueError('continuity notice retirement not confirmed')
            report['outbox_key'] = key
        report.update(state='not_sent', reason=reason, input_message_id=row['continuity']['event']['message_id'])
        _archive_notice(row, key)

    work_cases.update(snapshot['id'], suppress)


def _first_attempt(row: dict, entry: dict, runner) -> dict:
    if not work_cases.enabled():
        raise ValueError("continuity disabled")
    report = _report(row, "verifying")
    if (report.get("state") != "queued" or report.get("outbox_key") != entry.get("key")
            or "attempt_event_id" in report or "receipt" in report
            or entry.get("state") not in {"pending", "in_flight"} or entry.get("attempts") != 0):
        raise ValueError("continuity report already consumed or not queued")
    if _answered(row):  # Also checked under the same card lock as observe at wire admission.
        raise ValueError('continuity notice already answered')
    _match(row, entry)
    _check_destination(row, entry, runner)
    return report


def require_prepared(entry: dict, runner) -> bool:
    """Fresh read-only authority check used at the runner's existing doors."""
    _first_attempt(_card(_work_id(entry)), entry, runner)
    return True


def claim_transport(entry: dict, runner, *, outbox) -> None:
    """Resolve cancellation vs. one wire admission under the card lock."""
    attempt = entry.get("attempt_event_id")
    if entry.get("state") != "in_flight" or not isinstance(attempt, str) or not attempt:
        raise ValueError("continuity report has no owned outbox attempt")

    staged = previous = None

    def claim(row):
        nonlocal staged, previous
        report = _first_attempt(row, entry, runner)
        # A concurrent opener may have released this marker after the runner's
        # last read. Claim and startup release both lock card -> outbox.
        if outbox.get(entry["key"], verify_file=False, confirm_intent=True) != entry:
            raise ValueError("continuity report attempt changed before admission")
        _check_author(row, runner, locks)
        if not _available(runner, row):  # The journal lock and fsync can block.
            raise ValueError('continuity report delivery paused')
        staged, previous = row, report.copy()
        report.update(state="unknown", attempt_event_id=attempt,
                      reason="Telegram has not confirmed the admitted attempt")

    work_id = _work_id(entry)
    try:
        with ExitStack() as locks:
            work_cases.update(work_id, claim)
    except OSError:
        # A failed directory sync or journal append can leave our new TASK.md
        # visible. Only this live, still-pre-RPC stack knows it did not send.
        # Never infer that from a pending/requeued outbox after restart.
        if staged is not None:
            def undo(current):
                if current != staged or outbox.get(entry['key'], verify_file=False, confirm_intent=True) != entry:
                    raise ValueError('continuity report changed during failed admission')
                current['continuity']['report'] = previous

            work_cases.update(work_id, undo)
        raise  # Runner releases only this exact pre-wire marker.


def _release_interrupted(snapshot: dict, entry: dict, outbox, runner) -> dict | None:
    """Only a still-queued card can release the exact marker seen at opening."""
    work_id = _work_id(entry)
    with work_store._Lock(work_store._dir(work_id)):
        row = _card(work_id)
        if row != snapshot:
            return None
        _first_attempt(row, entry, runner)
        current, released = outbox.recover_attempt(
            entry["key"], entry["attempt_event_id"], "continuity report stopped before wire admission",
            prewire=True, startup_report=entry)
        return current if released else None


def reconcile(entry: dict, outbox) -> bool:
    """Apply an exact accepted receipt, including after process restart."""
    if not work_cases.enabled():
        return False
    work_id = _work_id(entry)
    entry = outbox.get(entry["key"], verify_file=False, confirm_intent=True) or {}
    receipt = entry.get("receipt")
    attempt = entry.get("attempt_event_id")
    if (entry.get("state") != "accepted" or not isinstance(receipt, dict)
            or not isinstance(attempt, str) or not attempt
            or receipt.get("random_id") != entry.get("random_id")
            or type(receipt.get("message_id")) is not int or receipt["message_id"] <= 0):
        raise ValueError("invalid continuity report receipt")

    def exact(row):
        report = _report(row, "verifying", "done")
        _match(row, entry)
        if (report.get("outbox_key") != entry["key"]
                or report.get("attempt_event_id") != attempt):
            raise ValueError("continuity report receipt has a different attempt")
        return report

    row = _card(work_id)
    archived = row['continuity'].get('notices', {}).get(entry['key'])
    if archived:
        # Reconcile a replay after rearming or even after final delivery. Never
        # let an earlier notice ACK enter the current report's state machine.
        prior = dict(row, status='verifying', continuity=dict(row['continuity'], report=archived))
        return exact(prior).get('receipt') == receipt and archived.get('state') == 'accepted'
    if row["status"] == "done":
        return exact(row).get("receipt") == receipt

    def accept(row):
        report = exact(row)
        if row["status"] != "verifying" or report.get("state") != 'unknown':
            raise ValueError("continuity report no longer verifying")
        report.update(state="accepted", receipt=dict(receipt), attempt_event_id=attempt)
        report.pop("reason", None)
        if 'notice_revision' in report:
            _archive_notice(row, entry['key'])
        else:
            row.update(status="done", phase="deliver")

    work_cases.update(work_id, accept)
    return True


def _prepare(snapshot: dict, outbox, runner) -> dict:
    def prepare(row):
        report = _report(row, "verifying")
        if report.get("state") != "ready" or row["revision"] != snapshot["revision"] or _answered(row):
            raise ValueError("continuity report changed before preparation")
        intent = _intent(row)
        _check_destination(row, intent, runner)
        key = intent["key"]
        outbox.prepare_text(key, text=intent["payload"]["text"], **{
            k: intent[k] for k in ("peer_id", "topic_id", "reply_to", "run_id", "call_id", "purpose")
        })
        # prepare_text can return a turn duplicate. Never adopt a different key.
        _match(row, outbox.get(key, verify_file=False, confirm_intent=True) or {})
        report.update(state="queued", outbox_key=key, durable_wire=True)

    return work_cases.update(snapshot["id"], prepare)


def _hold_unknown(snapshot: dict, reason: str) -> None:
    def hold(row):
        report = _report(row, "verifying")
        if report.get("state") != "queued" or row["revision"] != snapshot["revision"]:
            raise ValueError("continuity report changed before hold")
        report.update(state="unknown", reason=reason)

    work_cases.update(snapshot["id"], hold)


async def _one(runner, row: dict, outbox) -> None:
    report = _report(row, "verifying")
    if _answered(row):
        await asyncio.to_thread(_suppress, row, outbox)
        return
    if report.get("state") == "ready":
        if not _available(runner, row):
            return
        row = await asyncio.to_thread(_prepare, row, outbox, runner)
        report = _report(row, "verifying")
    key = _key(row["id"], report.get('notice_revision'))
    entry = await asyncio.to_thread(outbox.get, key, verify_file=False)
    if entry is not None:
        _match(row, entry)
        if entry.get("state") == "accepted":
            await asyncio.to_thread(reconcile, entry, outbox)
            return
    if report.get("state") != "queued":
        return  # Unknown only reads the journal, even if manually requeued.
    if not _available(runner, row):
        return
    if entry is not None and entry.get("state") == "in_flight":
        if key in runner._DIRECT_OUTBOX_RECOVERY:
            return  # The live runner still owns its exact recovery decision.
        if report.get('durable_wire') is not True:
            await asyncio.to_thread(_hold_unknown, row, 'Older wire marker: verify before any further action')
            return
        entry = await asyncio.to_thread(_release_interrupted, row, entry, outbox, runner)
        if entry is None:
            return  # Live attempt, changed card or lost the exact journal race.
    if entry is not None and entry.get("state") == "pending" and entry.get("attempts") == 0:
        try:
            await asyncio.wait_for(runner._send_direct_outbox_entry(entry), 30)
        except runner.agent.DurableSideEffectPending as exc:
            # Preserve the safe local diagnosis, not arbitrary transport text.
            if isinstance(exc.__cause__, _AuthorHeld):
                _LOG.warning('continuity report is held [%s] (%s)', row['id'], exc.__cause__)
        except Exception as exc:
            _LOG.warning("continuity report send unresolved [%s] (%s)", row["id"], type(exc).__name__)
        # Network return/exception isn't delivery evidence. Read the journal.
        entry = await asyncio.to_thread(outbox.get, key, verify_file=False)
        if entry is not None:
            _match(row, entry)
            if entry.get("state") == "accepted":
                await asyncio.to_thread(reconcile, entry, outbox)
                return
        row = await asyncio.to_thread(_card, row["id"])
        if (row["status"] != "verifying" or _report(row, "verifying").get("state") != "queued"
                or _report(row, "verifying").get("outbox_key") != key):
            return
        if _answered(row):
            await asyncio.to_thread(_suppress, row, outbox)
            return
        if entry and entry.get("state") == "pending" and entry.get("attempts") == 0:
            return
    # Another tick can own the resolution, or a release can be pending.
    if entry and entry.get('state') == 'in_flight':
        return
    await asyncio.to_thread(_hold_unknown, row, "No matching confirmed Telegram receipt; no resend")


async def tick(runner) -> None:
    if not work_cases.enabled():
        return
    outbox = None
    for row in await asyncio.to_thread(work_cases.rows):
        if row.get("status") != "verifying" or not (row.get("continuity") or {}).get("report"):
            continue
        try:
            if outbox is None:
                outbox = runner._direct_outbox()
            await _one(runner, row, outbox)
        except _AuthorHeld as exc:
            _LOG.warning('continuity report is held [%s] (%s)', row['id'], exc)
        except (ValueError, OSError, run_manager.RunError, work_store.WorkConflict, telegram_outbox.TelegramOutboxError) as exc:
            _LOG.warning("continuity report is held [%s] (%s)", row.get("id"), type(exc).__name__)
