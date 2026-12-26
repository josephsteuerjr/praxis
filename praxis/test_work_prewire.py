"""Crash either side of the real runner's continuity wire door; reopen disk."""
import asyncio
import json
import unittest
from unittest.mock import patch

import test_work_delivery as fixture
import mtproto_runner as runner
import telegram_outbox
import work_cases
import work_delivery
import work_store


class _ProcessLost(BaseException):
    """Bypass ordinary exception/cancellation recovery, as on process exit."""


class WorkPrewire(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.WorkDelivery()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.row = self.fx.prepare_case()
        self.key = self.fx.key(self.row)

    def interrupt(self, *, admitted=False):
        claim = work_delivery.claim_transport

        def lose_process(entry, transport, *, outbox):
            if admitted:
                claim(entry, transport, outbox=outbox)
            raise _ProcessLost()

        with patch.object(work_delivery, 'claim_transport', lose_process), self.assertRaises(_ProcessLost):
            self.fx.drive()
        self.assertFalse(self.fx.wire)
        self.assertNotIn(self.key, runner._DIRECT_OUTBOX_RECOVERY)
        entry = runner._direct_outbox().get(self.key)
        self.assertEqual(entry['state'], 'in_flight')
        self.assertEqual(self.fx.report(self.row)['state'], 'unknown' if admitted else 'queued')
        return entry

    def restart(self):
        box = telegram_outbox.TelegramOutbox(self.fx.box.root, max_attempts=1)
        self.enterContext(patch.multiple(runner, _DIRECT_OUTBOX=box, _DIRECT_OUTBOX_RECOVERY={},
                                         _DIRECT_OUTBOX_RECONCILED=set(), _DIRECT_OUTBOX_HELD={}))
        asyncio.run(runner._direct_outbox_once())
        return box

    def test_only_opening_can_release_and_repeated_crashes_cost_no_attempt(self):
        first = self.interrupt()
        self.fx.box.recover()  # A repair pass on a live box is not a restart.
        self.fx.drive()
        self.assertEqual(self.fx.box.get(self.key), first)
        self.assertEqual(self.fx.report(self.row)['state'], 'queued')
        self.restart()
        second = self.interrupt()
        self.assertNotEqual(second['attempt_event_id'], first['attempt_event_id'])
        box = self.restart()
        self.assertEqual(box.get(self.key), second)
        self.fx.drive()
        self.restart()
        self.fx.drive()
        self.assertEqual(self.fx.wire, [(42, 9, 'Draft checks passed.')])
        self.assertEqual(self.fx.card(self.row)['status'], 'done')
        self.assertEqual(self.fx.report(self.row)['receipt']['random_id'], first['random_id'])
        journal = box.entries_dir / (first['id'] + '.jsonl')
        self.assertEqual([json.loads(line)['kind'] for line in journal.read_bytes().splitlines()],
                         ['intent', 'attempt', 'released', 'attempt', 'released', 'attempt', 'accepted'])

    def test_delayed_first_read_keeps_wire_fence(self):
        entry = self.interrupt()
        cls = telegram_outbox.TelegramOutbox
        load = cls._load_state_locked
        def unreadable(box, path):
            if path.stem == entry['id']:
                raise telegram_outbox.TelegramOutboxIntegrityError('temporary I/O failure')
            return load(box, path)
        with patch.object(cls, '_load_state_locked', unreadable):
            box = cls(self.fx.box.root)
        with patch.object(runner, '_DIRECT_OUTBOX', box):
            box.held_recovery_attempts()
            self.fx.drive()
            self.fx.drive()
        self.assertEqual(len(self.fx.wire), 1)
        self.assertEqual(self.fx.card(self.row)['status'], 'done')

    def test_legacy_marker_without_directory_durability_needs_review(self):
        self.interrupt()
        work_cases.update(self.row['id'], lambda row: row['continuity']['report'].pop('durable_wire'))
        self.restart()
        self.fx.drive()
        self.assertFalse(self.fx.wire)
        self.assertEqual(self.fx.report(self.row)['state'], 'unknown')

    def test_interrupted_attempt_waits_for_controls_and_transport(self):
        entry = self.interrupt()
        box = self.restart()
        pause = work_store.BASE / 'memory/.control/autonomy-paused.json'
        pause.parent.mkdir(exist_ok=True)
        pause.write_text('{}')
        self.fx.drive()
        self.assertEqual(box.get(self.key), entry)
        pause.unlink()
        self.fx.connected = False
        self.fx.drive()
        self.assertEqual(box.get(self.key), entry)
        self.fx.connected = True
        self.fx.drive()
        self.fx.drive()
        self.assertEqual(len(self.fx.wire), 1)
        self.assertEqual(self.fx.card(self.row)['status'], 'done')

    def test_failed_live_claim_after_replace_can_undo_its_own_unsent_attempt(self):
        append = work_store._append

        def fail_commit(wid, kind, **kw):
            if kind == 'committed' and self.fx.report(self.row)['state'] == 'unknown':
                raise OSError('fixture: post-replace journal failure')
            return append(wid, kind, **kw)

        with patch.object(work_store, '_append', fail_commit):
            self.fx.drive()
        self.assertFalse(self.fx.wire)
        self.assertEqual(self.fx.report(self.row)['state'], 'queued')
        entry = self.fx.box.get(self.key)
        self.assertEqual((entry['state'], entry['attempts']), ('pending', 0))
        self.restart()
        self.fx.drive()
        self.fx.drive()
        self.assertEqual(len(self.fx.wire), 1)
        self.assertNotEqual(self.fx.report(self.row)['attempt_event_id'], entry['attempt_event_id'])

    def test_manual_requeue_is_not_proof_of_failed_admission(self):
        entry = self.interrupt(admitted=True)
        self.fx.box.dead_letter(self.key, 'operator hold')
        pending = self.fx.box.requeue(self.key, reason='operator requeue')
        self.assertEqual(pending['attempt_event_id'], entry['attempt_event_id'])
        self.restart()
        self.fx.drive()
        self.assertEqual(self.fx.report(self.row)['state'], 'unknown')
        self.assertFalse(self.fx.wire)

    def test_admission_without_return_stays_unknown_until_exact_receipt(self):
        old = self.interrupt(admitted=True)
        box = self.restart()
        self.fx.drive()
        self.assertEqual(box.get(self.key), old)
        self.assertEqual(self.fx.report(self.row)['attempt_event_id'], old['attempt_event_id'])
        self.assertEqual(self.fx.report(self.row)['state'], 'unknown')
        box.mark_accepted(self.key, message_id=701)
        self.restart()
        self.fx.drive()
        self.assertFalse(self.fx.wire)
        self.assertEqual(self.fx.card(self.row)['status'], 'done')
        self.assertEqual(self.fx.report(self.row)['receipt']['message_id'], 701)

    def test_old_runner_loses_after_final_read_and_cannot_release_successor(self):
        claim = work_delivery.claim_transport
        newer = []

        def race(entry, transport, *, outbox):
            # Another process opened the box and recycled A between the runner's
            # final journal read and admission. Its fresh B is still resolving.
            other = telegram_outbox.TelegramOutbox(outbox.root)
            snapshot = self.fx.card(self.row)
            released = work_delivery._release_interrupted(snapshot, entry, other, transport)
            self.assertEqual(released['state'], 'pending')
            successor = other.begin_attempt(self.key)
            newer.append((other, successor))
            claim(entry, transport, outbox=outbox)

        with patch.object(work_delivery, 'claim_transport', race):
            self.fx.drive()
        self.assertEqual(len(newer), 1)
        other, successor = newer[0]
        self.assertEqual(other.get(self.key), successor)
        self.assertFalse(self.fx.wire)
        self.assertEqual(self.fx.report(self.row)['state'], 'queued')
        self.assertIsNone(work_delivery._release_interrupted(
            self.fx.card(self.row), successor, other, runner))
        self.restart()
        self.fx.drive()
        self.assertEqual(len(self.fx.wire), 1)

    def test_authority_change_then_cancellation_wins_over_stale_opening_snapshot(self):
        entry = self.interrupt()
        snapshot = self.fx.card(self.row)
        box = self.restart()
        self.fx.frozen = True
        self.fx.drive()
        self.assertEqual(box.get(self.key), entry)
        self.fx.frozen = False
        origin = self.fx.manager.context(snapshot['continuity']['source']['run_id'])
        work_cases.execute(origin, 'cancel', work_id=self.row['id'], revision=snapshot['revision'])
        self.assertIsNone(work_delivery._release_interrupted(snapshot, entry, box, runner))
        self.fx.drive()
        self.assertEqual(box.get(self.key), entry)
        self.assertFalse(self.fx.wire)
        self.assertEqual(self.fx.report(self.row)['state'], 'withdrawn')

    def test_changed_journal_is_neither_released_nor_accepted_as_our_receipt(self):
        entry = self.interrupt()
        box = self.restart()
        receipt = box.mark_accepted(self.key, message_id=702)
        self.assertIsNone(work_delivery._release_interrupted(
            self.fx.card(self.row), entry, box, runner))
        self.fx.drive()
        self.assertEqual(box.get(self.key), receipt)
        self.assertEqual(self.fx.card(self.row)['status'], 'verifying')
        self.assertFalse(self.fx.wire)

    def test_retry_with_startup_reason_alone_never_proves_prewire(self):
        entry = self.interrupt()
        self.fx.box.record_retry(self.key, telegram_outbox.STARTUP_RECOVERY_REASON,
                                 expected_attempt=entry['attempt_event_id'], retry_after_seconds=0)
        self.restart()
        self.fx.drive()
        self.assertEqual(self.fx.report(self.row)['state'], 'unknown')
        self.assertFalse(self.fx.wire)
