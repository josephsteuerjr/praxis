"""Desktop transport: real WAL, spool, archive and HTTP receipt layer; no network."""
import dataclasses
import json
import types
import unittest
from unittest import mock

from desk.tests import t_focus_return_1211 as focus
from desk.tests.t_continuity_core import agent, media, transport
import botapi
import runner
from telegram_retry import Cooldown


class MediaRecovery(unittest.TestCase):
    setUpFixture = focus.fixtures.ContinuityTests.setUp
    configure = focus.FocusReturn.configure
    create = focus.FocusReturn.create
    archive = focus.fixtures.ContinuityTests.archive

    def setUp(self):
        self.setUpFixture()
        self.config = self.configure()
        self.adapter.telegram = lambda: runner._bot
        self.adapter.media_sender = runner.deliver_one_media
        self.enterContext(mock.patch.multiple(runner, _agent=agent, _desks=self.desks,
                                              _desk=self.desks.default, _bot=self.bot,
                                              _continuity=self.adapter))
        self.enterContext(mock.patch.object(agent, 'UNDELIVERED_MEDIA_PATH',
                                            self.base / 'undelivered.json'))

    def stage(self, count=1, *, room='42', live=False):
        run = focus.fixtures.ContinuityTests.create(self) if room == 'window-abcdef12' else self.create(room)
        self.rid, self.room = run.run_id, room
        self.items = [dataclasses.replace(agent._media_spool().resolve_outbound_bytes(
            b'untouched-' + bytes([i]), kind='document', filename=f'file{i}.txt',
            target_chat_id=room, scope='owner', reply_to_message_id=None,
            caption=f'original {i} (id 888)'), run_id=self.rid) for i in range(count)]
        self.qid = self.items[0].queue_id
        if not live:
            agent.run_delivery_started(self.rid, chat_id=room, text_chars=0,
                                       media_count=count, media_queue_ids=[i.queue_id for i in self.items])
            for item in self.items:
                agent._media_spool().enqueue(item)

    def live(self):
        return runner._deliver_outbound(types.SimpleNamespace(run_id=self.rid, outbound=self.items), self.room)

    def restart(self):
        self.manager.recover()
        agent._MEDIA_SPOOL = media.MediaSpool(self.base / 'media')
        self.adapter.resume_due()
        self.adapter.resume_due()

    def record(self, i=0):
        folder = agent._media_spool().root / 'outbox-ledger'
        return json.loads((folder / (self.items[i].queue_id + '.json')).read_bytes())

    def evidence(self):
        return agent._delivery_evidence(self.rid)

    def refused(self):
        self.assertEqual(self.record()['state'], 'failed')
        self.assertEqual(self.evidence()['refused_media_queue_ids'], [self.qid])
        self.assertEqual(self.evidence()['composite_receipt']['media_count'], 0)
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'done')
        self.assertIn('State: `failed`', (self.manager.path(self.rid) / 'RECAP.md').read_text(encoding='utf-8'))
        self.bot.client.upload.assert_called_once()

    def test_403_on_recovery_is_not_delivery(self):
        self.stage()
        self.bot.client.upload.side_effect = botapi.BotApiError('sendDocument', 403, 'blocked')
        self.adapter.resume_due()
        self.restart()
        self.refused()

    def test_403_receipt_precedes_missing_wal_then_retry_reads_it(self):
        self.stage(live=True)
        self.bot.client.upload.side_effect = botapi.BotApiError('sendDocument', 403, 'blocked')
        with mock.patch.object(agent, 'run_delivery_media_result', side_effect=OSError('WAL')):
            self.assertEqual(self.live(), 0)
        self.assertEqual(self.record()['state'], 'pending')
        self.restart()
        self.refused()

    def test_403_missing_spool_close_reconciles_from_terminal_run(self):
        self.stage(live=True)
        self.bot.client.upload.side_effect = botapi.BotApiError('sendDocument', 403, 'blocked')
        with mock.patch.object(agent._media_spool(), 'fail', side_effect=OSError('ledger')):
            self.assertEqual(self.live(), 0)
        self.assertEqual(self.record()['state'], 'pending')
        self.restart()
        self.refused()

    def test_accepted_missing_spool_close_reuses_exact_wal_id(self):
        self.stage(live=True)
        with mock.patch.object(agent._media_spool(), 'discard', side_effect=OSError('ledger')):
            self.assertEqual(self.live(), 1)
        self.restart()
        self.assertEqual(self.record()['result']['message_id'], '124')
        self.bot.client.upload.assert_called_once()

    def test_recovered_ok_uses_id_not_localized_sentence(self):
        self.stage()
        with mock.patch.object(self.bot.contacts, 'label', return_value='name (id 666)'):
            self.restart()
        self.assertEqual(self.record()['result']['message_id'], '124')
        self.assertEqual(self.evidence()['media_message_ids'], {self.qid: '124'})
        self.bot.client.upload.assert_called_once()

    def test_window_log_is_idempotent_across_lost_wal(self):
        self.stage(room='window-abcdef12', live=True)
        with mock.patch.object(agent, 'run_delivery_media_result', side_effect=OSError('WAL')):
            self.assertEqual(self.live(), 0)
        self.assertEqual(len(self.archive(self.room)), 1)
        runner._desks = transport.Desks(self.base, 'Local owner', 'Hélène')
        self.restart()
        rows = self.archive(self.room)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['message_id'], self.record()['result']['message_id'])
        self.assertEqual(rows[0]['text'], self.items[0].caption)
        self.assertEqual((self.base / rows[0]['media_path']).read_bytes(), b'untouched-\0')
        self.bot.client.upload.assert_not_called()

    def test_missing_bot_never_switches_to_window(self):
        self.stage(live=True)
        with mock.patch.object(runner, '_bot', None):
            self.assertEqual(self.live(), 0)
            self.restart()
        self.assertEqual(self.archive('window'), [])
        self.assertEqual(self.record()['media_reason'], 'channel_unavailable')
        self.assertFalse(self.evidence()['ready'])
        self.restart()
        self.bot.client.upload.assert_called_once()

    def test_identity_changed_before_live_and_recovery(self):
        self.stage(live=True)
        self.config['telegram']['bot_token'] = 'different'
        self.cfg.write_text(json.dumps(self.config), encoding='utf-8')
        self.assertEqual(self.live(), 0)
        self.restart()
        self.bot.client.upload.assert_not_called()
        self.assertEqual(self.record()['state'], 'pending')
        self.assertEqual(self.record()['media_reason'], 'authority')

    def test_wrong_target_is_never_substituted(self):
        self.stage(live=True)
        self.items[0] = agent._media_spool().resolve_outbound_bytes(
            b'private', kind='document', filename='secret.txt', target_chat_id='43',
            scope='owner', reply_to_message_id=None)
        self.items[0] = dataclasses.replace(self.items[0], run_id=self.rid)
        self.assertEqual(self.live(), 0)
        self.restart()
        self.bot.client.upload.assert_not_called()
        self.assertFalse(self.evidence()['ready'])

    def test_lost_http_never_resends_and_does_not_starve_another_file(self):
        self.stage(2, live=True)
        self.bot.client.upload.side_effect = [TimeoutError('lost response'), {'message_id': 125}]
        self.assertEqual(self.live(), 1)
        self.restart()
        self.assertEqual(self.bot.client.upload.call_count, 2)
        self.assertEqual(self.record(1)['result']['message_id'], '125')
        self.assertEqual(self.record()['state'], 'pending')
        self.assertEqual(self.record()['media_reason'], 'unconfirmed')
        self.assertEqual(self.evidence()['pending_media_queue_ids'], [self.qid])

    def test_no_transport_record_after_started_is_not_safe_to_resend(self):
        self.stage()
        agent.run_delivery_media_started(self.rid, self.qid)
        self.restart()
        self.bot.client.upload.assert_not_called()
        self.assertEqual(self.record()['media_reason'], 'unconfirmed')
        self.assertFalse(self.evidence()['ready'])

    def test_cancel_before_recovery_prevents_send(self):
        self.stage()
        self.manager.request_cancel(self.rid, actor='owner', reason='stop')
        self.restart()
        self.bot.client.upload.assert_not_called()
        self.assertEqual(self.record()['state'], 'pending')
        self.assertFalse(self.evidence()['ready'])

    def cooldown(self, interrupt=lambda: None):
        now = [0.0]
        def wait(seconds):
            now[0] += seconds
            interrupt()
        self.bot._cooldown = Cooldown(wait=wait, clock=lambda: now[0])
        self.bot.client.upload.side_effect = [botapi.BotApiError('sendDocument', 429, 'slow down', 1),
                                              {'message_id': 222}]

    def test_recovery_retries_only_explicit_429(self):
        self.stage()
        self.cooldown()
        self.restart()
        self.assertEqual(self.record()['result']['message_id'], '222')
        self.assertEqual(self.bot.client.upload.call_count, 2)

    def test_429_rechecks_owner_before_retry(self):
        self.stage(live=True)
        self.cooldown(lambda: self.cfg.write_text('{"owner":{"name":"new"}}', encoding='utf-8'))
        self.assertEqual(self.live(), 0)
        self.restart()
        self.bot.client.upload.assert_called_once()
        self.assertFalse(self.evidence()['ready'])

    def test_partial_enqueue_at_actual_boot(self):
        self.stage(2, live=True)
        focus.fixtures.ContinuityTests._checkpoint(
            self, self.manager.context(self.rid), iteration=1, system='system',
            messages=[dict(role='user', content='send report')], tools=[], outbound=self.items)
        self.adapter.prepare_telegram_text(self.rid, self.room, 'Report',
                                           media_queue_ids=[item.queue_id for item in self.items])
        agent._media_spool().enqueue(self.items[0])
        self.bot.client.upload.side_effect = [{'message_id': 71}, {'message_id': 72}]
        agent.recover_durable_state()
        self.adapter.resume_due()
        self.adapter.resume_due()
        self.bot.client.call.assert_called_once()
        self.assertEqual(self.bot.client.upload.call_count, 2)
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'done')
        self.assertEqual({self.record(i)['result']['message_id'] for i in (0, 1)}, {'71', '72'})

    def test_window_and_file_survive_a_crash_before_either(self):
        self.stage(room='window-abcdef12', live=True)
        envelope = types.SimpleNamespace(run_id=self.rid, outbound=self.items)
        self.assertEqual(runner._stage_outbound(envelope, self.room, boundary_text='Report'), self.items)
        self.restart()
        self.assertEqual([row['text'] for row in self.archive(self.room)], ['Report', self.items[0].caption])
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'done')

    def test_mixed_turn_accepts_text_before_file_after_lost_text_wal(self):
        self.stage(live=True)
        plan = self.adapter.prepare_telegram_text(self.rid, self.room, 'Report', media_queue_ids=[self.qid])
        envelope = types.SimpleNamespace(run_id=self.rid, outbound=self.items)
        runner._stage_outbound(envelope, self.room, intent_prepared=True)
        with mock.patch.object(agent, 'run_delivery_text_chunk_accepted', side_effect=OSError('WAL')):
            self.assertFalse(self.adapter.deliver_telegram_plan(plan))
            self.assertEqual(self.adapter.deliver_pending_media(), 0)
            self.bot.client.upload.assert_not_called()
        self.restart()
        self.bot.client.call.assert_called_once()
        self.bot.client.upload.assert_called_once()
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'done')

    def test_unconfirmed_text_keeps_file_in_queue(self):
        self.stage(live=True)
        self.adapter.prepare_telegram_text(self.rid, self.room, 'Report', media_queue_ids=[self.qid])
        runner._stage_outbound(types.SimpleNamespace(run_id=self.rid, outbound=self.items),
                               self.room, intent_prepared=True)
        self.bot.client.call.side_effect = TimeoutError('ambiguous')
        self.restart()
        self.bot.client.call.assert_called_once()
        self.bot.client.upload.assert_not_called()
        self.assertEqual(self.record()['media_reason'], 'waiting_text')

    def test_freeze_prevents_start_without_stranding_the_file(self):
        self.stage(live=True)
        with mock.patch('deskd.freeze.blocked', return_value=True):
            self.assertEqual(self.live(), 0)
        self.bot.client.upload.assert_not_called()
        self.assertEqual(self.evidence()['started_media_queue_ids'], [])
        self.restart()
        self.bot.client.upload.assert_called_once()

    def test_media_only_reply_hand_run_is_not_closed_as_silence(self):
        source = self.base / 'report.txt'
        source.write_text('Report', encoding='utf-8')
        def voice(*args, **kwargs):
            agent._stage_turn_media(source, kind='document')
            return ''
        ctx = agent.ChannelContext(chat_id='42', principal_id='42', owner=True,
                                   known=True, addressed=True, is_dm=True)
        with (mock.patch.object(agent.llm, 'configured', return_value=True),
              mock.patch.object(agent.work_loop, 'reply_hand_enabled', return_value=True),
              mock.patch.object(agent, '_voice', side_effect=voice)):
            envelope = agent.voice_turn_envelope('42', 'send report', 'Owner', ctx=ctx)
        self.assertEqual(len(envelope.outbound), 1)
        self.assertEqual(runner._deliver_outbound(envelope, '42'), 1)
        self.assertFalse(agent._delivery_evidence(envelope.run_id)['silent'])
        self.bot.client.upload.assert_called_once()

    def test_wrong_bot_or_connecting_bot_cannot_claim_file(self):
        self.stage(live=True)
        bot = botapi.BotTransport(agent, self.base, types.SimpleNamespace(),
                                  {'telegram': {'owner_id': '42', 'bot_token': 'replacement'}})
        bot.me = {'id': 88}
        bot.client = mock.Mock()
        with mock.patch.object(runner, '_bot', bot):
            self.assertEqual(self.live(), 0)
            bot.client.upload.assert_not_called()
        with mock.patch.object(self.bot, 'me', {}):
            self.adapter.resume_due()
            self.assertEqual(self.evidence()['started_media_queue_ids'], [])
        self.restart()
        self.bot.client.upload.assert_called_once()

    def test_429_owner_cancel_stops_before_retried_upload(self):
        self.stage(live=True)
        self.cooldown(lambda: self.manager.request_cancel(self.rid, actor='owner', reason='stop'))
        self.assertEqual(self.live(), 0)
        self.restart()
        self.bot.client.upload.assert_called_once()
        self.assertFalse(self.evidence()['ready'])
        self.assertEqual(self.record()['state'], 'pending')
