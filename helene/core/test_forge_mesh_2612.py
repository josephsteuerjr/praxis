"""Pure mesh transitions, including restart bytes and exact attempt identity."""

import json
from copy import deepcopy
import unittest

import forge_mesh as mesh


def _node(nid, *, role="worker", status="running", deps=()):
    return {"id": nid, "agent_id": f"agent-{nid}" if status != "pending" else "", "role": role,
            "status": status, "brief": nid, "deps": list(deps), "attempts": []}


class ForgeMeshTests(unittest.TestCase):
    def setUp(self):
        self.plan = {"version": 2, "max_parallel": 1,
                     "nodes": [_node("A"), _node("B"), _node("C", role="scout")]}

    def _node(self, nid):
        return next(node for node in self.plan["nodes"] if node["id"] == nid)

    def _apply(self, nid, request, action, **args):
        return mesh.apply(self.plan, node_id=nid, agent_id=self._node(nid)["agent_id"] if nid else "",
                          request_id=request, action=action, args=args)

    def _wait(self, nid, request, mode, *targets):
        return self._apply(nid, request, "wait", mode=mode, targets=list(targets))

    def _finish(self, nid, request):
        return mesh.finish_wait(self.plan, node_id=nid, agent_id=self._node(nid)["agent_id"], request_id=request)

    def _view(self, nid):
        return mesh.view(self.plan, node_id=nid, agent_id=self._node(nid)["agent_id"] if nid else "")

    def _result(self, nid, status="awaiting_acceptance", digest=None):
        self._node(nid).update(status=status, result_sha256=digest or f"result-{nid}",
                               request_sha256=f"request-{nid}")

    def test_dynamic_tree_spawn_and_restart_replay(self):
        spawn = dict(id="D", brief="  точный brief\n", role="reviewer", deps=["B"], owns=["src\\one"])
        first = self._apply("A", "spawn-1", "spawn", **spawn)
        self.assertEqual(self._node("D")["parent_id"], "A")
        self.assertEqual(self._node("D")["brief"], spawn["brief"])
        self.assertEqual(self._node("D")["owns"], ["src/one"])
        self.assertEqual(self.plan["mesh_ops"]["agent-A"]["spawn-1"]["command"]["args"], spawn)
        self.plan = json.loads(json.dumps(self.plan))
        self.assertEqual(self._apply("A", "spawn-1", "spawn", **spawn), first)
        self.assertEqual([n["id"] for n in self.plan["nodes"]], ["A", "B", "C", "D"])
        self._node("D").update(status="running", agent_id="agent-D")
        self.assertEqual(self._apply("D", "spawn-2", "spawn", id="E", brief="nested")["role"], "reviewer")
        self.assertEqual(self._node("E")["parent_id"], "D")
        self.assertEqual(self._apply("", "spawn-3", "spawn", id="F", brief="peer root")["parent_id"], "")
        with self.assertRaisesRegex(ValueError, "different intent"):
            self._apply("A", "spawn-1", "spawn", **{**spawn, "brief": "changed"})

    def test_bad_spawn_and_stale_identity_do_not_mutate_plan(self):
        before = deepcopy(self.plan)
        for args, reason in (({"id": "D", "brief": "no", "role": "worker"}, "read-oriented"),
                             ({"id": "B", "brief": "no"}, "duplicate"),
                             ({"id": "D", "brief": "no", "deps": ["missing"]}, "unknown"),
                             ({"id": "D/E", "brief": "no"}, "invalid")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, reason):
                self._apply("C", "one", "spawn", **args)
        with self.assertRaisesRegex(ValueError, "current attempt"):
            mesh.apply(self.plan, node_id="A", agent_id="agent-B", request_id="forged", action="send",
                       args={"target": "C", "message": "no"})
        self.assertEqual(self.plan, before)

    def test_inbox_is_addressed_exact_and_persistent(self):
        message = "\n не обрезать 😀  \n"
        first = self._apply("A", "m1", "send", target="B", message=message)
        self._apply("C", "m1", "send", target="B", message="second")
        self._apply("B", "up", "send", target="", message="to coordinator")
        self._apply("", "down", "send", target="C", message="from coordinator")
        self.plan = json.loads(json.dumps(self.plan))
        self.assertEqual(self._apply("A", "m1", "send", target="B", message=message), first)
        self.assertEqual(self._view("A")["inbox"], [])
        self.assertEqual(self._view("B")["inbox"], [
            {"node_id": "A", "agent_id": "agent-A", "target": "B", "request_id": "m1", "message": message},
            {"node_id": "C", "agent_id": "agent-C", "target": "B", "request_id": "m1", "message": "second"},
        ])
        self.assertEqual(self._view("")["inbox"][0]["message"], "to coordinator")
        self.assertEqual(self._view("C")["inbox"][0]["message"], "from coordinator")

    def test_all_wait_preserves_attempt_until_capacity_admitter_finishes(self):
        first = self._wait("A", "wait-1", "all", "B", "C")
        self.assertEqual(first["state"], "waiting")
        self.assertEqual(self._node("A")["status"], "running")
        self.assertEqual(self._node("A")["mesh_wait"]["agent_id"], "agent-A")
        self.assertEqual(self._wait("A", "wait-1", "all", "B", "C"), first)
        with self.assertRaisesRegex(ValueError, "already waiting"):
            self._wait("A", "other", "any", "C")
        self._result("B")
        self.assertEqual(mesh.ready(self.plan, "A"), [])
        before = deepcopy(self.plan)
        with self.assertRaisesRegex(ValueError, "not yet ready"):
            self._finish("A", "wait-1")
        self.assertEqual(self.plan, before)
        self._result("C", status="failed")
        before = deepcopy(self.plan)
        self.assertEqual(mesh.ready(self.plan, "A"), ["B", "C"])
        self.assertEqual(self.plan, before)
        finished = self._finish("A", "wait-1")
        self.assertEqual(finished["state"], "ready")
        self.assertEqual(finished["outcomes"], [
            {"node_id": "B", "agent_id": "agent-B", "status": "awaiting_acceptance",
             "result_sha256": "result-B", "request_sha256": "request-B"},
            {"node_id": "C", "agent_id": "agent-C", "status": "failed",
             "result_sha256": "result-C", "request_sha256": "request-C"},
        ])
        self.assertEqual(self._node("A")["agent_id"], "agent-A")
        self.assertNotIn("mesh_wait", self._node("A"))
        self._result("B", digest="newer")
        self.plan = json.loads(json.dumps(self.plan))
        self.assertEqual(self._finish("A", "wait-1"), finished)
        self.assertEqual(self._wait("A", "wait-1", "all", "B", "C"), finished)

    def test_immediate_wait_requires_observed_result_not_just_status(self):
        self._node("B")["status"] = "done"
        self._result("C", status="awaiting_acceptance")
        receipt = self._wait("A", "w", "any", "B", "C")
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual([outcome["node_id"] for outcome in receipt["outcomes"]], ["C"])
        self.assertIsNone(mesh.current_wait(self._node("A")))
        self.assertEqual(self._finish("A", "w"), receipt)

    def test_uncertain_target_wakes_without_offering_old_result_or_changing_state(self):
        for status in ("lost", "unknown"):
            with self.subTest(status=status):
                self._node("B").update(status="running", result_sha256="")
                self.assertEqual(self._wait("A", status, "all", "B", "C")["state"], "waiting")
                self._result("B", status=status, digest="uncertain")
                self.assertEqual(mesh.ready(self.plan, "A"), [])  # C is still running
                self._result("C")
                before = deepcopy(self._node("B"))
                self.assertEqual(mesh.ready(self.plan, "A"), ["B", "C"])
                self.plan = json.loads(json.dumps(self.plan))
                receipt = self._finish("A", status)
                observation, result = receipt["outcomes"]
                self.assertEqual(observation, {"node_id": "B", "agent_id": "agent-B", "status": status,
                                               "observation": "nonterminal", "reason": status,
                                               "blocked_by": "B", "blocker_status": status})
                self.assertEqual(result["result_sha256"], "result-C")
                self.assertEqual(self._node("B"), before)
                self._result("B", digest="recovered")
                self._node("C").update(status="running", result_sha256="")
                self.assertEqual(self._wait("A", status, "all", "B", "C"), receipt)

    def test_transitive_pending_observation_and_recheck_after_acceptance(self):
        self.plan["nodes"][:0] = [_node("E", status="pending", deps=["D"]),
                                 _node("D", status="pending", deps=["B"])]
        view = self._view("A")["nodes"][0]
        self.assertEqual(view["deps"], ["D"])
        view["deps"].clear()
        self.assertEqual(self._node("E")["deps"], ["D"])
        self.assertEqual(self._wait("A", "w", "any", "E", "C")["state"], "waiting")
        self._result("B")
        self.assertEqual(mesh.ready(self.plan, "A"), ["E"])
        # A disposition made before slot reacquisition can unblock the branch.
        self._node("B").update(status="done", accepted_sha256="result-B")
        self.assertEqual(mesh.ready(self.plan, "A"), [])
        with self.assertRaisesRegex(ValueError, "not yet ready"):
            self._finish("A", "w")
        statuses = ("failed", "stopped", "stalled", "stale_dependencies", "awaiting_acceptance", "done")
        for i, status in enumerate(statuses):
            with self.subTest(status=status):
                self._node("B").update(status=status, accepted_sha256="other-revision")
                receipt = self._finish("A", "w") if i == 0 else self._wait("A", str(i), "any", "E", "C")
                self.assertEqual(receipt["state"], "ready")
                self.assertEqual(receipt["outcomes"], [{"node_id": "E", "agent_id": "", "status": "pending",
                    "observation": "nonterminal", "reason": "dependency_not_accepted",
                    "blocked_by": "B", "blocker_status": status}])
                self.assertEqual(self._node("D")["status"], "pending")
                self.assertEqual(self._node("E")["status"], "pending")

    def test_cancelled_unstarted_dependency_wakes_without_fabricating_dependent_stop(self):
        self._apply("A", "child", "spawn", id="D", brief="not launched")
        self._apply("A", "next", "spawn", id="E", brief="depends on D", deps=["D"])
        self._apply("A", "stop", "cancel", target="D")
        receipt = self._wait("A", "w", "all", "D", "E")
        stopped, dependent = receipt["outcomes"]
        self.assertEqual(stopped["cancellation"]["state"], "confirmed")
        self.assertEqual((dependent["observation"], dependent["status"], dependent["blocked_by"]),
                         ("nonterminal", "pending", "D"))
        self.assertNotIn("result_sha256", dependent)
        self.assertNotIn("mesh_cancel", self._node("E"))

    def test_stale_queued_input_is_not_capacity_wait_or_automatic_rebind(self):
        self._result("B", status="done", digest="v1")
        self._node("B")["accepted_sha256"] = "v1"
        self._node("C").update(status="queued", deps=["B"], dependency_results={"B": "v1"},
                               queued_reason="Active worker slots exhausted: 1/1")
        self.assertEqual(self._wait("A", "w", "all", "C")["state"], "waiting")
        self._node("B").update(result_sha256="v2", accepted_sha256="v2")
        self.assertEqual(mesh.ready(self.plan, "A"), ["C"])
        row, = self._finish("A", "w")["outcomes"]
        self.assertEqual((row["reason"], row["status"], row["blocked_by"]), ("stale_dependencies", "queued", "B"))
        self.assertNotIn("result_sha256", row)
        self.assertEqual(self._node("C")["dependency_results"], {"B": "v1"})

    def test_unadmitted_or_uncertain_prerequisite_propagates_without_retry(self):
        self._apply("A", "spawn", "spawn", id="D", brief="depends on B", deps=["B"])
        for status in ("blocked_identity", "pending", "admission_failed", "lost", "unknown"):
            with self.subTest(status=status):
                self._node("B").update(status=status, agent_id="", error="admission failed")
                before = deepcopy(self._node("B"))
                receipt = self._wait("A", status, "all", "B", "D")
                self.assertEqual(receipt["state"], "ready")
                self.assertEqual([o["node_id"] for o in receipt["outcomes"]], ["B", "D"])
                for row in receipt["outcomes"]:
                    self.assertEqual(row["observation"], "nonterminal")
                    self.assertEqual(row["reason"], "admission_failed" if status == "pending" else status)
                    self.assertEqual(row["blocked_by"], "B")
                    self.assertNotIn("result_sha256", row)
                self.assertEqual(self._node("B"), before)

    def test_wait_deadlock_rejects_all_but_any_can_escape(self):
        self._wait("A", "wait-a", "all", "B")
        before = deepcopy(self.plan)
        with self.assertRaisesRegex(ValueError, "deadlock"):
            self._wait("B", "wait-b", "all", "A", "C")
        self.assertEqual(self.plan, before)
        self.assertEqual(self._wait("B", "wait-b", "any", "A", "C")["state"], "waiting")
        before = deepcopy(self.plan)
        with self.assertRaisesRegex(ValueError, "deadlock"):
            self._wait("C", "wait-c", "any", "A", "B")
        self.assertEqual(self.plan, before)
        self._result("C")
        self.assertEqual(mesh.ready(self.plan, "B"), ["C"])
        self.assertEqual(mesh.ready(self.plan, "A"), [])
        self._finish("B", "wait-b")
        self._result("B")
        self.assertEqual(mesh.ready(self.plan, "A"), ["B"])

    def test_static_dependency_can_close_a_dynamic_wait_cycle(self):
        self._apply("A", "child", "spawn", id="D", brief="depends on A", deps=["A"])
        with self.assertRaisesRegex(ValueError, "deadlock"):
            self._wait("A", "w1", "all", "D")
        self.assertEqual(self._wait("A", "w1", "any", "D", "B")["state"], "waiting")
        with self.assertRaisesRegex(ValueError, "deadlock"):
            self._wait("B", "w2", "any", "A", "D")

    def test_cancel_only_owned_subtree_with_physical_proof_binding(self):
        self._apply("A", "child", "spawn", id="D", brief="child")
        self._node("D").update(status="running", agent_id="agent-D")
        self._apply("D", "child", "spawn", id="E", brief="grandchild")
        self._apply("D", "child-2", "spawn", id="F", brief="already ended")
        self._node("F").update(agent_id="agent-F")
        self._result("F", status="done")
        self._node("F")["accepted_sha256"] = "result-F"
        before = deepcopy(self.plan)
        for actor, target in (("B", "D"), ("D", "A"), ("D", "D")):
            with self.subTest(actor=actor, target=target), self.assertRaisesRegex(ValueError, "descendants"):
                self._apply(actor, "stop", "cancel", target=target)
        self.assertEqual(self.plan, before)
        self._wait("D", "w", "all", "B")
        with self.assertRaisesRegex(ValueError, "already waiting"):
            self._apply("D", "stop", "cancel", target="E")
        receipt = self._apply("A", "stop", "cancel", target="D")
        self.assertEqual(receipt["node_ids"], ["D", "E", "F"])
        self.assertEqual(mesh.pending_stops(self.plan), [{"node_id": "D", "agent_id": "agent-D"},
                                                         {"node_id": "F", "agent_id": "agent-F"}])
        self.assertEqual(self._node("D")["status"], "running")
        self.assertEqual(self._node("E")["status"], "stopped")
        self.assertEqual(self._node("F")["status"], "done")
        self.assertEqual(self._node("F")["accepted_sha256"], "result-F")
        self.assertEqual(self._node("F")["mesh_cancel"]["state"], "already_terminal")
        self.assertIsNone(mesh.current_wait(self._node("D")))
        self.assertEqual(self._node("B")["status"], "running")
        with self.assertRaisesRegex(ValueError, "cancellation fence"):
            self._apply("D", "more", "spawn", id="G", brief="no")
        with self.assertRaisesRegex(ValueError, "identity changed"):
            mesh.confirm_cancel(self.plan, node_id="D", agent_id="agent-B")
        self.plan = json.loads(json.dumps(self.plan))
        self.assertEqual(self._apply("A", "stop", "cancel", target="D"), receipt)
        self.assertEqual(self._wait("A", "w", "all", "D", "E")["state"], "waiting")
        self.assertTrue(mesh.confirm_cancel(self.plan, node_id="D", agent_id="agent-D"))
        self.assertFalse(mesh.confirm_cancel(self.plan, node_id="D", agent_id="agent-D"))
        self.assertEqual(mesh.pending_stops(self.plan), [{"node_id": "F", "agent_id": "agent-F"}])
        self.assertTrue(mesh.confirm_cancel(self.plan, node_id="F", agent_id="agent-F"))
        self.assertFalse(mesh.confirm_cancel(self.plan, node_id="F", agent_id="agent-F"))
        self.assertEqual(self._node("F")["mesh_cancel"]["state"], "already_terminal")
        self.assertEqual(self._node("F")["status"], "done")
        self.assertEqual(self._node("F")["accepted_sha256"], "result-F")
        self.assertEqual(self._node("F")["result_sha256"], "result-F")
        self.assertEqual(mesh.pending_stops(self.plan), [])
        self.assertEqual(mesh.ready(self.plan, "A"), ["D", "E"])
        result = self._finish("A", "w")
        self.assertEqual(result["outcomes"][0]["cancellation"]["state"], "confirmed")
        self.assertEqual(result["outcomes"][0]["result_sha256"], "")

    def test_stop_of_finished_root_distinguishes_answer_from_custody(self):
        self._result("B")
        self._apply("", "stop", "cancel", target="B")
        target = {"node_id": "B", "agent_id": "agent-B"}
        self.assertEqual(mesh.pending_stops(self.plan), [target])
        self.assertTrue(self._view("A")["nodes"][1]["stop_pending"])
        receipt = self._wait("A", "w", "all", "B")
        row, = receipt["outcomes"]
        self.assertEqual(row["result_sha256"], "result-B")
        self.assertTrue(row["cancellation"]["custody_pending"])
        self.assertTrue(mesh.confirm_cancel(self.plan, **target))
        self.assertFalse(self._view("A")["nodes"][1]["stop_pending"])
        self.assertEqual(self._node("B")["status"], "awaiting_acceptance")
        self.assertEqual(self._wait("A", "w", "all", "B"), receipt)
        self._apply("", "stop", "cancel", target="B")
        self.assertEqual(mesh.pending_stops(self.plan), [])

    def test_coordinator_can_cancel_root_reservation_and_wait_does_not_transfer(self):
        self._apply("", "spawn", "spawn", id="D", brief="reserved")
        self._node("D")["reserved_agent_id"] = "agent-D"
        self._apply("", "stop", "cancel", target="D")
        self.assertEqual(mesh.pending_stops(self.plan), [{"node_id": "D", "agent_id": "agent-D"}])
        self.assertTrue(mesh.confirm_cancel(self.plan, node_id="D", agent_id="agent-D"))
        self.assertEqual(self._node("D")["status"], "stopped")
        self._wait("A", "w", "all", "B")
        self._node("A")["agent_id"] = "agent-new"
        self._result("B")
        self.assertEqual(mesh.ready(self.plan, "A"), [])
        with self.assertRaisesRegex(ValueError, "current attempt"):
            mesh.finish_wait(self.plan, node_id="A", agent_id="agent-A", request_id="w")
        self.assertEqual(self._wait("A", "w", "all", "B")["state"], "ready")


if __name__ == "__main__":
    unittest.main()
