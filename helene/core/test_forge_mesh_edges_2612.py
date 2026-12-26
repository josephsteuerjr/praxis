"""Coordinator-to-worker mesh integration with the real scheduler and durable files.

The existing team harness substitutes threads for worker processes, isolates the
installation and forbids subprocesses. Only the provider supplies test answers.
"""
from __future__ import annotations

import hashlib
import json
from threading import Event
import unittest
from unittest import mock

import forge
import forge_worker
import test_forge_team_consumer_2610 as team


ANSWER = "Сверено: Ωлето 🌿\nexact source"


class MeshEdges(unittest.TestCase):
    process_mode = False
    spawn_thread = team.TeamConsumers.spawn_thread
    thread_owns_request = team.TeamConsumers.thread_owns_request
    join_workers = team.TeamConsumers.join_workers
    nodes = team.TeamConsumers.nodes
    wait_result = team.TeamConsumers.wait_result
    accept = team.TeamConsumers.accept

    def setUp(self):
        actual_system = forge_worker._system
        team.TeamConsumers.setUp(self)
        forge._save_task({**forge.get(self.tid), "max_active_workers": 1})
        self.entered, self.release = Event(), Event()
        self.addCleanup(self.release.set)
        self.openings = {}
        self.stack.enter_context(mock.patch.object(forge_worker, "_system", actual_system))
        self.stack.enter_context(mock.patch.object(forge_worker.llm, "_config", return_value={}))
        self.stack.enter_context(mock.patch.object(forge_worker.llm, "chat", self.provider))

    def provider(self, _role, **wire):
        opening = wire["messages"][0]["content"]
        brief = opening.splitlines()[0]
        if brief in self.openings:
            raise AssertionError(f"unexpected duplicate first call for {brief}")
        self.openings[brief] = opening
        if brief == "hold-slot":
            self.entered.set()
            if not self.release.wait(20):
                raise AssertionError("fixture did not release its occupied slot")
        elif brief in {"derive", "consume"}:
            # This provider cannot inspect runtime files: its answer depends
            # on what the actual worker included in its opening user message.
            if "SWARM DEPENDENCY INPUTS" not in opening:
                raise AssertionError("no admitted dependencies in provider wire")
            page, = json.loads(opening.splitlines()[-1]).values()
            return team.reply(brief + ": " + page["text"])
        return team.reply(ANSWER if brief == "source" else brief + " finished")

    def unit(self, name):
        ident = self.nodes()[name]["agent_id"]
        self.assertTrue(ident, self.nodes()[name])
        return self.directory / "agents" / ident

    def result_bytes(self, unit):
        return (unit / "result.json").read_bytes()

    def coordinator(self, action, **args):
        return json.loads(forge.swarm(self.tid, action, plan=json.dumps(args)))

    def assert_input(self, unit, brief, predecessor, previous, digest, text):
        page = {"node_id": predecessor, "agent_id": previous.name, "result_sha256": digest,
                "status": "done", "offset": 0, "total_chars": len(text), "text": text,
                "next_offset": None}
        bound = {predecessor: page}
        self.assertEqual(forge._read_json(unit / "request.json")["mesh_inputs"], bound)
        self.assertEqual(json.loads(self.openings[brief].splitlines()[-1]), bound)
        self.assertEqual(self.nodes()[brief]["dependency_results"], {predecessor: digest})

    def test_exact_accepted_dependency_reaches_model_and_revocation_fences_next(self):
        # Reverse the storage order: acceptance follows edges, not JSON order.
        forge.swarm(self.tid, "plan", plan=json.dumps([
            {"id": "consume", "brief": "consume", "role": "scout", "deps": ["derive"]},
            {"id": "derive", "brief": "derive", "role": "reviewer", "deps": ["source"]},
            {"id": "source", "brief": "source", "role": "scout"},
        ]), max_parallel=1)
        forge.swarm(self.tid, "start")
        source = self.unit("source")
        self.assertEqual(self.wait_result(source.name)["result"], ANSWER)
        forge.swarm(self.tid, "tick")
        self.assertEqual(self.nodes()["source"]["status"], "awaiting_acceptance")
        self.assertFalse(self.nodes()["derive"]["agent_id"])
        a, raw_a = self.accept(source.name), self.result_bytes(source)
        self.assertEqual(a, hashlib.sha256(raw_a).hexdigest())

        forge.swarm(self.tid, "tick")
        derived = self.unit("derive")
        derived_text = "derive: " + ANSWER
        self.assertEqual(self.wait_result(derived.name)["result"], derived_text)
        self.assert_input(derived, "derive", "source", source, a, ANSWER)
        b, raw_b = self.accept(derived.name), self.result_bytes(derived)
        self.assertEqual(b, hashlib.sha256(raw_b).hexdigest())
        forge.swarm(self.tid, "status")
        self.assertEqual(self.nodes()["derive"]["accepted_sha256"], b)
        receipt, = list(derived.glob("disposition-*.json"))
        original_receipt = receipt.read_bytes()

        self.assertEqual(self.accept(source.name, "deferred"), a)
        forge.swarm(self.tid, "tick")
        stale = self.nodes()["derive"]
        self.assertEqual((stale["status"], stale["accepted_sha256"]), ("stale_dependencies", ""))
        self.assertEqual((stale["acceptance"], stale["result_sha256"]), ("integrated", b))
        self.assertFalse(self.nodes()["consume"]["agent_id"])
        self.assertNotIn("consume", self.openings)
        self.assertEqual(self.result_bytes(source), raw_a)
        self.assertEqual(self.result_bytes(derived), raw_b)
        self.assertEqual(receipt.read_bytes(), original_receipt)

        self.assertEqual(self.accept(source.name), a)
        forge.swarm(self.tid, "tick")
        consumer = self.unit("consume")
        self.assertEqual(self.wait_result(consumer.name)["result"], "consume: " + derived_text)
        self.assert_input(consumer, "consume", "derive", derived, b, derived_text)
        self.assertEqual(len(list(source.glob("disposition-*.json"))), 3)

    def test_coordinator_spawn_cancel_fences_exact_queued_attempt_not_sibling(self):
        forge.swarm(self.tid, "plan", plan='[{"id":"lead","brief":"hold-slot","role":"scout"}]',
                    max_parallel=3)
        forge.swarm(self.tid, "start")
        lead = self.unit("lead")
        self.assertTrue(self.entered.wait(8), "existing participant did not occupy the only worker slot")
        for name in ("cancelled", "sibling"):
            args = dict(request_id="spawn-" + name, id=name, brief=name, role="scout")
            receipt = self.coordinator("spawn", **args)
            self.assertEqual((receipt["state"], receipt["target"]), ("spawned", name))
            attempt = self.unit(name)
            self.assertEqual(self.coordinator("spawn", **args), receipt)
            self.assertEqual(self.unit(name), attempt)
            request = forge._read_json(attempt / "request.json")
            self.assertEqual((request["id"], request["status"]), (attempt.name, "queued"))
            self.assertFalse(request.get("supervisor_pid"))
        cancelled, sibling = self.unit("cancelled"), self.unit("sibling")
        cancel_args = dict(request_id="cancel-one-attempt", target="cancelled")
        receipt = self.coordinator("cancel", **cancel_args)
        self.assertEqual((receipt["state"], receipt["node_ids"]), ("cancel_requested", ["cancelled"]))
        self.assertEqual(self.coordinator("cancel", **cancel_args), receipt)
        result = self.result_bytes(cancelled)
        self.assertEqual(json.loads(result)["status"], "stopped")
        self.assertIs(json.loads(result)["never_started"], True)
        stop = forge._read_json(cancelled / "stop.json")
        self.assertEqual((stop["state"], stop["result_sha256"]),
                         ("settled", hashlib.sha256(result).hexdigest()))
        fence = self.nodes()["cancelled"]["mesh_cancel"]
        self.assertEqual((fence["agent_id"], fence["state"]), (cancelled.name, "confirmed"))
        self.assertFalse((sibling / "stop.json").exists())
        self.assertFalse((lead / "stop.json").exists())

        self.release.set()
        self.wait_result(lead.name)
        started = forge.tick_queued(self.tid)
        self.assertEqual([row.get("agent_id") for row in started], [sibling.name], started)
        self.assertEqual(self.wait_result(sibling.name)["result"], "sibling finished")
        self.assertNotIn("cancelled", self.openings)
        self.assertEqual(self.result_bytes(cancelled), result)
        self.assertEqual({p.name for p in (self.directory / "agents").glob("agent-*")},
                         {lead.name, cancelled.name, sibling.name})
        resume = forge.control(self.tid, "resume", agent_id=cancelled.name)
        self.assertEqual(resume["status"], "refused", resume)
        self.assertEqual(self.unit("cancelled"), cancelled)
        self.assertEqual({p.name for p in (self.directory / "agents").glob("agent-*")},
                         {lead.name, cancelled.name, sibling.name})

    def test_single_slot_three_generations_answer_and_peer_mail(self):
        # Adapted from test_forge_mesh_consumer. Only inspect the messages that
        # reached the fake model. No coordinator tick after the initial start.
        note = 'отдельное письмо через уровень'
        def provider(_role, **wire):
            messages = wire['messages']
            brief = messages[0]['content'].splitlines()[0]
            results, mail = [], []
            for message in messages:
                if message['role'] != 'user':
                    continue
                content = message['content']
                if isinstance(content, list):
                    results.extend(json.loads(item['content']) for item in content if item['type'] == 'tool_result')
                elif content.startswith('[ADDRESSED SWARM PEER MAIL]'):
                    mail.extend(json.loads(content.splitlines()[-1]))
            if brief == 'leaf':
                if not results:
                    return team.tool('mesh', action='send', target='lead', message=note)
                return team.reply(ANSWER)
            child, role = {'lead': ('mapper', 'scout'), 'mapper': ('leaf', 'reviewer')}[brief]
            if not results:
                return team.tool('mesh', action='spawn', id=child, brief=child, role=role)
            if len(results) == 1:
                return team.tool('mesh', action='wait', targets=[child], mode='all')
            answer = results[1]['answers'][child]['text']
            if brief == 'mapper':
                self.assertFalse(mail)
                return team.reply('map: ' + answer)
            message, = mail
            self.assertEqual(message['node_id'], 'leaf')
            if len(results) == 2:
                return team.tool('mesh', action='read', target='leaf', offset=1, limit=4)
            return team.reply(' | '.join((answer, message['message'], results[2]['text'])))

        self.stack.enter_context(mock.patch.object(forge_worker.llm, 'chat', provider))
        forge.swarm(self.tid, 'plan', plan='[{"id":"lead","role":"scout","brief":"lead"}]', max_parallel=1)
        forge.swarm(self.tid, 'start')
        result = self.wait_result(self.unit('lead').name)
        self.assertEqual(result['result'], ' | '.join(('map: '+ANSWER, note, ANSWER[1:5])))
        self.assertEqual(len(self.threads), 3)
        self.assertEqual(self.nodes()['leaf']['parent_id'], 'mapper')
        self.assertEqual(self.nodes()['mapper']['parent_id'], 'lead')
        self.assertFalse(any(node.get('mesh_wait') for node in self.nodes().values()))


if __name__ == "__main__":
    unittest.main()
