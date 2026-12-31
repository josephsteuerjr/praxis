"""Actual Forge worker processes in an isolated task. Only the SDK is a fixture."""
from pathlib import Path
import contextlib
import hashlib
import json
import os
import runpy
import signal
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

import praxis_test
import forge
import forge_runtime as rt
import forge_review as review
import llm
import work_receipts

URL = "https://fixture.invalid/v1/"
POLICY = dict(method="openai-utf8-upper-v1", model="fixture", certificate="synthetic-1byte",
              route_limit=1200000, reserve=4096, fixed=48, per_message=4, per_tool=12,
              extra_bytes=512, endpoint_sha256=hashlib.sha256(URL.encode()).hexdigest())
OWNER, CHILD, UID, RID = "code-11223344", "code-abcdef12", "agent-aabbccdd", "review-0123456789abcdef"


def setup(base, stack):
    tasks = base / "memory/.forge/tasks"
    for mod, name, x in [
        (forge, "BASE", base), (forge, "TASKS_DIR", tasks), (forge, "STATE_DIR", tasks.parent),
        (forge, "_event", lambda *a, **k: None), (forge, "emit_unit_event", lambda *a, **k: None),
        (llm, "_config", lambda: {"roles":{"voice":{"framework":"openai","model":"fixture"}}, "frameworks":{}}),
        (llm, "_resolve_requested_model", lambda *a: ("openai", "fixture")),
    ]:
        stack.enter_context(patch.object(mod, name, x))
    stack.enter_context(patch.dict(os.environ, PRAXIS_REVIEW_BOUND_V1=json.dumps(POLICY),
                                  PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC="0", PRAXIS_LINKED_WORK=""))
    return tasks


def child(path):
    unit = path.parent
    base = path.parents[6]
    req = rt._read(path)
    sh = req["self_review"]["subject_sha256"]
    mode = os.environ["TEST_CRITIC_CRASH"]
    correction = mode in ("correction", "corrected_resume")
    def kill():
        os.kill(os.getpid(), signal.SIGKILL)

    class SDK:
        base_url = URL
        def __init__(self):
            self.chat = NS(completions=self)
        def with_options(self, **kwargs):
            return self
        def create(self, **kw):
            state = rt._read(unit / "checkpoint.json")
            n = state["iteration"]
            with (unit / "attempts").open("a") as f:
                f.write(str(n) + "\n")
            if n == 2 and mode == "in_flight":
                kill()
            last = 5 if correction else 4
            assert 1 <= n <= last
            assert {t['function']['name'] for t in kw['tools']} == {'review_source', 'review_note'}
            if n == last:
                book = json.loads(kw['messages'][1]['content'])
                assert book['verdict_due'] and ''.join(p['text'] for p in book['assessed_pages']) == 'x = 100\n'*1000 + '# test\n'
            data = []
            if 2 <= n < last:
                questions, answers = [], []
                if correction:
                    if n == 2:
                        questions.append(dict(question="snapshot_index", paths=[]))
                    else:
                        if n == 4:
                            assert "prior open question" in state["review_book"]["protocol_error"]
                            assert any("not_executed" in str(m) for m in kw["messages"])
                        answers.append(dict(question="typo" if n == 3 else "snapshot_index",
                                            reason="", citations=[]))
                data.append(("review_note", dict(memo="checked page", findings=[],
                                                 questions=questions, answers=answers)))
            if correction and n == 2:
                data.append(("review_source", dict(action="index", side=None, path=None, offset=0, limit=32)))
            if n <= 2:
                data.append(("review_source", dict(action="read", side="candidate", path="a.py",
                                                   offset=(n-1)*8000, limit=8000)))
            calls = [NS(id=f"c{n}-{i}", index=i, type="function", function=NS(name=k, arguments=json.dumps(v)))
                     for i, (k, v) in enumerate(data)]
            text = None if calls else json.dumps(dict(subject_sha256=sh, verdict="clear", summary="examined",
                                                     coverage=["candidate/a.py"], findings=[]))
            return NS(choices=[NS(message=NS(content=text, tool_calls=calls),
                                  finish_reason="tool_calls" if data else "stop")], model="fixture")

    save = rt.Journal.save
    event = rt.Journal.event
    def intercept(self, boundary, phase, **kwargs):
        save(self, boundary, phase, **kwargs)
        if mode == "correction" and boundary == "model_ready" and self.state["iteration"] == 3:
            kill()
        if boundary == mode and (self.state["iteration"] == 2 or mode == "finalize"):
            kill()
    def intercept_event(self, kind, **kwargs):
        if mode == "ledger" and kind == "model_result" and self.state["iteration"] == 2:
            kill()
        row = event(self, kind, **kwargs)
        if mode == kind == "model_result" and self.state["iteration"] == 2:
            kill()
        return row
    with contextlib.ExitStack() as stack:
        setup(base, stack)
        sdk = SDK()
        stack.enter_context(patch.object(llm, "_client_for", lambda *a: sdk))
        stack.enter_context(patch.object(rt.Journal, "save", intercept))
        stack.enter_context(patch.object(rt.Journal, "event", intercept_event))
        runpy.run_path(req["self_review"]["worker_script"], run_name="__main__")


@unittest.skipUnless(sys.platform == "linux", "Linux process group exit proof required")
class CriticRecovery(unittest.TestCase):
    def exercise(self, mode):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp).resolve()
            tasks = setup(root, stack)
            frozen = tasks / OWNER / "reviews" / RID
            files = frozen / "candidate"
            files.mkdir(parents=True)
            where = tasks / CHILD / "agents" / UID
            path = where / "request.json"
            (files / "a.py").write_text("x = 100\n"*1000 + "# test\n")
            subject = dict(schema=1, id=RID, task_id=OWNER, criteria="audit", scope="selected paths",
                           manifests={"candidate":review.inventory(files)}, verification={"state":"not_run"})
            rt.atomic_json(frozen / "subject.json", subject)
            sh = review.digest((frozen / "subject.json").read_bytes())
            rt.atomic_json(tasks / OWNER / "task.json", dict(id=OWNER,status="active",max_active_workers=1,root=str(files)))
            # Forge's multi-side subject is not the app updater's single manifest.
            script = forge._typed_review_script()
            task = forge.self_review_task(CHILD, str(frozen), sh, str(script))
            task.update(coordinator_task_id=OWNER, coordinator_review_id=RID)
            forge._save_task(task)
            req = dict(id=UID, task_id=CHILD, role="reviewer", model="fixture", max_iters=12, brief="offline",
                       root=str(frozen), self_review=task["self_review"], queued_reason="",
                       checkout_identity=forge._checkout_identity(task))
            record = dict(schema=1, id=RID, task_id=OWNER, kind="review", subject_sha256=sh, review_task_id=CHILD,
                          units=[dict(id=UID,status="admitted",assignment_sha256=rt.request_identity(req))])
            rt.atomic_json(frozen / "record.json", record)
            rt.atomic_json(path, req)
            spawn = forge._spawn_runner
            def launch(actual, request_path, log):
                self.assertEqual(actual, script)
                return spawn(Path(__file__).resolve(), request_path, log)
            stack.enter_context(patch.object(forge, "_spawn_runner", launch))
            stack.enter_context(patch.dict(os.environ, TEST_CRITIC_CRASH="model_ready" if mode.startswith("published") else mode))
            def wait(pid, expected):
                proc = forge._RUNNERS.pop(pid)
                ret = proc.wait(timeout=40)
                self.assertEqual(ret, expected, (where / "supervisor.log").read_text()[-950:] +
                                 str(rt._read(where / "result.json", {}))[:360])
            with forge._mutation_lock(CHILD) as beat:
                pid = forge._launch_agent_unlocked(CHILD, where, req, beat)
            wait(pid, -signal.SIGKILL)
            self.assertFalse((where / "result.json").exists())
            original = rt._read(where / "checkpoint.json")
            gen = original["generation"]
            os.environ["TEST_CRITIC_CRASH"] = "corrected_resume" if mode == "correction" else "none"
            def resume(generation=gen):
                return forge.control(CHILD, "resume", UID, generation)
            self.assertEqual(resume("0"*32)["status"], "refused")
            if mode == "in_flight":
                self.assertEqual(resume()["status"], "refused")
                self.assertFalse((where / "resume.json").exists())
                self.assertEqual((where / "attempts").read_text().splitlines(), ["1","2"])
                return
            if mode.startswith("published"):
                from core import events
                def emit(*args, **kw):
                    self.assertEqual(args[0], "forge_review_result")
                    self.assertEqual(kw["payload"]["verdict"], "insufficient")
                    if mode == "published_torn":
                        raise OSError("lost acknowledgement")
                    return {"dedup_key": kw["dedup_key"]}
                with patch.object(events, "emit", side_effect=emit) as send:
                    review.tick()
                    self.assertTrue(send.called)
                self.assertTrue((frozen/"critic-publication.json").exists())
                self.assertEqual((frozen/"completion-events").exists(), mode == "published")
                self.assertEqual(resume()["status"], "refused")
                self.assertFalse((where/"resume.json").exists())
                return
            if mode == "model_ready":
                for target, data in [(where/"stop-request.json", b"{}"),
                                     (tasks/OWNER/"control.json", b'{"action":"pause"}'),
                                     (files/"a.py", b"changed"),
                                     (frozen/"record.json", json.dumps(dict(record,units=[])).encode()),
                                     (rt._payload_path(where, original["review_steps"][0]["input"]["sha256"]), b"bad")]:
                    old = target.read_bytes() if target.exists() else None
                    target.write_bytes(data)
                    self.assertEqual(resume()["status"], "refused", str(target))
                    if old is None:
                        target.unlink()
                    else:
                        target.write_bytes(old)
                with patch.dict(os.environ, PRAXIS_REVIEW_BOUND_V1=json.dumps(dict(POLICY, reserve=123))):
                    self.assertEqual(resume()["status"], "refused")
                held = rt.Journal(where)
                try:
                    self.assertEqual(resume()["status"], "refused")
                finally:
                    held.close()
            result = resume()
            self.assertEqual(result["status"], "running", result)
            self.assertEqual(result["agent_id"], UID)
            self.assertNotEqual(pid, result["supervisor_pid"])
            self.assertNotEqual(resume()["status"], "running")
            wait(result["supervisor_pid"], 0)
            final = rt._read(where / "checkpoint.json")
            self.assertEqual(final["previous_generation"], gen)
            self.assertNotEqual(final["generation"], gen)
            expected = ["1","2","3","4"]
            if mode == "correction":
                expected.append("5")
                self.assertEqual(original["review_book"]["reads"]["candidate/a.py"]["ranges"], [[0,8000]])
                self.assertEqual(final["review_book"]["answers"][0]["evidence_kind"], "snapshot_index")
            self.assertEqual((where / "attempts").read_text().splitlines(), expected)
            self.assertEqual(final["review_steps"][:len(original["review_steps"])], original["review_steps"])
            self.assertEqual(len(list(where.glob("resume-consumed-*.json"))), 1)
            self.assertEqual(resume(final["generation"])["status"], "refused")
            outcome = review._critic_outcome(record, subject)[0]
            self.assertEqual(outcome["verdict"], "clear", outcome)
            self.assertTrue(work_receipts.publishable_review(root, record, outcome))
            self.assertEqual(len(list(where.parent.iterdir())), 1)

    def test_published(self): self.exercise("published")
    def test_torn_publication(self): self.exercise("published_torn")
    def test_ledger(self): self.exercise("ledger")
    def test_ready(self): self.exercise("model_ready")
    def test_received(self): self.exercise("model_received")
    def test_correction(self): self.exercise("correction")
    def test_result_event(self): self.exercise("model_result")
    def test_finalize(self): self.exercise("finalize")
    def test_unanswered(self): self.exercise("in_flight")


if __name__ == "__main__" and "--request" in sys.argv:
    child(Path(sys.argv[sys.argv.index("--request")+1]))
