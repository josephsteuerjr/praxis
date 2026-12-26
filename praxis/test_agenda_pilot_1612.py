"""Read-only overview. Real agenda, fake clock/files, no run started."""
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_work_overview_1612 as fixtures
import work_overview as overview


class Agenda(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.Overview("test_empty_and_call_validation")
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.ctx = SimpleNamespace(scope="owner", principal_id="praxis:self")
        self.enterContext(patch.dict(os.environ, PRAXIS_WORK_OVERVIEW="1", PRAXIS_LINKED_WORK=""))

    def test_private_read_is_idempotent(self):
        import agent
        f = self.f
        f.review()
        f.write(".outbox/epoch-repair/events.jsonl", "{}\n")
        f.write("work/linked/code-aaaaaaaa/TASK.md", "not a readable work card")
        f.write(".forge/seen.json", {})
        def tree():
            return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in f.base.rglob("*")}
        before = tree()
        with patch.object(agent, "BASE", f.base), patch.object(agent.tasks, "TASKS", f.memory/"tasks.json"), \
                patch.object(agent.run_context, "current_run", return_value=self.ctx):
            for _ in range(2):
                out = agent.tool_my_agenda()
                self.assertIn("Проверка этой версии ещё идёт.", out)
                self.assertNotIn(fixtures.SECRET, out)
            for scope, principal in [("group", "praxis:self"), ("owner", "other")]:
                with patch.object(agent.run_context, "current_run", return_value=SimpleNamespace(
                        scope=scope, principal_id=principal)):
                    self.assertNotIn("forge/", agent.tool_my_agenda())
            with patch.dict(os.environ, PRAXIS_WORK_OVERVIEW="", PRAXIS_LINKED_WORK="candidate-v1"):
                self.assertNotIn("forge/", agent.tool_my_agenda())
        self.assertEqual(before, tree())

    def test_revision_chain_not_sort_order(self):
        f = self.f
        path = f.review()
        old = "review-ffffffffffffffff"
        new = "review-0000000000000001"
        for rid, previous in [(old, None), (new, fixtures.RID)]:
            sha = f.subject(rid)
            pre = f".forge/tasks/{fixtures.ROOT}/reviews/{rid}/"
            f.write(pre + "record.json", dict(id=rid, kind="review", task_id=fixtures.ROOT,
                    previous_review_id=previous, subject_sha256=sha))
            f.write(pre + "author-disposition.json", dict(decision="reject", subject_sha256=sha))
        record = json.loads((f.memory / path / "record.json").read_bytes())
        f.write(path+"record.json", dict(record, previous_review_id=old))
        f.unit(fixtures.STAND, "verifications", "verify-01010101", "passed_with_skips")
        first = f.report()["items"][0]["reason"]
        self.assertIn("третьей версии", first)
        self.assertIn("Проверка с пропусками относится к предыдущей версии.", first)
        for digest, confirmed in [(sha, True), ("b"*64, False)]:
            item = f.life("ready", findings={new:digest})
            line = f.report(lifecycle=[item])["items"][0]["reason"]
            self.assertEqual(confirmed, "в карточке этой версии есть замечания." in line.lower())
            self.assertNotIn("Пришло ревью", line)
        for prev in [new, None, "review-4444444444444444"]:
            f.write(path+"record.json", dict(record, previous_review_id=prev))
            self.assertIn("не подтверждён", f.report()["items"][0]["reason"])

    def test_no_guess_or_repeated_prompt(self):
        self.f.review()
        for extra, expect in [({}, "Отложено тобой."),
                              ({"condition_state":"pending"},
                               "Отложено тобой. Условие возврата не изменилось.")]:
            report = self.f.report(lifecycle=[self.f.life("deferred", **extra)])
            self.assertEqual(report["items"][0]["reason"], expect)
            self.assertNotIn("сверить условие", overview.render(report))
        v = {"task":"other", "state":"passed_with_skips"}
        r = {"id":fixtures.RID, "decision":"reject", "subject_sha256":"a"*64}
        self.assertIn("без подтверждённой связи", overview._headline([r], [v], "ready", ""))
        self.assertIn("не подтверждён", overview._headline([r, dict(r, id="x",
                        previous_review_id=fixtures.RID)], [v], "ready", ""))
