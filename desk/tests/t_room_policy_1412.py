from unittest import TestCase
from unittest.mock import Mock, patch
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
import asyncio, time, uuid
from deskd import freeze
from localharness import botapi, mtproto
from telegram_retry import DeliveryCancelled

class Control(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree=Path(tmp.name)
        self.room="-123__topic__4"
        freeze.bind(self.tree,"99")
    def command(self, room=None):
        room=room or self.room
        state=freeze.state(self.tree,room)
        data=dict(state,room=room,id=uuid.uuid4().hex,frozen=not state["frozen"])
        return data
    def flip(self, room=None):
        data=self.command(room)
        response=freeze.state(self.tree,data["room"],data)
        self.assertTrue(response["ok"])
        self.assertEqual(response["frozen"],data["frozen"])
        return response
    def test_scoped(self):
        self.flip()
        self.assertTrue(freeze.blocked(self.tree,self.room))
        for k in ("window","window-0011acef","-123","-123__topic__5","123"):
            self.assertFalse(freeze.blocked(self.tree,k))
        stale=self.command()
        freeze.bind(self.tree, "98")
        self.assertFalse(freeze.state(self.tree,self.room,stale)["ok"])
        self.assertFalse(freeze.blocked(self.tree,self.room))
        self.assertTrue(freeze.blocked(self.tree,self.room,account="99"))
    def test_ack_loss_two_windows(self):
        a,b=self.command(),self.command()
        self.assertEqual(freeze.state(self.tree,self.room,a)["rev"],1)
        self.assertFalse(freeze.state(self.tree,self.room,b)["ok"])
        self.flip()
        self.assertFalse(freeze.state(self.tree,self.room,a)["frozen"])
        self.assertTrue(freeze.state(self.tree,self.room,a)["replay"])
    def test_delayed(self):
        self.flip()
        then=time.time()
        self.assertTrue(freeze.blocked(self.tree,self.room,when=then,mid=17))
        self.flip()
        self.assertTrue(freeze.blocked(self.tree,self.room,when=then,mid=18))
        self.assertTrue(freeze.blocked(self.tree,self.room,when=time.time()+9,mid=17))
        self.assertTrue(freeze.finish(self.tree,"99",freeze.pending(self.tree,"99")))
        self.assertFalse(freeze.blocked(self.tree,self.room,when=time.time()+9,mid=19))
    def test_new_post_and_unauthorised_panic_do_not_capture(self):
        bot=object.__new__(botapi.BotTransport)
        bot.tree=self.tree
        bot.owner_id="12"
        bot.owner_control=Mock()
        bot.rooms=Mock()
        bot.username="fixture"
        self.flip()
        for uid,txt in ((12,"synthetic-private-content"),(33,"/panic"),(12,"/panic@someoneelse"),(12,"/panic")):
            bot._ingest({"message":{"chat":{"id":-123},"from":{"id":uid},"voice":{"duration":2},
              "is_topic_message":True,"message_thread_id":4,"message_id":37,"text":txt,"date":int(time.time())}})
        bot.owner_control.assert_called_once()
        self.assertFalse(bot.rooms.mock_calls)
        self.assertNotIn(b"synthetic-private-content",freeze._path(self.tree).read_bytes())
    def test_mtproto_before_download(self):
        self.flip()
        client=object.__new__(mtproto.MtprotoClient)
        client._tree=self.tree
        m=SimpleNamespace(reply_to=SimpleNamespace(forum_topic=True,reply_to_top_id=4),id=77,date=None,media=True)
        self.assertIsNone(asyncio.run(client._to_update(SimpleNamespace(message=m,chat_id=-123))))
    def test_outbound_block_after_thaw(self):
        bot=object.__new__(botapi.BotTransport)
        bot.tree=self.tree
        stamp=bot._guard_room(self.room)
        self.flip()
        with self.assertRaises(DeliveryCancelled):
            bot.post_status(self.room,"test")
        self.flip()
        with self.assertRaises(DeliveryCancelled):
            bot._guard_room(self.room,stamp)
    def test_unreadable_freeze_policy_never_dispatches(self):
        bot=object.__new__(botapi.BotTransport)
        bot.tree=self.tree
        bot.client=Mock()
        with patch.object(freeze,'_read',side_effect=OSError('unreadable policy')):
            with self.assertRaisesRegex(OSError,'unreadable policy'):
                bot.post_status(self.room,'fixture')
        bot.client.call.assert_not_called()
    def test_unrelated_tree(self):
        self.flip("window")
        self.assertFalse(freeze.blocked(self.tree/"other","window"))
        self.assertTrue(freeze.blocked(self.tree,"pult"))

    def test_disconnect_delayed_first_page_and_sibling(self):
        self.flip()
        self.flip()
        self.assertTrue(freeze.blocked(self.tree,self.room,when=time.time()+3600,mid=99))
        self.assertFalse(freeze.blocked(self.tree,'-123__topic__5',when=time.time()+3600,mid=100))
        self.assertTrue(freeze.state(self.tree,self.room)['syncing'])
        pending=freeze.pending(self.tree,'99')
        freeze.bind(self.tree,'99')
        self.assertEqual(pending,freeze.pending(self.tree,'99'))
        self.assertEqual(len(pending),1)
        self.assertTrue(freeze.finish(self.tree,'99',pending))
        self.assertFalse(freeze.state(self.tree,self.room)['syncing'])
        self.assertTrue(freeze.blocked(self.tree,self.room,when=time.time()+3600,mid=99))
        self.assertFalse(freeze.blocked(self.tree,self.room,when=time.time()+3600,mid=101))

    def test_stale_sync_and_account_cannot_open_another_revision(self):
        self.flip()
        self.flip()
        old=freeze.pending(self.tree,'99')
        self.flip()
        self.flip()
        self.assertFalse(freeze.finish(self.tree,'99',old))
        current=freeze.pending(self.tree,'99')
        freeze.bind(self.tree,'98')
        self.assertFalse(freeze.finish(self.tree,'99',current))
        self.assertFalse(freeze.finish(self.tree,'98',current))
        freeze.bind(self.tree,'99')
        self.assertTrue(freeze.blocked(self.tree,self.room))
        self.assertTrue(freeze.finish(self.tree,'99',current,high=200))
        self.assertTrue(freeze.blocked(self.tree,self.room,when=time.time()+1,mid=200))
        self.assertFalse(freeze.blocked(self.tree,self.room,when=time.time()+1,mid=201))
        self.assertFalse(freeze.blocked(self.tree,'-123__topic__5',when=time.time()+1,mid=199))

    def test_bot_poll_does_not_skip_other_topic_or_confirm_on_first_nonempty_page(self):
        import threading
        self.flip()
        self.flip()
        bot=object.__new__(botapi.BotTransport)
        bot.tree=self.tree
        bot.me={'id':99}
        bot._ready=True
        bot._last_profile_ok=time.monotonic()
        bot._stop=threading.Event()
        bot._stuck={}
        bot._record_connection=Mock()
        bot._load_offset=Mock(return_value=6)
        bot._save_offset=Mock()
        bot.rooms=Mock()
        received=[]
        def update(n,room):
            return {'update_id':n,'message':{'message_id':n,'message_thread_id':room,
              'is_topic_message':True,'chat':{'id':-123},'from':{'id':33},'date':int(time.time()+60)}}
        pages=iter([[update(6,4),update(7,5)],[update(8,4)],[],[update(9,4)]])
        def call(method, **kw):
            row=next(pages)
            if row and row[0]['update_id']==9:
                bot._stop.set()
            return row
        bot.client=Mock()
        bot.client.call.side_effect=call
        def ingest(row):
            room='-123__topic__'+str(row['message']['message_thread_id'])
            if not freeze.blocked(self.tree,room,mid=row['update_id'],when=row['message']['date']):
                received.append(row['update_id'])
        bot._ingest=ingest
        bot._wait_connection_retry=lambda n:bot._stop.set()
        with patch.object(botapi.telegram_media,'recover'):
            bot._poll_forever()
        self.assertEqual(received,[7,9])
        self.assertEqual([x.kwargs['offset'] for x in bot.client.call.call_args_list],[6,8,9,9])
        self.assertEqual([x.kwargs['timeout'] for x in bot.client.call.call_args_list][:3],[0,0,0])
        self.assertFalse(freeze.blocked(self.tree,self.room))

    def test_account_boundary_failed_query_then_recovery(self):
        from unittest.mock import AsyncMock
        self.flip()
        self.flip()
        ticket,=freeze.pending(self.tree,'99')
        t=object.__new__(mtproto.MtprotoTransport)
        t.tree=self.tree
        query=AsyncMock(side_effect=[TimeoutError(),[SimpleNamespace(id=212)]])
        t.client=SimpleNamespace(_me=SimpleNamespace(id=99),client=SimpleNamespace(get_messages=query))
        asyncio.run(t._confirm_room("99",ticket))
        self.assertTrue(freeze.blocked(self.tree,self.room))
        asyncio.run(t._confirm_room("99",ticket))
        query.assert_awaited_with(-123,limit=1)
        self.assertTrue(freeze.blocked(self.tree,self.room,mid=212,when=time.time()+9))
        self.assertFalse(freeze.blocked(self.tree,self.room,mid=213,when=time.time()+9))

    def test_attachment_in_flight_revoked_before_publication(self):
        import telegram_media as files
        def download(message,path):
            path.write_bytes(b"fixture")
            self.flip()
            self.flip()
            freeze.finish(self.tree,"99",freeze.pending(self.tree,"99"))
        client=SimpleNamespace(download_media=download)
        message={"message_id":88,"document":{"file_name":"sample.pdf"}}
        with self.assertRaises(PermissionError):
            files.persist(client,self.tree,self.room,message)
        self.assertEqual(list((self.tree/"memory/telegram-media").iterdir()),[])

    def test_deferred_attachment_cannot_cross_accounts(self):
        import telegram_media as files
        msg={"message_id":92,"date":int(time.time()),"document":{"file_id":"fixture"}}
        files.defer(self.tree,self.room,msg)
        freeze.bind(self.tree,"77")
        rooms=Mock()
        with patch.object(files.time,"time",return_value=time.time()+30),patch.object(files,"persist") as save:
            files.recover(self.tree,Mock(),rooms)
            save.assert_not_called()
            rooms.attach_media.assert_not_called()
