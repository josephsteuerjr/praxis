"""Delivery boundaries through the real pilot, with synthetic HTTPS and model only."""
from pathlib import Path
import sqlite3
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import t_matrix_pilot_2612 as fixture
from t_matrix_pilot_2612 import ANSWER, USER, event, store


class Delivery(unittest.TestCase):
    def setUp(self):
        self.f = fixture.PilotTest()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.f.begin()
        self.f.p.tick()
        self.assertEqual(self.f.states(), {'$one': 'prepared'})

    def restart(self):
        self.f.p.close()
        self.f.p = self.f.launch()

    def outbox(self):
        with store.db(self.f.tree) as c:
            row, = c.execute('SELECT * FROM outbox')
            return dict(row)

    def test_connect_failure_before_write_keeps_one_decision(self):
        f = self.f
        original = f.p.client.put
        def disconnected(*args, **kwargs):
            connection = f.connection('example.invalid', None)
            connection.connect.side_effect = TimeoutError
            with patch.object(fixture.pilot.http.client, 'HTTPSConnection', return_value=connection):
                return original(*args, **kwargs)
        with patch.object(f.p.client, 'put', disconnected), self.assertRaises(TimeoutError):
            f.sync()
        self.assertEqual(f.sent, [])
        self.assertEqual(f.states(), {'$one': 'prepared'})
        tx = self.outbox()['tx']
        self.restart()
        f.sync()
        self.assertEqual(f.states(), {'$one': 'accepted'})
        self.assertEqual((len(f.sent), len(f.calls)), (1, 1))
        self.assertEqual(f.sent[0][0].split('/')[-1], tx)
        self.assertEqual(f.sent[0][1]['body'], ANSWER)

    def test_preflight_policy_unavailable_then_edit(self):
        f = self.f
        with patch.object(f.p, 'encryption', side_effect=OSError), self.assertRaises(OSError):
            f.sync()
        self.assertEqual(f.states(), {'$one': 'prepared'})
        self.restart()
        f.sync(event('edit', **{'m.relates_to': {'rel_type': 'm.replace', 'event_id': '$one'},
                                'm.new_content': {'msgtype': 'm.text', 'body': 'changed'}}))
        self.assertEqual(f.states(), {'$one': 'held'})
        self.assertFalse(f.sent)

    def test_accepted_receipt_visible_once_before_echo_and_removed_on_redaction(self):
        f = self.f
        f.sync()
        self.restart()
        f.sync(event('two'))
        f.reply = {'type': 'tool_use', 'name': 'stay_silent', 'input': {}}
        f.p.tick()
        self.assertEqual(f.calls[-1][1]['messages'][1], dict(role='assistant', content=ANSWER))
        def replies():
            return [r for r in store.history(f.tree, f.p.k) if r['outgoing']]
        self.assertEqual([(r['text'], r['reply_to']) for r in replies()], [(ANSWER, '$one')])
        f.sync(event('accepted', ANSWER, USER))
        self.assertEqual(len(replies()), 1)
        f.sync(dict(event('redact'), type='m.room.redaction', redacts='$accepted'), event('three'))
        f.p.tick()
        self.assertEqual(replies(), [])
        self.assertNotIn(ANSWER, str(f.calls[-1][1]['messages']))
        self.assertEqual(self.outbox()['accepted'], '$accepted')
        self.assertEqual(len(f.sent), 1)

    def echo(self, eid, *, text=ANSWER, tx=None, target='$one'):
        return dict(event(eid, text, USER, **{'m.relates_to': {'m.in_reply_to': {'event_id': target}}}),
                    unsigned={'transaction_id': tx or self.outbox()['tx']})

    def test_reconcile_lost_receipt_only_with_exact_own_echo(self):
        f = self.f
        f.receipt = None
        with self.assertRaises(TimeoutError):
            f.sync()
        self.restart()
        f.sync(self.echo('x', tx='another'), self.echo('y', text=ANSWER.strip()),
               self.echo('z', target='$old'), event('unbound', ANSWER, USER))
        self.assertEqual(f.states(), {'$one': 'unknown'})
        self.assertIsNone(self.outbox()['accepted'])
        f.sync(self.echo('proof'))
        self.assertEqual(f.states(), {'$one': 'accepted'})
        self.assertEqual(self.outbox()['accepted'], '$proof')
        self.assertEqual(store.status(f.tree)['held'], 0)
        self.restart()
        f.sync(self.echo('proof'), event('one'), event('two'))
        f.p.tick()
        self.assertEqual(len(f.sent), 1)
        self.assertEqual([m['content'] for m in f.calls[-1][1]['messages'] if m['role']=='assistant'], [ANSWER])

    def test_crash_during_put_reconciles_only_original_epoch(self):
        f = self.f
        class Interrupted(BaseException):
            pass
        def crash(*args, before_write):
            before_write()
            raise Interrupted
        with patch.object(f.p.client, 'put', side_effect=crash), self.assertRaises(Interrupted):
            f.sync()
        self.assertEqual(f.states(), {'$one': 'sending'})
        f.owner.pause_generation.return_value = {'id': 'changed'}
        self.restart()
        f.sync(self.echo('proof'))
        self.assertEqual(f.states(), {'$one': 'unknown'})
        self.assertIsNone(self.outbox()['accepted'])
        self.assertFalse(f.sent)

    def test_commit_failure_rolls_back_both_ledgers_and_sync_can_repair(self):
        f = self.f
        with store.db(f.tree, write=True) as c:
            c.execute("""CREATE TRIGGER fail_history BEFORE INSERT ON events WHEN NEW.decision='sent'
                         BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            f.sync()
        self.assertEqual(f.states(), {'$one': 'unknown'})
        self.assertIsNone(self.outbox()['accepted'])
        self.assertFalse(any(r['outgoing'] for r in store.history(f.tree, f.p.k)))
        self.restart()
        f.sync(self.echo('accepted'))
        self.assertEqual(f.states(), {'$one': 'accepted'})
        self.assertEqual(self.outbox()['accepted'], '$accepted')
        self.assertEqual(len(f.sent), 1)

    def test_invalid_thread_never_downgrades_to_main_room(self):
        f = self.f
        f.sync(event('no-root', **{'m.relates_to': {'rel_type': 'm.thread'}}),
               event('bad-ref', **{'m.relates_to': {'m.in_reply_to': ['x']}}),
               event('valid', **{'m.relates_to': {'rel_type': 'm.thread', 'event_id': '$old'}}))
        f.p.tick()
        self.restart()
        f.receipt = {'event_id': '$second'}
        f.sync()
        self.assertEqual(f.states(), {'$one': 'accepted', '$valid': 'accepted'})
        self.assertEqual(f.sent[1][1]['m.relates_to'], {
            'rel_type': 'm.thread', 'event_id': '$old', 'm.in_reply_to': {'event_id': '$valid'}})

    def reject_put(self, payload):
        f = self.f
        original = f.p.client.put
        def limited(*args, **kwargs):
            connection = f.connection('example.invalid', None)
            getresponse = connection.getresponse
            def rejected():
                response = getresponse.return_value
                response.status = 429
                response.getheader = lambda key, default: '85'
                return response
            getresponse.side_effect = rejected
            with patch.object(fixture.pilot.http.client, 'HTTPSConnection', return_value=connection):
                return original(*args, **kwargs)
        with patch.object(f.p.client, 'put', limited), patch.object(f, 'receipt', payload):
            f.sync()

    def test_proven_429_keeps_deadline_and_exact_transaction_across_restart(self):
        f = self.f
        before = time.time()
        self.reject_put({'errcode': 'M_LIMIT_EXCEEDED', 'retry_after_ms': 65000})
        self.assertEqual(f.states(), {'$one': 'prepared'})
        self.restart()
        f.sync()
        self.assertEqual(len(f.sent), 1)
        with store.db(f.tree, write=True, pilot=True) as c:
            deadline = c.execute('SELECT retry_at FROM pilot.attempts').fetchone()[0]
            self.assertGreaterEqual(deadline, before+85)
            c.execute('UPDATE pilot.attempts SET retry_at=?',(time.time()-1,))
        f.sync()
        self.assertEqual(f.states(), {'$one': 'accepted'})
        self.assertEqual(f.sent, [f.sent[0]]*2)
        self.assertEqual(len(f.calls), 1)

    def test_conflicting_429_is_never_retried(self):
        f = self.f
        with self.assertRaises(ValueError):
            self.reject_put({'errcode': 'M_LIMIT_EXCEEDED', 'event_id': '$maybe'})
        self.restart()
        f.sync()
        self.assertEqual(f.states(), {'$one': 'unknown'})
        self.assertEqual(len(f.sent), 1)

    def test_failed_429_commit_does_not_replay_or_stall_next_turn(self):
        f = self.f
        with store.db(f.tree, write=True, pilot=True) as c:
            c.execute("""CREATE TRIGGER pilot.fail_retry BEFORE UPDATE OF retry_at ON attempts
                         BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.reject_put({'errcode': 'M_LIMIT_EXCEEDED', 'retry_after_ms': 65000})
        self.assertEqual(f.states(), {'$one': 'unknown'})
        self.assertEqual(store.status(f.tree)['held'], 1)
        self.assertIsNone(self.outbox()['accepted'])
        f.sync(event('one'), event('two'))
        f.p.tick()
        f.sync()
        self.assertEqual(f.states(), {'$one': 'unknown', '$two': 'accepted'})
        self.assertEqual(len(f.calls), 2)
        self.assertEqual([body['m.relates_to']['m.in_reply_to']['event_id'] for _, body in f.sent],
                         ['$one', '$two'])

    def test_outbox_replaced_during_policy_check_never_authorizes_write(self):
        f = self.f
        def alter(*args):
            with store.db(f.tree, write=True) as c:
                c.execute("UPDATE outbox SET tx='other'")
            return False
        with patch.object(f.p, 'encryption', alter), self.assertRaises(store.DeliveryConflict):
            f.sync()
        self.assertEqual(f.states(), {'$one': 'held'})
        self.assertFalse(f.sent)

    def test_invalid_put_receipt_does_not_authorize_replay_after_restart(self):
        f = self.f
        f.receipt = {'event_id': ['$invalid']}
        with self.assertRaisesRegex(ValueError, 'Missing delivery receipt'):
            f.sync()
        self.restart()
        f.sync()
        self.assertEqual(f.states(), {'$one': 'unknown'})
        self.assertIsNone(self.outbox()['accepted'])
        self.assertEqual((len(f.sent), len(f.calls)), (1, 1))

    def test_duplicate_receipt_cannot_close_second_intent(self):
        f = self.f
        f.sync(event('two'))
        f.p.tick()
        with self.assertRaises(ValueError):
            f.sync()
        self.restart()
        f.sync()
        self.assertEqual(f.states(), {'$one': 'accepted', '$two': 'unknown'})
        self.assertEqual(len(f.sent), 2)
        self.assertNotEqual(f.sent[0][0], f.sent[1][0])


if __name__ == '__main__':
    unittest.main()
