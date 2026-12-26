"""Deliver canonical Forge completion events in Hélène's single runner loop."""
from __future__ import annotations

import hashlib
import json
import re
import logging
import os
import time

log = logging.getLogger("helene.forge-events")


def key(event):
    if event.get("kind") == "forge_review_result":
        from core.events import delivery_key
        return delivery_key(event)
    return str(event.get("dedup_key") or event.get("id") or "")


class ForgeEvents:
    def __init__(self, continuity, events, forge, perception):
        self.continuity, self.events = continuity, events
        self.forge, self.perception = forge, perception
        self.path = continuity.desks.tree / "memory" / ".state" / "helene-forge-handoff.json"
        self.last = 0.0
        self._prefer_ordinary = False
        self._next_reconcile = 0.0
        # Install before structural recovery and the first generic resume scan.
        continuity.forge_exclusions = self.excluded_runs

    @staticmethod
    def _identities(claim):
        run = claim.get("run_id")
        rows = claim.get("events")
        stamp = claim.get("owner_stamp")
        if (claim.get("schema", "helene.forge-handoff.v1") != "helene.forge-handoff.v1"
                or not isinstance(run, str) or not re.fullmatch(r"run-[A-Za-z0-9._-]+", run)
                or not isinstance(stamp, str) or not stamp.strip()
                or not isinstance(rows, list) or not rows):
            raise ValueError("Invalid Forge handoff identity")
        keys = set()
        for row in rows:
            if (not isinstance(row, dict) or row.get("kind") not in {"subagent_result", "forge_review_result"}
                    or not isinstance(row.get("dedup_key") or row.get("id"), str)
                    or not key(row).strip()):
                raise ValueError("Invalid held Forge event")
            keys.add(key(row))
        return run, keys

    def _held(self):
        runs, keys = set(), set()
        try:
            files = list(self.path.parent.iterdir())
        except FileNotFoundError:
            return runs, keys
        for path in files:
            if not path.name.startswith("helene-forge-held-"):
                continue
            raw = path.read_bytes()
            if path.name != "helene-forge-held-" + hashlib.sha256(raw).hexdigest() + ".json":
                raise ValueError("Damaged Forge hold, inspection required")
            run, blocked = self._identities(json.loads(raw))
            runs.add(run)
            keys.update(blocked)
        return runs, keys

    def _current(self):
        """One runner owns this slot. A disputed claim is never a delivery receipt."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        claim = json.loads(raw)
        if claim == {}:
            return {}
        run, keys = self._identities(claim)
        held_runs, held_keys = self._held()
        if claim["owner_stamp"] != self.continuity.owner_stamp():
            reason = "owner_stamp mismatch"
        elif run in held_runs or keys & held_keys:
            reason = "overlaps held activation"
        elif self._uncertain(run):
            reason = "unresolved tool effect"
        else:
            return claim
        self._hold(raw, run, keys, reason)
        return {}

    def _uncertain(self, run):
        manager = self.continuity.agent._runs()
        if run not in manager.run_ids():
            return False
        status = manager.manifest(run)["status"]
        if status == "in_doubt":
            return True
        if status != "paused" or not hasattr(manager, "outstanding_tools"):
            return False
        # A known read or an idempotent retry still belongs to normal recovery.
        return any(row.get("side_effect") is not False and not row.get("idempotent")
                   for row in manager.outstanding_tools(run).values())

    def _hold(self, raw, run, keys, reason):
        digest = hashlib.sha256(raw).hexdigest()
        dest = self.path.with_name("helene-forge-held-" + digest + ".json")
        if dest.exists() and dest.read_bytes() != raw:
            raise ValueError("Conflicting Forge hold, inspection required")
        if self.path.read_bytes() != raw:
            raise ValueError("Forge handoff changed during inspection")
        age = max(0, int(time.time() - self.path.stat().st_mtime))
        # Same-directory rename preserves the original, including unrecognised
        # fields, across a crash between freeing the slot and the next tick.
        self.path.replace(dest)
        if os.name == "posix":
            fd = os.open(dest.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        log.warning("Forge hold %s (%s), %d events, age %ds, file %s",
                    run, reason, len(keys), age, dest.name)

    def excluded_runs(self):
        self._current()
        return self._held()[0]

    def _save(self, claim):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as sink:
            json.dump(claim, sink, ensure_ascii=False)
            sink.flush()
            os.fsync(sink.fileno())
        temp.replace(self.path)

    def _accepted(self, events, *, silent=False):
        if not events:
            return
        keys = [key(event) for event in events]
        guarded = getattr(self.events, "mark_delivered_if", None)
        if silent and guarded is not None:
            # A silent decision needs an active queue at the locked write.
            # A completed turn already owns its receipt, even after Stop.
            if not guarded(keys, self.events.enabled):
                return
        else:
            self.events.mark_delivered(keys)
        bridge = []
        for event in events:
            payload = event.get("payload") or {}
            unit = f"{payload.get('task_id')}:{payload.get('agent_id')}"
            if key(event) == "forge:" + unit:
                bridge.append(unit)
            elif key(event).endswith(":overdue"):
                bridge.append(unit + ":overdue")
        self.forge.mark_seen(bridge)

    def _dedicated(self, event):
        """Old journals predate the producer's dedicated-adapter exclusion.

        Resolve identities only inside this owner's canonical Forge tree; event
        receipt paths are presentation, never authority to open arbitrary files.
        """
        payload = event.get("payload") or {}
        if payload.get("self_review") or payload.get("source_update"):
            return True
        task, unit = str(payload.get("task_id") or ""), str(payload.get("agent_id") or "")
        if not task or any(c in task + unit for c in "/\\:") or task in {".", ".."} or unit in {".", ".."}:
            return False
        folder = self.continuity.desks.tree / "memory" / ".forge" / "tasks" / task
        paths = [folder / "task.json"]
        if unit:
            paths.append(folder / "agents" / unit / "request.json")
        for path in paths:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            if not isinstance(value, dict):
                raise ValueError("Forge adapter metadata must be an object: " + str(path))
            if value.get("self_review") or value.get("source_update"):
                return True
        return False

    def suppress_dedicated_handoff(self):
        """Fence an old automatic turn before generic durable-run resumption.

        A mixed old snapshot cannot be edited into a new authority. Cancel that
        activation, acknowledge only dedicated events, and leave ordinary ones
        pending for their normal consumer. Unknown tool effects retain the claim.
        """
        claim = self._current()
        if not claim:
            return False
        dedicated = [event for event in claim["events"] if self._dedicated(event)]
        if not dedicated:
            return False
        manager = self.continuity.agent._runs()
        run_id = claim["run_id"]
        if run_id in manager.run_ids():
            context = manager.context(run_id)
            channel, _ = self.continuity.agent._load_exact_run_channel(manager, context)
            if context.kind != "task_window" or not channel.praxis_self:
                raise ValueError("Forge handoff points to a different run authority")
            status = manager.manifest(run_id)["status"]
            if status not in {"done", "failed", "cancelled"}:
                receipt = manager.request_cancel(run_id, actor="helene:forge-adapter-migration",
                    reason="Dedicated source review/update belongs to its coordinator, not an ordinary turn")
                if receipt.get("status") != "cancelled":
                    return True  # Retain evidence and never resume uncertain effects.
        elif list(manager.root.glob("*/" + run_id)):
            raise ValueError("partial Forge event run needs inspection; handoff retained")
        self._accepted(dedicated)
        self._save({})
        log.warning("Retired historical dedicated Forge activation %s; original run retained", run_id)
        return False

    def _reconcile(self):
        if self.suppress_dedicated_handoff():
            return True
        claim = self._current()
        if not claim:
            return False
        run_id = claim["run_id"]
        manager = self.continuity.agent._runs()
        if run_id not in manager.run_ids():
            if list(manager.root.glob("*/" + run_id)):
                raise ValueError("partial Forge event run needs inspection; handoff retained")
            self._save({})
            return False
        context = manager.context(run_id)
        channel, snapshot = self.continuity.agent._load_exact_run_channel(manager, context)
        if context.kind != "task_window" or not channel.praxis_self:
            raise ValueError("Forge handoff points to a different run authority")
        status = manager.manifest(run_id)["status"]
        if self.continuity.closed_without_effects(run_id):
            self._save({})
            return False  # Retry the event under the core's existing attempt cap.
        if status in {"done", "cancelled"}:
            # A completed run is the acceptance receipt; a human cancellation
            # must not resurrect the same work as another event activation.
            self._accepted(claim["events"])
            self._save({})
            return False
        if status == "failed":
            self._save({})
            return False
        return True  # Resume/control owns this run. Never create a second one.

    def tick(self):
        if not self.events.enabled() or not self.continuity.agent.llm.configured():
            return
        # The consumer runs on every UI-loop tick. A recovery scan is a
        # backstop, never required for newly journalled publications.
        now = time.monotonic()
        if now >= self._next_reconcile:
            self.forge.reconcile_subagent_events()
            self._next_reconcile = now + 15.0
            if hasattr(self.continuity.agent, "forge_wake_key"):
                # Typed review subjects live under their parent Forge task.
                # The installation updater uses a separate coordinator.
                import forge_review
                forge_review.tick()
        if self._reconcile():
            return
        gap = float(self.perception.value("forge_event_gap_sec"))
        if time.time() - self.last < gap:
            return
        # Exclude BEFORE the journal's page limit and before any ACK or bump.
        _, blocked = self._held()
        agent = self.continuity.agent
        # Use the edition activation hook, including owner binding, busy state
        # and Stop. The linked claim owns its run instead of the ordinary slot.
        if hasattr(agent, "forge_wake_key"):
            import work_return
            import tasks
            from core import subagents
            blocked.update(subagents.event_key(*pair) for pair in tasks.selected_forge_pairs())
            if (getattr(agent, '_helene_continuity', None) is not None
                    and getattr(getattr(agent, 'work_cases', None), 'LINKED_WINDOW_PROTOCOL', None) == 1):
                from localharness import case_dispatch
                blocked.update(subagents.event_key(*pair) for pair in case_dispatch.forge_pairs())
            base = agent.BASE
            if os.getenv("PRAXIS_LINKED_WORK") == "pilot-v2" or (base / "memory/work/linked").is_dir():
                owned, entered = work_return.pump_pass(
                    base, agent._runs(), blocked, agent.forge_event_turn,
                    agent.forge_wake_key, prefer_ordinary=self._prefer_ordinary)
                self._prefer_ordinary = entered
                if entered:
                    self.last = time.time()
                    return
                blocked.update(owned)
            if not self.events.enabled():
                return
            pending = work_return.ordinary_page(base, blocked)
        else:
            pending = (self.events.undelivered({"subagent_result"}, exclude_keys=blocked)
                       if blocked else self.events.undelivered({"subagent_result"}))
        dedicated = [event for event in pending if self._dedicated(event)]
        self._accepted(dedicated, silent=True)
        pending = [event for event in pending if event not in dedicated]
        if not pending:
            return
        self.last = time.time()
        keys = [key(event) for event in pending]
        preview = getattr(self.events, "next_attempts_if", None)
        counts = preview(keys, self.events.enabled) if preview else self.events.bump_attempts(keys)
        if not counts:
            return
        shown = self.forge._wake_load_seen()
        quiet, loud, exhausted = [], [], []
        for event in pending:
            payload = event.get("payload") or {}
            if counts.get(key(event), 1) > self.events.MAX_DELIVERY_ATTEMPTS:
                exhausted.append(event)
            elif ((payload.get("causality") or {}).get("cancelled_by") == "praxis"
                  or payload.get("reported_inline")
                  or f"{payload.get('task_id')}:{payload.get('agent_id')}" in shown):
                quiet.append(event)
            else:
                loud.append(event)
        if not self.events.enabled():
            return
        if exhausted:
            log.error("Forge: исчерпаны попытки ядра (%s); события: %s",
                      self.events.MAX_DELIVERY_ATTEMPTS, [key(e) for e in exhausted])
        self._accepted(quiet + exhausted, silent=True)
        if loud and self.events.enabled():
            def before(context):
                self._save({"schema": "helene.forge-handoff.v1", "run_id": context.run_id,
                            "owner_stamp": self.continuity.owner_stamp(), "events": loud})
            try:
                with self.continuity.activation(before):
                    self.continuity.agent.forge_event_turn(loud)
            except getattr(agent, "ForgeEventNotDispatched", ()):
                # No model input was admitted. Keep the entire retry budget.
                raise
            except Exception:
                claim = self._current()
                if preview and claim:
                    manager = agent._runs()
                    if manager.manifest(claim["run_id"])["status"] == "failed":
                        self.events.bump_attempts_if([key(item) for item in loud], self.events.enabled)
                raise
            finally:
                self._reconcile()
        self.events.compact()
