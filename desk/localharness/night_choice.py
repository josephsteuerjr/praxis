"""Optional one-word night decision. A vote is never chat admission or an ACK."""
from __future__ import annotations

import logging
import os
import time

log = logging.getLogger('helene.night')
MAX_CHOICES = 12
CHOICE_WAIT = 12.0


class Choices:
    """One synchronous scheduled night; not inherited by the chat or a later night."""
    def __init__(self):
        self.notes = set()
        self.rooms = set()
        self.originals = set()
        self.count = 0
        self.unavailable = False

    def choose(self, agent, check, stage, kind, seconds):
        import model_watch
        llm, language = agent.llm, agent.frame_language
        started = time.monotonic()
        deadline = started + CHOICE_WAIT

        def guard(*_):
            check()
            if os.getenv('PRAXIS_NIGHT_HANDOVER', '').strip().lower() != 'ask':
                raise RuntimeError('policy_changed')
            if time.monotonic() >= deadline:
                raise TimeoutError('choice_deadline')

        def interrupted():
            try:
                guard()
            except Exception as exc:
                return exc
            return None

        self.count += 1
        decision = 'invalid'
        try:
            with language.pin(), llm.single_provider_attempt(), llm.bind_provider_admission(guard):
                system = language.text('sleep.handover.choice')
                facts = language.text('sleep.handover.wait', stage=stage, kind=kind,
                                      seconds=max(0, int(seconds)))
                guard()
                reply = model_watch.call_with_stop(
                    lambda: llm.chat('voice', system=system, messages=[{'role': 'user', 'content': facts}],
                                     max_tokens=128, reasoning_effort='low', allow_fallback=False),
                    interrupted, poll_sec=0.2, on_abandon=llm.abandon_call, on_settle=llm.settle_call)
                guard()
            if (reply.stop_reason == 'end_turn' and reply.final_seen is not False
                    and reply.text.strip() in ('TAKE', 'STAY')
                    and not any(b['type'] in ('tool_use', 'tool_use_fragment') for b in reply.blocks)):
                decision = reply.text.strip()
        except Exception as exc:
            # A late provider call might still settle. Never start more choices
            # this night after an exception, and never apply an abandoned vote.
            self.unavailable = True
            decision = type(exc).__name__
        finally:
            log.info('night_choice stage=%s source=%s wait_s=%d decision=%s elapsed_ms=%.2f',
                     stage, kind, max(0, int(seconds)), decision, (time.monotonic()-started)*1000)
        check()
        return decision == 'TAKE' and not self.unavailable

    def offer(self, runner, inbox, check, stage):
        if self.unavailable or self.count >= MAX_CHOICES:
            return False
        from deskd import freeze
        inputs = runner.telegram_inputs
        bot = runner._bot
        before = self.count
        # A previously deferred head can fail its seal or read on this pass,
        # before window() is called. Its room must still wait behind it.
        deferred = {runner._inbox_target(path.stem) for path in inbox.glob('*.md')
                    if path.name in self.notes}

        def window(path, blob):
            room = runner._inbox_target(path.stem)
            if path.name in self.notes or room in deferred:
                # A newer note in the same conversation could otherwise
                # collect a deferred correction as late input out of order.
                deferred.add(room)
                return None
            stamp = path.stat().st_mtime
            if freeze.blocked(runner._tree, room, when=stamp):
                return None
            self.notes.add(path.name)
            take = self.choose(runner._agent, check, stage, 'window', time.time()-stamp)
            return (take and path.read_bytes() == blob and path.stat().st_mtime == stamp
                    and not freeze.blocked(runner._tree, room, when=stamp))

        def telegram():
            ticket = bot.night_candidate(self.rooms) if bot else None
            if ticket is None:
                return False
            self.rooms.add(ticket)
            room, since = ticket
            # Inspect one bounded page, without ASR, dequeue or movement of
            # the normal selection cursor. A stale hint cannot order a call.
            record = next((v for v in bot.inputs.batch(room=room) if v['published']
                           and not v['run_id'] and inputs.permitted(bot, v)), None)
            if not record or record['nonce'] in self.originals:
                return False
            self.originals.add(record['nonce'])
            kind = ('group' if not record['is_dm'] else 'owner_dm'
                    if room == record['owner_id'] == record['sender_id'] else 'dm')
            if not self.choose(runner._agent, check, stage, kind, time.monotonic()-since):
                return False
            if (runner._bot is not bot or bot.inputs.get(inputs.identity(record)) != record
                    or not inputs.permitted(bot, record)):
                return False
            token = inputs.NIGHT_NOMINEE.set(record)
            try:
                return runner._telegram_slice(night='ask', nomination=ticket)
            finally:
                inputs.NIGHT_NOMINEE.reset(token)

        def note():
            return runner._window_once(inbox, inbox/'processed', before_admit=check, nominate=window)

        order = (telegram, note) if runner._night_telegram_next else (note, telegram)
        for attempt in order:
            check()
            reserved = attempt()
            if self.count != before:
                runner._night_telegram_next = attempt is note
                return reserved
        return False
