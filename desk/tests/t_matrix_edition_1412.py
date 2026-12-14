import time, json, uuid, tempfile, unittest, secrets
from pathlib import Path
from unittest.mock import Mock
from deskd import freeze, matrix_store as m, matrix_auth

ROOM='!a:test.invalid'
SECOND='!b:test.invalid'
USER='@first:test.invalid'
BASE='https://test.invalid'
def msg(e,body,**data):
    return dict(event_id='$'+e,origin_server_ts=int(time.time()*1000),sender='@guest:test.invalid',type='m.room.message',
                content=dict(msgtype='m.text',body=body,**data))
def page(token,*rooms):
    return {'next_batch':token,'rooms':{'join':{rid:{'state':{'events':[{'type':'m.room.name','content':{'name':'Same'}}]},
                'timeline':{'events':events}} for rid,events in rooms}}}
class Base(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree=Path(tmp.name)
        self.a=m.register(self.tree,BASE,USER,'device')
        self.k=m.room_key(self.a,ROOM)
        self.remote=Mock()
        self.remote.encryption.return_value=False
        self.guard=Mock()
    def flip(self,k):
        state=freeze.state(self.tree,k)
        data=dict(state,frozen=not state['frozen'],id=uuid.uuid4().hex)
        self.assertTrue(freeze.state(self.tree,k,data)['ok'])
    def init(self):
        self.assertEqual(m.sync_page(self.tree,self.a,None,page('t1',(ROOM,[msg('a','old')]))),[])
    def send(self,value='sample'):
        return m.deliver(self.tree,self.a,ROOM,'id','run1',value,reply='$a',thread='$a',
            transport=self.remote,guard=self.guard)
class Store(Base):
    def test_beta_reports_no_network_or_device_authority(self):
        state=m.status(self.tree)
        self.assertEqual(state["mode"],"local_history")
        self.assertFalse(any(state[k] for k in ("login","writable","e2ee")))
        self.assertEqual(set(state["accounts"][0]),{"server","mxid","device","updated"})
        m.disconnect(self.tree,self.a)
        self.assertEqual(m.status(self.tree)["accounts"],[])

    def test_scopes_and_replay(self):
        self.init()
        b=m.register(self.tree,BASE,'@second:test.invalid','device2')
        p=page('t2',(ROOM,[msg('b','one')]),(SECOND,[msg('b','two')]))
        self.assertEqual(len(m.sync_page(self.tree,self.a,'t1',p)),2)
        self.assertEqual(m.sync_page(self.tree,self.a,'t1',p),[])
        self.assertEqual(m.sync_page(self.tree,b,None,p),[])
        self.assertEqual(len(set(x['peer_id'] for x in m.chats(self.tree))),4)
        self.assertEqual(len(m.history(self.tree,self.k)),2)
        m.disconnect(self.tree,b)
        self.assertEqual(len(m.chats(self.tree)),2)
        self.assertEqual(m.history(self.tree,m.room_key(b,ROOM)),[])
    def test_pause_between_rooms(self):
        self.init()
        k2=m.room_key(self.a,SECOND)
        secret=secrets.token_hex(18)
        p=page('t2',(ROOM,[msg('b','one')]),(SECOND,[msg('b',secret)]))
        result=m.sync_page(self.tree,self.a,'t1',p,before_room=lambda k:self.flip(k) if k==k2 else None)
        self.assertEqual(result,[(self.k,'$b')])
        self.assertEqual(m.cursor(self.tree,self.a),'t2')
        self.flip(k2)
        p['next_batch']='t3'
        self.assertEqual(m.sync_page(self.tree,self.a,'t2',p),[])
        self.assertEqual(m.history(self.tree,k2),[])
        self.assertNotIn(secret.encode(),m.path(self.tree).read_bytes())
    def test_interrupted_page(self):
        self.init()
        with self.assertRaises(ValueError):
            m.sync_page(self.tree,self.a,'t1',page('t2',(ROOM,[msg('b','new')]),(SECOND,[{}])))
        self.assertEqual(m.cursor(self.tree,self.a),'t1')
        self.assertEqual(len(m.history(self.tree,self.k)),1)
    def test_edit_redact_echo(self):
        self.init()
        edit=msg('b','*edited',**{'m.relates_to':{'rel_type':'m.replace','event_id':'$a'},
                                    'm.new_content':{'msgtype':'m.text','body':'edited'}})
        echo=dict(msg('e','echo'),sender=USER)
        self.assertFalse(m.sync_page(self.tree,self.a,'t1',page('t2',(ROOM,[edit,echo]))))
        self.assertIn('edited',[r['text'] for r in m.history(self.tree,self.k)])
        red=dict(msg('r',''),type='m.room.redaction',redacts='$a')
        m.sync_page(self.tree,self.a,'t2',page('t3',(ROOM,[red])))
        self.assertEqual([x['text'] for x in m.history(self.tree,self.k)],['echo'])
    def test_receipt(self):
        self.init()
        seen={}
        def send(account,path,body):
            self.assertEqual(body['m.relates_to']['m.in_reply_to']['event_id'],'$a')
            self.assertEqual(body['m.relates_to']['rel_type'],'m.thread')
            if path not in seen:
                seen[path]='$accepted'
                raise TimeoutError
            return {'event_id':seen[path]}
        self.remote.put.side_effect=send
        with self.assertRaises(TimeoutError):self.send()
        self.assertEqual(self.send(),'$accepted')
        self.flip(self.k)
        self.assertEqual(self.send(),'$accepted')
        self.assertEqual((len(seen),self.remote.put.call_count),(1,2))
        with self.assertRaises(ValueError):self.send('different')
    def test_never_downgrade(self):
        self.init()
        self.remote.encryption.return_value=None
        with self.assertRaises(PermissionError):self.send()
        self.remote.encryption.return_value=False
        encrypted=dict(msg('z',''),type='m.room.encrypted',content={'ciphertext':'x'})
        self.assertEqual(m.sync_page(self.tree,self.a,'t1',page('t2',(ROOM,[encrypted]))),[])
        with self.assertRaises(PermissionError):self.send()
        self.assertTrue(m.chats(self.tree)[0]['needs_keys'])
        self.remote.put.assert_not_called()
    def test_stop_after_encryption_check(self):
        self.init()
        self.guard.side_effect=[None,PermissionError('stopped')]
        with self.assertRaises(PermissionError):self.send()
        self.remote.put.assert_not_called()
    def gap(self):
        p=page("t2",(ROOM,[msg("d","live")]),(SECOND,[msg("e","sibling")]))
        p["rooms"]["join"][ROOM]["timeline"].update(limited=True,prev_batch="back-2")
        return p

    def apply_gap(self,get):
        return m.sync_page(self.tree,self.a,"t1",self.gap(),backfill=get,guard=self.guard)

    def test_paginated_gap_exact_anchor_no_history_wake(self):
        self.init()
        def get(a,rid,token,limit):
            self.assertEqual((a,rid,limit),(self.a,ROOM,100))
            self.assertEqual(m.cursor(self.tree,a),"t1")
            if token=="back-2":
                return dict(start=token,end="back-1",chunk=[msg("c","three")])
            return dict(start=token,chunk=[msg("b","two"),msg("a","old")])
        self.assertEqual(self.apply_gap(get),[(self.k,"$d"),(m.room_key(self.a,SECOND),"$e")])
        self.assertEqual({x["text"] for x in m.history(self.tree,self.k)},{"old","two","three","live"})
        repeat=Mock()
        self.assertEqual(self.apply_gap(repeat),[])
        repeat.assert_not_called()

    def test_page_overlaps_anchor_does_not_wake_for_older_content(self):
        self.init()
        p=self.gap()
        p["rooms"]["join"][ROOM]["timeline"]["events"][:0]=[msg("x","old history"),msg("a","old")]
        get=Mock()
        self.assertEqual(m.sync_page(self.tree,self.a,"t1",p,backfill=get,guard=self.guard),
                         [(self.k,"$d"),(m.room_key(self.a,SECOND),"$e")])
        get.assert_not_called()

    def test_unproven_gap_never_advances(self):
        self.init()
        for row in [dict(chunk=[msg("b","two")],end="back-2"),dict(chunk=[]),
                    dict(chunk=[dict(msg("a","old"),room_id=SECOND)])]:
            with self.assertRaises(ValueError):
                self.apply_gap(Mock(return_value=row))
            self.assertEqual(m.cursor(self.tree,self.a),"t1")
            self.assertEqual(len(m.history(self.tree,self.k)),1)

    def test_gap_stop_device_change_and_freeze(self):
        self.init()
        self.guard.side_effect=[None,PermissionError("stop")]
        with self.assertRaises(PermissionError):
            self.apply_gap(Mock(return_value=dict(chunk=[msg("a","old")])))
        self.guard.side_effect=None
        def change(*args):
            m.register(self.tree,BASE,USER,"other")
            return dict(chunk=[msg("a","old")])
        with self.assertRaises(PermissionError):
            self.apply_gap(change)
        self.assertEqual(m.cursor(self.tree,self.a),"t1")
        secret=secrets.token_hex(18)
        def pause(*args):
            self.flip(self.k)
            self.flip(self.k)
            return dict(chunk=[msg("b",secret),msg("a","old")])
        self.assertEqual(self.apply_gap(pause),[(m.room_key(self.a,SECOND),"$e")])
        self.assertNotIn(secret.encode(),m.path(self.tree).read_bytes())
        self.assertEqual(len(m.history(self.tree,self.k)),1)

class Auth(Base):
    def setUp(self):
        super().setUp()
        self.vault=Mock()
        self.secret=secrets.token_hex(15)
        self.vault.take.return_value=self.secret
        self.remote.discover.return_value={'homeserver':BASE,'issuer':BASE,
              'flows':[{'type':'m.login.password'},{'type':'m.login.sso'}]}
        self.remote.authorization_url.return_value=BASE+'/auth'
        self.remote.sso_url.return_value=BASE+'/sso'
        self.remote.exchange.return_value=self.secret
        self.remote.whoami.side_effect=lambda *x:{'user_id':USER,'device_id':self.remote.exchange.call_args.args[2]}
        self.now=0
        self.auth=matrix_auth.Auth(self.tree,vault=self.vault,remote=self.remote,
            authorize=lambda caller,ref:(BASE,USER),guard=self.guard,clock=lambda:self.now)
    def test_password(self):
        flow=self.auth.begin('agent','agent1','password')
        result=self.auth.finish('agent','agent1',flow['flow_id'],'opaque-ref')
        self.assertNotIn(self.secret,json.dumps([flow,result]))
        self.assertFalse(result['verified'])
        with self.assertRaises(PermissionError):self.auth.finish('agent','agent1',flow['flow_id'],'opaque-ref')
        self.assertEqual(self.auth.logout('agent','agent1')['state'],'disconnected')
    def test_bound(self):
        key=self.auth.begin('agent','agent1','password')['flow_id']
        with self.assertRaises(PermissionError):self.auth.finish('owner','agent1',key,'ref')
        self.now+=301
        with self.assertRaises(PermissionError):self.auth.finish('agent','agent1',key,'ref')
        self.vault.take.assert_not_called()
        key=self.auth.begin('agent','agent1','password')['flow_id']
        self.auth.cancel('agent','agent1',key)
        with self.assertRaises(PermissionError):self.auth.finish('agent','agent1',key,'ref')
    def test_browser(self):
        callback='https://callback.invalid/complete'
        for method in ('sso','oauth'):
            key=self.auth.begin('owner','owner1',method,callback=callback)['flow_id']
            state=(self.remote.sso_url if method=='sso' else self.remote.authorization_url).call_args.args[2]
            for args in (dict(state='wrong',callback=callback),dict(state=state,callback=callback+'2')):
                with self.assertRaises(PermissionError):self.auth.finish('owner','owner1',key,'ref',**args)
            self.assertEqual(self.auth.finish('owner','owner1',key,'ref',state=state,callback=callback)['mxid'],USER)
        self.assertEqual(self.remote.authorization_url.call_args.args[4],'S256')
    def test_untrusted(self):
        self.remote.sso_url.return_value='https://evil.invalid/sso'
        with self.assertRaises(PermissionError):self.auth.begin('owner','owner1','sso',callback='https://callback.invalid')
        self.remote.whoami.side_effect=lambda *x:{'user_id':USER,'device_id':'wrong'}
        key=self.auth.begin('owner','owner1','password')['flow_id']
        with self.assertRaises(PermissionError):self.auth.finish('owner','owner1',key,'ref')
        self.vault.store.assert_not_called()
