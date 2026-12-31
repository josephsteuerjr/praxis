"""Local alarm provenance and claim-to-run handoff. tasks.json remains canonical."""
from __future__ import annotations

from contextvars import ContextVar
import functools
import inspect
import logging

import transport

log = logging.getLogger("helene.alarms")


class AlarmClock:
    def __init__(self, continuity, tasks):
        self.continuity, self.tasks = continuity, tasks
        self._adding = ContextVar("helene_alarm_origin", default=None)

    def install(self):
        original_add, original_save = self.tasks.add, self.tasks._save
        self.continuity.alarm_clock = self
        self.continuity.agent._runs().focus_presented = self.focus_presented
        self._install_linked_receipt()

        @functools.wraps(original_add)
        def add(*args, **kwargs):
            channel = self.continuity.agent._TURN_CHANNEL.get()
            room = str(getattr(channel, "chat_id", "") or "")
            if not room and getattr(channel, "praxis_self", False):
                room = transport.ROOM_DEFAULT
            origin = None
            if transport.is_room(room) and (getattr(channel, "owner", False) or getattr(channel, "praxis_self", False)):
                origin = {"room": room, "owner_stamp": self.continuity.owner_stamp()}
            elif getattr(channel, 'owner', False) and getattr(channel, 'is_dm', False):
                binding = self.continuity.telegram_binding(room, getattr(channel, 'principal_id', ''))
                origin = {'room':room, 'transport':'telegram', 'binding':binding,
                          'owner_stamp':self.continuity.owner_stamp()}
            if (args[0] if args else kwargs.get('kind')) == 'linked_window' and not origin:
                raise ValueError('linked_alarm_origin_unavailable')
            token = self._adding.set((origin, {t.get("id") for t in self.tasks._load()}))
            try:
                return original_add(*args, **kwargs)
            finally:
                self._adding.reset(token)

        @functools.wraps(original_save)
        def save(items):
            adding = self._adding.get()
            if adding is not None and adding[0] is not None and items:
                # tasks.add appends its own object last, immediately before _save.
                # Other additions since our initial read must not inherit this origin.
                item = items[-1]
                if item.get('id') not in adding[1]:
                    item['helene_origin'] = dict(adding[0])
            return original_save(items)

        self.tasks.add, self.tasks._save = add, save

    def _install_linked_receipt(self):
        # Protocol 1's original agent invokes focus_presented only for named
        # work alarms. Bridge its durable completion, including after resume,
        # before a tool can schedule the next linked alarm on the same root.
        import boot
        agent = self.continuity.agent
        if 'linked_window' not in getattr(self.tasks, 'KINDS', ()) or not boot.local_case_protocol(agent):
            return
        import work_return
        if 'record_hold' in inspect.signature(work_return._allow).parameters:
            return
        manager = agent._runs()
        append = manager.append_event

        @functools.wraps(append)
        def append_event(run_id, kind, **data):
            event = append(run_id, kind, **data)
            if kind == 'model_completed':
                context = agent.run_context.current_run()
                if (context and context.run_id == run_id and context.kind == 'task_window'
                        and (context.goal or '').startswith('linked-window:')):
                    self.focus_presented(context)
            return event

        manager.append_event = append_event

    def admits_owner(self, context, channel):
        """Only the installed, snapshotted private channel may assert local ownership."""
        if (context.kind != 'chat_turn' or not channel or not channel.owner or not channel.is_dm
                or channel.chat_id != context.delivery_chat_id or context.scope != 'owner'
                or not self.continuity.agent._is_human_owner()):
            return False
        try:
            self.continuity.verify_delivery_owner(context.run_id, context)
            return True
        except (OSError, ValueError, self.continuity.agent.DurableExecutionError):
            return False

    def room(self, task):
        origin = task.get("helene_origin")
        if origin is None:
            log.warning("будильник #%s без старой привязки: прежняя комната window", task["id"])
            return transport.ROOM_DEFAULT
        room = str(origin.get("room") or "")
        if origin.get('transport') == 'telegram':
            expected = self.continuity.telegram_binding(room, (origin.get('binding') or {}).get('owner_id'))
            if origin.get('binding') != expected or origin.get('owner_stamp') != self.continuity.owner_stamp():
                raise ValueError('alarm Telegram owner binding changed')
            return room
        if not transport.is_room(room) or origin.get("owner_stamp") != self.continuity.owner_stamp():
            raise ValueError("alarm origin is invalid or its local owner changed")
        return room

    def _change_claim(self, task_id, callback):
        items = self.tasks._load()
        for item in items:
            if item.get("id") == task_id and item.get("status") == "pending" and item.get("claim"):
                callback(item)
                self.tasks._save(items)
                return True
        return False

    def reconcile_claims(self):
        manager = self.continuity.agent._runs()
        for task in self.tasks.open_claims():
            claim = task.get("claim") or {}
            if task.get('kind') == 'linked_window':
                try:
                    self._recover_linked(task, manager)
                except Exception:
                    log.exception('Linked alarm #%s retained for inspection', task.get('id'))
                continue
            if task.get('work_id'):
                try:
                    self._recover_focus(task, manager)
                except Exception:
                    log.exception('Focused alarm #%s retained for inspection', task.get('id'))
                continue
            run_id = str(claim.get("helene_run_id") or "")
            if not run_id:
                self._change_claim(task["id"], lambda item: item.pop("claim", None))
                continue
            try:
                # No manifest and no partial directory means creation never began.
                if run_id not in manager.run_ids():
                    if list(manager.root.glob("*/" + run_id)):
                        raise ValueError("incomplete durable run needs inspection; claim retained")
                    self._change_claim(task["id"], lambda item: item.pop("claim", None))
                    continue
                context = manager.context(run_id)
                self.continuity.verify_delivery_owner(run_id, context)
                if (context.delivery_chat_id != claim.get("helene_room")
                        or claim.get("helene_owner_stamp") != self.continuity.owner_stamp()):
                    raise ValueError("alarm claim differs from durable run authority")
                if self.continuity.closed_without_effects(run_id):
                    self._change_claim(task["id"], lambda item: item.pop("claim", None))
                    continue
                # Creation alone is not acceptance: a crash before the first
                # model output leaves an evidence-free orphan. Keep the claim
                # while resume/control owns the run; terminal state is a receipt.
                if manager.manifest(run_id)["status"] not in {"done", "failed", "cancelled"}:
                    continue
                self.tasks.mark_fired(task["id"])
                log.info("будильник #%s передан существующему запуску %s", task["id"], run_id)
            except Exception:
                log.exception("будильник #%s: захват сохранён для разбора", task["id"])

    def _focus_card(self, task):
        import work_store
        self.room(task)  # verify the original owner, never inject a synthetic chat message
        work_id = task['work_id']
        row = work_store.card(work_id, include_body=False)
        if row and row.get('id') == work_id and row.get('status') in work_store.TERMINAL:
            self.tasks.cancel(task['id'])
            return None
        return row if work_store.is_open_card(row, work_id) else None

    @staticmethod
    def _selected(row, pair):
        import forge
        if not isinstance(pair, list) or len(pair) != 2:
            return None
        return forge.observe_focus_child(row, *pair)

    def release_focus_waits(self):
        for task in self.tasks.list_open():
            if not task.get('after_forge') or task.get('claim') or task.get('forge_result'):
                continue
            try:
                row = self._focus_card(task)
                receipt = self._selected(row, task['after_forge']) if row else None
                if receipt:
                    self.tasks.admit_forge_result(task, receipt)
            except Exception:
                log.exception('Cannot verify selected worker for #%s', task.get('id'))

    def verify_focus_resume(self, context):
        import work_store
        rows = [t for t in self.tasks._load(strict=True) if t.get('id') == context.work_alarm_id]
        if len(rows) != 1 or context.kind != 'task_window' or context.scope != 'owner' or (
                context.principal_id != 'praxis:self' or context.origin_chat_id is not None
                or context.delivery_chat_id is not None):
            raise ValueError('Unverified focus run authority')
        task = rows[0]
        self.room(task)
        if task.get('work_id') != context.work_id or not (
                (task.get('status') == 'focus_pending' and (task.get('claim') or {}).get('run_id') == context.run_id)
                or (task.get('status') == 'done' and task.get('opened_run_id') == context.run_id)):
            raise ValueError('Focused occurrence does not own this run')
        card = work_store.card(context.work_id, include_body=False)
        if not card or card.get('id') != context.work_id or context.run_id not in card.get('run_ids', ()):
            raise ValueError('Focused run is not attached to its card')
        return task

    def prepare_focus_resume(self, context):
        """After a restart the generic resume pass precedes the alarm tick."""
        task = self.verify_focus_resume(context)
        if task.get('status') == 'done':
            return
        manager = self.continuity.agent._runs()
        if any(event.get('kind') == 'model_output' for event in manager.iter_events(context.run_id, strict=True)):
            # Retire the old claim before replaying tools from this response;
            # one of them may explicitly schedule the next turn on this card.
            self.focus_presented(context)
        elif task.get('after_forge'):
            from core import events
            row = self._focus_card(task)
            if (not events.enabled() or not row or not task.get('forge_result')
                    or self._selected(row, task['after_forge']) != task['forge_result']):
                raise ValueError('Selected result not admissible on resume')

    def focus_presented(self, context):
        if not context.work_alarm_id:
            # Linked windows use their exact reserved run id, not a work_id.
            # A matching prefix in an ordinary goal is not an alarm receipt.
            if any(t.get('kind') == 'linked_window' and t.get('status') == 'focus_pending'
                   and (t.get('claim') or {}).get('run_id') == context.run_id
                   for t in self.tasks._load(strict=True)):
                self.verify_linked_resume(context)
            return
        task = self.verify_focus_resume(context)
        if task.get('status') == 'done':
            return

        def handoff():
            if task.get('after_forge'):
                from core import events, subagents
                import forge
                import work_store
                pair = task['after_forge']
                row = work_store.card(context.work_id, include_body=False)
                if not task.get('forge_result') or self._selected(row, pair) != task['forge_result']:
                    raise ValueError('Selected result changed before handoff')
                events.mark_delivered([subagents.event_key(*pair)])
                forge.mark_seen([':'.join(pair)])

        if not self.tasks.confirm_work_run(task['id'], context.work_id, context.run_id, handoff=handoff):
            raise ValueError('Focused alarm claim changed before handoff')

    def _recover_focus(self, task, manager):
        run_id = task['claim'].get('run_id')
        if not run_id:
            # The old adapter could claim a focus row but could never bind it:
            # _change_claim only admitted pending (ordinary) rows.
            if not task['claim'].get('helene_run_id'):
                self.tasks.release_work_claim(task)
            return
        if manager.creation_absent(run_id):
            self.tasks.release_work_claim(task)
            return
        context = manager.context(run_id)
        if context.work_id != task['work_id'] or context.work_alarm_id != task['id']:
            raise ValueError('Focus claim points to a different occurrence')
        if self.continuity.closed_without_effects(run_id):
            self.tasks.release_work_claim(task)
            return
        if task['claim'].get('failed_without_output'):
            return  # explicit cancellation is available; never replay a possible model call
        self.verify_focus_resume(context)
        # A partial or paused run belongs to the ordinary resume machinery.
        # An explicit owner cancellation must not turn into another wake.
        status = manager.manifest(run_id)['status']
        journal = list(manager.iter_events(run_id, strict=True))
        kinds = {event.get('kind') for event in journal}
        if status == 'cancelled' or 'model_output' in kinds:
            self.focus_presented(context)
        elif status == 'failed' and any(event.get('kind') == 'status_changed'
                and event.get('to_status') == 'failed' for event in journal):
            # A frame failure before the first dispatch can retry under the
            # runner's ordinary tick/hour limits. Unknown or post-dispatch
            # failures stay visible and cancellable, not an automatic replay.
            safe = {'run_created', 'status_changed', 'context_snapshot_degraded',
                    'run_checkpoint', 'model_input', 'recap_written'}
            self.tasks.release_work_claim(task, failed_without_output=not kinds <= safe)

    def fire_focus(self, task, *, transport_status):
        import run_context
        from core import notices
        agent = self.continuity.agent
        kind = task.get('kind')
        if (task.get('author') != 'praxis' or task.get('recur') or task.get('after_run')
                or kind not in ('wake', 'window') or task.get('status') != 'focus_pending'):
            return False
        row = self._focus_card(task)
        if not row or any(not agent.run_is_terminal(rid) for rid in row.get('run_ids', ())):
            return False
        selected = task.get('forge_result')
        if task.get('after_forge'):
            from core import events
            if not events.enabled() or not selected or self._selected(row, task['after_forge']) != selected:
                return False
        elif selected is not None:
            return False
        run_id = run_context.new_run_id()
        if not self.tasks.claim_open(task['id'], kind, run_id=run_id, work_id=task['work_id'], forge_result=selected):
            return False

        def before(context):
            self.room(task)
            if (context.run_id != run_id or context.work_id != task['work_id']
                    or context.work_alarm_id != task['id']):
                raise ValueError('Unexpected focused activation')

        def opened(actual):
            if actual != run_id:
                raise ValueError('Different focused run opened')
            self.verify_focus_resume(agent._runs().context(actual))
            notices.bind_alarm_run(task['id'], actual)

        try:
            with self.continuity.activation(before) as activation:
                agent.task_window(task.get('goal', ''), work_id=task['work_id'], work_alarm_id=task['id'],
                                  assigned_run_id=run_id, focus_result=selected, transport=transport_status,
                                  on_run=opened)
                return activation['run_id'] == run_id
        finally:
            self.reconcile_claims()

    def _linked_context(self, task, context):
        self.room(task)
        if (context.kind != 'task_window' or context.principal_id != 'praxis:self'
                or context.scope != 'owner' or context.delivery_chat_id is not None
                or context.origin_chat_id is not None or context.goal != task['goal']
                or context.work_id or context.work_alarm_id):
            raise ValueError('Linked window authority changed')

    def _confirm_linked(self, task, rid):
        from core import notices
        if not self.tasks.confirm_work_run(task['id'], None, rid,
                handoff=lambda: notices.bind_alarm_run(task['id'], rid)):
            raise ValueError('Linked alarm claim changed')

    def _recover_linked(self, task, manager):
        """Never consume a wake on creation alone or retry a possible dispatch."""
        import work_return
        rid = task['claim']['run_id']
        if task['claim'].get('failed_without_output'):
            return
        if manager.creation_absent(rid):
            self.tasks.release_work_claim(task)
            return
        context = manager.context(rid)
        self._linked_context(task, context)
        manifest = manager.manifest(rid)
        events = work_return._complete_journal(manager, rid, manifest)
        if any(e['kind'] == 'model_output' for e in events):
            self.verify_linked_resume(context)
            return
        status = manifest['status']
        if status == 'pending' and not manifest.get('control') and all(
                e['kind'] in ('run_created', 'context_snapshot_degraded') for e in events):
            # Startup recovery only moves running manifests. An interrupted
            # pending creation has neither a checkpoint nor any runnable work.
            manifest = manager.transition(rid, 'failed', expected='pending', reason='linked_alarm_interrupted')
            status = manifest['status']
        if status == 'cancelled' and not self.continuity.closed_without_effects(rid):
            self._confirm_linked(task, rid)  # explicit Stop, never another occurrence
        elif status in ('failed', 'cancelled'):
            clean = work_return._before_response(manager, {'run_id': rid}, manifest)
            self.tasks.release_work_claim(task, failed_without_output=not clean)
        # A nonterminal run, including a recovery pause, belongs to resume.

    @staticmethod
    def _allow_linked(base, row, manager, *, record_hold=False):
        import work_return
        if 'record_hold' in inspect.signature(work_return._allow).parameters:
            return work_return._allow(base, row, manager, record_hold=record_hold)
        # A retained 3.8.1 core verifies the owner, seal and switches, but
        # considers *any* terminal source sufficient even for a promised report.
        if not work_return._allow(base, row, manager):
            return False
        if row.get('report'):
            state = manager.manifest(row['source_run'])['status'] if row['durable_source'] else 'unverified'
            if state != 'done':
                if record_hold:
                    work_return._uncertain(base, row, 'linked_source_' + state)
                return False
        return True

    def verify_linked_resume(self, context):
        """The alarm handoff and original owner must still describe this exact run."""
        import work_lifecycle as work
        import work_return
        import work_exit
        agent = self.continuity.agent
        rid = context.run_id
        manager = agent._runs()
        journal = work_return._complete_journal(manager, rid, manager.manifest(rid))
        events = [e for e in journal
                  if e.get('kind') == 'work_exit_subject' and e.get('source') == 'alarm']
        alarms = [t for t in self.tasks._load(strict=True) if t.get('kind') == 'linked_window'
                  and ((t.get('status') == 'done' and t.get('opened_run_id') == rid)
                       or (t.get('status') == 'focus_pending' and (t.get('claim') or {}).get('run_id') == rid))]
        if len(alarms) != 1 or len(events) != 1 or not work_exit.enabled():
            raise ValueError('Linked alarm handoff not confirmed')
        task, event = alarms[0], events[0]
        root = task['target']
        self._linked_context(task, context)
        row = work.read(agent.BASE, root)
        if (not task.get('helene_origin') or not row or task['linked']['seal'] != row['start_seal']
                or (task.get('claim') or {}).get('failed_without_output')
                or event['subject'] != root or event['receipt_key'] != 'exit:' + work.digest(['alarm', task['id'], root])
                or not self._allow_linked(agent.BASE, row, manager)):
            raise ValueError('Linked alarm no longer has the original source')
        if row['phase'] in work.STOPPED:
            last = work.last_decision(row) or {}
            if (not last or last.get('unverified')
                    or row['history'][last['revision'] - 1]['origin']['run_id'] != rid):
                raise ValueError('Linked work stopped outside this run')
        if task['status'] == 'focus_pending' and any(e['kind'] == 'model_output' for e in journal):
            self._confirm_linked(task, rid)

    def fire_linked(self, task, *, transport_status):
        """An alarm hands off to one private run, never to the chat inbox."""
        import run_context
        import work_exit
        import work_lifecycle as work
        agent = self.continuity.agent
        root = task.get('target')
        if (not work.enabled() or not work_exit.enabled() or task.get('kind') != 'linked_window' or task.get('recur')
                or task.get('author') != 'praxis' or task.get('work_id') or not task.get('helene_origin')
                or not isinstance(root, str) or not work.ROOT.fullmatch(root)
                or not task['goal'].startswith(f'linked-window:{root} ')):
            return False
        self.room(task)
        row = work.read(agent.BASE, root)
        if not row or row['start_seal'] != task['linked']['seal']:
            return False
        if row['phase'] in work.CLOSED:
            self.tasks.cancel(task['id'])
            return False
        if (row['phase'] in work.STOPPED or row['claim']
                or not agent.run_is_terminal(task['linked']['origin']['run_id']) or not agent.linked_report_available()):
            return False
        with work.work_store._Lock(work._location(agent.BASE, root)):
            if (work.read(agent.BASE, root) != row
                    or not self._allow_linked(agent.BASE, row, agent._runs(), record_hold=True)):
                return False
        rid = run_context.new_run_id()
        if not self.tasks.claim_open(task['id'], 'linked_window', run_id=rid, linked_alarm=task):
            return False

        def before(context):
            if context.run_id != rid or context.goal != task['goal']:
                raise ValueError('Unexpected linked window')

        def opened(actual):
            if actual != rid or work.read(agent.BASE, root) != row or not self._allow_linked(agent.BASE, row, agent._runs()):
                raise ValueError('Linked window changed before handoff')
            manager = agent._runs()
            context = manager.context(actual)
            self._linked_context(task, context)
            work_exit.bind(manager, context, task['id'], root, kind='alarm')
            self.verify_linked_resume(context)  # binding only: no durable output yet

        try:
            with self.continuity.activation(before) as activation:
                agent.task_window(task['goal'], assigned_run_id=rid, on_run=opened,
                                  mailbox_index='', transport=transport_status)
                return activation['run_id'] == rid
        finally:
            self.reconcile_claims()

    def fire(self, task, invoke):
        if task.get('work_id') or task.get('kind') == 'linked_window':
            raise ValueError('Focused alarm cannot open a chat turn')
        room = self.room(task)
        if not self.tasks.claim_open(task["id"], kind=task.get("kind") or ""):
            return False

        def before(context):
            if context.delivery_chat_id != room:
                raise ValueError("alarm activation changed rooms")
            def link(item):
                item["claim"].update(helene_run_id=context.run_id, helene_room=room,
                                     helene_owner_stamp=self.continuity.owner_stamp())
            if not self._change_claim(task["id"], link):
                raise ValueError("alarm claim was cancelled before run creation")

        def after(context):
            self.continuity.verify_delivery_owner(context.run_id, context)

        try:
            with self.continuity.activation(before, after):
                invoke(room)
        finally:
            # Also handles no brain / exception before create. Called only while
            # the single runner thread is idle, never over a concurrent turn.
            self.reconcile_claims()
        return True
