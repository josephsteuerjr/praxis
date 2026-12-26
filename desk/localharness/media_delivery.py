"""One media boundary for the live envelope and the desktop recovery tick.

The run owns the address and slots. The transport owns acceptance by key; a
started slot can only consult that key (or retry an explicit rate refusal).
Commit the run result before closing the spool, even for permanent refusals.
"""
from __future__ import annotations

import json
import re

import botapi
import telegram_recovery
import transport
from telegram_receipts import BotApiDeliveryRefused, UnknownDelivery
from telegram_retry import DeliveryCancelled


class Held(RuntimeError):
    pass


def _authorize(adapter, run_id, context, room, queue_id, *, live):
    agent = adapter.agent
    manager = agent._runs()
    manifest = manager.manifest(run_id)
    if manifest.get('control'):
        raise Held('control')
    try:
        if transport.is_room(room):
            adapter.verify_local_owner(run_id, context)
        else:
            channel, snapshot = agent._load_exact_run_channel(manager, context)
            bot = adapter.telegram() if adapter.telegram else None
            if bot is None or not bot.me.get('id'):
                raise Held('channel_unavailable')
            if not live or (channel.owner and channel.is_dm) or 'helene_telegram_source' in snapshot['authority']:
                telegram_recovery.verify(adapter, context, channel, snapshot)
            else:
                # Existing explicit window-to-chat route: no new background grant.
                cfg = json.loads(adapter.config_path.read_text(encoding='utf-8-sig'))
                if (not adapter.verify_telegram_speaker_for(context, channel)
                        or bot.media_account != bot.media_identity(cfg.get('telegram') or {})
                        or (channel.owner and str(bot.owner_id) != str(context.principal_id))):
                    raise Held('authority')
    except Held:
        raise
    except Exception as exc:
        raise Held('authority') from exc
    if not live and manifest['status'] == 'paused':
        claim_restart(agent, run_id)
    latest = manager.manifest(run_id)
    if latest.get('control') or latest['status'] not in ('running', 'blocked'):
        raise Held('control')
    if not transport.is_room(room):
        telegram_recovery.require_open(agent, context, queue_id=queue_id)


def claim_restart(agent, run_id):
    """A process recovery pause is not a request by the owner to stop."""
    manager = agent._runs()
    manifest = manager.manifest(run_id)
    if manifest['status'] != 'paused' or manifest.get('control'):
        return
    event = next((row for row in manager.iter_events(run_id, reverse=True, strict=True)
                  if row.get('kind') == 'status_changed'), {})
    if (event.get('to_status') == 'paused' and not event.get('control_action')
            and (event.get('details') or {}).get('pause_kind') == 'process_recovery'
            and all(row.get('tool') in {'telegram.deliver', 'telegram.send_media'}
                    for row in manager.outstanding_tools(run_id).values())):
        waiting = agent._delivery_evidence(run_id)['pending_media_queue_ids']
        if waiting and set(waiting).difference(item.queue_id for item in agent._media_spool().pending()
                                               if item.run_id == run_id):
            # Ordinary transport_owned resume must first restore any
            # checkpoint descriptors that never made it into the spool.
            return
        manager.claim_resume(run_id, expected_revision=manifest['revision'],
                             expected_event_seq=manifest['event_seq'],
                             actor='transport:media-reconciler')


def _id(room, value):
    pattern = r'helene-[0-9a-f]{24}' if transport.is_room(room) else r'[1-9][0-9]*'
    if not re.fullmatch(pattern, str(value or '')):
        raise UnknownDelivery('Invalid media acceptance ID')
    return str(value)


def deliver(adapter, run_id, room, items, sender, log, *, live=False, accepted=None):
    if not items:
        return 0
    agent = adapter.agent
    manager = agent._runs()
    context = manager.context(run_id)
    spool = agent._media_spool()
    evidence = agent._delivery_evidence(run_id)
    ids = evidence['media_message_ids']
    refused = evidence['refused_media_queue_ids']
    started = set(evidence['started_media_queue_ids'])
    sent = closed = 0

    def authorize():
        _authorize(adapter, run_id, context, room, key, live=live)

    for item in items:
        key = item.queue_id
        committed = key in ids or key in refused
        try:
            if (not room or str(context.delivery_chat_id) != room or evidence['delivery_chat_id'] != room
                    or str(item.target_chat_id) != room or item.run_id != run_id
                    or item.scope != context.scope or evidence['legacy_media_ambiguous']
                    or key not in evidence['expected_media_queue_ids']):
                raise Held('authority')
            # Exact run evidence repairs the interrupted second write even if
            # the run is now done or its original transport is no longer here.
            if key in ids:
                mid = _id(room, ids[key])
                closed += 1
                sent += int(live)
                spool.discard(key, receipt={'message_id': mid})
                continue
            if key in refused:
                closed += 1
                spool.fail(key, reason='refused')
                continue
            if evidence.get('pending_text_chunks'):
                if key not in started:
                    spool.note_pending(key, 'waiting_text')
                continue
            authorize()
            if not spool.ready(key):
                continue
            def before_effect():
                # Freeze and archive checks can fail before the transport
                # has claimed this operation. Do not strand it on restart.
                authorize()
                spool.validate_outbound(item, expected_chat_id=room, expected_scope=context.scope)
                agent.run_delivery_media_started(run_id, key)
                spool.note_pending(key, 'sending')
                authorize()
            try:
                result = sender(item, room, authorize=before_effect, reconcile_only=key in started)
                failure = str(result) if isinstance(result, agent.DirectSendRefusal) else None
            except (BotApiDeliveryRefused, botapi.BotApiError) as error:
                if not error.permanent:
                    raise
                failure = str(error)
            details = dict(chat_id=room, path=str(item.path), caption=item.caption)
            if failure is not None:
                agent.run_delivery_media_result(run_id, key, ok=False, permanent=True,
                                                error=failure[:200], **details)
                committed = True
                closed += 1
                spool.fail(key, reason='refused')
            else:
                mid = _id(room, result)
                agent.run_delivery_media_result(run_id, key, ok=True, message_id=mid, **details)
                committed = True
                closed += 1
                sent += 1
                spool.discard(key, receipt={'message_id': mid})
                if accepted:
                    accepted(item, mid)
        except Exception as exc:
            reason = (str(exc) if isinstance(exc, Held) else
                      'control' if isinstance(exc, DeliveryCancelled) else
                      'cooldown' if isinstance(exc, botapi.BotApiError) and exc.code == 429 else
                      'unconfirmed')
            log.exception('Media slot retained [%s/%s]: %s', run_id, key, reason)
            try:
                spool.note_pending(key, reason)
                # The WAL already protects an ambiguous prior attempt. Do not
                # grow it on every tick while waiting for the missing receipt.
                if (key not in started and not committed
                        and reason in ('unconfirmed', 'cooldown')):
                    agent.run_delivery_media_result(run_id, key, ok=False, error=type(exc).__name__,
                                                    chat_id=room, path=str(item.path), caption=item.caption)
            except Exception:
                log.exception('Could not annotate pending media [%s/%s]', run_id, key)
    if closed == len(items) and manager.manifest(run_id)['status'] not in ('done', 'failed', 'cancelled'):
        agent.run_delivery_finalize_recovered(run_id)
    return sent
