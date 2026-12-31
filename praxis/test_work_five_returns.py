"""An owed DM survives five separate linked returns, not five calls in one run."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import agent
from core import events
import forge
import mtproto_runner as runner
import run_manager
import run_resume
import telegram_outbox
import test_work_receipts_1612 as evidence
import test_work_reporting_2112 as reports
from test_work_barrier_2112 import request
from test_work_continuation_1912 import Crash, _inputs, _status, _text_lines, _tool
from test_work_pump_1612 import ROOT, _pending, _publish, _tick
import work_lifecycle as work
import work_loop
import work_return


FIRST_GOAL = "Compare the builds, then report back to the requester."
BLOCKER = "The archive owner must supply the missing reference snapshot."
NOTICE = "Review found a discrepancy. Nothing installed. Please send the reference snapshot."


def pending_review(verdict='findings', lead=None, *, target=ROOT):
    # Use the existing two-critic fixture under this pump's root. Only the
    # requests are live at registration; even cold repair must wait for results.
    layout = SimpleNamespace(review=forge.TASKS_DIR / target / "reviews" / evidence.RID,
                             child=forge.TASKS_DIR / evidence.CHILD)
    with patch.object(evidence, "ROOT", target):
        event = evidence.ReceiptTest.review_event(layout, verdict=verdict, lead=lead)
    files = [layout.child / "agents" / uid / "result.json" for uid in evidence.CRITICS]
    files.append(layout.marker)
    for path in files:
        path.rename(path.with_suffix(".pending"))

    def publish():
        for path in files:
            path.with_suffix(".pending").rename(path)
        return events.emit(event["kind"], event["source"], event["payload"], dedup_key=event["dedup_key"])

    return publish


def receipt(messages, call):
    # Read the model-facing JSON, not a card or the tool journal. The host may
    # append a ResultRef on the following line.
    text, = work_return._tool_blocks(messages, call)
    return json.JSONDecoder().raw_decode(text.lstrip())[0]


def bundle(messages):
    line, = _text_lines(messages, work_return.MARK)
    return json.loads(line.removeprefix(work_return.MARK))


class FiveReturns(unittest.TestCase):
    def restart(self):
        h = self.h
        manager = run_manager.RunManager(agent.BASE)
        h.patch.setattr(agent, "_RUN_MANAGER", manager)
        h.patch.setattr(work_return, "_next_scan", {})
        h.patch.setattr(work_return, "_SUPPLIED", {})
        h.box = telegram_outbox.TelegramOutbox()
        h.patch.setattr(runner, "_DIRECT_OUTBOX", h.box)
        h.box.recover()
        return manager

    def wait_for_next(self, goal, task_id, agent_id):
        h = self.h
        h.calls = []

        def wait():
            return _tool("remind_self", "wait", kind="wake", goal=goal,
                         after_forge_task=task_id, after_forge_agent=agent_id)

        def defer():
            target = receipt(h.calls[-1], "wait")
            return _tool("coding_session", "defer", action="work", task_id=ROOT,
                         work=dict(action="defer", reason="Need the next result", next_move="Compare evidence",
                                   revision=target["revision"], resume_on=target["target"],
                                   results=bundle(h.calls[0])["keys"]))

        h.run_steps(_status, wait, defer, h.end)
        self.assertEqual(len(h.calls), 4, h.card()["phase"])
        self.assertIs(bundle(h.calls[0])["report_required"], True)
        target = receipt(h.calls[2], "wait")
        self.assertIs(target["timer_created"], False)
        self.assertEqual(receipt(h.calls[-1], "defer")["resume_on"], target["target"])
        row = h.card()
        self.assertEqual(row["phase"], "deferred")
        self.assertEqual(list(row["waits"]), [target["target"]])
        self.assertEqual(work.last_decision(row)["condition"], "pending")
        self.assertEqual(row["report"]["delivery"]["state"], "owed")
        self.assertFalse(row["claim"] or _pending() or h.wire)
        self.assertEqual(agent._runs().manifest(h.rid)["status"], "done")
        return h.rid

    def test_self_follow_up_from_return_keeps_connection_and_promise(self):
        import asyncio
        import tasks
        h = self.h = reports.Reporting()
        self.addCleanup(h.doCleanups)
        h.setup_case(current_contract=True)
        h.patch.setenv('PRAXIS_CONTINUITY', '1')
        h.patch.setattr(runner, '_self_id', None)
        h.patch.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
        h.patch.setattr(agent, '_mailbox_evidence', lambda: '')
        h.patch.setattr(agent, '_mailbox_frame_block', lambda: '')
        def schedule():
            return _tool('remind_self', 'later', kind='linked_window', target=ROOT,
                         when='in 0m', goal='Check the cause myself')
        h.run_steps(_status, schedule, lambda: h.choose('continue'), h.end)
        previous = h.rid
        self.assertEqual(agent._runs().manifest(previous)['status'], 'done')
        self.assertIsNone(h.card()['claim'])
        self.assertEqual(h.card()['report']['delivery']['state'], 'owed')
        self.assertEqual([a['target'] for a in tasks.due()], [ROOT])
        self.assertFalse(h.wire)
        self.restart()
        h.calls = []
        body = 'Withdrawing the proposal after investigation; no installation.'
        h.steps = (_status, lambda: h.choose('drop', body=body), h.report, h.end)
        asyncio.run(runner._fire_due_tasks())
        self.assertNotEqual(h.rid, previous)
        self.assertIn('work_frame', str(h.calls[0]))
        self.assertEqual(h.card()['phase'], 'dropped')
        asyncio.run(runner._fire_due_tasks())
        self.assertEqual([x[:3] for x in h.wire], [(42, 14026, body)])

    def test_large_unrequested_review_preview_does_not_abort_or_prove_read(self):
        h = self.h = reports.Reporting()
        self.addCleanup(h.doCleanups)
        h.setup_case(current_contract=True)
        h.patch.setenv('PRAXIS_CONTINUITY', '1')
        h.patch.setenv('PRAXIS_WORK_EXIT', 'decision-v1')
        h.patch.setattr(agent.context_policy, 'inline_chars', lambda: 4000)
        issue = dict(path='candidate/code.py', reason='start-' + 'x'*2300 + '-end')
        def inspect():
            self.assertTrue(pending_review('insufficient', issue)())
            return _tool('coding_review', 'open', action='status', task_id=ROOT, review_id=evidence.RID)
        def decide():
            return h.renewed('drop', reason='Partial evidence only', report_text=NOTICE)
        h.run_steps(inspect, _status, decide, h.report, h.end)
        self.assertEqual(len(h.calls), 5, agent._runs().manifest(h.rid)['status'])
        block, = work_return._tool_blocks(h.calls[1], 'open')
        self.assertIn('review_leads', block)
        self.assertNotIn(issue['reason'], block)
        item, = [v for v in h.card()['results'].values() if v['fact']['kind'] == 'review']
        self.assertFalse(work_return._poll_proof(agent._runs(), item['polls'][0], fact=item['fact']))
        self.assertEqual(h.card()['phase'], 'dropped')
        self.assertEqual(len(h.wire), 1)

    def test_insufficient_return_opens_the_saved_issue_before_the_decision(self):
        h = self.h = reports.Reporting()
        self.addCleanup(h.doCleanups)
        h.setup_case(current_contract=True)
        h.patch.setenv('PRAXIS_CONTINUITY', '1')
        issue = dict(path='candidate/code.py', reason='Missing receipt during confirmation')
        publish = pending_review('insufficient', issue)
        self.wait_for_next('Read the verdict', evidence.CHILD, evidence.CRITICS[0])
        self.assertTrue(publish())
        h.calls = []

        def inspect():
            self.assertIn('review_leads', str(h.calls[0]))
            self.assertNotIn(issue['reason'], str(h.calls[0]))
            self.assertFalse(bundle(h.calls[0])['outcomes'][0]['can_prove_criterion'])
            return _tool('coding_review', 'open', action='status', task_id=ROOT, review_id=evidence.RID)

        def verify_lead():
            self.assertIn(issue['reason'], str(h.calls[-1]))
            self.assertIn('insufficient', str(h.calls[-1]))
            return _status()

        def decide():
            return h.renewed('drop', reason='Reproduced the reported issue', report_text=NOTICE)

        def report():
            decision = receipt(h.calls[-1], 'later-drop')
            self.assertEqual(decision['action'], 'drop')
            return h.report()

        h.run_steps(inspect, verify_lead, decide, report, h.end)
        self.assertEqual(len(h.calls), 5, work_return._tool_blocks(h.calls[-1], 'later-drop'))
        self.assertEqual(h.card()['phase'], 'dropped')
        self.assertEqual([x[:3] for x in h.wire], [(42, 14026, NOTICE)])
        _tick()
        self.assertEqual(len(h.wire), 1)
        self.assertFalse(h.card()['claim'] or h.card()['waits'] or _pending())

    def test_findings_release_wait_not_promise(self):
        h = self.h = reports.Reporting()
        self.addCleanup(h.doCleanups)
        h.setup_case(current_contract=True)  # owner DM #14026, explicit promise, first worker ready
        h.patch.setenv("PRAXIS_CONTINUITY", "1")
        runs = []
        for number, goal in enumerate((FIRST_GOAL, "Check the diff", "Compare both builds"), 502):
            runs.append(self.wait_for_next(goal, **request(number)))
            if number == 503:
                self.assertEqual(bundle(h.calls[0])["outcomes"][0]["wait_goal"], FIRST_GOAL)
                self.restart()
                _tick()
                self.assertEqual(len(h.calls), 4)  # no wake before the named result
            _publish(ROOT, number)

        publish = pending_review()
        runs.append(self.wait_for_next("Read the verdict", evidence.CHILD, evidence.CRITICS[0]))
        self.assertTrue(publish())
        h.calls = []

        def block():
            return h.renewed("block", reason="Review has findings", blocked_by=BLOCKER,
                             next_move="Compare with the reference snapshot", report_text=NOTICE)

        # Die after the wire receipt but before the next checkpoint. Recovery
        # must supply the existing receipt to the same run, not send again.
        manager = agent._runs()
        save = manager.store_result

        def interrupt(rid, value, **kw):
            ref = save(rid, value, **kw)
            if kw.get("event_kind", "tool_result") == "tool_result" and kw.get("call_id") == "report-3":
                raise Crash
            return ref

        with patch.object(manager, "store_result", interrupt), self.assertRaises(Crash):
            h.run_steps(_status, block, h.report, h.end)
        rid = h.rid
        runs.append(rid)
        self.assertEqual(len(set(runs)), 5)
        self.assertIn("work_frame", str(h.calls[0]))
        first = bundle(h.calls[0])
        self.assertEqual(first["last_decision"]["action"], "defer")
        self.assertEqual(first["last_decision"]["condition"], "met")
        self.assertEqual(first["author"]["next_move"], "Compare evidence")
        self.assertIs(first["report_required"], True)
        self.assertNotIn(FIRST_GOAL, json.dumps(first))
        outcome, = first["outcomes"]
        self.assertEqual((outcome["item"], outcome["wait_goal"]), (evidence.RID, "Read the verdict"))
        self.assertIs(outcome["can_prove_criterion"], False)
        self.assertRegex(str(h.calls[0]), r'"verdict"\s*:\s*"findings"')
        session, = [t for t in _inputs(rid)[0][1]["tools"] if t.get("name") == "coding_session"]
        schema = session["input_schema"]["properties"]["work"]["properties"]
        self.assertIn("blocked_by", schema)
        self.assertTrue({"block", "report"} <= set(schema["action"]["enum"]))
        self.assertEqual([entry[:3] for entry in h.wire], [(42, 14026, NOTICE)])
        work_loop.release(rid)
        manager = self.restart()
        self.assertTrue(any(e["to"] == "paused" for e in manager.recover(run_ids=[rid])))
        plan = run_resume.plan_resume(manager, rid)
        self.assertTrue(plan.auto_resume, plan.reason)
        recovery = agent.resume_durable_run(rid)
        self.assertEqual(manager.manifest(rid)["status"], "done", recovery)
        _tick()
        _tick()

        # The recovered closing call still sees the actual authored choice
        # and knows the accepted notice did not discharge the final report.
        last = _inputs(rid)[-1][1]["messages"]
        decision = receipt(h.calls[-1], "later-block")
        self.assertEqual(decision, receipt(last, "later-block"))
        self.assertEqual((decision["action"], decision["blocked_by"]), ("block", BLOCKER))
        self.assertEqual(decision["report_kind"], "blocker")
        self.assertIs(decision["final_report_due"], True)
        self.assertIs(decision["automatic_return"], False)
        self.assertEqual(receipt(h.calls[-1], "report-3")["state"], "accepted")
        row = h.card()
        self.assertEqual(row["phase"], "blocked")
        self.assertIs(work.view(row)["final_report_due"], True)
        self.assertEqual([e["run_id"] for e in row["history"] if e["action"] == "reserve"], runs)
        self.assertEqual(len(row["results"]), 5)
        self.assertEqual({item["settled"] for item in row["results"].values()}, set(runs))
        self.assertFalse(row["waits"] or row["claim"] or _pending() or manager.outstanding_tools(rid))
        self.assertEqual([entry[:3] for entry in h.wire], [(42, 14026, NOTICE)])
        self.assertEqual(row["report"]["delivery"]["receipt"], h.box.get(h.wire[0][3])["receipt"])
