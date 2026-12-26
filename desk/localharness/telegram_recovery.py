"""The runner may finish an admitted response, not infer a new destination.

The account, sender, chat/topic, source post and freeze revision travel in the
immutable chat-turn snapshot. No search in recent messages or topic metadata.
"""
from __future__ import annotations

import json
import re

from deskd import freeze, telegram_revisions
from telegram_retry import DeliveryCancelled


def supports(record):
    return bool(record['row'].get('telegram_account')) and (
        record['is_dm'] or record.get('telegram_group') is True)


def _current(adapter):
    bot = adapter.telegram() if adapter.telegram else None
    if bot is None or not bot.me.get('id'):
        raise DeliveryCancelled('Telegram identity unavailable')
    tg = json.loads(adapter.config_path.read_text(encoding='utf-8-sig')).get('telegram') or {}
    if bot.media_account != bot.media_identity(tg):
        raise DeliveryCancelled('Telegram account settings changed')
    return bot, tg


def _binding(adapter, bot, tg, authority):
    room = str(authority.get('delivery_chat_id') or '')
    principal = str(authority.get('principal_id') or '')
    mid = authority.get('origin_message_id')
    account = str(bot.me['id'])
    if (authority.get('kind') != 'chat_turn' or not authority.get('addressed')
            or not authority.get('known') or authority.get('family')
            or authority.get('origin_chat_id') != room
            or type(mid) is not int or mid <= 0 or authority.get('origin_message_ids') != [mid]
            or not re.fullmatch(r'[1-9][0-9]*', principal)
            or authority.get('owner') != (principal == str(bot.owner_id))
            or not bot.is_allowed(principal) or not bot.is_allowed(principal, policy=tg)
            or bot.rooms.account != account):
        raise DeliveryCancelled('Telegram source no longer admitted')
    if authority.get('is_dm'):
        if room != principal or authority.get('scope') != 'known':
            raise DeliveryCancelled('Invalid private Telegram source')
    elif (not re.fullmatch(r'-[1-9][0-9]*(?:__topic__[1-9][0-9]*)?', room)
          or authority.get('scope') != 'group'):
        raise DeliveryCancelled('Invalid group Telegram source')
    generation = freeze.generation(bot.tree, room, account)
    if not generation or freeze.blocked(bot.tree, room, account=account, generation=generation):
        raise DeliveryCancelled('Telegram source frozen or unavailable')
    revision = telegram_revisions.status(bot.tree, account, room, mid)
    if revision not in (None, (0, 0)):
        raise DeliveryCancelled('Original Telegram post was edited or removed')
    return dict(schema='helene.telegram-source.v1', account=account, profile=adapter.owner_stamp(),
                settings=bot.media_account, room=room, generation=list(generation),
                sender=principal, message=mid)


def capture(adapter, authority, record):
    bot, tg = _current(adapter)
    binding = _binding(adapter, bot, tg, authority)
    if (not record['published'] or record['run_id'] or record['row'].get('outgoing')
            or record['row'].get('telegram_account') != binding['account']
            or record['owner_id'] != str(bot.owner_id) or record['is_dm'] != authority['is_dm']
            or record['room'] != binding['room'] or record['sender_id'] != binding['sender']
            or record['message_id'] != str(binding['message'])):
        raise DeliveryCancelled('Telegram input does not match the originating account and post')
    return binding


def _source(record):
    return dict(account=record['row']['telegram_account'], room=record['room'],
                sender=record['sender_id'], message=record['message_id'],
                received=record['created_at'], owner=record['owner_id'])


def _check(bot, tg, sources):
    for source in sources:
        room, account, sender = source['room'], source['account'], source['sender']
        if (account != str(bot.me['id']) or account != bot.rooms.account
                or source['owner'] != str(bot.owner_id) or not bot.is_allowed(sender)
                or not bot.is_allowed(sender, policy=tg)
                or freeze.blocked(bot.tree, room, account=account, when=source['received'])
                or telegram_revisions.status(bot.tree, account, room, source['message']) not in (None, (0, 0))):
            raise DeliveryCancelled('Telegram input is no longer current')


def capture_batch(adapter, authority, records):
    """Revocation evidence only. Never grant a route from a secondary input."""
    bot, tg = _current(adapter)
    if (records[0]['message_id'] != str(authority.get('origin_message_id'))
            or any(not r['published'] or r['run_id'] or r['row'].get('outgoing')
                   or r['is_dm'] != authority['is_dm'] or r['room'] != authority['origin_chat_id']
                   or r['sender_id'] != authority['principal_id'] for r in records)):
        raise DeliveryCancelled('Telegram batch differs from origin')
    sources = [_source(r) for r in records]
    _check(bot, tg, sources)
    return sources


def record_late(agent, context, record):
    agent._runs().append_event_once(context.run_id, 'helene_telegram_input', record['nonce'],
                                    source=_source(record))


def _check_inputs(adapter, context, authority, bot, tg):
    sources = list(authority.get('helene_telegram_inputs', ()))
    sources.extend(row['source'] for row in adapter.agent._runs().iter_events(context.run_id, strict=True)
                   if row.get('kind') == 'helene_telegram_input')
    _check(bot, tg, sources)


def verify_live(adapter, context, channel, snapshot):
    """Keep legacy live authority separate from permission to resume delivery."""
    if 'helene_telegram_source' in snapshot['authority'] or (channel.owner and channel.is_dm):
        return verify(adapter, context, channel, snapshot)
    bot, tg = _current(adapter)
    if not adapter.verify_telegram_speaker_for(context, channel):
        raise DeliveryCancelled('Telegram speaker changed')
    _check_inputs(adapter, context, snapshot['authority'], bot, tg)
    return bot


def live_guard(bot, run_id=''):
    """Capture the calling run, not whichever turn owns the room after a retry."""
    adapter = getattr(getattr(bot, 'agent', None), '_helene_continuity', None)
    if adapter is None:
        return None
    agent = adapter.agent
    manager = agent._runs()
    context = manager.context(run_id) if run_id else agent.run_context.current_run()
    if context is None:
        return None

    def authorize():
        channel, snapshot = agent._load_exact_run_channel(manager, context)
        authority = snapshot['authority']
        if 'helene_telegram_inputs' in authority or 'helene_telegram_source' in authority:
            active = verify_live(adapter, context, channel, snapshot)
        else:
            # A late owner DM can also join a non-Telegram turn. It is a
            # revocation check, not permission to change that turn's route.
            active, tg = _current(adapter)
            _check_inputs(adapter, context, authority, active, tg)
        if active is not bot:
            raise DeliveryCancelled('Telegram transport changed')
    return authorize


def verify(adapter, context, channel, snapshot):
    bot, tg = _current(adapter)
    if channel.owner and channel.is_dm:
        adapter.verify_delivery_owner(context.run_id, context)
        if str(bot.owner_id) != str(context.principal_id):
            raise DeliveryCancelled('Telegram owner transport changed')
    else:
        authority = snapshot['authority']
        if authority.get('helene_telegram_source') != _binding(adapter, bot, tg, authority):
            raise DeliveryCancelled('Telegram source absent or changed')
    _check_inputs(adapter, context, snapshot['authority'], bot, tg)
    return bot


def require_open(agent, context, *, queue_id=None, chunk=None):
    """Like Praxis' run_telegram_delivery_may_send: never reopen closed calls."""
    rid = context.run_id
    manager = agent._runs()
    rows = list(manager.iter_events(rid, strict=True))
    parent = agent.run_resume._transport_intent(rid, context, rows)
    if not parent:
        raise DeliveryCancelled('No Telegram delivery intent')
    args = parent['args']
    if queue_id is not None:
        ids = args.get('media_queue_ids')
        if (not isinstance(ids, list) or queue_id not in ids or len(set(ids)) != len(ids)
                or len(ids) != args.get('media_count')):
            raise DeliveryCancelled('File outside delivery plan')
    if chunk is not None:
        plan = agent._normalize_delivery_text_plan(rid, args.get('text_plan'), text_chars=args['text_chars'])
        if (not plan or plan['conversation_id'] != context.delivery_chat_id
                or chunk not in plan['chunks']):
            raise DeliveryCancelled('Text outside delivery plan')
    for row in rows:
        if row.get('kind') not in agent.run_manager.TOOL_OUTCOME_KINDS:
            continue
        if queue_id and row.get('call_id') == 'delivery-media:' + queue_id:
            raise DeliveryCancelled('File delivery closed')
        if row.get('call_id') == parent['call_id'] and not (
                queue_id and row.get('kind') == 'tool_result' and row.get('name') == 'telegram-text'):
            raise DeliveryCancelled('Telegram delivery closed')
    current = manager.manifest(rid)
    if current.get('control') or current['status'] not in ('running', 'blocked'):
        raise DeliveryCancelled('Telegram delivery on hold')
