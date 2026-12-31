"""The model request reader, including access through an ordinary paired phone."""
import hashlib,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from aiohttp.test_utils import TestClient,TestServer
from test_praxis_phone import app
from deskd import readers

RUN="run-20261220T103000000000Z-0a1b2c3d"
CALL="model-"+"a"*32
T="2026-12-20T10:30:00Z"
INDEX="/api/run/requests/index"
PATH="/api/run/"+RUN+"/request?call="+CALL
S="never-output-canary"
def raw(o):
    return json.dumps(o,ensure_ascii=False).encode()

class RequestReader(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tree=Path(temp.name).resolve()
        self.enterContext(patch.object(readers,"tree",return_value=self.tree))
        self.enterContext(patch.object(app,"TOKEN","test-owner"))
        self.enterContext(patch.object(app,"_DEVICES_CACHE",{"stamp":None,"rows":[]}))
        self.enterContext(patch.dict("os.environ",{"HELENE_DESK_STATE":str(self.tree/"state")}))
        app._save_devices([{"id":"fixture","hash":app._key_hash("test-phone")}])
        self.client=TestClient(TestServer(app.build_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.phone={"Authorization":"Bearer test-phone"}
        self.owner={"Authorization":"Bearer test-owner"}
        self.folder=self.tree/"memory/runs/2026-12"/RUN
        (self.folder/"results").mkdir(parents=True)
        self.events=[]
        self.entry={"system":[{"type":"text","text":"# Письма\nТест"}],
                    "messages":[dict(role="user",content="Когда отходит катер?")],
                    "tools":[dict(name="schedule",input_schema=dict(type="object"))],
                    "frame_v6_live_system":S,"keat_economy_legacy_messages":[S],"pointer":S}
        self.primary=self.add(raw(self.entry))
        self.events.append(dict(kind="model_started",call_id=CALL,run_id=RUN,seq=2,at=T))
        self.save()

    def add(self,data,alt=False):
        seq=len(self.events)+1
        name="model-input"+("-fallback" if alt else "")
        path=f"results/{seq:04d}-{name}.log"
        (self.folder/path).write_bytes(data)
        result=dict(run_id=RUN,result_id=f"result-{seq:04d}",path=path,sha256=hashlib.sha256(data).hexdigest(),size=len(data))
        self.events.append(dict(kind=name.replace("-","_"),call_id=CALL,seq=seq,at=T,run_id=RUN,name=name,result=result))
        return self.folder/path

    def save(self):
        (self.folder/"manifest.json").write_bytes(raw(dict(context={"run_id":RUN,"kind":"chat_turn"},event_seq=len(self.events),status="done")))
        (self.folder/"events.jsonl").write_bytes(b"".join(raw(e)+b"\n" for e in self.events))

    async def get(self,path=PATH,owner=False):
        res=await self.client.get(path,headers=self.owner if owner else self.phone)
        self.assertEqual(res.status,200)
        self.assertEqual(res.headers.get("Cache-Control"),"private, no-store")
        value=await res.json()
        self.assertNotIn(S,repr(value))
        return value

    async def test_scope(self):
        for url in [INDEX,INDEX+"?watch=1",PATH]:
            self.assertEqual((await self.client.get(url)).status,403)
            self.assertEqual((await self.client.post(url,headers=self.owner)).status,405)
        self.assertEqual((await self.client.get("/api/window/run/"+RUN+"/frame?call="+CALL,headers=self.phone)).status,403)
        self.assertEqual((await self.client.get("/api/window/live-frame",headers=self.phone)).status,403)
        self.assertEqual((await self.client.get(PATH+"x",headers=self.phone)).status,404)
        self.assertEqual((await self.client.get(INDEX+"?run=..",headers=self.phone)).status,409)

    async def test_catalog_and_watch_do_not_read_payload(self):
        with patch.object(readers,"run_result",side_effect=AssertionError):
            self.assertEqual((await self.get(INDEX))["runs"][0]["id"],RUN)
            item=(await self.get(INDEX+"?run="+RUN))["calls"][0]
            self.assertEqual(item["call"],CALL)
            self.assertNotIn("system",repr(item))
            self.assertEqual((await self.get(INDEX+"?watch=1"))["state"],"idle")

    async def test_only_three_sections(self):
        for owner in (False,True):
            d=await self.get(owner=owner)
            self.assertTrue(d["available"] and d["verified"])
            for key in ("system","messages","tools"):self.assertEqual(d[key],self.entry[key])

    async def test_incomplete_or_missing_denied_to_device(self):
        for result in ({},{"run_id":RUN,"complete":False,"result_id":"result-0001","text":"secret"}):
            with patch.object(readers,"run_result",return_value=result):
                self.assertFalse((await self.get())["available"])
                self.assertTrue((await self.get(owner=True))["available"])

    async def test_fallback_never_reveals_superseded_intent(self):
        alt=self.add(raw(dict(self.entry,system="Замена перед отправкой")),True);self.save()
        for endpoint in [PATH,"/api/window/run/"+RUN+"/frame?call="+CALL]:
            doc=await self.get(endpoint,owner=endpoint!=PATH)
            self.assertEqual(doc["system"],"Замена перед отправкой")
            self.assertTrue(doc["fallback"])
        alt.write_bytes(raw(self.entry))
        self.assertFalse((await self.get())["available"])
        alt.unlink()
        self.assertNotIn("system",await self.get())

    async def test_untrusted_log(self):
        self.events[0]["result"]["run_id"]=RUN+"bad";self.save()
        self.assertFalse((await self.get())["available"])
        self.events[0]["result"]["run_id"]=RUN
        self.events.append(self.events[0]);self.save()
        self.assertFalse((await self.get())["available"])

    async def test_not_well_formed(self):
        self.add('{"messages":[],"system":"abc","system":"дубль"}'.encode(),True);self.save()
        self.assertFalse((await self.get())["available"])

    async def test_filtered_before_transport(self):
        data=dict(self.entry,signed_thinking_omitted=True,messages=[dict(role="assistant",content=[
            dict(type="thinking",thinking=S,signature=S),dict(type="image",source={"data":S}),
            dict(type="tool_use",input={"api_key":S,"password":S,"args":{"secret":S}}),
            dict(type="text",text="Bearer "+S+"\nhttps://invalid.example/#s="+S)])])
        self.add(raw(data),True);self.save()
        out=await self.get()
        self.assertTrue(out["omitted"]);self.assertGreaterEqual(out["hidden"],7)

    async def test_large_result(self):
        self.add(raw(dict(self.entry,system="a"*readers.RESULT_READ_MAX)),True);self.save()
        self.assertEqual((await self.get())["reason"],"large")

    async def test_file_and_run_binding(self):
        self.events[0]["result"]["path"]="../cross.log";self.save()
        self.assertFalse((await self.get())["available"])
        self.events[0]["result"]["path"]="results/0001-model-input.log";self.save()
        self.primary.write_bytes(raw(self.entry)+b" ")
        self.assertEqual((await self.get())["reason"],"integrity")

    async def test_during_read_a_new_selection_invalidates_previous(self):
        original=readers.run_result
        def changed(*args):
            result=original(*args)
            self.add(raw(dict(self.entry,system="Смена")),True);self.save()
            return result
        with patch.object(readers,"run_result",side_effect=changed):
            self.assertEqual((await self.get())["reason"],"changing")
        self.assertEqual((await self.get())["system"],"Смена")

    async def test_choose_exact_attempt_even_after_missing_and_replacement(self):
        other="model-"+"2"*32
        last="model-"+"3"*32
        self.events.append(dict(kind="model_completed",call_id=CALL,run_id=RUN,seq=3,at=T,
                                tool_calls=2,model="m-1",duration_ms=133,text=S))
        self.events.append(dict(kind="model_started",call_id=other,run_id=RUN,seq=4,at=T))
        self.add(raw(dict(self.entry,system="Three")))
        self.events[-1]["call_id"]=last
        self.events.append(dict(kind="model_started",call_id=last,run_id=RUN,seq=6,at=T,message_count=25))
        self.add(raw(dict(self.entry,system="New three")),True)
        self.events[-1]["call_id"]=last
        self.save()
        for owner in (True,False):
            index=await self.get(INDEX+"?run="+RUN,owner=owner)
            self.assertEqual(len(index["calls"]),2)
            self.assertEqual([x["step"] for x in index["steps"]],[1,2,3])
            self.assertEqual([x["seq"] for x in index["steps"]],[2,4,6])
            a,b,c=index["steps"]
            self.assertEqual(a["uses"],2)
            self.assertEqual(b["reason"],"missing")
            self.assertEqual(c["input_seq"],7)
            self.assertTrue(c["fallback"])
            self.assertEqual(c["messages"],25)
            self.assertEqual((await self.get(PATH.replace(CALL,last),owner=owner))["system"],"New three")
            self.assertEqual((await self.get(owner=owner))["system"],self.entry["system"])
            self.assertEqual((await self.client.get(PATH.replace(CALL,other),headers=self.phone)).status,404)

    async def test_no_false_step_numbers_in_tail(self):
        for event in self.events:
            event["seq"]+=4800
        self.save()
        catalog=await self.get(INDEX+"?run="+RUN)
        self.assertTrue(catalog["partial"])
        self.assertIsNone(catalog["steps"][0]["step"])
        self.assertEqual(catalog["steps"][0]["seq"],4802)

    async def test_truncated_journal_can_still_identify_attempt(self):
        self.events=self.events[1:]
        self.save()
        steps=(await self.get(INDEX+"?run="+RUN))["steps"]
        self.assertEqual(steps[0]["reason"],"missing")

    async def test_ambiguous_attempt_is_refused(self):
        self.events.append(dict(self.events[-1], seq=3))
        self.save()
        self.assertEqual((await self.client.get(INDEX+"?run="+RUN,headers=self.phone)).status,409)
        self.assertFalse((await self.get())["available"])

    async def test_metadata_paging_and_redaction(self):
        entries=[dict(id=RUN[:-8]+format(400-i,"08x"),kind="chat_turn",goal_head="Bearer "+S,
                      run_label="Север",text=S) for i in range(49)]
        with patch.object(readers,"list_runs",return_value=entries) as runs:
            first=await self.get(INDEX)
            self.assertEqual(first["before"],entries[-2]["id"])
            self.assertEqual(len(first["runs"]),48)
            self.assertEqual(first["runs"][0]["title"],"")
            self.assertEqual(first["runs"][0]["room"],"Север")
            await self.get(INDEX+"?before="+first["before"])
            self.assertEqual(runs.call_args.kwargs["before"],entries[-2]["id"])
            self.assertEqual(runs.call_args.kwargs["audience"],"work")
            self.assertEqual((await self.client.get(INDEX+"?before=..",headers=self.phone)).status,409)

    async def test_sizing_per_role_without_body(self):
        self.events[0]["result"]["size"]=readers.RESULT_READ_MAX+1
        self.save()
        with patch.object(readers,"run_result",side_effect=AssertionError):
            self.assertEqual((await self.get(INDEX+"?run="+RUN))["steps"][0]["reason"],"large")
            self.assertNotIn("reason",(await self.get(INDEX+"?run="+RUN,owner=True))["steps"][0])
