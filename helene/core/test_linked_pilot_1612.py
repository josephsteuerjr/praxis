"""Exercise the actual host tools, receipts and dispatch with a disposable owner."""
from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import datetime, timezone
import json
import os
from unittest import TestCase
from unittest.mock import patch

import agent
import forge
import run_context
import work_bridge
import work_lifecycle as work
import work_receipts as receipts
import work_return as ret
import test_work_lifecycle_1612 as f
from test_work_receipts_1612 import ROOT, WORKER, save

OTHER = "agent-91929394"


def _utc_stamp(day, hour, minute, second, microsecond=0):
    # Agenda displays the machine's local wall clock, but the store records UTC.
    local = datetime(2026, 12, day, hour, minute, second, microsecond)
    return local.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Pilot(TestCase):
    def setUp(self):
        self.h = h = f.Work("test_actual_worker_event_and_repair_return_once")
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.assertIn("linked-", h.start())

    def _third_review(self):
        h = self.h
        last = None
        for n in (1, 2, 3):
            rid = f"review-{n:016x}"
            folder = h.tasks / ROOT / "reviews" / rid
            sha = save(folder / "subject.json", dict(schema=1, task_id=ROOT, id=rid))
            record = dict(id=rid, task_id=ROOT, kind="review", subject_sha256=sha,
                          previous_review_id=last)
            if n == 3:
                stand = "code-aaaaaaaa"
                from test_work_overview_1612 import planned_stand
                record["schema"] = 1
                record["verification"], request = planned_stand(stand)
                save(h.tasks / stand / "task.json", dict(id=stand, status="done", root="/stand",
                     coordinator_task_id=ROOT, coordinator_review_id=rid))
                where = h.tasks / stand / "verifications/verify-12345678"
                save(where / "request.json", dict(id="verify-12345678", task_id=stand, **request))
                save(where / "result.json", dict(status="passed_with_skips", skipped=1, failed=0,
                     checks=[dict(request["checks"][0], status="timed_out")],
                     finished="2026-12-15T21:30:00Z"))
            save(folder / "record.json", record)
            save(folder / "author-disposition.json", dict(decision="reject",
                 subject_sha256=record["subject_sha256"]))
            last = rid
        save(h.tasks / ROOT / "coordinator-checkpoint.json", dict(task_id=ROOT,
             revision=1, next_action="Отложено тобой в 12:34. Условие возврата не изменилось."))

    def _overview(self):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=timezone.utc):
                return cls(2026, 12, 16, 2, 3).astimezone(tz)
        import work_overview  # Cache the real datetime class before replacing the clock.
        with patch("datetime.datetime", Clock), run_context.bind_run(self.h.owner):
            result = agent.tool_my_agenda()
        return result.split('\n{"events_enabled":')[0]

    def test_verdict_and_missing_choice_even_without_linked_card(self):
        self._third_review()
        h = self.h
        for cards in (work.list_cards(h.base), []):
            with patch.object(work, "list_cards", return_value=cards):
                text = self._overview()
                self.assertIn("третьей версии не подтверждено. Версия отклонена.", text)
                self.assertIn("Проверка с пропусками относится к этой версии.", text)
                self.assertIn("Решение о продолжении не записано.", text)
                self.assertNotIn("Отложено тобой", text)
                self.assertNotIn("12:34", text)
        self.assertEqual("", work_bridge.agenda(h.base, h.ctx))

    def test_late_event_preserves_decision_time_and_exact_condition(self):
        self._third_review()
        h = self.h
        awaited = h.worker()
        token = json.loads(h.wait())["target"]
        self.assertIn("Решение о продолжении не записано.", self._overview())
        paused_at = _utc_stamp(16, 0, 49, 59, 201000)
        with patch.object(work.work_store, "_now", return_value=paused_at):
            self.assertIn("deferred", h.choice("defer", resume_on=token))
        other = h.worker(OTHER)
        work.observe(h.base, receipts.resolve(h.base, other))
        before = h.row()
        self.assertNotEqual(before["updated_at"], work.last_decision(before)["at"])
        text = self._overview()
        self.assertIn("Версия отклонена. Проверка с пропусками относится к этой версии.", text)
        self.assertIn("Отложено тобой в 00:49. Условие возврата не изменилось.", text)
        self.assertNotIn("личное основание", text)
        self.assertNotIn("Решение о продолжении не записано.", text)
        self.assertEqual(before, h.row())
        self.assertEqual(text, self._overview())
        self.assertFalse(h.voices)
        work.observe(h.base, receipts.resolve(h.base, awaited))
        after = self._overview()
        self.assertNotIn("Условие возврата не изменилось", after)
        self.assertIn("   Пауза снята: условие возврата выполнено. Ты отложила дело в 00:49.", after.splitlines())
        self.assertNotIn("Отложено тобой", after)
        # The sealed checkpoint binds this result, independent of timestamp display.
        self.assertIn(WORKER + " — завершил работу", after)
        self.assertIn("Версия отклонена. Проверка с пропусками относится к этой версии.", after)
        claim = h.reserve()
        self.assertEqual(json.loads(claim["bundle"])["last_decision"],
                         {"action":"defer", "revision":3, "at":paused_at, "condition":"met"})

    def test_return_after_midnight_dates_the_original_pause(self):
        import work_overview
        paused = datetime(2026, 12, 15, 23, 57, 4).astimezone()
        choice = dict(action="defer", at=paused.astimezone(timezone.utc).isoformat(), condition="met")
        moment = datetime(2026, 12, 16, 0, 2).astimezone()
        self.assertEqual("Пауза снята: условие возврата выполнено. Ты отложила дело 15.12.2026 в 23:57.",
                         work_overview._decision_line(choice, moment))

    def test_manual_choice_is_not_a_condition_and_resume_replaces_it(self):
        self._third_review()
        h = self.h
        h.worker()
        h.wait()
        with patch.object(work.work_store, "_now", return_value=_utc_stamp(15, 0, 49, 4)):
            self.assertIn("deferred", h.choice("defer"))
        text = self._overview()
        self.assertIn("Отложено тобой 15.12.2026 в 00:49.", text)
        self.assertNotIn("Условие возврата", text)
        with patch.object(work.work_store, "_now", return_value=_utc_stamp(16, 1, 55, 0)):
            h.choice("resume", call="resume")
        self.assertIn("Ты возобновила работу в 01:55.", self._overview())
        self.assertNotIn("Отложено тобой", self._overview())
        with patch.object(work.work_store, "_now", return_value=_utc_stamp(16, 1, 58, 0)):
            h.choice("continue", call="go")
        self.assertIn("Ты решила продолжить в 01:58.", self._overview())
        self.assertNotIn("возобновила", self._overview())

    def test_unverified_or_changed_wait_never_says_unchanged(self):
        h = self.h
        h.worker()
        token = json.loads(h.wait())["target"]
        h.choice("defer", resume_on=token)
        for broken in ("wait", "resume", "receipt", "clock", "wait_receipt"):
            r = h.row()
            if broken == "wait":
                r["waits"][token]["root"] = "code-45678901"
            elif broken == "resume":
                r["resume_on"] = "other"
            elif broken == "clock":
                r["history"][-1]["at"] = "no time"
            else:
                entry = r["history"][-1 if broken == "receipt" else -2]
                del r["calls"][entry["origin"]["call_key"]]
            view = work.view(r)
            with patch.object(work, "list_cards", return_value=[view]):
                text = self._overview()
                self.assertNotIn("Условие возврата не изменилось", text)
                self.assertIn("требует сверки", text)
                self.assertNotIn("Решение о продолжении не записано", text)

    def test_real_schema_exposes_explicit_choices_only_when_requested(self):
        tools, reminder, agenda = copy.deepcopy((agent.FORGE_TOOLS, agent.REMIND_SELF_TOOL,
                                                agent.MY_AGENDA_TOOL))
        spec = next(t for t in tools if t["name"] == "coding_session")
        fields = spec["input_schema"]["properties"]
        if "work" not in fields:
            work_bridge.describe_pilot(tools, reminder, agenda)
        self.assertIn("work", fields["action"]["enum"])
        self.assertIn("resume_on", fields["work"]["properties"])
        self.assertIn("after_forge_task", reminder["description"])
        self.assertIn("defer", fields["work"]["properties"]["action"]["enum"])

    def test_skipped_stand_unblocks_exact_wait_but_cannot_finish(self):
        from test_work_receipts_1612 import ReceiptTest, CHILD, RID, STAND, VID, change
        h = self.h
        h.root, h.child = h.tasks / ROOT, h.tasks / CHILD
        h.review = h.root / "reviews" / RID
        h.review_event = lambda: ReceiptTest.review_event(h)
        ReceiptTest.verification(h)
        result = h.tasks / STAND / "verifications" / VID / "result.json"
        change(result, status="passed_with_skips", finished="T1", skipped=1, failed=0,
               checks=[dict(id="c1", command="tests", status="timed_out")])
        args = dict(kind="wake", goal="Inspect", after_forge_task=STAND, after_forge_agent=VID)
        with f.bound(h.ctx, "remind_self", args, "verify-wait"):
            self.assertIn("forge_event", agent.tool_remind_self(**args))
        h.pump()
        h.pump()
        self.assertEqual(1, len(h.voices))
        (key, item), = h.row()["results"].items()
        self.assertEqual("passed_with_skips", item["fact"]["status"])
        self.assertIn("failed evidence", h.choice("finish", results=[key],
                                              checks=[dict(key=key, detail="test")]))

    def test_same_result_without_wait_does_not_wake_or_change_decision(self):
        h = self.h
        event = h.worker()
        h.emit(event)
        h.pump()
        h.pump()
        self.assertFalse(h.voices)
        self.assertEqual("active", h.row()["phase"])
        result, = work.view(h.row())["outcomes"]
        self.assertFalse(result["expected"])
        self.assertFalse(result["shown"])
        self.assertFalse(f.events.undelivered(ret.KINDS))
        self.assertEqual([result["key"]], json.loads(h.wait())["already_received"])
        h.pump()
        h.pump()
        self.assertEqual(1, len(h.voices))
        self.assertEqual(h.voices[0], h.row()["results"][result["key"]]["settled"])

    def test_wrong_wait_preserved_no_broad_wake(self):
        h = self.h
        original = h.worker()
        wait = json.loads(h.wait())
        h.emit(h.worker(OTHER))
        # Simulate pending execution, no result file yet for the awaited worker.
        with patch.object(ret, "repair"):
            h.pump()
        self.assertFalse(h.voices)
        self.assertIn(wait["target"], h.row()["waits"])
        self.assertEqual("waiting", h.row()["phase"])
        h.emit(original)
        h.pump()
        h.pump()
        self.assertEqual(1, len(h.voices))
        rr = h.row()["results"]
        self.assertEqual(1, sum(bool(i["shown"]) for i in rr.values()))
        self.assertEqual(2, len(rr))

    def test_private_pause_ignores_other_event_then_exact_condition(self):
        h = self.h
        expected = h.worker()
        token = json.loads(h.wait())["target"]
        other = h.worker(OTHER)
        h.wait(OTHER, "wait-other")
        self.assertIn("condition", h.choice("defer", call="bad", resume_on="arbitrary words"))
        self.assertEqual("deferred", json.loads(h.choice("defer", resume_on=token))["phase"])
        h.emit(other)
        with patch.object(ret, "repair"):
            h.pump()
        self.assertFalse(h.voices)
        before = h.row()
        with run_context.bind_run(h.owner):
            for _ in range(2):
                self.assertIn("Условие возврата не изменилось", agent.tool_my_agenda())
        self.assertEqual(before, h.row())
        h.emit(expected)
        h.pump()
        h.pump()
        self.assertEqual(1, len(h.voices))
        r = h.row()
        self.assertEqual("ready", r["phase"])
        self.assertEqual("", r["resume_on"])
        self.assertEqual([WORKER], [x["fact"]["agent_id"] for x in r["results"].values()
                                    if x["via_condition"] and x["shown"]])

    def test_new_comment_does_not_lift_pause_even_after_restart(self):
        h = self.h
        h.choice("defer")
        h.emit(h.worker())
        h.pump()
        h.manager = f.run_manager.RunManager(h.base)
        h.pump()
        self.assertFalse(h.voices)
        self.assertEqual("deferred", h.row()["phase"])
        self.assertRegex(work_bridge.agenda(h.base, h.owner), r"Отложено тобой .*в \d\d:\d\d\.")
        self.assertNotIn("Условие возврата не изменилось", work_bridge.agenda(h.base, h.owner))
        h.choice("resume", call="resume")
        h.pump()
        self.assertFalse(h.voices)

    def test_poll_proof_arrives_between_reservation_and_dispatch(self):
        h = self.h
        event = h.worker()
        h.wait()
        fact = receipts.resolve(h.base, event)
        work.observe(h.base, fact)
        claim = h.reserve()
        self.assertIn("без отправки", json.loads(claim["bundle"])["author"]["bounds"])
        h.manager.create(h.owner, "fixture")
        h.manager.transition(h.owner.run_id, "running")
        args = dict(action="poll", task_id=ROOT, agent_id=WORKER)
        with f.bound(h.owner, "coding_agent", args, "early"):
            output = agent.tool_coding_agent(**args)
        h.input(h.owner.run_id, [dict(role="tool", tool_call_id="early", content=output)])
        h.emit(event)
        h.pump()
        h.pump()
        self.assertFalse(h.voices)
        self.assertFalse(h.row()["claim"])
        self.assertEqual(h.owner.run_id, h.row()["results"][fact["key"]]["settled"])

    def test_concurrent_starts_dispatch_once_per_distinct_call(self):
        h = self.h
        first = h.row()
        def competing(n):
            a = dict(h.start_args, goal="Another goal " + str(n))
            with f.bound(h.ctx, "coding_session", a, "accept-"+str(n)):
                return agent.tool_coding_session(**a)
        new = ["code-11111111", "code-22222222"]
        with patch.object(forge, "_id", side_effect=new) as ids, ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(competing, [1, 2, 1, 2]))
        self.assertEqual(2, ids.call_count)
        roots = [next(r for r in new if r in response) for response in responses]
        self.assertEqual(roots[:2], roots[2:])
        self.assertEqual(set(roots), set(new))
        self.assertEqual({ROOT, *new}, set(work.roots(h.base)))
        self.assertIn(ROOT, h.start())
        self.assertEqual(first, h.row())

    def _missing(self):
        h = self.h
        path = h.tasks / ROOT / "agents" / WORKER
        save(path / "request.json", dict(id=WORKER, task_id=ROOT, created="T0", role="worker",
             root=str(h.source), supervisor_pid=99999999, supervisor_started_at="T0"))
        wait = json.loads(h.wait())
        event = dict(id="evt-lost", kind="subagent_result", source="forge", dedup_key=f"forge:{ROOT}:{WORKER}",
                     payload=dict(schema="praxis.subagent-result.v1", task_id=ROOT, agent_id=WORKER,
                                  role="worker", status="failed", forge_status="lost", started_at="T0"))
        return path, wait["target"], event

    def test_no_file_is_not_loss_event_and_living_worker_is_not_lost(self):
        h = self.h
        path, target, event = self._missing()
        h.pump()
        self.assertIn(target, h.row()["waits"])
        self.assertFalse(h.voices)
        h.emit(event)
        with patch.object(forge, "_pid_alive", return_value=True):
            h.pump()
        self.assertFalse(h.voices)
        self.assertIn(target, h.row()["waits"])
        save(path/"stop-request.json", {"state":"pending"})
        h.pump()
        self.assertFalse(h.voices)
        self.assertTrue(f.events.undelivered(ret.KINDS))

    def test_lost_worker_confirmed_once_not_success(self):
        h = self.h
        path, target, event = self._missing()
        self.assertIsNone(ret.confirmed_loss(h.base, dict(event, payload=dict(event["payload"],started_at="old"))))
        h.emit(event)
        h.pump()
        h.pump()
        self.assertEqual(1, len(h.voices))
        r = h.row()
        self.assertNotIn(target, r["waits"])
        (key, item), = r["results"].items()
        self.assertEqual(("loss", "lost", "failed"), tuple(item["fact"][k] for k in
                         ("kind", "forge_status", "status")))
        self.assertIn("failed evidence", h.choice("finish", results=[key],
                                             checks=[dict(key=key, detail="test")]))
        self.assertFalse(f.events.undelivered(ret.KINDS))

    def test_disabled_modes_and_missing_source_are_not_consent(self):
        h = self.h
        for flag in ("", "candidate-v1", "on"):
            with patch.dict(os.environ, PRAXIS_LINKED_WORK=flag, PRAXIS_WORK_OVERVIEW="1"):
                self.assertIn("off", h.start())
                self.assertFalse(work.enabled())
        self.assertIn("explicit source", h.start(h.owner))

    def test_unrequested_loss_only_for_review(self):
        h = self.h
        path, target, event = self._missing()
        # Register an independent worker under the same root.
        fresh = path.parent / OTHER
        req = json.loads((path/"request.json").read_bytes())
        save(fresh/"request.json", dict(req, id=OTHER))
        h.emit(dict(event, payload=dict(event["payload"], agent_id=OTHER),
                    dedup_key=f"forge:{ROOT}:{OTHER}"))
        h.pump()
        self.assertIn(target, h.row()["waits"])
        self.assertFalse(h.voices)
        self.assertEqual(1, len(h.row()["results"]))
        self.assertFalse(f.events.undelivered(ret.KINDS))


    def test_fourteenth_paused_agenda_moves_only_the_check_with_its_backlink(self):
        self._third_review()
        h = self.h
        self.assertIn("deferred", h.choice("defer"))
        before = h.row()
        reviews = h.tasks/ROOT/"reviews"
        second, third = ("review-" + f"{i:016x}" for i in (2, 3))
        for rid in second, third:
            (reviews/rid/"author-disposition.json").unlink()
        records = {rid: json.loads((reviews/rid/"record.json").read_bytes()) for rid in (second, third)}
        plan = records[third].pop("verification")
        stand = h.tasks/plan["task_id"]/"task.json"
        for current, other in ((second, third), (third, second)):
            save(reviews/current/"record.json", dict(records[current], verification=plan, schema=1))
            save(reviews/other/"record.json", records[other])
            save(stand, dict(json.loads(stand.read_bytes()), coordinator_review_id=current))
            for flag in ("pilot-v2", ""):
                with patch.dict(os.environ, PRAXIS_LINKED_WORK=flag, PRAXIS_WORK_OVERVIEW="1"):
                    text = self._overview()
                    self.assertIn(f"verify-12345678 · версия {int(current[-1])} ({current}) — завершена с пропусками", text)
                    self.assertNotIn("у " + other, text)
        self.assertEqual(before, h.row())
