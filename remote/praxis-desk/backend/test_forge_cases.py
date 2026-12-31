"""Read-only UI contracts. All names and data here are synthetic."""
import datetime as dt
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from test_praxis_phone import app
from deskd import forge_cases as cases, forge_reader, readers, praxis_window as window


T = "code-aabbccdd"
C = "code-11223344"
U = "agent-11111111"
R = "review-1234567890123456"
RUN = "run-20261220T123000000000Z-1122aabb"
CALL = "model-" + "1" * 32
ALT = "model-" + "2" * 32
HIDDEN = "PRIVATE-SYNTHETIC-CANARY"
CLOCK = "2026-12-20T12:00:00Z"
BASE = "/api/phone/forge/tasks"
LIVE = "/api/window/live-frame"


def dump(p, data):
    p.parent.mkdir(exist_ok=True, parents=True)
    p.write_text(json.dumps(data), encoding="utf-8")


def now(seconds=0):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)).isoformat()


class Views(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tree = Path(folder.name).resolve()
        self.enterContext(patch.object(readers, "tree", return_value=self.tree))
        self.enterContext(patch.object(app, "TOKEN", "synthetic-owner"))
        self.enterContext(patch.object(app, "_DEVICES_CACHE", {"stamp": None, "rows": []}))
        app._save_devices([{"id": "fixture", "hash": app._key_hash("synthetic-phone")}])
        self.client = TestClient(TestServer(app.build_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.phone = {"Authorization": "Bearer synthetic-phone"}
        self.owner = {"Authorization": "Bearer synthetic-owner"}
        self.tasks = self.tree / "memory/.forge/tasks"
        self.unit = self.tasks / T / "agents" / U
        self.unit.mkdir(parents=True)
        self.file = self.tree / "memory/work/linked" / T / "TASK.md"
        self.file.parent.mkdir(parents=True)
        proof = dict(schema=cases.SCHEMA, goal="Короткая цель", root_id=T, address=HIDDEN)
        proof["seal"] = cases._digest(proof)
        self.task = dict(id=T, goal=proof["goal"], linked_work=proof, status="active", secret=HIDDEN)
        dump(self.tasks / T / "task.json", self.task)
        key = cases._digest([RUN, CALL])
        origin = dict(tool="coding_session", run_id=RUN, call_id=CALL, call_key=key)
        receipt = dict(id="linked-"+T, root_id=T, phase="blocked", revision=1, action="block",
                       evidence_scope="authored decision only", results=["item"])
        fact = dict(root=T, item=U, kind="worker", verified=True, status="failed", execution="failed",
                    can_finish_wait=True, prompt=HIDDEN)
        self.card = dict(id=receipt["id"], schema=cases.SCHEMA, root_id=T, start_seal=proof["seal"],
                         phase="blocked", author_phase="blocked", delivery_state="settled", revision=1,
                         results={"item": dict(fact=fact, shown=True, decision=key, settled=True)}, waits={},
                         calls={key: dict(origin=origin, receipt=receipt)}, private=True, address=HIDDEN,
                         history=[dict(receipt, origin=origin, at=CLOCK, next_move=HIDDEN, reason="Только для окна")])
        self.save()
        self.run = self.tree / "memory/runs/2026-12" / RUN

    def save(self):
        row = dict(self.card, state_sha256=cases._digest(self.card))
        self.file.write_text("---\n"+"".join(k+": "+json.dumps(v)+"\n" for k,v in row.items())+"---\n"+HIDDEN,
                             encoding="utf-8", newline="\n")

    async def get(self, view, owner=False, **args):
        res = await self.client.get(BASE, params=dict(view=view, **args), headers=self.owner if owner else self.phone)
        self.assertEqual(res.status, 200, await res.text())
        self.assertEqual(res.headers["Cache-Control"], "private, no-store")
        self.assertNotIn(HIDDEN, await res.text())
        return await res.json()

    async def test_roles(self):
        for view in ("cases", "case", "team", "report"):
            self.assertEqual((await self.client.get(BASE, params={"view":view})).status,403)
        for headers in ({}, self.phone):
            self.assertEqual((await self.client.get(LIVE, headers=headers)).status,403)
        self.assertEqual((await self.client.post(LIVE, headers=self.owner)).status,405)

    async def test_independent_of_archive_and_payload(self):
        for i in range(60):
            tid = f"code-{i:08x}"
            dump(self.tasks/tid/"task.json",dict(id=tid,status="done",goal="test"))
        dump(self.unit/"result.json", {"result":HIDDEN})
        seen = []
        old = cases._raw
        def observe(*args, **kw):
            seen.append(args[-1])
            return old(*args, **kw)
        with patch.object(forge_reader, "task_detail", side_effect=AssertionError), patch.object(cases, "_raw", observe):
            first = await self.get("cases")
        self.assertTrue(set(seen) <= {"TASK.md","task.json"})
        self.assertEqual(len(first["items"]), cases.PAGE+1)
        second = await self.get("cases", before=first["more"])
        self.assertFalse({v["id"] for v in first["items"]} & {v["id"] for v in second["items"]})

    async def test_decision_is_separate_from_delivery(self):
        detail = await self.get("case",task_id=T)
        work = detail["work"]
        self.assertEqual((work["author"],work["delivery"]),("blocked","settled"))
        self.assertEqual(work["decision"]["action"],"block")
        self.assertEqual(work["decision"]["basis"][0]["execution"],"failed")
        self.assertNotIn("reason",work["decision"])
        full = await self.get("case",owner=True,task_id=T)
        self.assertEqual(full["work"]["decision"]["reason"],"Только для окна")
        self.card["results"]["item"]["decision"]="earlier"
        self.save()
        self.assertEqual((await self.get("case",task_id=T))["work"]["decision"]["basis"],[])

    async def test_bad_receipt_or_damage(self):
        self.card["calls"].clear()
        self.save()
        self.assertEqual((await self.get("case",task_id=T))["work"]["decision"],{"action":"unverified"})
        self.file.write_text(self.file.read_text("utf-8").replace("blocked","done"),encoding="utf-8")
        bad = await self.get("case",task_id=T)
        self.assertTrue(bad["unverified"])
        self.assertNotIn("work",bad)

    async def test_wrong_record_and_unreadable_are_not_done(self):
        dump(self.tasks/T/"task.json",dict(self.task,id=C))
        self.assertEqual((await self.get("cases"))["skipped"],1)
        for tid in (T,"..","wrong"):
            res=await self.client.get(BASE,params={"view":"case","task_id":tid},headers=self.phone)
            self.assertEqual(res.status,409)

    async def test_redirected_card(self):
        self.file.unlink()
        other=self.tree/"other"
        other.write_text(HIDDEN)
        try:
            self.file.symlink_to(other)
        except OSError:
            self.skipTest("no symlinks")
        self.assertTrue((await self.get("case",task_id=T))["unverified"])

    async def test_recent_process_identity_and_expiration(self):
        info=dict(task_id=T, supervisor_pid=7, process_identity={"nonce":2})
        dump(self.unit/"request.json",dict(info,id=U, status="running",brief=HIDDEN))
        for age,pid,expected in [(0,7,1),(-60,7,0),(0,8,0)]:
            dump(self.unit/"liveness.json",dict(dict(info,supervisor_pid=pid),schema=1,unit_id=U,
                                                 observed_at=now(age),state="alive"))
            self.assertEqual((await self.get("cases"))["items"][0]["running"],expected)
        dump(self.unit/"result.json", dict(status="stalled", iters_used=10,iters_max=10,result=HIDDEN))
        self.assertEqual((await self.get("case",task_id=T))["actors"][0]["reason"],"iteration_limit")

    def review(self):
        folder=self.tasks/T/"reviews"/R
        dump(folder/"subject.json",dict(id=R,task_id=T,schema=1))
        digest=hashlib.sha256((folder/"subject.json").read_bytes()).hexdigest()
        dump(folder/"record.json",dict(id=R,schema=1,task_id=T,kind="review",subject_sha256=digest,
                                       review_task_id=C,units=[dict(id=U)]))
        identity=dict(subject_sha256=digest)
        dump(self.tasks/C/"task.json",dict(id=C,self_review=identity,coordinator_task_id=T,coordinator_review_id=R))
        agent=self.tasks/C/"agents"/U
        dump(agent/"request.json",dict(id=U,task_id=C,role="reviewer",self_review=identity))
        result=dict(subject_sha256=digest,verdict="findings",findings=[
            dict(path="draft.ts",reason="Строка пропала"),dict(path="x",reason="password="+HIDDEN)],summary=HIDDEN)
        dump(agent/"result.json",dict(status="done",self_review=True,subject_sha256=digest,result=json.dumps(result)))
        return folder,agent

    async def test_subject_and_child_must_match(self):
        folder,agent=self.review()
        self.assertEqual((await self.get("case",task_id=T))["reviews"][0]["team"],C)
        report=await self.get("report",task_id=T,review_id=R)
        self.assertEqual(len(report["records"][0]["notes"]),1)
        dump(agent/"result.json",dict(status="done",self_review=True,subject_sha256="0"*64))
        self.assertEqual((await self.get("report",task_id=T,review_id=R))["records"],[])
        dump(folder/"subject.json", dict(id=R,task_id=T,schema=1,changed=True))
        data=await self.get("case",task_id=T)
        self.assertEqual((data["reviews"],data["skipped"]),([],1))

    def events(self, events, age=0, status="running", operator=False):
        dump(self.run/"manifest.json",dict(status=status,updated_at=now(age),event_seq=len(events),
             context=dict(run_id=RUN,kind="operator_control_probe" if operator else "chat_turn")))
        rows=[dict({"at":CLOCK,"seq":i,"run_id":RUN,"call_id":CALL},**event) for i,event in enumerate(events,1)]
        (self.run/"events.jsonl").write_text("".join(json.dumps(x)+"\n" for x in rows),encoding="utf8")

    async def live(self):
        res=await self.client.get(LIVE,headers=self.owner)
        self.assertEqual(res.status,200)
        self.assertEqual(res.headers["Cache-Control"],"private, no-store")
        self.assertNotIn(HIDDEN,await res.text())
        return await res.json()

    async def test_live_switch_same_run_and_pause(self):
        events=[dict(kind="model_input",metadata={"secret":HIDDEN},result=dict(run_id=RUN,result_id="a",size=500,inline=HIDDEN)),
                dict(kind="model_started",message_count=5,tool_count=6),
                dict(kind="model_completed",usage={"in":120,"cache_read":30,"out":5,"prompt":HIDDEN})]
        self.events(events)
        row=await self.live()
        self.assertTrue(row["input"])
        self.assertEqual((row["bytes"],row["messages"],row["usage"]["in"]),(500,5,120))
        events.append(dict(kind="model_started",call_id=ALT,message_count=1))
        self.events(events)
        row=await self.live()
        self.assertEqual((row["call"],row["usage"],row["input"]),(ALT,{},False))
        self.assertNotIn("bytes",row)
        events.append(dict(kind="status_changed",to_status="running"))
        self.events(events)
        self.assertNotIn("call",await self.live())

    async def test_no_historical_frame(self):
        events=[dict(kind="model_started", message_count=1)]
        for values in [dict(status="done"),dict(age=-601),dict(age=60),dict(operator=True)]:
            self.events(events,**values)
            self.assertEqual(await self.live(),{"state":"idle"})
        self.events(events)
        with patch.object(readers,"reader_status",return_value=dict(ever=True,alive=True,busy=False)):
            self.assertEqual(await self.live(),{"state":"idle"})
        with patch.object(readers,"reader_status",return_value=dict(ever=True,alive=False)):
            self.assertEqual(await self.live(),{"state":"unknown"})

    async def test_changing_or_invalid_frame(self):
        self.events([dict(kind="model_input",run_id="other")])
        self.assertEqual((await self.live())["state"],"unknown")
        self.events([dict(kind="model_started",seq=7)])
        self.assertEqual((await self.live())["state"],"changing")
        self.events([dict(kind="model_started"),dict(kind="model_input_fallback")])
        self.assertTrue((await self.live())["fallback"])
        self.events([dict(kind="model_completed",usage={"in":-1,"out":HIDDEN,"cache_read":True})])
        self.assertEqual((await self.live())["usage"],{})

if __name__ == "__main__":
    unittest.main()
