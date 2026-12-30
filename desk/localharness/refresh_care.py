"""Serialized compact-refresh care outside the turn and ingress threads.

Debt remains in canonical memory; this queue is only a best-effort trigger. Stop
rejects new requests and drops queued triggers, never claims to cancel a model
call already running. The daemon thread cannot hold process exit indefinitely.
"""
from __future__ import annotations

import contextvars
import logging
import os
import threading
import time

log = logging.getLogger(__name__)


def _repair_worker():
    # A preserved core may predate the separate permission. Never call its
    # idle worker on the strength of the emergency policy alone.
    try:
        import epoch_repair
    except ModuleNotFoundError as exc:
        if exc.name != 'epoch_repair':
            log.warning('epoch repair dependency unavailable', exc_info=True)
        return None
    return epoch_repair if callable(getattr(epoch_repair, 'early_repair_enabled', None)) else None


def refresh_cooldown():
    return float(os.getenv('PRAXIS_REFRESH_COOLDOWN_SEC', '600') or 600)


def runtime_knobs():
    """Effective startup permissions for the existing System table; no raw env values."""
    worker = _repair_worker()
    knobs = {'PRAXIS_EPOCH_EARLY_REPAIR': '0'}
    if worker is not None:
        import frame_epoch
        knobs['PRAXIS_EPOCH_ARCHIVE_EARLY'] = '1' if os.getenv('PRAXIS_EPOCH_ARCHIVE_EARLY', '1') == '1' else '0'
        knobs['PRAXIS_EPOCH_REPAIR'] = '1' if worker.enabled() else '0'
        if (refresh_cooldown() > 0
                and frame_epoch.enabled() and frame_epoch.rooms() and frame_epoch.max_chars()
                and worker.early_repair_enabled()):
            knobs['PRAXIS_EPOCH_EARLY_REPAIR'] = '1'
    return knobs


class RefreshCare:
    def __init__(self, life, *, cooldown=600.0, clock=time.monotonic):
        self.life = life
        self.cooldown = float(cooldown)
        self.clock = clock
        self._condition = threading.Condition()
        self._pending = {}
        self._last = {}
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="edition-refresh", daemon=True)

    def start(self):
        self._thread.start()
        return self

    def request(self, chat_id):
        if not self.cooldown > 0:
            return False
        place = str(self.life.place_key(chat_id))
        with self._condition:
            now = self.clock()
            if self._stopping or place in self._pending:
                return False
            if place in self._last and now - self._last[place] < self.cooldown:
                return False
            self._last[place] = now
            self._pending[place] = contextvars.copy_context(), str(chat_id)
            self._condition.notify()
            return True

    def stop(self, timeout=2.0):
        with self._condition:
            self._stopping = True
            self._pending.clear()
            self._condition.notify_all()
        if self._thread.ident is not None:
            self._thread.join(timeout)
        alive = self._thread.is_alive()
        if alive:
            log.warning("compact refresh still in flight at shutdown; canonical debt retained")
        return not alive

    def _pay(self, place, chat=None):
        # Early recap is opt-in, even when repair of refused wakes is enabled.
        # Refresh of already stale compacts is a separate operation below.
        epoch_repair = _repair_worker() if getattr(self.life, "__name__", "") == "memory_life" else None
        if epoch_repair is not None:
            chat = str(place if chat is None else chat)
            try:
                epoch_repair.offer_saved_archive_check(chat)
                with self._condition:
                    if self._stopping:
                        return
                hint = epoch_repair.next_archive_check(chat)
                if hint is not None:
                    epoch_repair.check_archive(hint)
            except Exception:
                log.exception("deferred epoch check failed")
        runtime = getattr(self.life, 'forks_runtime', None)
        store = runtime.active() if runtime is not None else None
        if store is not None:
            with self._condition:
                if self._stopping:
                    return
            self.life.offer_refresh_if_due(store, place)
            return
        debt = self.life.refresh_debt(place)
        with self._condition:
            if self._stopping:
                return
        if int(debt.get("unresolved_group_count") or 0):
            result = self.life.refresh_compacts(place, max_chunks=1)
            log.info("compact refresh [%s]: %s", place, result)

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._stopping or self._pending)
                if self._stopping:
                    return
                place = next(iter(self._pending))
                context, chat = self._pending.pop(place)
            try:
                context.run(self._pay, place, chat)
            except Exception:
                log.exception("compact refresh failed [%s]; debt remains canonical", place)
