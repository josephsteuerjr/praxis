"""A Telegram display name is not an authorship receipt."""
import asyncio
import sys
import time
import unittest
from unittest.mock import patch

import dialogue_projection
import forks_runtime
import test_epoch_revision_receipts_2010 as fixture

runner, ml, gc, ROOM = fixture.runner, fixture.ml, fixture.gc, fixture.ROOM


class PresentAuthor(unittest.TestCase):
    def test_compact_respects_direction_and_keeps_untyped_legacy_label(self):
        rows = [dict(id=str(i), actor=actor, direction=direction, line=f'{actor}: line-{i}')
                for i, (actor, direction) in enumerate([
                    ('Praxis', 'in'), ('PRAXIS', 'in'), ('Other', 'out'), ('Praxis', None)])]
        text, manifest = ml._pack_compact_prompt(rows)
        self.assertEqual(manifest['seen'], ['0', '1', '2', '3'])
        self.assertEqual(['[Я]' in line for line in text.splitlines()], [False, False, True, True])

    @unittest.skipUnless(sys.platform == 'linux', 'POSIX Store lease and directory fsync')
    def test_two_namesakes_and_an_accepted_reply_on_file_and_sql(self):
        lab = fixture.IncomingEpochReceipts()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        self.enterContext(patch.multiple(gc, BASE=ml.BASE, MEM_DIR=ml.MEM_DIR,
                                         STATE_DIR=ml.MEM_DIR/'.state'/'group_context',
                                         GROUPS_DIR=ml.MEM_DIR/'groups'))
        self.enterContext(patch.multiple(runner, _LIFE_RECORD_LOCKS={}, _LIFE_WAITING={}))

        def inbound(mid, sender_id, text):
            event = lab.event(mid, text)
            event.sender.first_name = 'Praxis'
            event.sender.id = event.sender_id = sender_id
            asyncio.run(runner.on_new(event))

        inbound(1, 21, 'first ')
        with patch.object(runner, 'time', wraps=time) as clock:
            clock.time.return_value = lab.event(2, '').message.date.timestamp()
            asyncio.run(runner._persist_sent_reply_admitted(ROOM, ['own '], ['2'], is_dm=False))
        inbound(3, 22, 'second ')
        events = ml.iter_events(chat_id=ROOM, kinds={'conversation_message'})
        archive = [r['row'] for r in gc.archive_occurrences(ROOM)['occurrences']]
        self.assertEqual([r['sender_id'] for r in archive], [21, 22])
        self.assertEqual([r['dedupe_key'] for r in events],
                         [f'telegram:{ROOM}:{key}' for key in ('1:in', '2:out', '3:in')])
        self.assertEqual([gc.epoch_life_signature(r) for r in archive],
                         [(e['source_id'], e['direction'], e['text']) for e in events[::2]])

        def check():
            tape = lab.prepare()
            self.assertFalse(tape['residuals'])
            self.assertEqual(dialogue_projection.epoch_dialogue(tape['rows']), (
                [{'role': 'user', 'content': 'Praxis: first'},
                 {'role': 'assistant', 'content': 'own '}], 'Praxis: second'))

        check()
        with forks_runtime.Store() as store:
            store.import_room(ROOM)
            with forks_runtime.activate(store):
                check()
