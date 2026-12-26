"""Desktop runner/Telegram checks on synthetic profiles. No external services."""
import contextvars
import dataclasses
import json
import os
import types
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from desk.tests import t_focus_return_1211 as focus
from desk.tests.t_continuity_core import agent, media
import botapi
import control_watch
import runner
import telegram_inputs
import turn_pulse
from deskd import freeze, telegram_revisions


class ChannelTurns(unittest.TestCase):
    configure = focus.FocusReturn.configure
    archive = focus.fixtures.ContinuityTests.archive
    room = '-100300__topic__19'

    def setUp(self):
        focus.fixtures.ContinuityTests.setUp(self)
        self.config = self.configure()
        tg = self.config['telegram']
        tg.update(allow_from='listed', allowed_ids=['18'])
        self.cfg.write_text(json.dumps(self.config), encoding='utf-8')
        self.bot.refresh_admission(tg)
        self.bot.rooms.account = '99'
        freeze.bind(self.base, 99)
        self.adapter.media_sender = runner.deliver_one_media
        self.enterContext(patch.multiple(runner, _agent=agent, _tree=self.base,
                        _desks=self.desks, _desk=self.desks.default, _bot=self.bot,
                        _continuity=self.adapter, _life=None, _restart_wanted=[False]))
        self.enterContext(patch.object(agent, 'UNDELIVERED_MEDIA_PATH', self.base/'missing.json'))

    def ingest(self, sender=18):
        self.bot._ingest({'message':{'message_id':82, 'text':'Original message',
            'from':{'id':sender, 'first_name':'Sender'}, 'date':1700000000,
            'reply_to_message':{'from':{'id':99}}, 'chat':{'id':-100300,'type':'supergroup'},
            'message_thread_id':19,'is_topic_message':True}})
        self.assertEqual(self.bot.pop_pending(), self.room)

    def stage(self, sender=18):
        self.ingest(sender)
        batch = telegram_inputs.select(runner, self.room)
        ctx = agent.ChannelContext(chat_id=self.room, principal_id=str(sender), owner=sender==42,
                      known=True, addressed=True, is_dm=False, **telegram_inputs.origin_fields(batch[0]))
        with (telegram_inputs.activation(runner,batch), self.adapter.telegram_input(batch[0]['record'])):
            run = agent._create_durable_run(ctx=ctx, kind='chat_turn', goal='Topic test', conversation='test')
        self.rid = run.run_id
        item = agent._media_spool().resolve_outbound_bytes(b'original', kind='document', filename='report.txt',
                        target_chat_id=self.room, scope='group', reply_to_message_id=None)
        self.file = dataclasses.replace(item, run_id=self.rid)
        self.plan = self.adapter.prepare_telegram_text(self.rid, self.room, 'ab'*2200, media_queue_ids=[item.queue_id])
        agent._media_spool().enqueue(self.file)
        self.assertEqual(len(self.plan['chunks']),2)

    def restart(self):
        self.manager.recover()
        agent._MEDIA_SPOOL = media.MediaSpool(self.base / 'media')
        self.adapter.resume_due()
        self.adapter.resume_due()

    def test_restart_sends_only_the_rest_to_the_saved_topic_then_the_file(self):
        self.stage(42)
        first = self.plan['chunks'][0]
        agent.run_delivery_text_chunk_accepted(self.rid, index=0, delivery_key=first['delivery_key'], message_id='91')
        self.bot._topic_names[('-100300', 20)] = 'Recent topic'
        self.restart()
        self.bot.client.call.assert_called_once_with('sendMessage',chat_id='-100300',message_thread_id=19,
                                                   text=self.plan['chunks'][1]['text'])
        self.bot.client.upload.assert_called_once()
        self.assertEqual(self.bot.client.upload.call_args.kwargs['message_thread_id'],19)
        self.assertEqual(agent._delivery_evidence(self.rid)['message_ids'],['91','123'])
        self.assertEqual(self.manager.manifest(self.rid)['status'],'done')
        self.assertFalse(self.archive('window'))

    def test_revocation_while_preparing_first_part_blocks_text_and_file(self):
        self.stage()
        def revoke(client, params):
            self.config['telegram']['allowed_ids'] = []
            self.cfg.write_text(json.dumps(self.config),encoding='utf-8')
            return client.call
        with patch.object(type(self.bot.client),'prepare_message', revoke,create=True):
            self.assertFalse(self.adapter.deliver_telegram_plan(self.plan))
        self.restart()
        self.bot.client.call.assert_not_called()
        self.bot.client.upload.assert_not_called()
        self.assertEqual(len(agent._delivery_evidence(self.rid)['pending_text_chunks']),2)

    def test_live_nested_hand_rechecks_origin_without_a_resume_snapshot(self):
        self.stage()
        context = self.manager.context(self.rid)
        channel, _ = agent._load_exact_run_channel(self.manager, context)
        runtime = types.SimpleNamespace(channel=channel,
            plan=types.SimpleNamespace(context=context, run_id=self.rid))
        from telegram_retry import DeliveryCancelled
        with self.adapter.telegram_input({'selected': True}):
            agent._AgentResumeRuntime._validate_current_authority(runtime)
            self.config['telegram']['allowed_ids'] = []
            self.cfg.write_text(json.dumps(self.config),encoding='utf-8')
            with self.assertRaises(DeliveryCancelled):
                agent._AgentResumeRuntime._validate_current_authority(runtime)

    def test_owner_private_or_window_only_between_stages(self):
        inbox = self.base / 'memory/.control/desk_inbox'
        processed = inbox / 'processed'
        processed.mkdir(parents=True,exist_ok=True)
        for key in ('a','b'):
            (inbox / (key+'.md')).write_text(key,encoding='utf8')
        self.bot._enqueue('42')
        with (patch.dict(os.environ,PRAXIS_NIGHT_HANDOVER='off',PRAXIS_SLEEP_CYCLE='on'),
              patch.object(runner,'_set_busy'), patch.object(runner,'_SEALED',False),
              patch.object(runner,'_handle_note') as handle):
            self.assertFalse(runner._night_handover('identity'))
            os.environ['PRAXIS_NIGHT_HANDOVER']='owner'
            self.assertTrue(runner._night_handover('identity'))
            handle.assert_called_once_with(processed/'a.md','a',processed)
            self.assertTrue((inbox/'b.md').is_file())
            self.assertEqual(self.bot.pop_pending(),'42')

    def test_closed_parent_cannot_send(self):
        self.stage()
        self.manager.append_event(self.rid,'tool_failed',call_id='delivery:'+self.rid,tool='telegram.deliver')
        self.assertFalse(self.adapter.deliver_telegram_plan(self.plan))
        self.bot.client.call.assert_not_called()

    def test_replaced_account_or_deleted_origin_hold(self):
        self.stage()
        with patch.object(self.bot,'me',{'id':100}):
            self.assertFalse(self.adapter.deliver_telegram_plan(self.plan))
        telegram_revisions.before(self.base,'99',self.room,'82',-1)
        self.assertFalse(self.adapter.deliver_telegram_plan(self.plan))
        self.bot.client.call.assert_not_called()

    def test_thaw_does_not_republish_old_intent(self):
        self.stage()
        for command in (True,False):
            before = freeze.state(self.base,self.room)
            self.assertTrue(freeze.state(self.base,self.room,dict(key=before['key'],rev=before['rev'],
                frozen=command,id='test-freeze-'+str(command)))['ok'])
        freeze.finish(self.base,99,freeze.pending(self.base,99))
        self.assertFalse(freeze.blocked(self.base,self.room,account=99))
        self.assertFalse(self.adapter.deliver_telegram_plan(self.plan))
        self.bot.client.call.assert_not_called()

    def test_actual_turn_unknown_second_part_stays_held_one_private_notice(self):
        self.ingest()
        def turn(chat,convo,speaker,ctx,**kwargs):
            run = agent._create_durable_run(ctx=ctx,kind='chat_turn',goal='topic',conversation=convo)
            self.rid = run.run_id
            return types.SimpleNamespace(text='ab'*2200, run_id=self.rid, deferred=False, failed=False, outbound=[])
        self.bot.client.call.side_effect = [{'message_id':314}, TimeoutError('lost')]
        with (patch.multiple(runner,_run_turn=turn,_room_title=Mock(return_value='Topic'),
                            _last_n=Mock(return_value=10),_telegram_media_refs=Mock(return_value=([],[])),
                            _set_busy=Mock(),_compact=Mock()),patch.object(turn_pulse,'TurnPulse'),
              patch.object(control_watch,'delivery',return_value=nullcontext(True))):
            runner.handle_bot(self.room)
        self.adapter.deliver_pending_text()
        self.assertEqual(self.bot.client.call.call_count,2)
        self.assertEqual(agent._delivery_evidence(self.rid)['accepted_text_indices'],[0])
        notice, = self.archive('window')
        self.assertTrue(notice['system'])
        self.assertEqual(notice['display_notice']['values'], dict(run=self.rid, first='314', count=1,total=2,next=2))
        self.assertNotIn(self.room,json.dumps(notice))
        self.assertNotIn('ababab',json.dumps(notice))

    def test_owner_urgent_oldest_and_tail_make_progress_under_load(self):
        seen = []
        for room in ('-1','-2','-3','-4','42'):
            self.bot._enqueue(room)
        def handle(room):
            seen.append(room)
            self.bot._enqueue('-99',urgent=True)
            self.bot._enqueue('42')
        with patch.object(runner,'handle_bot',side_effect=handle):
            for index in range(5):
                runner._telegram_slice()
                seen.append('tail')
        self.assertEqual(seen[:3],['42','-1','tail'])
        self.assertEqual(seen.count('42'),5)
        self.assertEqual(seen.count('tail'),5)
        self.assertEqual([x for x in seen if x not in ('42','-99','tail')],['-1','-2','-3','-4'])

    def test_sleep_lends_stack_at_completed_stage_not_its_context(self):
        import sleep, night_memory
        self.bot._enqueue('-2')
        self.bot._enqueue('42')
        marker = contextvars.ContextVar('private',default='empty')
        token = marker.set('night')
        self.addCleanup(marker.reset,token)
        seen=[]
        def reply(room):
            seen.append((room,marker.get()))
            marker.set('chat')
        def offer(stage):
            if stage=='night_memory': raise sleep.NightInterrupted(stage)
            result = runner._night_handover(stage)
            seen.append((stage, marker.get()))
            return result
        with (patch.dict(os.environ,PRAXIS_NIGHT_HANDOVER='owner',PRAXIS_SLEEP_CYCLE='on'),
              patch.object(runner,'handle_bot',side_effect=reply),patch.object(runner,'_set_busy'),
              patch.object(sleep,'STATE_PATH',self.base/'night.json'),patch.object(sleep,'_journal'),
              patch.object(sleep.appetite,'background_hold',return_value=None),
              patch.object(sleep.consolidate,'run') as later,
              patch.multiple(night_memory,resolve_fold_offers=Mock(return_value={}),receipt=Mock(),
                             gnome_compact_audit=Mock(),gnome_contradiction_audit=Mock(),
                             freshness_candidates=Mock(return_value=[]),verify_pass=Mock(return_value={}),
                             receipts=Mock(return_value=[]),night_report=Mock(return_value='ok')),
              patch('runs_nightly.night_pass',return_value={})):
            self.assertEqual(sleep.run_scheduled(handover=offer),'interrupted')
            night_memory.resolve_fold_offers.assert_called_once()
            later.assert_not_called()
        self.assertEqual(seen,[('42','empty'),('fold_offers','night'),('verify','night')])
        self.assertEqual(self.bot.pop_pending(),'-2')
        self.assertIsNone(self.bot.pop_pending())
