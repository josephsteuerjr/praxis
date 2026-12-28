"""One private tree, real SQLite and MIME, synthetic SMTP/IMAP and owner turn."""
from contextlib import ExitStack
import datetime as dt
from email.message import EmailMessage
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import agent
import frame_language
import mailer
import mailroom
import scheduled_email
import tasks
from localharness import mail_pilot
from localharness.alarm_clock import AlarmClock


class MailPilotTests(unittest.TestCase):
    def setUp(self):
        s = ExitStack()
        self.addCleanup(s.close)
        self.root = Path(s.enter_context(tempfile.TemporaryDirectory()))
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'lang':'zh','agent':{'frame_language':'fr'}}), encoding='utf8')
        s.enter_context(patch.dict(os.environ, {
            'PRAXIS_EMAIL_ADDR':'me@example.invalid', 'PRAXIS_EMAIL_PASS':'dummy-only',
            'PRAXIS_SMTP_HOST':'smtp.example.invalid', 'PRAXIS_IMAP_HOST':'imap.example.invalid',
            'HELENE_CONFIG':str(self.config), 'PRAXIS_EMAIL_AUTONOMOUS':'1',
            'HELENE_MAIL_POLL':'1', 'HELENE_MAIL_SCHEDULE':'1'}))
        s.enter_context(patch.object(mailroom,'MAILBOX',self.root / 'memory/mailbox.json'))
        s.enter_context(patch.object(tasks,'TASKS',self.root / 'memory/tasks.json'))
        s.enter_context(patch.object(agent,'TOOL_IMPL',dict(agent.TOOL_IMPL)))
        s.enter_context(patch.object(agent,'OWNER_TOOLS',list(agent.OWNER_TOOLS)))
        self.stamp = Mock(return_value='fixture_profile')
        continuity = SimpleNamespace(agent=agent, owner_stamp=self.stamp, verify_delivery_owner=Mock())
        continuity.alarm_clock = AlarmClock(continuity,tasks)
        s.enter_context(patch.object(agent,'_helene_continuity',continuity,create=True))
        s.enter_context(patch.object(agent.run_context,'current_run',return_value=SimpleNamespace(
            kind='chat_turn', scope='owner', delivery_chat_id='window', run_id='mock', work_id='')))
        self.owner = s.enter_context(patch.object(agent,'_is_human_owner',return_value=True))
        self.ctx = agent.ChannelContext(is_dm=True,owner=True,chat_id='window')
        s.callback(agent._TURN_CHANNEL.reset, agent._TURN_CHANNEL.set(self.ctx))
        s.enter_context(patch.object(mailer.ssl,'create_default_context',return_value=None))
        self.smtp = s.enter_context(patch.object(mailer,'SMTP_SSL'))
        self.session = self.smtp.return_value.__enter__.return_value
        self.session.send_message.return_value = {}
        self.imap = s.enter_context(patch.object(mailer,'IMAP4_SSL'))
        self.start = s.enter_context(patch.object(mail_pilot.MailPilot,'_start'))
        s.enter_context(patch.object(mail_pilot.atexit,'register'))
        self.stop = SimpleNamespace(stopped=Mock(return_value=False),paused=Mock(return_value=False))
        self.now = dt.datetime(2031,1,1,tzinfo=dt.timezone.utc).timestamp()
        self.kw = dict(id='letter_01', when='2031-01-01T05:00:00+04:00', to='you@example.invalid',
                       subject='Ж {subject} $&', body='Bonjour\n  # {body} 文')

    def install(self):
        self.pilot = mail_pilot.install(agent,self.root,self.stop,restarting=lambda:False)
        self.assertIsNotNone(self.pilot)
        self.ledger = self.pilot.ledger
        self.ledger.clock = lambda:self.now

    def call(self, action, **kwargs):
        return json.loads(agent.TOOL_IMPL['scheduled_email'](action,**kwargs))

    def status(self):
        return self.call('status', id=self.kw['id'])

    def due(self):
        self.install()
        self.assertEqual(self.call('schedule', **self.kw)['state'], 'pending')
        self.now += 3600

    def tick(self):
        self.ledger.tick(self.pilot.can_send)

    def test_legacy_flag_and_reminders_never_authorize_smtp(self):
        row = tasks.add('email','Unsent',target='x@example.invalid')
        before = tasks.TASKS.read_bytes()
        with patch.dict(os.environ, {'HELENE_MAIL_POLL':'0','HELENE_MAIL_SCHEDULE':'0'}):
            self.assertIsNone(mail_pilot.install(agent,self.root,self.stop,restarting=lambda:False))
            self.start.assert_not_called()
            self.assertNotIn('scheduled_email',agent.TOOL_IMPL)
        self.install()
        self.tick()
        self.assertEqual(tasks.due(),[row])
        self.assertEqual(tasks.TASKS.read_bytes(),before)
        self.smtp.assert_not_called()
        self.imap.assert_not_called()

    def test_import_and_scheduled_delivery_have_separate_clocks(self):
        self.install()
        jobs = {name: (fn, interval) for name, fn, interval in
                (call.args for call in self.start.call_args_list)}
        self.assertEqual(set(jobs), {'mail-import', 'mail-send'})
        self.assertEqual(jobs['mail-import'], (self.pilot.poll, 120))
        send, interval = jobs['mail-send']
        self.assertEqual(interval, 15)
        with patch.object(self.ledger, 'tick') as tick:
            send()
            tick.assert_called_once_with(self.pilot.can_send)
        self.imap.assert_not_called()
        self.smtp.assert_not_called()

    def test_read_only_import_preview_and_mail_read_do_not_send(self):
        self.install()
        self.assertEqual(self.start.call_count,2)
        msg = EmailMessage()
        msg['Message-ID'] = '<test@example.invalid>'
        msg.set_content('<p>'+'Z'*13000+'</p>', subtype='html')
        msg.add_attachment('not the body',filename='example.txt')
        remote = self.imap.return_value
        remote.select.return_value = ('OK',[b'1'])
        remote.response.side_effect = lambda key: (key, [b'4' if key == 'UIDVALIDITY' else None])
        raw = msg.as_bytes()
        remote.uid.side_effect = [('OK',[b'9']),
                                  ('OK',[(b'1 (UID 9 BODY[] {%d}' % len(raw),raw), b')']),
                                  ('OK',[b'9']), ('NO',[])]
        self.stop.paused.return_value = True
        self.pilot.poll()
        self.imap.assert_not_called()
        self.stop.paused.return_value = False
        self.pilot.poll()
        remote.select.assert_called_once_with('INBOX',readonly=True)
        remote.uid.assert_called_with('FETCH','9','(UID BODY.PEEK[])')
        remote.fetch.assert_not_called()
        entry, = self.call('inbox')['items']
        self.assertTrue(entry['preview_truncated'])
        self.assertTrue(entry['body_truncated'])
        self.assertEqual(entry['body_chars'],13000)
        self.assertEqual(entry['attachment_name_count'],1)
        self.assertEqual(entry['subject'],frame_language.catalog('fr')['mail.result.no_subject'])
        result = agent.tool_mail_read(entry['hash'])
        self.assertIn('12000',result)
        self.assertNotIn('not the body',result)
        self.assertTrue(mailroom.set_draft(entry['hash'],'still here'))
        self.pilot.poll()
        self.assertEqual(self.call('inbox')['last_poll']['added'],0)
        self.assertEqual(mailroom.get(entry['hash'])['draft'],'still here')
        with self.assertRaises(mailer.imaplib.IMAP4.error):
            self.pilot.poll()
        self.assertIn('error',self.call('inbox')['last_poll'])
        self.smtp.assert_not_called()

    def test_malformed_archive_is_never_replaced(self):
        self.install()
        mailroom.MAILBOX.parent.mkdir(exist_ok=True,parents=True)
        mailroom.MAILBOX.write_bytes(b'{broken')
        with self.assertRaises(ValueError):
            mailroom.ingest([{'body':'ok'}])
        self.assertIn('error',self.call('inbox'))
        self.assertEqual(mailroom.MAILBOX.read_bytes(),b'{broken')

    def test_private_conversation_and_nonempty_future_payload_required(self):
        self.install()
        self.owner.return_value = False
        self.assertIn('error',self.call('schedule',**self.kw))
        self.owner.return_value = True
        with patch.object(agent,'_TURN_CHANNEL') as channel:
            channel.get.return_value=agent.ChannelContext(is_dm=False,owner=True)
            self.assertIn('error',self.call('list'))
        with patch.dict(os.environ,{'PRAXIS_EMAIL_AUTONOMOUS':'0'}):
            self.assertIn('error',self.call('schedule',**self.kw))
        for changes in ({'when':'2031-01-01T09:00'}, {'when':'2029-01-01T09:00Z'},
                        {'subject':'bad\nheader'}, {'to':'a@b,c@d'}, {'body':''}, {'id':'abc'}):
            self.assertIn('error', self.call('schedule', **{**self.kw,**changes}))
        self.assertFalse(self.call('list')['items'])
        self.smtp.assert_not_called()

    def test_idempotent_schedule_and_receipt_after_restart(self):
        self.install()
        offered = {t['name']:t for t in agent.catalog_tools_for(self.ctx)}
        self.assertEqual(offered['scheduled_email']['description'],frame_language.catalog('fr')['native.mail.schedule'])
        self.assertTrue(self.call('schedule',**self.kw)['created'])
        self.assertFalse(self.call('schedule',**self.kw)['created'])
        self.assertEqual(self.call('schedule',**{**self.kw,'body':'different'})['error'],'intent_conflict')
        self.now += 3599
        self.tick()
        self.smtp.assert_not_called()
        self.now += 1
        self.tick()
        self.assertEqual(self.call('schedule',**self.kw)['state'],'accepted')
        self.assertFalse(self.call('cancel',id=self.kw['id'])['cancelled'])
        self.ledger = scheduled_email.ScheduledEmailLedger(self.root,clock=lambda:self.now,owner_stamp=self.stamp)
        self.ledger.recover()
        self.tick()
        self.session.send_message.assert_called_once()
        msg = self.session.send_message.call_args.args[0]
        self.assertEqual(str(msg['To']), self.kw['to'])
        self.assertEqual(str(msg['Subject']), self.kw['subject'])
        self.assertEqual(msg.get_content(),self.kw['body']+'\n')
        self.assertEqual([event['state'] for event in self.status()['events']],['pending','in_flight','accepted'])
        self.assertNotIn(b'dummy-only',self.ledger.path.read_bytes())

    def test_cancellation_during_login_wins(self):
        self.due()
        self.session.login.side_effect = lambda *args:self.call('cancel',id=self.kw['id'])
        self.tick()
        self.tick()
        self.session.send_message.assert_not_called()
        self.assertEqual(self.status()['state'],'cancelled')

    def test_pause_or_flag_revocation_before_data_and_sender_change(self):
        self.due()
        self.session.login.side_effect=lambda *args:setattr(self.stop.paused,'return_value',True)
        self.tick()
        self.assertEqual(self.status()['state'],'pending')
        self.stop.paused.return_value=False
        self.session.login.side_effect=lambda *args:os.environ.update(HELENE_MAIL_SCHEDULE='0')
        self.tick()
        self.assertEqual(self.status()['state'],'pending')
        os.environ.update(HELENE_MAIL_SCHEDULE='1',PRAXIS_EMAIL_ADDR='other@example.invalid')
        self.tick()
        self.assertEqual(self.status()['state'],'not_sent')
        self.session.send_message.assert_not_called()

    def test_interrupted_data_is_unknown_no_replay(self):
        self.due()
        def crash(*args):
            self.assertFalse(self.call('cancel',id=self.kw['id'])['cancelled'])
            raise SystemExit(2)
        self.session.send_message.side_effect = crash
        with self.assertRaises(SystemExit):
            self.tick()
        self.assertEqual(self.status()['state'],'in_flight')
        self.ledger = scheduled_email.ScheduledEmailLedger(self.root,clock=lambda:self.now,owner_stamp=self.stamp)
        self.ledger.recover()
        self.tick()
        self.assertEqual(self.status()['state'],'unknown')
        self.session.send_message.assert_called_once()

    def test_no_language_parser_or_automatic_retries(self):
        self.due()
        self.session.send_message.side_effect = TimeoutError('Отправлено')
        self.tick()
        self.tick()
        self.assertEqual(self.status()['state'],'unknown')
        self.session.send_message.assert_called_once()
        self.kw.update(id='letter_02',when='2031-01-01T09:00:00Z')
        self.call('schedule',**self.kw)
        self.now += 86400
        self.session.login.side_effect = OSError('Отправлено')
        self.tick()
        self.tick()
        self.assertEqual(self.status()['state'],'not_sent')
        self.assertEqual(self.session.login.call_count,2)
        self.kw.update(id='letter_03',when='2031-01-04T09:00:00Z')
        self.call('schedule',**self.kw)
        self.now += 3*86400
        with patch.object(mailer,'send',return_value='Отправлено'):
            self.tick()
        self.assertEqual(self.status()['state'],'unknown')

    def test_sender_profile_cannot_be_inherited(self):
        self.due()
        self.stamp.return_value='another_profile'
        self.assertFalse(self.call('list')['items'])
        self.assertEqual(self.status()['error'],'not_found')
        self.tick()
        self.smtp.assert_not_called()
        self.stamp.return_value='fixture_profile'
        self.assertEqual(self.status()['events'][-1]['detail'],'owner_changed')


class WindowMail(unittest.TestCase):
    def test_real_alarm_authority_and_tool_dispatch(self):
        # Real owner note, durable run, tool loop and receipts; scripted model.
        script = r'''
from pathlib import Path
import sys, os, json
sys.path.insert(0,sys.argv[1])
from t_two_errands_2612 import start, call, feedback, STAMP
from unittest.mock import patch
base=Path.cwd()
responses=[]
def provider(*args,messages,tools,**kwargs):
    assert any(t['name']=='scheduled_email' for t in tools)
    if not responses:
        blocks=[call('scheduled_email','plan',action='schedule',id='owner-0001',
                     when='2099-01-01T05:00:00Z',to='x@example.invalid',subject='hello',body='world')]
    elif len(responses)==1:
        assert json.JSONDecoder().raw_decode(feedback(messages,'plan'))[0]['state']=='pending'
        blocks=[call('scheduled_email','stop',action='cancel',id='owner-0001')]
    else:
        assert json.JSONDecoder().raw_decode(feedback(messages,'stop'))[0]['state']=='cancelled'
        blocks=[call('end_turn','end',outcome='done')]
    responses.append(blocks)
    return agent.llm.LLMResponse(stop_reason='tool_use',blocks=blocks)
os.environ.update(HELENE_MAIL_SCHEDULE='1',HELENE_MAIL_POLL='0',PRAXIS_EMAIL_AUTONOMOUS='1',
                  PRAXIS_EMAIL_ADDR='owner@example.invalid',PRAXIS_EMAIL_PASS='offline')
with patch('socket.socket.connect',side_effect=AssertionError('network')) as network:
    r=start(base,provider)
    import agent, owner_stop, tasks
    from localharness import alarm_clock, mail_pilot
    alarm_clock.AlarmClock(r._continuity,tasks).install()
    with patch.object(mail_pilot.MailPilot,'_start'):
        pilot=mail_pilot.install(agent,base,owner_stop,restarting=lambda:False)
    processed=base/'memory/.control/desk_inbox/processed'
    processed.mkdir(parents=True,exist_ok=True)
    path=processed/(STAMP.format(1)+'.md')
    path.write_text('# Alex\nSchedule and cancel the test message.',encoding='utf-8')
    r._handle_note(path,r._read_message(path),processed)
    assert len(responses)==3, (responses, r._desk.rows())
    assert pilot.ledger.status('owner-0001')['state']=='cancelled'
    network.assert_not_called()
'''
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run([sys.executable,'-B','-X','utf8','-c',script,str(Path(__file__).resolve().parent)],
                                    cwd=folder,capture_output=True,timeout=90)
            self.assertEqual(result.returncode,0,(result.stdout+result.stderr).decode('utf-8','replace'))
