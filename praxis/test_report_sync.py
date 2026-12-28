"""Receipt visibility alone cannot close a linked or ordinary report."""
import asyncio
import errno
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import agent
import mtproto_runner as runner
import telegram_outbox as outbox
import test_r4 as windows
import test_work_delivery as ordinary
import test_work_exit as exits
import test_work_reporting_2112 as linked
import work_reporting


class ReportSync(unittest.TestCase):
    def test_private_ack_io_after_claim_keeps_recovery_eligible(self):
        h = linked.Reporting()
        self.addCleanup(h.doCleanups)
        resume = agent.resume_durable_run

        def resume_twice(rid):
            delivery = h.card()['report']['delivery']
            path = h.box._event_path(outbox._entry_id(delivery['idempotency_key']))
            fsync = os.fsync
            failures = []

            def after_claim(fd):
                if (os.path.samestat(os.fstat(fd), path.stat()) and not failures
                        and agent._runs().manifest(rid)['status'] == 'running'):
                    failures.append(fd)
                    raise OSError(errno.EIO, 'receipt unavailable after claim')
                return fsync(fd)

            with patch.object(os, 'fsync', after_claim):
                attempt = resume(rid)
            self.assertEqual(len(failures), 1)
            self.assertEqual(attempt['phase'], 'acquire_lease')
            self.assertTrue(linked.run_resume.plan_resume(agent._runs(), rid).auto_resume)
            self.assertEqual(list(agent._runs().outstanding_tools(rid)), ['report-2'])
            self.assertEqual(len(h.wire), 1)
            return resume(rid)

        with patch.object(agent, 'resume_durable_run', resume_twice):
            h.lost_private_receipt('sent')  # Checks receipt, unchanged card and one send, then renewal.

    def test_interrupted_result_replay(self):
        h = linked.Reporting()
        self.addCleanup(h.doCleanups)
        h.setup_case()
        store = agent._runs().store_result

        def cut(rid, value, **kw):
            if kw.get('call_id') == 'report-2':
                self.assertEqual(json.loads(value)['state'], 'accepted')
                raise linked.Crash
            return store(rid, value, **kw)

        with patch.object(agent._runs(), 'store_result', cut), self.assertRaises(linked.Crash):
            h.run_steps(lambda: h.decision(text=None), lambda: h.report(report_text=linked.BODY), h.end)
        delivery = h.card()['report']['delivery']
        self.assertEqual(delivery['state'], 'accepted')
        linked.work_loop.release(h.rid)
        manager = linked.run_manager.RunManager(agent.BASE)
        h.patch.setattr(agent, '_RUN_MANAGER', manager)
        h.box = outbox.TelegramOutbox()
        h.patch.setattr(runner, '_DIRECT_OUTBOX', h.box)
        manager.recover(run_ids=[h.rid])
        self.assertTrue(linked.run_resume.plan_resume(manager, h.rid).auto_resume)
        path = h.box._event_path(outbox._entry_id(delivery['idempotency_key']))
        fault, failures = self.hold_ack(path, once=True)
        with fault:
            agent.resume_durable_run(h.rid)
        self.assertEqual(len(failures), 1)
        self.assertEqual(json.loads(windows.receipts(h.rid)['report-2'])['state'], 'unknown')
        linked._tick()
        h.delivered()

    def test_concurrent_projection_and_failed_readback(self):
        h = linked.Reporting()
        self.addCleanup(h.doCleanups)
        h.setup_case()
        read = agent._TELETHON['linked_report']
        raced = []

        def concurrent(row, req, dispatch):
            if dispatch:
                ack = read(row, req, True)
                raced.append(work_reporting.reconcile(agent.BASE, ack))
                return None  # The first reader missed the receipt.
            if req and raced == [True]:
                raced.append('unreadable')
                raise OSError(errno.EIO, 'receipt unavailable')
            return read(row, req, False)

        h.patch.setitem(agent._TELETHON, 'linked_report', concurrent)
        h.run_steps()
        self.assertEqual(raced, [True, 'unreadable'])
        self.assertEqual(json.loads(windows.receipts(h.rid)['report-2'])['state'], 'unknown')
        h.delivered()

    def linked_sender(self):
        h = linked.Reporting()
        self.addCleanup(h.doCleanups)
        h.setup_case(current_contract=True)
        exits.configure(h.patch)
        h.patch.setenv('PRAXIS_WORK_CONTINUATIONS', '0')
        h.run_steps(windows._status, lambda: h.choose('finish', body='Final'), h.end, h.end)
        self.assertFalse(h.wire)
        key = h.card()['report']['delivery']['idempotency_key']
        return h, key, h.box._event_path(outbox._entry_id(key))

    def hold_ack(self, path, *, directory=False, once=False):
        fsync = os.fsync
        failures = []

        def sync(fd):
            target = path.parent if directory else path
            if not (once and failures) and path.exists() and os.path.samestat(os.fstat(fd), target.stat()):
                lines = path.read_bytes().splitlines()
                if lines and json.loads(lines[-1])['kind'] == 'accepted':
                    failures.append(fd)
                    raise OSError(errno.EIO, 'receipt sync unavailable')
            return fsync(fd)

        return patch.object(os, 'fsync', sync), failures

    def exercise_linked(self, *, directory=False):
        h, key, path = self.linked_sender()
        fault, failures = self.hold_ack(path, directory=directory)
        with fault:
            windows.window(h, h.report, h.end)
            sender = h.rid
            result = windows.receipts(sender)['report-1']
            self.assertTrue(failures)
            self.assertEqual(h.box.get(key)['state'], 'accepted')  # visible
            self.assertEqual(json.loads(result)['state'], 'unknown')
            self.assertEqual(agent._runs().manifest(sender)['status'], 'failed')
            windows.window(h, h.report, h.end)
            windows.sealed(h.rid)
            self.assertEqual(json.loads(windows.receipts(h.rid)['report-1'])['state'], 'unknown')
            before = len(failures)
            asyncio.run(runner._direct_outbox_once())
            self.assertGreater(len(failures), before)
            self.assertNotIn(key, runner._DIRECT_OUTBOX_RECONCILED)
            self.assertEqual(h.card()['phase'], 'reporting')
            self.assertEqual(h.card()['report']['delivery']['state'], 'unknown')
        for _ in range(2):
            asyncio.run(runner._direct_outbox_once())
        self.assertIn(key, runner._DIRECT_OUTBOX_RECONCILED)
        self.assertEqual(h.card()['phase'], 'done')
        self.assertEqual(h.card()['report']['delivery']['receipt'],
                         {'message_id': 700, 'random_id': outbox.stable_random_id(key)})
        self.assertEqual(windows.receipts(sender)['report-1'], result)
        self.assertEqual(h.wire, [(42, 14026, 'Final', key)])

    def test_file_sync_unavailable(self):
        self.exercise_linked()

    @unittest.skipIf(os.name == 'nt', 'outbox directory sync is POSIX only')
    def test_directory_sync_unavailable(self):
        self.exercise_linked(directory=True)

    def test_scan_cannot_use_stale_snapshot(self):
        h, key, path = self.linked_sender()
        h.stage = 'timeout'
        windows.window(h, h.report, h.end)
        snapshot = h.box.mark_accepted(key, message_id=701)
        read = Path.read_bytes

        def fail_read(file):
            if file == path:
                raise OSError(errno.EIO, 'receipt unreadable')
            return read(file)

        with patch.object(Path, 'read_bytes', fail_read):
            self.assertFalse(asyncio.run(runner._reconcile_direct_outbox_entry(snapshot)))
        self.assertEqual(h.card()['phase'], 'reporting')
        self.assertNotIn(key, runner._DIRECT_OUTBOX_RECONCILED)
        self.assertTrue(asyncio.run(runner._reconcile_direct_outbox_entry(snapshot)))
        self.assertEqual(h.card()['phase'], 'done')
        self.assertEqual(len(h.wire), 1)

    def test_ordinary_tick_recovers_after_sync_and_read_failure(self):
        fx = ordinary.WorkDelivery()
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        row = fx.prepare_case()
        key = fx.key(row)
        path = fx.box._event_path(outbox._entry_id(key))
        fault, failures = self.hold_ack(path)
        with fault:
            fx.drive()
            self.assertGreaterEqual(len(failures), 2)
            self.assertEqual(fx.report(row)['state'], 'unknown')
        other = fx.prepare_case(slot='independent')
        read = Path.read_bytes
        errors = []

        def fail_read(file):
            if file == path:
                errors.append(file)
                raise OSError(errno.EIO, 'receipt unreadable')
            return read(file)

        with patch.object(Path, 'read_bytes', fail_read):
            fx.drive()
            self.assertTrue(errors)
            self.assertEqual(fx.report(row)['state'], 'unknown')
            self.assertEqual(fx.card(other)['status'], 'done')
        fx.drive()
        fx.drive()
        self.assertEqual(fx.card(row)['status'], 'done')
        self.assertEqual(fx.report(row)['receipt'], fx.box.get(key)['receipt'])
        self.assertEqual(len(fx.wire), 2)
