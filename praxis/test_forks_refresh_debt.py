"""A stale compact is permanent history; its request for a new recap is not."""
import asyncio
import os
import unittest
from unittest.mock import patch

import forks_runtime as runtime
import group_context as gc
import memory_life as life
from test_coverage_vs_current import Base, ROOM
from test_forks_inspect import no_scan


@unittest.skipUnless(os.name == 'posix', 'requires flock')
class RefreshDebt(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                         GROUPS_DIR=life.MEM_DIR/'groups', _KEY_CACHE={}))

    def repair(self, cid, limit=50):
        draft = life.prepare_authored_fold(ROOM, compact_id=cid, limit=limit)
        self.assertEqual(draft.get('kind'), 'refresh', draft)
        out = life.apply_authored_fold(ROOM, draft['selection'], 'fresh')
        self.assertTrue(out['ok'] and not out.get('receipt_incomplete'), out)
        return out

    def test_runner_partial_complete_then_edit_replacement(self):
        import mtproto_runner as runner
        cid = self._compact([self._msg(1, 'one'), self._msg(2, 'two')])['id']
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan(), patch.object(runner, '_REFRESH_LAST_PAID', {}), \
                    patch.object(runner, '_REFRESH_COOLDOWN_SEC', 60):
                self.assertFalse(store.stale_candidate(ROOM))
                self._edit(1, 'corrected')
                first = self.repair(cid, 1)
                self.assertEqual(first['remaining_count'], 1)
                self.assertTrue(store.stale_candidate(ROOM))
                asyncio.run(runner._maybe_pay_refresh_debt(ROOM))
                self.assertIn(ROOM, life.fold_offers())
                self.assertEqual(self.repair(cid)['remaining_count'], 0)
                self.assertEqual(life.refresh_debt(ROOM)['needs_refresh'], 0)
                runner._REFRESH_LAST_PAID.clear()
                asyncio.run(runner._maybe_pay_refresh_debt(ROOM))
                self.assertNotIn(ROOM, life.fold_offers())
                self.assertFalse(store.stale_candidate(ROOM))
                done = life.prepare_authored_fold(ROOM, compact_id=cid)
                self.assertEqual(done['reason'], 'already_refreshed')
        runtime.Store.rebuild(ROOM)
        with runtime.Store() as store, runtime.activate(store), no_scan():
            self.assertFalse(store.stale_candidate(ROOM))
            self._delete(1)
            self.assertTrue(store.stale_candidate(ROOM))
            reopened = life.refresh_debt(ROOM)
            self.assertEqual((reopened['needs_refresh'], reopened['resolved_stale']), (2, 0))
            self.repair(cid)
            self.assertFalse(store.stale_candidate(ROOM))
            debt = life.refresh_debt(ROOM)
        self.assertEqual(debt, life.refresh_debt(ROOM))

    def test_unproved_receipt_then_reconcile_existing_coverage(self):
        cid = self._compact([self._msg(1, 'one')])['id']
        latest = self._edit(1, 'correction')
        replacement = self._compact([latest])['id']
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan():
                import forks_inspect as inspect
                group, = inspect.refresh_snapshot(store, ROOM)['unresolved_groups']
                self.assertEqual(group['remaining_count'], 0)
                self.assertEqual(group['replacement_compact_ids'], [replacement])
                life._append_refresh_receipt(ROOM, group, [cid])  # wrong, though all IDs exist
                self.assertTrue(store.stale_candidate(ROOM))
                life.offer_refresh_if_due(store, ROOM)
                self.assertIn(ROOM, life.fold_offers())
                done = life.prepare_authored_fold(ROOM)
                self.assertEqual(done['reason'], 'refresh_reconciled')
                self.assertFalse(store.stale_candidate(ROOM))
                self.assertNotIn(ROOM, life.fold_offers())
                # Simulate a positive pre-check that raced with completion.
                with patch.object(store, 'stale_candidate', return_value=True):
                    life.offer_refresh_if_due(store, ROOM)
                self.assertNotIn(ROOM, life.fold_offers())
        self.assertEqual(life.refresh_debt(ROOM)['needs_refresh'], 0)

    def test_later_edit_and_payment_skip_settled_histories(self):
        import forks_inspect as inspect
        roots = [self._compact([self._msg(i, 'old')])['id'] for i in range(1, 41)]
        for i in range(1, 41):
            self._edit(i, 'new')
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan():
                for root in roots:
                    self.repair(root)
                self.assertFalse(store.stale_candidate(ROOM))
        with runtime.Store() as store, runtime.activate(store), no_scan():
            self.assertFalse(store.stale_candidate(ROOM))
            with patch.object(inspect, '_lookup', wraps=inspect._lookup) as lookup:
                self._delete(1)
                self.assertTrue(store.stale_candidate(ROOM))
                lookup.assert_not_called()
                debt = life.refresh_debt(ROOM)
                self.assertEqual((debt['needs_refresh'], debt['resolved_stale']), (2, 39))
                self.assertEqual(lookup.call_count, 2)
                self.repair(roots[0])
                self.assertFalse(store.stale_candidate(ROOM))
                self.assertLess(lookup.call_count, 20)
                self.assertFalse(set(roots[1:]) & {call.args[1] for call in lookup.call_args_list})
                lookup.reset_mock()
                final = life.refresh_debt(ROOM)
                lookup.assert_not_called()
        self.assertEqual(final, life.refresh_debt(ROOM))

    def test_new_stale_root_unites_previously_settled_groups(self):
        roots = [self._compact([self._msg(i, 'old')])['id'] for i in (1, 2)]
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan(), patch.multiple(life, TIER_HI=2, TIER_LO=0):
                for i, root in enumerate(roots, 1):
                    self._edit(i, 'new')
                    self.repair(root)
                draft = life.prepare_authored_fold(ROOM)
                self.assertEqual(draft['kind'], 'tier')
                self.assertTrue(life.apply_authored_fold(ROOM, draft['selection'], 'both')['ok'])
                self.assertFalse(store.stale_candidate(ROOM))
                self._delete(1)
                debt = life.refresh_debt(ROOM)
                self.assertEqual((debt['needs_refresh'], debt['unresolved_group_count']), (4, 1))
                self.repair(roots[1])  # explicitly target the formerly paid, unchanged side
                self.assertFalse(store.stale_candidate(ROOM))
                final = life.refresh_debt(ROOM)
        self.assertEqual(final, life.refresh_debt(ROOM))

    def test_restart_proves_receipts_once_not_per_stale_generation(self):
        from test_compact_chain_validity_0512 import real_chain
        import forks_inspect as inspect
        _, chain = real_chain(self, 80)
        paid = self._compact([self._msg(100, 'separate')])['id']
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan():
                self._edit(100, 'corrected')
                self.repair(paid)
                self._edit(1, 'new beginning')
        with patch.object(inspect, '_lookup', wraps=inspect._lookup) as reads, \
                patch.object(life, '_refresh_choose_replacements', wraps=life._refresh_choose_replacements) as plans, \
                runtime.Store() as store, runtime.activate(store), no_scan():
            self.assertTrue(store.stale_candidate(ROOM))
            self.assertLessEqual(reads.call_count, len(chain) + 2)
            self.assertEqual(plans.call_count, 1)  # only the separate receipt's historical choice
            debt = life.refresh_debt(ROOM)
            self.assertEqual((debt['needs_refresh'], debt['resolved_stale']), (len(chain), 1))

    def test_poll_replays_archive_revision_before_checking_queue(self):
        self._compact([self._msg(1, 'one')])
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store), no_scan():
                self.assertFalse(store.stale_candidate(ROOM))
                gc.observe_message(peer_id=ROOM, message_id=1, topic_id=None, text='after',
                                   timestamp=1, sender_name='Николай', sender_id=42,
                                   edited_at=90, origin='backfill', reply_to_message_id=None)
                self.assertTrue(store.stale_candidate(ROOM))
                self.assertNotIn('pending_revision_peers', life.status())
