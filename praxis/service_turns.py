"""Voluntary handover at completed units of work. No message bodies or authority here."""
from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

import perception

log = logging.getLogger("praxis-service-turns")
_worker = threading.local()


@contextmanager
def bind(scope, offer):
    """Only this synchronous worker can park itself, never a copied tool context."""
    previous = getattr(_worker, "binding", None)
    _worker.binding = (scope, offer)
    try:
        yield
    finally:
        _worker.binding = previous


def handed_over(scope):
    binding = getattr(_worker, "binding", None)
    return bool(binding and binding[0] == scope and binding[1].lent)


def checkpoint(scope, stage):
    binding = getattr(_worker, "binding", None)
    if binding is None or binding[0] != scope:
        return False
    return binding[1](stage)


_QUESTION = (
    "Ты Праксис. Завершён этап твоей работы, одно обращение уже ждёт общего хода. "
    "Выбираешь сама. TAKE — дать ход этому обращению и затем вернуться сюда. "
    "STAY — продолжить работу, оставив обращение в обычной очереди. "
    "Ты видишь только тип и длительность ожидания, содержание и срочность неизвестны. "
    "Верни ровно одно слово TAKE или STAY."
)


def _decide(scope, stage, kind, seconds):
    """One tool-free call on the worker. Never ask a fallback to decide for her."""
    import llm
    channel = {"owner_dm": "личка Егора", "dm": "личка собеседника",
               "addressed": "прямое обращение в группе"}[kind]
    facts = (f"Работа {scope}. Завершён этап {stage}. "
             f"Обращение — {channel}. В очереди {int(seconds)} с.")
    try:
        with llm.single_provider_attempt(io_timeout=12.0):
            reply = llm.chat("voice", system=_QUESTION,
                             messages=[{"role": "user", "content": facts}],
                             max_tokens=128, reasoning_effort="low")
        choice = reply.text.strip()
        if (reply.stop_reason == "end_turn" and choice in {"TAKE", "STAY"}
                and not any(b.get("type") == "tool_use" for b in reply.blocks)):
            return choice
        return "invalid"
    except Exception as exc:
        # Keep errors and any partial provider text out of the scheduler log.
        log.warning("service_choice_unavailable error=%s", type(exc).__name__)
        return "unavailable"


@dataclass(frozen=True, eq=False)
class _Ticket:
    kind: str
    since: float


class WaitingChats:
    """Loop-owned registry. Membership is exactly the wait for ONE_MIND in _run_pass."""

    def __init__(self):
        self._waiting = {}
        self._pending = threading.Event()

    @contextmanager
    def waiting(self, kind, current=lambda: True):
        if kind is None:
            yield
            return
        task = asyncio.current_task()
        self._waiting[task] = (_Ticket(kind, time.monotonic()), current)
        self._pending.set()
        try:
            yield
        finally:
            self._waiting.pop(task, None)
            if not self._waiting:
                self._pending.clear()

    def worker(self, scope, loop, available, handover, fn, /, *args, **kwargs):
        """Keep the caller's stack. Never resume on a timeout while a chat owns the lock."""
        started = time.monotonic()
        previous = started
        paused = 0.0
        count = 0
        asked = set()

        def dispatch(coro):
            # Neither the parent run nor its tool/channel context enters the event loop.
            return contextvars.Context().run(
                asyncio.run_coroutine_threadsafe, coro, loop).result()

        def policy_now():
            try:
                return perception.value(scope + "_handover")
            except Exception:
                log.warning("service policy unavailable scope=%s", scope)
                return "off"

        def offer(stage):
            nonlocal previous, paused, count
            now = time.monotonic()
            pending = self._pending.is_set()
            log.info("service_stage scope=%s stage=%s elapsed_ms=%.3f waiting=%s",
                     scope, stage, (now - previous) * 1000, pending)
            previous = now
            if not pending:
                return False
            policy = policy_now()
            if policy not in ("owner", "dm", "addressed", "ask"):
                return False
            ticket = None
            if policy == "ask":
                ticket = dispatch(self._nominate(available, asked))
                if ticket is None:
                    return False
                # One attempt per pass in this parent. Never re-prompt on every tool.
                asked.add(ticket)
                choice = _decide(scope, stage, ticket.kind, time.monotonic() - ticket.since)
                previous = time.monotonic()
                log.info("service_choice scope=%s stage=%s recipient=%s decision=%s elapsed_ms=%.3f",
                         scope, stage, ticket.kind, choice, (previous - now) * 1000)
                if choice != "TAKE" or policy_now() != "ask":
                    return False
            before = time.monotonic()
            result = dispatch(self._offer(scope, stage, policy, ticket, handover))
            previous = time.monotonic()
            if result:
                count += 1
                offer.lent = True
                paused += previous - before
            return result

        offer.lent = False
        try:
            with bind(scope, offer):
                return fn(*args, **kwargs)
        finally:
            now = time.monotonic()
            log.info("service_finished scope=%s total_ms=%.3f final_stage_ms=%.3f "
                     "handover_ms=%.3f reservations=%d", scope, (now-started)*1000,
                     (now-previous)*1000, paused*1000, count)

    def _eligible(self):
        for task, (ticket, current) in self._waiting.items():
            if not task.done() and not task.cancelling() and current():
                yield task, ticket

    async def _nominate(self, available, asked):
        if available():
            return next((t for _, t in self._eligible() if t not in asked), None)

    async def _offer(self, scope, stage, policy, selected, handover):
        # Oldest eligible pass or the exact ticket chosen by the voice.
        for task, ticket in self._eligible():
            if policy == "ask" and ticket is not selected:
                continue
            if policy == "owner" and ticket.kind != "owner_dm":
                continue
            if policy == "dm" and ticket.kind not in ("owner_dm", "dm"):
                continue
            return await handover(task, scope, stage, ticket.kind, ticket.since)
        return False
