"""Regression tests for review-899ab771511c4e72, using real local cards and receipts."""
import json
import os
import unittest
from unittest.mock import patch

import agent
import forge
import run_context
import work_lifecycle as work
import work_receipts as receipts
import work_return as ret
from core import events
import test_linked_pilot_1612 as pilot
import test_work_lifecycle_1612 as helpers
import test_work_receipts_1612 as fixtures
from test_work_receipts_1612 import ROOT, WORKER, CHILD, RID, STAND, VID, CRITICS, save, change


class Acceptance(unittest.TestCase):
    def setUp(self):
        self.case = pilot.Pilot("test_verdict_and_missing_choice_even_without_linked_card")
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.h = self.case.h
        self.h.root, self.h.child = self.h.tasks / ROOT, self.h.tasks / CHILD
        self.h.review = self.h.root / "reviews" / RID
        self.h.review_event = lambda: fixtures.ReceiptTest.review_event(self.h)

    def test_repair_duplicate_armed_followups_without_writing_on_read(self):
        from telegram_followups import FollowUpLedger
        path = self.h.base/"old-ledger.json"
        ledger = FollowUpLedger(path)
        rows = [ledger.create(target_ref="7", target_label="A", target_peer_id=7, target_user_id=7,
                              sent_message_id=n, request_text="check", sent_at=n, notify_owner=True)
                for n in (10, 20)]
        ledger.observe_incoming(peer_id=7, sender_id=7, message_id=51, text="A", received_at=51)
        prior = json.loads(path.read_bytes())
        for item in prior["items"]:
            item["notice_skipped"] = ""
        save(path, prior)
        raw = path.read_bytes()
        self.assertEqual([rows[1]["id"]], [i["id"] for i in ledger.pending_notifications()])
        self.assertEqual(raw, path.read_bytes())
        self.assertTrue(ledger.mark_notified(rows[1]["id"]))
        change(path, items=[ledger.get(rows[0]["id"])])
        ledger.set_notice(rows[0]["id"], True)
        self.assertFalse(ledger.pending_notifications())

    def _changed(self):
        h = self.h
        h.pump()
        self.assertFalse(h.voices)
        self.assertEqual("uncertain", h.row()["phase"])
        self.assertFalse(any(i.get("settled") for i in h.row()["results"].values()))

    def test_f2_merged_observations_and_late_emit(self):
        import forge_worker
        self.h.worker()
        unit = self.h.root / "agents" / WORKER
        result = unit / "result.json"
        request = unit / "request.json"
        data = json.loads(result.read_bytes())
        save(result, {"status": "running", "observation": 123})
        with patch.object(forge, "_published_worker_owner", return_value=True), \
             patch.object(forge, "_admission_reason", return_value=""):
            self.assertTrue(forge_worker._publish_result(request, ROOT, data))
        self.assertEqual(123, data["observation"])
        self.assertEqual(data, json.loads(result.read_bytes()))
        import hashlib
        digest = hashlib.sha256(result.read_bytes()).hexdigest()
        change(unit / "checkpoint.json", result_sha256=digest)
        forge.emit_unit_event(ROOT, WORKER, data, json.loads(request.read_bytes()))
        event, = events.forge_publications(set())
        self.assertEqual(digest, event["payload"]["result_sha256"])
        self.assertTrue(receipts.resolve(self.h.base, event)["verified"])
        change(result, observation=456)
        forge.emit_unit_event(ROOT, WORKER, data, json.loads(request.read_bytes()))
        self.assertEqual([event], list(events.forge_publications(set())))
        self.assertFalse(receipts.resolve(self.h.base, event)["verified"])


    def test_f1_worker_changed_after_reservation(self):
        h = self.h
        h.record()
        claim = h.reserve()
        self.assertTrue(claim)
        h.worker(revision="c")
        self._changed()

    def test_f1_worker_changed_before_reservation(self):
        h = self.h
        h.record()
        (h.root / "agents" / WORKER / "checkpoint.json").unlink()
        self.assertIsNone(h.reserve())
        self._changed()

    def _register(self, tid, uid):
        args = dict(kind="wake", goal="Inspect", after_forge_task=tid, after_forge_agent=uid)
        with helpers.bound(self.h.ctx, "remind_self", args, "stand"):
            self.assertIn("forge_event", agent.tool_remind_self(**args))
        ret.repair(self.h.base, ROOT)
        self.assertTrue(self.h.reserve())

    def test_f1_review_lost_marker_after_reservation(self):
        self.h.review_event()
        self._register(CHILD, CRITICS[1])
        self.h.marker.unlink()
        self._changed()

    def test_f1_verification_changed_after_reservation(self):
        h = self.h
        fixtures.ReceiptTest.verification(h)
        result = h.tasks / STAND / "verifications" / VID / "result.json"
        self._register(STAND, VID)
        result.unlink()
        self._changed()

    def test_f1_change_between_preflight_and_admission(self):
        h = self.h
        h.record()
        original = agent.forge_event_turn
        def race(events, *, linked):
            h.worker(revision="b")
            return original(events, linked=linked)
        with patch.object(agent, "forge_event_turn", race):
            self._changed()

    def test_f2_unconfirmed_loss_and_valid_publication_survive_compaction(self):
        h = self.h
        current = h.worker()
        h.wait()
        loss = dict(current, payload=dict(current["payload"], forge_status="lost", status="failed"))
        h.emit(loss, current)
        with patch.object(events, "KEEP", 1):
            for k in range(6):
                events.emit("other", "fixture", {}, dedup_key="other-" + str(k))
            events.compact()
        h.pump()
        h.manager = helpers.run_manager.RunManager(h.base)
        h.pump()
        self.assertEqual(len(h.voices), 1)
        item, = h.row()["results"].values()
        self.assertTrue(item["publications"])
        self.assertFalse(any(e["payload"]["forge_status"] == "done" for e in events.undelivered(ret.KINDS)))
        self.assertEqual(item["settled"], h.voices[0])

    def test_f2_ack_of_old_generation_does_not_cover_future_generation(self):
        h = self.h
        h.emit(h.worker())
        h.pump()
        self.assertFalse(events.undelivered(ret.KINDS))
        h.manager = helpers.run_manager.RunManager(h.base)
        h.emit(h.worker(revision="d"))
        h.pump()
        self.assertEqual({"a"*32, "d"*32}, {i["fact"]["generation"] for i in h.row()["results"].values()})
        self.assertFalse(h.voices)

    def test_f3_second_expected_result_survives_pause_and_joins_return(self):
        h = self.h
        first = h.worker()
        token = json.loads(h.wait())["target"]
        second = h.worker(pilot.OTHER)
        h.wait(pilot.OTHER, "second")
        self.assertIn("deferred", h.choice("defer", resume_on=token))
        h.emit(second)
        with patch.object(ret, "repair"):
            h.pump()
        self.assertFalse(h.voices)
        self.assertEqual("deferred", h.row()["phase"])
        h.manager = helpers.run_manager.RunManager(h.base)
        h.emit(first)
        h.pump()
        h.pump()
        self.assertEqual(len(h.voices), 1)
        self.assertEqual(2, len(h.row()["results"]))
        self.assertTrue(all(i.get("settled") == h.voices[0] for i in h.row()["results"].values()))

    def test_f4_urgent_and_hourly_fallback_exclude_linked_even_if_disabled(self):
        h = self.h
        h.record()
        h.reserve()
        pair = ROOT + ":" + WORKER
        group = [dict(task_id=ROOT, key=pair, agent_id=WORKER, priority="urgent"),
                 dict(task_id="code-11112222", key="code-11112222:"+WORKER, agent_id=WORKER, priority="normal")]
        with patch.dict(os.environ, PRAXIS_LINKED_WORK="off", PRAXIS_FORGE_EVENTS="off"), \
             patch.object(forge, "_scan_worker_completions", return_value=group), \
             patch.object(forge, "_wake_load_seen", return_value=set()), \
             patch.object(forge, "_wake_save_seen") as seen:
            self.assertEqual([group[1]], forge.pending_completions(False))
            self.assertFalse(forge.has_urgent_pending())
            self.assertEqual([group[1]], forge.pending_completions())
            seen.assert_called_once_with({group[1]["key"]})

    def test_f5_explicit_narrate_stays_available_without_automatic_recipient(self):
        h = self.h
        h.record()
        claim = h.reserve()
        saved = h.voice
        observations = []
        def spy(*args, **kwargs):
            ctx = run_context.current_run(required=True)
            with patch.object(forge, "task_origin", return_value="") as origin, \
                 patch.object(agent, "_TELETHON", {}), patch.dict(os.environ, PRAXIS_NARRATION="1"):
                agent.tool_narrate("private", ROOT)
                observations.append((ctx.to_dict(), origin.called, kwargs["extra_system"]))
            return saved(*args, **kwargs)
        with patch.object(agent, "_voice", spy):
            h.pump()
        (ctx, resolved, frame), = observations
        self.assertEqual(claim["run_id"], ctx["run_id"])
        self.assertTrue(resolved)
        self.assertIn("narrate", frame)
        self.assertFalse(ctx.get("delivery_chat_id"))
        with run_context.bind_run(run_context.RunContext.from_dict(ctx)), \
             patch.object(forge, "task_origin", return_value="") as origin, \
             patch.object(agent, "_TELETHON", {}), patch.dict(os.environ, PRAXIS_NARRATION="1"):
            agent.tool_narrate("private", "code-22222222")
            origin.assert_called_once_with("code-22222222")
        with run_context.bind_run(h.ctx), patch.object(forge, "task_origin", return_value="") as origin, \
             patch.dict(os.environ, PRAXIS_NARRATION="1"):
            agent.tool_narrate("ordinary", ROOT)
            origin.assert_called_once_with(ROOT)

    def test_f6_invalid_payload_does_not_block_following_receipt(self):
        self._bad_event("bad", ["invalid"])

    def test_f6_invalid_key_does_not_block_following_receipt(self):
        self._bad_event(["bad"], {"task_id": ROOT})

    def _bad_event(self, key, payload):
        h = self.h
        valid = h.worker()
        h.wait()
        bad = dict(valid, payload=payload, dedup_key=key, ts=1, id="bad")
        events.JOURNAL.write_text(json.dumps(bad)+"\n", encoding="utf8")
        h.emit(valid)
        h.pump()
        self.assertEqual(len(h.voices), 1)
        self.assertIn("bad", events.JOURNAL.read_text(encoding="utf8"))

    def test_f7_verified_findings_survive_author_choice(self):
        h = self.h
        self.case._third_review()
        rv = "review-0000000000000003"
        path = h.root / "reviews" / rv / "author-disposition.json"
        import work_bridge
        card, = work.list_cards(h.base)
        for action, expected in (("accept", "принято автором"), ("defer", "отложено"),
                                 ("reject", "Версия отклонена")):
            change(path, decision=action)
            sha = json.loads(path.read_bytes())["subject_sha256"]
            for digest in (sha, "a"*64):
                card["findings"] = {rv:digest}
                with patch.object(work, "list_cards", return_value=[card]):
                    text = work_bridge.agenda(h.base, h.owner).split("\n{")[0]
                self.assertIn(expected, text)
                self.assertEqual("в карточке этой версии есть замечания." in text.lower(), digest == sha)
                self.assertNotIn("Пришло ревью", text)
                self.assertIn("Решение о продолжении не записано.", text)
