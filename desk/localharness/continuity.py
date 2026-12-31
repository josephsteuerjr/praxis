"""Подключение durable-механик ядра к одному последовательному циклу Hélène.

Политика продолжения, CAS, паузы и расписки остаются в ядре. Здесь только
локальная личность владельца, наблюдение начала и доставка в архив окна.
Недостающие крючки изолированы в install(): сохранение снимка и run,
наблюдение начала и проверка локального владельца. Telegram не подменяем.
"""
from __future__ import annotations

import functools
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import logging
from pathlib import Path
import re

import transport
import owner_stop
import boot

log = logging.getLogger("helene.continuity")


def is_case_id(agent, wid):
    # On a downgrade the old core doesn't know this reserved namespace. Never
    # resume a private return as a free task or discard its waiting material.
    if boot.local_case_protocol(agent):
        return agent.work_cases.is_case_id(wid)
    return isinstance(wid, str) and bool(re.fullmatch('case-[0-9a-f]{32}', wid))


def is_desk_id(wid):
    return isinstance(wid, str) and bool(re.fullmatch('case-desk-[0-9a-f]{32}', wid))


def inbox_target(stem):
    target = stem.partition('__to__')[2].strip()
    return transport.ROOM_DEFAULT if target in ('', transport.ROOM_LEGACY) else target


class Continuity:
    def __init__(self, agent, desks, config_path: Path, activity, media_sender=None, telegram=None):
        self.agent, self.desks = agent, desks
        self.config_path = Path(config_path)
        self.activity = activity
        # Чем доставлять спуленный файл. Передаёт раннер (`runner.deliver_one_media`):
        # тело доставки одно на живой и на возобновлённый ход. None — доставщика нет,
        # и тогда очередь честно не разбирается, а не разбирается наполовину.
        self.media_sender = media_sender
        self.telegram = telegram
        self.forge_exclusions = frozenset
        self._activation = None
        self._ingress = ContextVar('helene_case_ingress', default=None)
        self._telegram_input = ContextVar('helene_telegram_input', default=None)

    @contextmanager
    def telegram_input(self, *records):
        """A nested hand cannot narrow the selected batch to its primary ID."""
        token = self._telegram_input.set(self._telegram_input.get() or records)
        try:
            yield
        finally:
            self._telegram_input.reset(token)

    def telegram_binding(self, room, principal):
        cfg = json.loads(self.config_path.read_text(encoding='utf-8-sig'))
        tg = cfg.get('telegram') or {}
        owner = str(tg.get('owner_id') or '').strip()
        if not owner.isdecimal() or int(owner) <= 0 or str(room) != owner or str(principal) != owner:
            raise ValueError('Telegram origin is not the current owner private conversation')
        material = [self.owner_stamp(), owner] + [str(tg.get(key) or '')
                    for key in ('mode','bot_token','api_id','api_hash')]
        return {'schema':'helene.telegram-authority.v1', 'owner_id':owner,
                'stamp':hashlib.sha256(json.dumps(material).encode()).hexdigest()}

    def verify_delivery_owner(self, run_id, context):
        room = str(context.delivery_chat_id or '')
        if transport.is_room(room):
            return self.verify_local_owner(run_id, context)
        channel, snapshot = self.agent._load_exact_run_channel(self.agent._runs(), context)
        expected = self.telegram_binding(room, context.principal_id)
        if (context.origin_chat_id != room or context.scope != 'owner'
                or not channel.owner or not channel.is_dm
                or snapshot['authority'].get('helene_telegram_owner') != expected):
            raise self.agent.DurableExecutionError('Telegram owner binding is absent or changed; delivery retained')

    def verify_telegram_speaker(self, runtime) -> bool:
        """The Telegram cases the core would check against PRAXIS_OWNER_ID and known_ids.

        The edition never sets PRAXIS_OWNER_ID: its owner is telegram.owner_id in helene.json,
        and who may start a turn is the bot's own gate (allow_from, allowed_ids, admitted).
        Before 2.8.3 only the owner's private chat had an edition check here, so the owner
        writing in a group fell through to the core and was refused as "no longer the
        configured owner". Every nested h.hand from such a turn failed before it started,
        and the script saw InDoubt (the agent in AbstractDL, 15-16.11). A paused group turn of
        the owner could not resume for the same reason.

        Returns True when the edition decided; False leaves the core's own rules.
        """
        return self.verify_telegram_speaker_for(runtime.plan.context, runtime.channel)

    def verify_telegram_speaker_for(self, context, channel):
        room = str(context.delivery_chat_id or '')
        if transport.is_room(room):
            return False
        if channel.owner:
            cfg = json.loads(self.config_path.read_text(encoding='utf-8-sig'))
            owner = str((cfg.get('telegram') or {}).get('owner_id') or '').strip()
            if not owner.isdecimal() or int(owner) <= 0 or str(context.principal_id) != owner:
                raise self.agent.DurableExecutionError(
                    'Telegram turn no longer belongs to the configured owner')
            return True
        if channel.known and not channel.family:
            bot = self.telegram() if self.telegram else None
            if bot is None or not bot.is_allowed(context.principal_id):
                raise self.agent.DurableExecutionError(
                    'Telegram sender is no longer admitted by this installation')
            return True
        return False

    def owner_stamp(self) -> str:
        # Повторная проверка при resume: смена владельца не наследует доверие
        # прежнего. Это provenance локальной установки, не Telegram-id.
        return transport.rooms.owner_stamp(self.config_path)

    @contextmanager
    def owner_note(self, room, ingress_id):
        """Only the window inbox, not a wake, birth or update with owner=True."""
        token = self._ingress.set((room, ingress_id))
        try:
            yield
        finally:
            self._ingress.reset(token)

    def pending_input(self, room=None):
        """Check both sides of the atomic rename before admitting a return or report."""
        inbox = self.desks.tree / 'memory/.control/desk_inbox'
        for folder in (inbox, inbox / 'processed'):
            try:
                names = {p.name for p in folder.iterdir()}
            except FileNotFoundError:
                continue
            for name in names:
                if not name.endswith('.md') or name.startswith('.tmp-'):
                    continue
                if folder != inbox and name + '.done' in names:
                    continue
                if room is None or inbox_target(name[:-3]) == room:
                    return True
        return False

    @staticmethod
    def render_case(row):
        from localharness import case_dispatch
        return case_dispatch.render(row)

    def verify_local_owner(self, run_id: str, context, *, published=None) -> dict:
        room = str(context.delivery_chat_id or "")
        channel, snapshot = self.agent._load_exact_run_channel(
            self.agent._runs(), context, **({'published': published} if published is not None else {}))
        binding = snapshot["authority"].get("helene_local_owner") or {}
        if (not transport.is_room(room) or context.origin_chat_id != room
                or context.scope != "owner" or context.principal_id != "unknown"
                or not channel.owner or binding.get("schema") != "helene.local-authority.v1"
                or binding.get("owner_stamp") != self.owner_stamp()):
            raise self.agent.DurableExecutionError(
                "local owner binding is absent or changed; explicit adoption is required")
        return binding

    def admits_linked_source(self, run_id, context):
        """Revalidate the originating turn, even if the new worker is roomless."""
        try:
            channel, _ = self.agent._load_exact_run_channel(self.agent._runs(), context)
            if channel.owner and channel.is_dm:
                self.verify_delivery_owner(run_id, context)
            elif transport.is_room(str(context.delivery_chat_id or "")):
                return False
            elif channel.owner or (channel.known and not channel.family):
                self.verify_telegram_speaker_for(context, channel)
            return True
        except Exception:
            log.warning("Linked work retained: source authority cannot be confirmed")
            return False

    def install(self) -> None:
        agent = self.agent
        if getattr(agent, "_helene_continuity", None) is not None:
            raise RuntimeError("continuity adapter is already installed")
        original_create = agent._create_durable_run
        original_resume = agent.resume_durable_run
        original_authority = agent._AgentResumeRuntime._validate_current_authority
        original_snapshot = agent.run_snapshot.write
        manager = agent._runs()
        original_persist = manager.create

        @functools.wraps(original_snapshot)
        def snapshot(**kwargs):
            authority = kwargs["authority"]
            if transport.is_room(str(authority.get("delivery_chat_id") or "")) and authority.get("owner"):
                owner = {"schema": "helene.local-authority.v1", "owner_stamp": self.owner_stamp()}
                note = self._ingress.get()
                if (note and authority.get('kind') == 'chat_turn' and authority.get('is_dm')
                        and note[0] == authority.get('delivery_chat_id')):
                    owner['ingress_id'] = note[1]
                kwargs["authority"] = dict(authority, helene_local_owner=owner)
            elif authority.get('owner') and authority.get('is_dm'):
                kwargs['authority'] = dict(authority, helene_telegram_owner=self.telegram_binding(
                    authority.get('delivery_chat_id'), authority.get('principal_id')))
            if authority.get('kind') == 'chat_turn' and self._telegram_input.get():
                import telegram_recovery
                records = self._telegram_input.get()
                bound = dict(kwargs['authority'], helene_telegram_inputs=
                             telegram_recovery.capture_batch(self, authority, records))
                if 'helene_telegram_owner' not in bound and telegram_recovery.supports(records[0]):
                    bound['helene_telegram_source'] = telegram_recovery.capture(self, authority, records[0])
                kwargs['authority'] = bound
            return original_snapshot(**kwargs)

        @functools.wraps(original_persist)
        def persist(context, markdown):
            with owner_stop.LOCK:
                # Direct owner chat remains available during autonomy pause,
                # even when the Window inbox binds its note to this run.
                note = self._ingress.get()
                if context.kind != 'chat_turn' or (self._activation is not None and not (
                        note and note[0] == context.delivery_chat_id and transport.is_room(note[0]))):
                    owner_stop.require_admission()
                return persist_admitted(context, markdown)

        def persist_admitted(context, markdown):
            activation = self._activation
            if activation is not None and not activation["run_id"]:
                # Source stores the intended run id BEFORE the run exists.
                # A crash can be reconciled by that id without guessing from text.
                activation["before"](context)
                activation["run_id"] = context.run_id
            return original_persist(context, markdown)

        @functools.wraps(original_create)
        def create(**kwargs):
            ctx = kwargs["ctx"]
            run = original_create(**kwargs)
            activation = self._activation
            if activation is not None and activation["run_id"] == run.run_id:
                activation["after"](run)
            self.activity(run.run_id, str(ctx.chat_id or ""))
            return run

        @functools.wraps(original_resume)
        def resume(run_id):
            if run_id in self.forge_exclusions():
                return {"run_id": run_id, "status": "not_resumable", "reason": "forge_hold",
                        "lease_acquired": False, "effects_started": False}
            owner_stop.require_admission()
            context = agent._runs().context(run_id)
            if is_desk_id(getattr(context, 'work_id', '')) and (
                    getattr(agent, 'DESK_PROTOCOL', None) != 1 or not self.desk_ready()):
                return {'run_id': run_id, 'status': 'not_resumable', 'reason': 'desk_hold',
                        agent.run_resume.WAIT_NOT_DUE: True,
                        'lease_acquired': False, 'effects_started': False}
            self.activity(run_id, str(context.delivery_chat_id or ""))
            return original_resume(run_id)

        @functools.wraps(original_authority)
        def authority(runtime):
            context = runtime.plan.context
            if context.principal_id == getattr(agent, "PRAXIS_SELF_PRINCIPAL", "praxis:self"):
                # Self-owned work has no Telegram sender. Core also checks
                # linked-work evidence on this path before acquiring a lease.
                if is_desk_id(getattr(context, 'work_id', '')):
                    if getattr(agent, 'DESK_PROTOCOL', None) != 1 or not boot.local_case_protocol(agent):
                        raise agent.DurableExecutionError('desk_return_unavailable')
                    from localharness import desk_dispatch
                    desk_dispatch.verify_resume(self, context)
                elif getattr(context, 'work_alarm_id', ''):
                    self.alarm_clock.prepare_focus_resume(context)
                elif context.kind == 'task_window' and (context.goal or '').startswith('linked-window:'):
                    try:
                        self.alarm_clock.verify_linked_resume(context)
                    except (KeyError, OSError, ValueError) as exc:
                        raise agent.DurableExecutionError('linked_return_unavailable') from exc
                elif is_case_id(agent, getattr(context, 'work_id', '')):
                    if not boot.local_case_protocol(agent) or not agent.work_cases.enabled():
                        raise agent.DurableExecutionError('case_return_unavailable')
                    from localharness import case_dispatch
                    case_dispatch.verify_resume(self, context)
                return original_authority(runtime)
            if (transport.is_room(str(context.delivery_chat_id or ""))
                    and runtime.channel.owner and context.principal_id == "unknown"):
                self.verify_local_owner(runtime.plan.run_id, context)
                return
            # Live nested hands share this hook, but unlike resume have no
            # runtime.snapshot. Only a selected Telegram origin can carry it.
            saved = getattr(runtime, 'snapshot', None)
            if saved is None and self._telegram_input.get():
                _, saved = agent._load_exact_run_channel(manager, context)
            if saved and ('helene_telegram_source' in saved['authority'] or
                          'helene_telegram_inputs' in saved['authority']):
                import telegram_recovery
                telegram_recovery.verify_live(self, context, runtime.channel, saved)
                return
            if runtime.channel.owner and runtime.channel.is_dm:
                self.verify_delivery_owner(runtime.plan.run_id, context)
                return
            if self.verify_telegram_speaker(runtime):
                return
            return original_authority(runtime)

        agent._create_durable_run = create
        agent.resume_durable_run = resume
        agent._AgentResumeRuntime._validate_current_authority = authority
        agent.run_snapshot.write = snapshot
        manager.create = persist
        manager.admits_linked_source = self.admits_linked_source
        agent._helene_continuity = self

    @contextmanager
    def activation(self, before, after=lambda run: None):
        """A source-to-run handoff in the runner's single execution thread."""
        if self._activation is not None:
            raise RuntimeError("nested source activation")
        self._activation = {"before": before, "after": after, "run_id": ""}
        try:
            yield self._activation
        finally:
            self._activation = None

    def deliver_pending_text(self) -> int:
        accepted = 0
        held = self.forge_exclusions()
        for plan in self.agent.run_pending_text_deliveries(limit=20 + len(held)):
            if plan["run_id"] in held:
                continue
            room = str(plan.get("conversation_id") or "")
            if not transport.is_room(room):
                if self.telegram is not None:
                    accepted += self.deliver_telegram_plan(plan)
                continue
            run_id = plan["run_id"]
            try:
                manager = self.agent._runs()
                context = manager.context(run_id)
                self.verify_delivery_owner(run_id, context)
                if context.delivery_chat_id != room:
                    raise ValueError("delivery room differs from run authority")
                manifest = manager.manifest(run_id)
                if ((manifest.get("control") or {}).get("action") in {"pause", "cancel"}
                        or manifest.get("status") in {"done", "failed", "cancelled"}):
                    continue
                desk = self.desks.get(room)
                self.activity(run_id, room)
                for chunk in plan.get("pending_chunks") or ():
                    # Архив — расписка приёма. Краш после fsync, но до WAL ядра
                    # повторно проецирует ту же расписку, не второе сообщение.
                    control = manager.manifest(run_id).get("control") or {}
                    if control.get("action") in {"pause", "cancel"}:
                        break
                    receipt = desk.deliver_once(str(chunk["text"]),
                                                key=str(chunk["delivery_key"]))
                    self.agent.run_delivery_text_chunk_accepted(
                        run_id, index=int(chunk["index"]),
                        delivery_key=str(chunk["delivery_key"]), message_id=receipt)
                    accepted += 1
                self.agent.run_delivery_text_reconcile(run_id)
                self.agent.run_delivery_finalize_recovered(run_id)
            except Exception:
                log.exception("локальная доставка ждёт подтверждения [%s]", run_id)
        return accepted

    def prepare_telegram_text(self, run_id, room, text, *, media_queue_ids=()):
        """Write the exact plan before any network call; the normal tick can resume it."""
        from botapi import peer_thread
        peer, topic = peer_thread(str(room))
        chunks = [{'index':index,'text':part,'delivery_key':f'run:{run_id}:chunk:{index}',
                   'sha256':hashlib.sha256(part.encode()).hexdigest(),'reply_to':None}
                  for index,part in enumerate(self.agent._split_durable_telegram_text(text))]
        plan = {'schema':self.agent._TELEGRAM_TEXT_PLAN_SCHEMA, 'conversation_id':str(room),
                'peer_id':str(peer),'topic_id':topic,'chunks':chunks}
        self.agent.run_delivery_started(run_id,chat_id=room,text_chars=sum(len(c['text']) for c in chunks),
                                        media_count=len(media_queue_ids),media_queue_ids=list(media_queue_ids),
                                        text_plan=plan)
        return {**plan,'run_id':run_id,'pending_chunks':chunks}

    def deliver_telegram_text(self, run_id, room, text):
        return self.deliver_telegram_plan(self.prepare_telegram_text(run_id,room,text))

    def deliver_telegram_plan(self, plan):
        import media_delivery
        import telegram_recovery
        from telegram_receipts import BotApiDeliveryRefused, UnknownDelivery
        from telegram_retry import DeliveryCancelled
        run_id, room = plan['run_id'], str(plan.get('conversation_id') or '')
        try:
            manager = self.agent._runs()
            context = manager.context(run_id)
            if context.delivery_chat_id != room:
                raise DeliveryCancelled('Telegram delivery differs from run authority')
            def current():
                channel, snapshot = self.agent._load_exact_run_channel(manager, context)
                return telegram_recovery.verify(self, context, channel, snapshot)
            bot = current()
            evidence = self.agent._delivery_evidence(run_id)
            if (evidence['delivery_chat_id'] != room or evidence['text_plan'] is None
                    or plan.get('chunks') != evidence['text_plan']['chunks']):
                raise DeliveryCancelled('Telegram delivery plan mismatch')
            media_delivery.claim_restart(self.agent, run_id)
            for chunk in evidence['pending_text_chunks']:
                def authorize():
                    if current() is not bot:
                        raise DeliveryCancelled('Telegram transport changed')
                    telegram_recovery.require_open(self.agent, context, chunk=chunk)
                authorize()
                target = chunk.get('reply_to')
                # The durable core also uses a topic root as its default MTProto
                # reply target. Bot API carries that as message_thread_id already.
                if target == evidence['text_plan']['topic_id']:
                    target = None
                receipt = bot.deliver_text(room,str(chunk['text']),str(target or ''),
                    run_id=run_id,reply_evidence=True,delivery_key=str(chunk['delivery_key']),
                    receipt_id=True,authorize=authorize)
                if isinstance(receipt,self.agent.DirectSendRefusal):
                    raise BotApiDeliveryRefused(403)
                self.agent.run_delivery_text_chunk_accepted(run_id,index=int(chunk['index']),
                    delivery_key=str(chunk['delivery_key']),message_id=receipt)
            self.agent.run_delivery_text_reconcile(run_id)
            self.agent.run_delivery_finalize_recovered(run_id)
            return True
        except DeliveryCancelled:
            log.exception('Telegram result held by transport controls [%s]', run_id)
            return False
        except Exception as error:
            prior = self.agent._delivery_evidence(run_id)
            ids = list(prior['message_ids'])
            if isinstance(error, UnknownDelivery) and ids and prior['pending_text_chunks']:
                self._partial_notice(run_id, prior, ids)
            self.agent.run_delivery_failed(run_id,error,observed_message_ids=ids)
            log.exception('Telegram result retained for inspection/recovery [%s]',run_id)
            return False

    def _partial_notice(self, run_id, evidence, ids):
        """Show one owner-only notice per accepted prefix, no draft or recipient."""
        try:
            from localharness import product_notices
            count = len(ids)
            if (evidence['accepted_text_indices'] != list(range(count))
                    or not re.fullmatch('[1-9][0-9]*', ids[0])):
                return
            notice = product_notices.recipe('telegram_partial', run=run_id, first=ids[0],
                        count=count, total=len(evidence['text_plan']['chunks']), next=count+1)
            self.desks.default.archive(product_notices.legacy(notice), outgoing=False,
                sender='Hélène', system=True, display_notice=notice,
                source_id=f'telegram-partial:{run_id}:{count}')
        except Exception:
            log.exception('Telegram partial notice unavailable [%s]', run_id)

    def deliver_pending_media(self) -> int:
        """Reconcile closed slots too; a held file cannot starve a later run."""
        if self.media_sender is None:
            return 0
        import media_delivery
        sent = 0
        held = self.forge_exclusions()
        for plan in self.agent.run_pending_media_deliveries(limit=None):
            run_id = plan['run_id']
            if run_id in held:
                continue
            room = str(plan.get('conversation_id') or '')
            try:
                self.activity(run_id, room)
                sent += media_delivery.deliver(self, run_id, room, plan['items'],
                                               self.media_sender, log)
            except Exception:
                log.exception('Media batch retained [%s]', run_id)
        return sent

    def resume_due(self) -> list[dict]:
        self.deliver_pending_text()
        held = self.forge_exclusions()
        reports = self.agent.resume_durable_runs(limit=1, **({"exclude_run_ids": held} if held else {}))
        self.deliver_pending_text()
        # Медиа — ПОСЛЕ подъёма ходов: именно возобновлённый ход и кладёт файл в спул,
        # а до него разбирать нечего.
        self.deliver_pending_media()
        for report in reports:
            if report.get("status") not in {"noop", "not_resumable"}:
                log.info("продолжение [%s]: %s / %s / %s", report.get("run_id"),
                         report.get("plan_kind"), report.get("run_status") or report.get("status"),
                         report.get("reason", ""))
        return reports

    def closed_without_effects(self, run_id: str) -> bool:
        """Only the core may prove that a restart orphan never began work."""
        manager = self.agent._runs()
        if manager.manifest(run_id).get("status") != "cancelled":
            return False
        for row in manager.iter_events(run_id, reverse=True, strict=True):
            if row.get("kind") == "status_changed" and row.get("to_status") == "cancelled":
                return (row.get("control_action") == "cancel"
                        and row.get("requested_by") == "resume:evidence-free-orphan")
        return False
