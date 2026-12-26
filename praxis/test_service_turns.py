"""Voluntary handover tests. No network or live inputs."""
import asyncio
import contextvars
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock, Mock

with patch.dict(os.environ):
    import mtproto_runner as r
    import sleep
    import night_memory
    import perception


class Policy(unittest.TestCase):
    def setUp(self):
        p = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(perception, STATE_PATH=p/"test.json",
                                       _CACHE={"mtime": None, "data": {}},
                                       _spine=Mock(), _journal=Mock()))
        self.enterContext(patch.dict(os.environ, PRAXIS_SERVICE_HANDOVER="", PRAXIS_NIGHT_HANDOVER=""))

    def test_self_authored_live_policy(self):
        self.assertEqual(perception.value("night_handover"), "off")
        self.assertEqual(perception.value("service_handover"), "off")
        self.assertFalse(perception.set_knob("night_handover", "yes")["ok"])
        self.assertTrue(perception.set_knob("night_handover", "dm", reason="test")["ok"])
        self.assertEqual(perception.value("night_handover"), "dm")
        self.assertEqual(perception.value("service_handover"), "off")
        row = next(x for x in perception.effective() if x["knob"] == "night_handover")
        self.assertEqual((row["source"],row["reason"]), ("praxis","test"))
        self.assertIn("addressed",row["choices"])
        self.assertTrue(perception.reset_knob("night_handover")["ok"])
        self.assertEqual(perception.value("night_handover"), "off")
        self.assertEqual(perception._spine.call_count, 2)

    def test_live_tool(self):
        with patch.object(r.agent, "_is_sovereign_actor", return_value=True):
            r.agent.tool_manage_perception("set","service_handover","owner","test")
        self.assertEqual(perception.value("service_handover"),"owner")
        with patch.object(perception,"skips_today",return_value={}), patch.object(perception,"ambient_today",return_value={}):
            self.assertIn("service_handover = owner", r.agent.tool_manage_perception("list"))


class Turns(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from service_turns import WaitingChats, checkpoint
        self.checkpoint = checkpoint
        self.queue = WaitingChats()
        self.lock = r._OneMind()
        self.loop = asyncio.get_running_loop()
        self.events = []
        self.policy = "addressed"
        self.tasks = []
        self.enterContext(patch.multiple(r, _ONE_MIND=self.lock, _WAITING_CHATS=self.queue,
                          _EXPECT_DISCONNECT=asyncio.Event(), _SHUTDOWN=asyncio.Event(),
                          _FOCUS_YIELD=None, _MODERATION_PRIORITY_PENDING=False, _MODERATION_QUEUED=False))
        self.read = self.enterContext(patch.object(perception,"value",side_effect=lambda name: self.policy))
        self.enterContext(patch.multiple(r.agent, _CURRENT_HISTORY=None, _CURRENT_CHAT=None))

    async def asyncTearDown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def waiter(self, kind, work=None):
        async def run():
            with self.queue.waiting(kind):
                await self.lock.acquire()
            try:
                self.events.append(kind)
                if work:
                    await work()
            finally:
                self.lock.release()
        task = asyncio.create_task(run())
        self.tasks.append(task)
        await asyncio.sleep(0)
        return task

    async def unit(self, scope="night", stage="formation"):
        return await asyncio.wait_for(r._mind_worker(
            r._service_job(scope,self.checkpoint), scope, stage), 3)

    async def test_real_sleep_control_flow_and_reserved_order(self):
        entered = threading.Event()
        ready = threading.Event()
        def scheduled():
            self.events.append("start")
            entered.set()
            assert ready.wait(2)
            self.assertTrue(self.checkpoint("night","verify"))
            self.assertTrue(self.lock.locked())
            self.events.append("back")
            self.assertTrue(self.checkpoint("night","index"))
            self.events.append("end")
            return "OK"
        with patch.object(sleep,"run_scheduled", scheduled):
            night = asyncio.create_task(r._run_night_cycle())
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            ambient = await self.waiter(None)
            first = await self.waiter("dm")
            second = await self.waiter("addressed")
            ready.set()
            await asyncio.wait_for(asyncio.gather(night, first, second, ambient), 4)
        self.assertEqual(self.events,["start","dm","back","addressed","end",None])
        self.assertTrue(self.lock.free_now())
        self.assertFalse(self.queue._pending.is_set())

    async def test_no_waiter_no_policy_read(self):
        async with self.lock:
            self.assertFalse(await self.unit())
            self.read.assert_not_called()
        self.assertFalse(self.checkpoint("night","verify"))

    async def test_policy_reread_cancel_and_oldest_eligible(self):
        async with self.lock:
            old = await self.waiter("owner_dm")
            old.cancel()
            await asyncio.gather(old, return_exceptions=True)
            group = await self.waiter("addressed")
            dm = await self.waiter("dm")
            owner = await self.waiter("owner_dm")
            self.policy = "off"
            self.assertFalse(await self.unit())
            self.policy = "owner"
            self.assertTrue(await self.unit())
            self.assertTrue(owner.done())
            self.assertFalse(await self.unit())
            self.policy = "dm"
            self.assertTrue(await self.unit())
            self.assertTrue(dm.done())
            self.assertFalse(group.done())
        await group
        self.assertEqual(self.events, ["owner_dm","dm","addressed"])

    async def test_cancelled_parent_stays_parked_until_chat_returns(self):
        started = asyncio.Event()
        done = asyncio.Event()
        async def hold():
            started.set()
            await done.wait()
        async def parent():
            async with self.lock:
                task = await self.waiter("dm", hold)
                try:
                    await self.unit()
                finally:
                    self.assertTrue(task.done())
                    self.assertTrue(self.lock.locked())
                    self.events.append("cleanup")
        a=asyncio.create_task(parent())
        await asyncio.wait_for(started.wait(),2)
        a.cancel()
        await asyncio.sleep(.02)
        self.assertFalse(a.done())
        self.assertTrue(self.lock.locked())
        done.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(a,3)
        self.assertEqual(self.events,["dm","cleanup"])
        self.assertTrue(self.lock.free_now())

    async def test_cancelled_recipient_returns_lock(self):
        started = asyncio.Event()
        async def hold():
            started.set()
            await asyncio.Event().wait()
        async with self.lock:
            recipient = await self.waiter("dm", hold)
            p=asyncio.create_task(self.unit())
            await asyncio.wait_for(started.wait(),2)
            recipient.cancel()
            self.assertTrue(await p)
            self.assertTrue(self.lock.locked())
            self.assertIsNone(self.lock._recipient)
        self.assertTrue(self.lock.free_now())

    async def test_chat_exception_does_not_repeat_or_lose_stage(self):
        async def fail():
            raise ValueError("fixture")
        async with self.lock:
            await self.waiter("dm",fail)
            with self.assertLogs(r.log, level="ERROR"):
                self.assertTrue(await self.unit())
            self.assertTrue(self.lock.locked())
        self.assertTrue(self.lock.free_now())

    async def test_focus_moderation_shutdown_and_disconnect(self):
        async with self.lock:
            dm = await self.waiter("owner_dm")
            for key, value in [("_MODERATION_PRIORITY_PENDING", True), ("_MODERATION_QUEUED", True),
                               ("_FOCUS_YIELD", object())]:
                with patch.object(r,key,value):
                    self.assertFalse(await self.unit())
            for flag in (r._SHUTDOWN, r._EXPECT_DISCONNECT):
                flag.set()
                self.assertFalse(await self.unit())
                flag.clear()
            self.assertFalse(dm.done())
        await dm

    async def test_run_context_and_legacy_history_never_mixed(self):
        secret = contextvars.ContextVar("parent", default=None)
        async def child():
            self.assertIsNone(secret.get())
            self.assertFalse(await asyncio.to_thread(self.checkpoint, "service","tool_batch"))
            r.agent._CURRENT_HISTORY = ["child"]
            r.agent._CURRENT_CHAT = "child"
        async with self.lock:
            dm = await self.waiter("dm",child)
            def operation():
                secret.set("service")
                self.assertFalse(self.checkpoint("night","index"))
                self.assertTrue(self.checkpoint("service","tool_batch"))
                self.assertEqual(secret.get(),"service")
                self.assertIsNone(r.agent._CURRENT_HISTORY)
                self.assertIsNone(r.agent._CURRENT_CHAT)
            await r._mind_worker(r._service_job("service", operation))
            self.assertTrue(dm.done())
            self.read.assert_called_once_with("service_handover")

    async def test_native_pass_only_at_admission(self):
        self.policy="owner"
        meta={"11":dict(is_dm=True,is_owner=True,sender_id=11,origin_message_id=90,priority=True)}
        trace = []
        async def first_read(chat):
            trace.append("under_lock")
            self.assertTrue(self.lock.locked())
            raise asyncio.CancelledError
        with patch.multiple(r,OWNER_ID=11,_meta=meta,_passing=set(),_dm_lock_waiters={},
                            _dm_rearm=set(),_supersede_gen={},_last_n_text=first_read,
                            _last_pass={"11":0.0},
                            _route_from_state=Mock(return_value=SimpleNamespace(peer_id="11",topic_id=None)),
                            _maybe_compact=AsyncMock()),patch("core.notices.clear_chat"):
            async with self.lock:
                dm=asyncio.create_task(r._run_pass("11"))
                self.tasks.append(dm)
                await asyncio.sleep(0)
                self.assertIs(r._dm_lock_waiters.get("11"),dm)
                self.assertTrue(await self.unit())
                self.assertEqual(trace,["under_lock"])
                self.assertTrue(dm.done())
                self.assertFalse(self.queue._waiting)
                self.assertFalse(r._dm_lock_waiters)
                self.assertFalse(r._passing)


    async def test_real_sleep_resume_consumes_each_verdict_once(self):
        import json
        root = Path(self.enterContext(TemporaryDirectory()))
        p = root / "gnome.jsonl"
        self.enterContext(patch.multiple(night_memory,GNOME_VERDICTS_PATH=p,
            RECEIPTS_PATH=root/"receipts.jsonl",
            recent_compacts=Mock(return_value=[dict(id="first"),dict(id="second")]),
            _memory_life=Mock(return_value=SimpleNamespace(
                iter_events=lambda **kw:[], compact_text=lambda *a:"sample")),
            _gnome_ask=Mock(return_value={"verdict":"ok"}),
            resolve_fold_offers=Mock(return_value={}),gnome_contradiction_audit=Mock(return_value=[]),
            freshness_candidates=Mock(return_value=[]),verify_pass=Mock(return_value={})))
        import runs_nightly, runs_prune, identity, computer_inventory, memory_catalog
        for module, name, result in [
            (sleep.appetite,"usage_delta",None),(sleep.appetite,"sleep_depth","full"),
            (sleep.appetite,"background_hold",None),(sleep.appetite,"promise_line",""),
            (sleep,"_journal",None),(sleep.consolidate,"run","test"),
            (sleep.formation,"run",{"summary":"ok"}),(identity,"night_pass","test"),
            (sleep,"svs_dossier_pass",(0,0)),(sleep,"crystallisation_pass",0),
            (sleep,"rumination_pass",(0,0)),(sleep,"rem_pass",(0,False)),
            (sleep,"sweep_inbox",0),(sleep.turns,"day_line",""),(sleep.rails,"sync_md",None),
            (computer_inventory,"refresh",{"ok":True}),(memory_catalog,"rebuild",None),
            (runs_prune,"prune",{}),(runs_prune,"report_line","ok"),
            (runs_nightly,"night_pass",{})]:
            self.enterContext(patch.object(module,name,return_value=result))
        self.enterContext(patch.object(sleep,"STATE_PATH",root/"night.json"))
        entered = threading.Event()
        ready = threading.Event()
        def audit(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                if not ready.wait(2): raise RuntimeError("no waiter")
            return {"verdict":"ok"}
        night_memory._gnome_ask.side_effect = audit
        self.policy = "dm"
        observed = []
        async def see_receipt():
            observed.extend(row["subject"] for row in night_memory._read_jsonl(p))
        night = asyncio.create_task(r._run_night_cycle())
        self.tasks.append(night)
        self.assertTrue(await asyncio.to_thread(entered.wait,3))
        dm = await self.waiter("dm",see_receipt)
        self.assertFalse(dm.done())
        ready.set()
        await asyncio.wait_for(asyncio.gather(night,dm), 6)
        self.assertEqual(observed,["first"])
        self.assertEqual(night_memory._gnome_ask.call_count,2)
        self.assertEqual([x["subject"] for x in night_memory._read_jsonl(p)],["first","second"])
        self.assertTrue(json.loads(sleep.STATE_PATH.read_text())["last_ok_ts"])
        await r._run_night_cycle()
        self.assertEqual(night_memory._gnome_ask.call_count,2)
        self.assertEqual(night_memory.verify_pass.call_count,1)
        self.assertEqual([x["subject"] for x in night_memory._read_jsonl(p)],["first","second"])

    async def test_model_batch_persisted_before_chat_then_same_service_continues(self):
        import json
        a=r.agent
        actor=SimpleNamespace(kind="wake",run_id="service-test")
        def store(*args,**kw):
            if kw.get("event_kind")=="run_checkpoint":
                obj=json.loads(args[1])
                self.events.append(("checkpoint",obj["iteration"]))
            return {"inline":{"head":"ok"}}
        model=Mock(side_effect=[
            a.llm.LLMResponse(stop_reason="tool_use",blocks=[
                {"id":k, "type":"tool_use","name":"read_fixture","input":{"key":k}}
                for k in ("x","y")]),
            a.llm.LLMResponse(text="finished")])
        def tool(name,fn,data):
            self.events.append(data["key"])
            return "OK"
        manager=Mock()
        manager.store_result.side_effect=store
        messages=[{"role":"user","content":"fixture"}]
        offered=[{"name":"read_fixture","description":"fixture",
                  "input_schema":{"type":"object","properties":{"key":{"type":"string"}}}}]
        async def guest():
            self.assertEqual(model.call_count,1)
            self.assertEqual(manager.start_tool.call_count,2)
        self.enterContext(patch.dict(a.TOOL_IMPL,read_fixture=lambda **kw: "OK"))
        self.enterContext(patch.multiple(a,_runs=Mock(return_value=manager),
                      _model_call=model,_call_tool_with_ceiling=tool,
                      _run_status_gate=Mock(),_notices_block=Mock(return_value=""),
                      _work_loop_continue=Mock(return_value=False),_tool_trace_event=Mock(),
                      _tool_has_side_effect=Mock(return_value=False),
                      _tool_idempotency_key=Mock(return_value=None)))
        self.enterContext(patch.object(a.run_context,"current_run",return_value=actor))
        async with self.lock:
            dm=await self.waiter("dm",guest)
            out=await r._mind_worker(r._service_job("service",a._terminal_tool_loop),
                system="fixture",messages=messages,tools=offered)
            self.assertEqual(out,"finished")
            self.assertTrue(dm.done())
        self.assertEqual(self.events,["x","y",("checkpoint",1),"dm"])
        self.assertEqual(model.call_count,2)
        self.assertEqual(manager.start_tool.call_count,2)
        self.assertEqual([i["tool_use_id"] for i in messages[-1]["content"] if i["type"]=="tool_result"],["x","y"])
        self.assertIn("after service handover",[c.kwargs["phase"] for c in a._run_status_gate.call_args_list])

    async def test_native_dm_with_actual_admission_and_night(self):
        from collections import defaultdict,deque
        meta={"11":dict(is_dm=True,is_owner=True,sender_id=11,origin_message_id=90,priority=True)}
        trace = []
        async def voice(*args,**kwargs):
            self.assertEqual(kwargs["ctx"].origin_message_id,90)
            self.assertTrue(self.lock.locked())
            trace.append("dm")
            return SimpleNamespace(deferred=True,run_id="")
        with patch.multiple(r, OWNER_ID=11,_meta=meta,_passing=set(),_dm_lock_waiters={},
                            _dm_rearm=set(),_supersede_gen={},_last_pass=defaultdict(float),
                            _recent_msgs=defaultdict(deque),_pending_media={},
                            _last_n_text=AsyncMock(return_value="test"),
                            _dm_dialogue=Mock(return_value=([],"fixture")),
                            _voice_turn_with_typing=voice,_maybe_compact=AsyncMock()),patch("core.notices.clear_chat"):
            async with self.lock:
                dm=asyncio.create_task(r._run_pass("11"))
                self.tasks.append(dm)
                await asyncio.sleep(0)
                self.assertIs(r._dm_lock_waiters.get("11"),dm)
                self.assertTrue(await self.unit())
                self.assertEqual(trace,["dm"])
                self.assertTrue(dm.done())
                self.assertFalse(self.queue._waiting)
                self.assertFalse(r._dm_lock_waiters)
                self.assertFalse(r._passing)

    async def test_real_wake_does_not_repeat_claim_or_run(self):
        ready=threading.Event()
        started=threading.Event()
        claim=AsyncMock(return_value=True)
        def agent_wake(*args, **kwargs):
            self.events.append("start")
            started.set()
            assert ready.wait(3)
            self.checkpoint("service","tool_batch")
            self.events.append("finish")
        with patch.object(r.agent,"wake_turn",side_effect=agent_wake) as run:
            task=asyncio.create_task(r._wake_pass("synthetic",on_open=claim))
            self.tasks.append(task)
            self.assertTrue(await asyncio.to_thread(started.wait,3))
            dm=await self.waiter("dm")
            ready.set()
            self.assertTrue(await asyncio.wait_for(task,4))
            self.assertTrue(dm.done())
            self.assertEqual(self.events,["start","dm","finish"])
            run.assert_called_once()
            claim.assert_awaited_once()



    async def test_reservation_is_busy_until_parent_owns_lock_again(self):
        # The chat releases ONE_MIND before it finishes async receipt cleanup.
        # A scheduler ticking inside that interval must not launch another job.
        observations=[]
        async def recipient():
            with self.queue.waiting("owner_dm"):
                await self.lock.acquire()
            self.lock.release()
            await asyncio.sleep(0)
            observations.append((self.lock.locked(), r._one_mind_is_free()))
        async with self.lock:
            generation = self.lock.generation
            task = asyncio.create_task(recipient())
            self.tasks.append(task)
            await asyncio.sleep(0)
            self.assertTrue(await self.unit())
            self.assertEqual(observations,[(False,False)])
            self.assertEqual(generation, self.lock.generation)

    async def test_policy_failure_does_not_break_service(self):
        async with self.lock:
            dm = await self.waiter("dm")
            self.read.side_effect = OSError("test")
            with self.assertLogs("praxis-service-turns",level="WARNING"):
                self.assertFalse(await self.unit())
            self.assertFalse(dm.done())
        await dm

    async def test_concurrent_queue_and_return_without_starvation(self):
        for i in range(12):
            async with self.lock:
                chats=[await self.waiter("dm") for _ in range(4)]
                self.assertTrue(await self.unit())
                self.assertEqual(sum(t.done() for t in chats),1)
                self.assertTrue(await self.unit())
                self.assertEqual(sum(t.done() for t in chats),2)
                self.assertTrue(self.lock.locked())
            await asyncio.wait_for(asyncio.gather(*chats),3)
            self.assertTrue(self.lock.free_now())
        self.assertEqual(len(self.events),48)

    async def test_decision_is_made_off_loop_and_applies_to_one_waiter(self):
        import llm
        self.policy="ask"
        facts=[]
        def ask(role,**kwargs):
            facts.append((role, threading.get_ident(), llm._SINGLE_PROVIDER_ATTEMPT.get(),
                          llm._ATTEMPT_TIMEOUT.get(), kwargs))
            return llm.LLMResponse(text="TAKE")
        with patch.object(llm, "chat", side_effect=ask):
            async with self.lock:
                self.assertFalse(await self.unit())
                owner=await self.waiter("owner_dm")
                other=await self.waiter("dm")
                with patch.object(r,"_MODERATION_QUEUED",True):
                    self.assertFalse(await self.unit())
                self.assertFalse(facts)
                self.assertTrue(await self.unit())
                self.assertTrue(owner.done())
                self.assertFalse(other.done())
                self.assertEqual(len(facts),1)
            await other
        role, thread, single, timeout, kw = facts[0]
        self.assertEqual(role,"voice")
        self.assertNotEqual(thread,threading.get_ident())
        self.assertTrue(single)
        self.assertEqual(timeout,12.0)
        self.assertFalse(kw.get("tools"))
        self.assertEqual(kw["max_tokens"],128)
        self.assertEqual(len(kw["messages"]),1)
        self.assertRegex(kw["messages"][0]["content"],
                         r"^Работа night\. Завершён этап formation\. Обращение — личка Егора\. В очереди \d+ с\.$")

    async def test_no_decision_retries_and_no_fail_open(self):
        import llm
        self.policy="ask"
        def series():
            return [self.checkpoint("service","tool_batch") for _ in range(3)]
        cases=[llm.LLMResponse(text="STAY"),llm.LLMResponse(text="TAKE?"),
               llm.LLMResponse(text="TAKE",stop_reason="max_tokens"),
               llm.LLMResponse(text="TAKE",blocks=[dict(type="tool_use")]),
               llm.LLMResponse(text=""),TimeoutError("fixture")]
        for case in cases:
            with patch.object(llm,"chat",side_effect=[case]) as model:
                async with self.lock:
                    dm=await self.waiter("dm")
                    results=await r._mind_worker(r._service_job("service",series))
                    self.assertEqual(results,[False]*3)
                    model.assert_called_once()
                    self.assertFalse(dm.done())
                await dm

    async def test_ask_cannot_transfer_consent_to_a_replacement(self):
        import llm
        self.policy="ask"
        ready,release=threading.Event(),threading.Event()
        def choose(*a,**kw):
            ready.set()
            assert release.wait(3)
            return llm.LLMResponse(text="TAKE")
        with patch.object(llm,"chat",side_effect=choose) as model:
            async with self.lock:
                first=await self.waiter("dm")
                call=asyncio.create_task(self.unit())
                self.assertTrue(await asyncio.to_thread(ready.wait,2))
                first.cancel()
                await asyncio.gather(first,return_exceptions=True)
                second=await self.waiter("dm")
                release.set()
                self.assertFalse(await call)
                self.assertFalse(second.done())
                self.assertTrue(self.lock.locked())
                model.assert_called_once()
            await second

    async def test_ask_rechecks_edit_rule_and_moderation(self):
        import llm
        for change in ("edit", "policy", "moderation"):
            self.policy="ask"
            valid=[True]
            async def group():
                with self.queue.waiting("addressed",lambda:valid[0]):
                    await self.lock.acquire()
                self.lock.release()
            def vote(*a, **kw):
                if change=="edit":
                    valid[0]=False
                elif change=="policy":
                    self.policy="off"
                else:
                    self.loop.call_soon_threadsafe(setattr,r,"_MODERATION_PRIORITY_PENDING",True)
                return llm.LLMResponse(text="TAKE")
            with patch.object(llm,"chat",side_effect=vote) as model:
                async with self.lock:
                    t=asyncio.create_task(group())
                    self.tasks.append(t)
                    await asyncio.sleep(0)
                    self.assertFalse(await self.unit())
                    model.assert_called_once()
                    self.assertFalse(t.done())
                await t
                r._MODERATION_PRIORITY_PENDING=False

    async def test_decision_and_rule_are_independent(self):
        import llm
        self.read.side_effect=lambda knob: {"night_handover":"owner","service_handover":"ask"}[knob]
        with patch.object(llm,"chat",return_value=llm.LLMResponse(text="TAKE")) as model:
            async with self.lock:
                dm=await self.waiter("dm")
                self.assertFalse(await self.unit("night"))
                model.assert_not_called()
                self.assertTrue(await self.unit("service","tool_batch"))
                model.assert_called_once()
                self.assertTrue(dm.done())


class Transport(unittest.TestCase):
    def test_scoped_io_timeout_and_reset(self):
        import llm
        import run_context
        for framework in ("openai","anthropic"):
            cli=Mock()
            limited=Mock()
            cli.with_options.return_value=limited
            with patch.object(run_context,"current_run",return_value=None), \
                 patch.object(llm,"_client_for",return_value=cli), \
                 patch.object(llm,"_call_"+framework) as call:
                with llm.single_provider_attempt(io_timeout=12.0):
                    llm._call(framework,"sample",_resolved=True,system="test")
                cli.with_options.assert_called_once_with(timeout=12.0,max_retries=0)
                call.assert_called_once_with(limited,"sample",system="test")
                llm._call(framework,"sample",_resolved=True,system="test")
                call.assert_called_with(cli,"sample",system="test")
                self.assertFalse(llm._SINGLE_PROVIDER_ATTEMPT.get())
                self.assertIsNone(llm._ATTEMPT_TIMEOUT.get())

    def test_run_owned_adapter_gets_timeout_without_changing_shared_configuration(self):
        import llm, model_step, run_context
        with patch.object(run_context,"current_run",return_value=SimpleNamespace(run_id="r")), \
             patch.dict(os.environ,PRAXIS_TEST="",PRAXIS_OPENAI_CACHE_LAYOUT=""),patch.object(llm,"_TEST_CLIENTS",{}), \
             patch.object(llm,"_config",return_value={}),patch.object(model_step,"call") as call:
            with llm.single_provider_attempt(io_timeout=12.0):
                llm._call("openai","sample",_resolved=True,system="test")
            call.assert_called_once_with("openai","sample",dict(system="test",_io_timeout=12.0,_cache_layout="legacy"),
                                         {},single_attempt=True)
            self.assertIsNone(llm._ATTEMPT_TIMEOUT.get())
