"""Tail progress with the real queues. Synthetic local files, no network/model."""
import os
import unittest
from unittest.mock import Mock, patch

from desk.tests import t_telegram_pending_inputs as fixtures
import runner
import telegram_inputs as incoming


class QueueProgress(unittest.TestCase):
    # Reuse the real Bot API receiver, durable input manager and checkpoint fixture.
    keep = fixtures.TelegramInputs.keep
    make_bot = fixtures.TelegramInputs.make_bot
    feed = fixtures.TelegramInputs.feed
    transcribe = fixtures.TelegramInputs.transcribe
    persist = fixtures.TelegramInputs.persist
    bound = fixtures.TelegramInputs.bound
    drain = fixtures.TelegramInputs.drain
    store = fixtures.TelegramInputs.store

    def setUp(self):
        fixtures.TelegramInputs.setUp(self)
        self.keep(patch.multiple(runner, _restart_wanted=[False], _night_telegram_next=False,
                                 _replay_cursor=None, _SEALED=False, _set_busy=Mock()))
        self.inbox = self.root / 'memory/.control/desk_inbox'
        self.processed = self.inbox / 'processed'
        self.processed.mkdir(parents=True, exist_ok=True)

    def test_global_tick_and_room_select_find_byte_limited_tail_and_ack_only_it(self):
        # A Telegram-sized CJK message duplicated in input_text and row means
        # fewer than LIMIT records fit in a page. Only the very last is ready.
        for mid in range(1, incoming.LIMIT + 1):
            self.feed(mid, '界' * 4000, sender=22 if mid != incoming.LIMIT else 11)
        self.bot.refresh_admission({'allow_from': 'owner', 'owner_id': '11'})
        store = self.bot.inputs
        key = '123:' + str(incoming.LIMIT)
        before = {k: store.path(k).read_bytes() for k in store.items}
        self.assertLess(len(store.batch()), incoming.LIMIT)
        seen = []

        def handle(room):
            batch = incoming.select(runner, room)
            if batch:
                seen.extend(incoming.identity(p['record']) for p in batch)
                self.bound(batch)
                self.drain(runner._drain_owner_inputs, [])

        with patch.multiple(runner, _continuity=Mock(), handle_bot=handle):
            for _ in range(5):
                store.last_tick = -10
                incoming.tick(runner)
                runner._telegram_slice()
        self.assertEqual(seen, [key])
        self.assertEqual(self.events, ['checkpoint'])
        self.assertIn('Telegram input ' + key + ';', self.saved['messages'][0]['content'])
        self.assertFalse(store.path(key).exists())
        del before[key]
        self.assertEqual({k: store.path(k).read_bytes() for k in store.items}, before)

    def test_paging_survives_ack_interleaved_readers_and_a_growing_tail(self):
        store = self.bot.inputs
        for mid in range(1, 65):
            self.feed(mid, str(mid))
        first = store.batch(room='123', rotate=True)
        self.assertEqual(len(first), 32)
        removed = first[2]
        store.ack(incoming.identity(removed), removed['nonce'], '')
        # Later arrivals must not indefinitely postpone revisiting the head.
        for mid in range(65, 99):
            self.feed(mid, str(mid))
        store.batch(rotate=True)
        second = store.batch(room='123', rotate=True)
        third = store.batch(room='123', rotate=True)
        self.assertEqual([int(v['message_id']) for v in second], list(range(33, 65)))
        self.assertEqual(third[0]['message_id'], '1')

    def test_busy_window_and_urgent_arrivals_do_not_own_every_stage(self):
        seen = []
        rooms = [str(-10000-i) for i in range(24)]
        for mid, room in enumerate(rooms, 1):
            self.bot._ingest({'message': {'chat': {'id': int(room), 'type': 'supergroup'},
                'message_id': mid, 'date': 1700000000, 'text': 'addressed',
                'reply_to_message': {'from': {'id': 99}}, 'from': {'id': 22}}})

        def busy():
            # Publish while handling this turn, not between snapshots.
            (self.inbox / f'{len(seen):03}.md').write_text('next', encoding='utf8')
            self.feed(1000+len(seen), '! urgent', room=11)
            self.bot._enqueue('11', urgent=True)

        def window(*args):
            seen.append('window')
            busy()

        def telegram(room):
            for item in incoming.select(runner, room):
                seen.append(item['record']['room'])
            busy()

        busy()
        with (patch.dict(os.environ, PRAXIS_NIGHT_HANDOVER='addressed', PRAXIS_SLEEP_CYCLE='on'),
              patch.multiple(runner, _handle_note=window, handle_bot=telegram)):
            for stage in range(2 * len(rooms)):
                runner._night_handover(str(stage))
                self.assertEqual(len(seen), stage + 1)
        self.assertEqual(seen[::2], ['window'] * len(rooms))
        self.assertEqual(seen[1::2], rooms)
        self.assertIsNone(incoming.NIGHT_POLICY.get())
        self.assertEqual(self.bot.pop_pending(), '11')
        # Selection without a checkpoint is not an ACK.
        self.assertEqual(len(incoming.PendingInputs(self.root).items), len(rooms)+len(seen)+1)

    def test_night_policy_rechecks_actual_sender_before_preparing_media(self):
        self.feed(1, room=11, sender=22, voice=True)
        with patch.dict(os.environ, PRAXIS_NIGHT_HANDOVER='owner', PRAXIS_SLEEP_CYCLE='on'):
            runner._night_handover('identity')
        self.assertEqual(self.calls, [])
        self.assertIsNotNone(self.bot.inputs.get('11:1'))
        self.assertEqual(len(incoming.select(runner, '11')), 1)  # normal policy still applies

    def test_pause_during_voice_keeps_window_note_for_later(self):
        import sleep
        path = self.inbox / 'note.md'
        path.write_text('wait', encoding='utf8')
        def pause(*args):
            runner._restart_wanted[0] = True
            return True
        with (patch.dict(os.environ, PRAXIS_NIGHT_HANDOVER='owner', PRAXIS_SLEEP_CYCLE='on'),
              patch.object(runner, '_prepare_note_voice', pause),
              patch.object(runner, '_handle_note') as handle):
            with self.assertRaises(sleep.NightInterrupted):
                runner._night_handover('verify')
            handle.assert_not_called()
        self.assertTrue(path.is_file())

    def test_replay_moves_past_pending_page_without_charging_tries(self):
        for i in range(6):
            (self.processed / f'{i}.md').write_text(str(i), encoding='utf8')
        def seal(path, **kwargs):
            return (True, '') if path.name == '5.md' else (None, 'pending')
        with (patch.object(runner, '_seal_claim', side_effect=seal) as claim,
              patch.object(runner, 'handle_desk') as handle):
            self.assertEqual(runner._replay_unclaimed_notes(self.processed), [])
            self.assertEqual(claim.call_count, 5)
            self.assertEqual(runner._replay_unclaimed_notes(self.processed), ['5.md'])
            handle.assert_called_once_with('5', room='window', attachments=[], ingress_id='note:5')
        for i in range(5):
            self.assertEqual(runner._note_tries(self.processed, f'{i}.md'), 0)
            self.assertFalse((self.processed / f'{i}.md.done').exists())
