"""Offline pilot: real private profile, HTTPS request shapes, projection and queue.
Only the wire and voice provider are fakes. No production configuration is read.
"""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit, parse_qs

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / d) for d in ('desk', 'helene/core')]
from deskd import matrix_store as store, freeze
from localharness import matrix_pilot as pilot
import frame_language

ROOM = '!réunion:example.invalid'
USER = '@bot:example.invalid'
FROM = '@alice:example.invalid'
OTHER = '@bob:example.invalid'
TEXT = '  Смета 🌊\n\n  3 x 5  '
ANSWER = '  Total : 15 🏠  '


def event(key, body=TEXT, sender=FROM, **extra):
    return dict(type='m.room.message', sender=sender, event_id='$'+key,
                origin_server_ts=int(time.time()*1000), content=dict(msgtype='m.text', body=body, **extra))


class PilotTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = Path(tmp.name) / 'helene.json'
        self.profile.write_text(json.dumps(dict(lang='en',agent={'frame_language':'fr'})))
        env = patch.dict(os.environ, HELENE_CONFIG=str(self.profile))
        env.start()
        self.addCleanup(env.stop)
        self.tree = self.profile.parent / 'data'
        self.path = store.pilot_config(self.tree)
        self.path.parent.mkdir(parents=True)
        self.serial = 0
        self.token = secrets.token_urlsafe(24)
        self.options = dict(profile=str(self.profile), enabled=True, homeserver='https://example.invalid',
                            user_id=USER, device_id='DEVICE', room_id=ROOM, allowed_senders=[FROM],
                            access_token=self.token)
        self.policy = [dict(type='m.room.member', state_key=USER, content={'membership':'join'}),
                       dict(type='m.room.join_rules', state_key='', content={'join_rule':'invite'})]
        self.who = dict(user_id=USER, device_id='DEVICE')
        self.receipt = {'event_id':'$accepted'}
        self.sent, self.calls, self.cursors = [], [], []
        self.events = []
        self.reply = {'type':'tool_use','name':'reply','input':{'text':ANSWER}}
        self.hook = None
        self.status = 200
        self.owner = Mock(pause_generation=Mock(return_value=None))
        llm = SimpleNamespace(chat=self.model, abandon_call=None, settle_call=None,
                              single_provider_attempt=nullcontext,bind_provider_admission=nullcontext)
        self.runner = SimpleNamespace(_agent_name='Hélène', _set_busy=Mock(), _brain_ready=lambda: True,
            _agent=SimpleNamespace(llm=llm,frame_language=frame_language),owner_stop=self.owner)
        wire = patch.object(pilot.http.client, 'HTTPSConnection', side_effect=self.connection)
        self.connection_mock = wire.start()
        self.addCleanup(wire.stop)
        self.save()
        self.p = self.launch()

    def launch(self):
        with patch.object(pilot.threading.Thread, 'start'):
            return pilot.start(self.runner, self.profile, self.tree, Mock())

    def save(self):
        self.path.write_text(json.dumps(self.options),encoding='utf8')
        self.path.chmod(0o600)

    def connection(self, host, port, **kwargs):
        self.assertEqual((host,port), ('example.invalid',None))
        connection=Mock()
        def request(method,path,body,headers):
            self.assertEqual(headers['Authorization'],'Bearer '+self.token)
            self.assertNotIn(self.token,path)
            at=urlsplit(path)
            if at.path.endswith('/sync'):
                query=parse_qs(at.query)
                self.assertEqual(json.loads(query['filter'][0])['room']['rooms'],[ROOM])
                self.cursors.append(query.get('since',[None])[0])
                self.serial+=1
                data=dict(next_batch=str(self.serial),rooms={'join':{
                    ROOM:{'timeline':{'events':self.events}},'!other:example.invalid':{'timeline':{'events':[event('foreign')]}}}})
            elif at.path.endswith('/state'):
                data=self.policy
            elif at.path.endswith('/whoami'):
                data=self.who
            else:
                self.assertEqual(method,'PUT')
                self.assertIn('/rooms/%21r%C3%A9union%3Aexample.invalid/send/m.room.message/helene-',path)
                self.sent.append((path,json.loads(body)))
                if self.receipt is None:
                    raise TimeoutError
                data=self.receipt
            connection.getresponse.return_value=SimpleNamespace(status=self.status,
                                                               read=lambda n:json.dumps(data).encode())
        connection.request.side_effect=request
        return connection

    def model(self, role, **kwargs):
        self.calls.append((role,kwargs))
        if self.hook:
            self.hook()
        return SimpleNamespace(stop_reason='tool_use', final_seen=True, blocks=[self.reply])

    def sync(self,*events):
        self.events=list(events)
        self.p.sync_once()

    def begin(self):
        self.sync(event('old','not a new turn'))
        self.p.tick()
        self.assertFalse(self.calls)
        self.sync(event('one'))

    def states(self):
        with store.db(self.tree,pilot=True) as c:
            return {r['e']:r['state'] for r in c.execute('SELECT * FROM pilot.turns')}

    def test_read_only_without_explicit_profile_account_and_sender(self):
        for field, bad in [('enabled',1),('profile',str(self.tree)),('device_id',''),
                           ('homeserver','http://example.invalid'),('homeserver','https://x@evil.invalid'),
                           ('allowed_senders',[]),('allowed_senders',[USER]),('allowed_senders','*')]:
            with self.subTest(field=field):
                with patch.dict(self.options,{field:bad}):
                    self.save()
                    self.assertIsNone(self.launch())
        self.path.unlink()
        self.assertIsNone(self.launch())
        self.assertEqual(store.status(self.tree)['mode'],'local_history')
        self.connection_mock.assert_not_called()
        self.assertNotIn(self.token,repr(self.p.cfg))

    def test_explicit_reply_recovery_and_history_isolation(self):
        self.sync(event('old','not a new turn'))
        self.sync(event('one'),event('unauthorized','private',OTHER),event('echo','unrelated',USER),
                  dict(event('file'),content={'msgtype':'m.image','body':'photo'}))
        self.p.tick()
        self.assertEqual(self.states(),{'$one':'prepared'})
        role,ask=self.calls[0]
        self.assertEqual(role,'voice')
        self.assertFalse(ask['allow_fallback'])
        self.assertEqual({t['name'] for t in ask['tools']},{'reply','stay_silent'})
        self.assertEqual(ask['system'],frame_language.catalog('fr')['matrix.pilot.turn'].format(name='Hélène'))
        self.assertEqual(ask['messages'],[dict(role='user',content=f'[Matrix · {FROM} · $one]\n{TEXT}')])
        self.assertNotIn(self.token,str(ask))
        self.assertNotIn(b'private',store.path(self.tree).read_bytes())
        self.p=self.launch()
        self.sync(event('one'))
        self.assertEqual(self.sent[0][1],{'msgtype':'m.text','body':ANSWER,
                                             'm.relates_to':{'m.in_reply_to':{'event_id':'$one'}}})
        self.assertEqual(self.states(),{'$one':'accepted'})
        self.assertEqual(self.cursors,[None,'1','2'])
        self.assertIsNone(store.cursor(self.tree,self.p.a))
        self.p=self.launch()
        self.sync(event('accepted',ANSWER,USER),event('one'),event('two','Merci !'))
        self.reply={'type':'tool_use','name':'stay_silent','input':{}}
        self.p.tick()
        self.sync()
        self.assertEqual(len(self.sent),1)
        self.assertEqual(len(self.calls),2)
        self.assertEqual(self.calls[1][1]['messages'][1],dict(role='assistant',content=ANSWER))
        self.assertEqual(self.states(),{'$one':'accepted','$two':'silent'})
        self.assertEqual(len(store.chats(self.tree)),1)
        self.assertIn(ANSWER,[r['text'] for r in store.history(self.tree,self.p.k)])
        state=store.status(self.tree)
        self.assertTrue(state['recent'])
        self.assertFalse(state['login'] or state['writable'] or state['e2ee'])
        self.assertNotIn(self.token,str(state))
        for path in [store.path(self.tree),store.pilot_path(self.tree)]:
            self.assertNotIn(self.token.encode(),path.read_bytes())

    def test_policy_and_account_must_be_current(self):
        self.begin()
        self.p.tick()
        for bad in (dict(type='m.room.encryption',state_key='',content={}),
                    dict(type='m.room.history_visibility',state_key='',content={'history_visibility':'world_readable'})):
            self.policy.append(bad)
            with self.assertRaises(PermissionError): self.sync()
            self.policy.pop()
        self.who['device_id']='OTHER'
        with self.assertRaises(PermissionError): self.sync()
        self.assertEqual(self.sent,[])
        self.assertEqual(store.pilot_cursor(self.tree,self.p.a,self.p.scope),'2')

    def test_attempt_timeout_is_never_replayed(self):
        self.begin()
        self.p.tick()
        self.receipt=None
        with self.assertRaises(TimeoutError): self.sync()
        self.p=self.launch()
        self.sync(event('one'))
        self.p.tick()
        self.assertEqual((self.states(),len(self.sent),len(self.calls)),({'$one':'unknown'},1,1))
        self.assertEqual(store.status(self.tree)['held'],1)

    def test_crash_after_claim_and_before_receipt(self):
        self.begin()
        self.p._claim(self.p.scope,'queued','thinking')
        self.p=self.launch()
        self.sync(event('two'))
        self.assertEqual(self.states(),{'$one':'held','$two':'queued'})
        self.p.tick()
        self.p._claim(self.p.scope,'prepared','sending')
        self.p=self.launch()
        self.sync()
        self.assertEqual(self.states(),{'$one':'held','$two':'unknown'})
        self.assertEqual(self.sent,[])

    def test_no_redirect_or_implicit_send(self):
        self.status=302
        with self.assertRaises(OSError): self.sync()
        self.assertEqual(self.connection_mock.call_count,1)
        self.status=200
        self.begin()
        self.reply={'type':'text','text':'unsent draft'}
        self.p.tick()
        self.sync()
        self.assertEqual(self.states(),{'$one':'held'})
        self.assertEqual(self.sent,[])

    def test_credential_held(self):
        self.begin()
        self.reply['input']['text']='leak '+self.token
        self.p.tick()
        self.sync()
        self.assertEqual(self.states(),{'$one':'held'})
        self.assertEqual(self.sent,[])

    def test_redacted_source_and_foreign_device_are_not_authority(self):
        self.begin()
        self.sync(dict(event('r'),type='m.room.redaction',redacts='$one'),event('two'))
        self.p.tick()
        self.assertFalse(self.calls)
        self.sync()
        store.disconnect(self.tree,self.p.a)
        self.p.tick()
        self.assertFalse(self.calls)

    def test_control_epoch_changed_while_thinking(self):
        self.begin()
        self.hook=lambda:setattr(self.owner.pause_generation,'return_value',{'id':'new','paused':False})
        self.p.tick()
        self.sync(event('after-pause'))
        self.assertEqual(self.states(),{'$one':'held'})
        self.assertEqual(self.cursors[-1],None)
        self.assertFalse(self.sent)

    def test_freeze_thaw_before_delivery(self):
        self.begin()
        self.p.tick()
        for desired in (True,False):
            policy=freeze.state(self.tree,self.p.k)
            freeze.state(self.tree,self.p.k,dict(policy,id=secrets.token_hex(16),frozen=desired))
        self.sync()
        self.assertEqual(self.states(),{'$one':'held'})
        self.assertFalse(self.sent)

    def test_removed_config_stops_model(self):
        self.begin()
        self.path.unlink()
        self.p.tick()
        self.assertTrue(self.p.closed.is_set())
        self.assertEqual(self.calls,[])


if __name__=='__main__':
    unittest.main()
