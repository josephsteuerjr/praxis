"""Linux process witness: a one-slot swarm grows twice without coordinator ticks.

PRAXIS_TEST_FORGE_PROCESS=1 python -m unittest -v test_forge_mesh_consumer
Only the provider and the surrounding installation are fixtures, not the mesh,
worker prompts, dispatch, scheduler, journal, or subprocess launch.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest import mock

import forge
import forge_mesh_runtime
import forge_swarm
import forge_worker
import test_forge_team_consumer_2610 as team


ENABLED = sys.platform.startswith("linux") and os.environ.get("PRAXIS_TEST_FORGE_PROCESS") == "1"
SCRIPT = Path(__file__).resolve()
ANSWER = "Ωлето🌿\nвывод листа"
NOTE = "отдельное письмо через уровень"


def observations(messages):
    results, mail = [], []
    for message in messages:
        if message["role"] != "user":
            continue
        content = message["content"]
        if isinstance(content, list):
            results.extend(json.loads(row["content"]) for row in content if row["type"] == "tool_result")
        elif content.startswith("ADDRESSED SWARM PEER MAIL"):
            mail.extend(json.loads(content.splitlines()[-1]))
    return results, mail


def provider(messages):
    # Use only what was delivered to this call. In particular neither ancestor
    # can fetch the answer or the note directly from the task files.
    brief = messages[0]["content"].splitlines()[0]
    results, mail = observations(messages)
    if brief == "mesh-leaf":
        if not results:
            return team.tool("mesh", action="send", target="lead", message=NOTE)
        return team.reply(ANSWER)
    child, role = {"mesh-lead": ("mapper", "scout"), "mesh-mapper": ("leaf", "reviewer")}[brief]
    if not results:
        return team.tool("mesh", action="spawn", id=child, brief="mesh-" + child, role=role)
    if len(results) == 1:
        return team.tool("mesh", action="wait", targets=[child], mode="all")
    answer = results[1]["answers"][child]["text"]
    if brief == "mesh-mapper":
        return team.reply("map: " + answer)
    note, = mail  # Must arrive on the first post-wait call and remain exactly once.
    if len(results) == 2:
        return team.tool("mesh", action="read", target="leaf", offset=1, limit=4)
    return team.reply(" | ".join((answer, note["message"], results[2]["text"])))


def process_entry(path):
    request = json.loads(path.read_text(encoding="utf-8"))
    forge.BASE = Path(request["root"])
    forge.TASKS_DIR = path.parents[3]
    actual_system = forge_worker._system

    def chat(_role, **wire):
        plan = forge_swarm.load(path.parents[2])
        record = {"pid": os.getpid(), "messages": wire["messages"],
                  "tools": [tool["name"] for tool in wire["tools"]],
                  "parked": [node["id"] for node in plan["nodes"] if node.get("mesh_wait")]}
        with (path.parent / "wire.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
        if request['brief'] in ('nested-parent', 'nested-child'):
            return team.provider(**dict(wire, system=json.dumps(request)))
        if request['brief'] == 'mesh-writer':
            step = sum(m['role'] == 'assistant' for m in wire['messages'])
            if not step:
                return team.tool('mesh', action='spawn', id='editor', role='worker', brief='nested-parent')
            if step == 1:
                return team.tool('mesh', action='wait', targets=['editor'], mode='all')
            if step == 2:
                assert observations(wire['messages'])[0][1]['answers']['editor']['status'] == 'done'
                return team.tool('edit', action='replace', path='serial.txt', old='PCP', new='PCPX')
            return team.reply('writer returned')
        return provider(wire["messages"])

    # Scope the same fake provider to every generation, including launches
    # initiated by a parked participant rather than the test coordinator.
    with (team.worker_environment(), mock.patch.object(forge, "_worker_script", return_value=SCRIPT),
          mock.patch.object(forge_worker, "_system", actual_system),
          mock.patch.object(forge_worker.llm, "_config", return_value={}),
          mock.patch.object(forge_worker.llm, "chat", chat)):
        return forge_worker.run(path)


@unittest.skipUnless(ENABLED, "isolated Linux real-process mesh consumer")
class MeshConsumer(unittest.TestCase):
    process_mode = True
    join_workers = team.TeamConsumers.join_workers
    nodes = team.TeamConsumers.nodes
    wait_result = team.TeamConsumers.wait_result

    def setUp(self):
        team.TeamConsumers.setUp(self)
        self.stack.enter_context(mock.patch.object(forge, "_worker_script", return_value=SCRIPT))
        forge._save_task({**forge.get(self.tid), "max_active_workers": 1})
        self.addCleanup(self.stop_unfinished)

    def stop_unfinished(self):
        if any(not forge._root_released(self.tid, path.name)
               for path in (self.directory / "agents").glob("agent-*")):
            receipt = forge.control(self.tid, "stop")
            self.assertEqual(receipt["status"], "settled", receipt)

    def test_single_slot_transfers_through_mesh_then_delegate_and_back(self):
        forge.swarm(self.tid, 'plan', plan='[{"id":"lead","brief":"mesh-writer"}]', max_parallel=1)
        forge.swarm(self.tid, 'start')
        lead = self.nodes()['lead']['agent_id']
        self.assertEqual(self.wait_result(lead)['result'], 'writer returned')
        self.assertEqual((self.root / 'serial.txt').read_text(), 'PCPX')
        self.assertFalse((self.root / 'unsafe.txt').exists())
        editor = self.nodes()['editor']['agent_id']
        child, = [p for p in (self.directory / 'agents').glob('agent-*') if p.name not in {editor, lead}]
        self.assertEqual(forge._read_json(child / 'request.json')['parent_unit_id'], editor)
        forge.swarm(self.tid, 'cancel', plan='{"target":"editor","request_id":"reconcile"}')
        self.assertFalse((self.directory / 'agents' / lead / 'stop.json').exists())
        plan = forge_swarm.load(self.directory)
        self.assertTrue(forge_mesh_runtime._branch_stopped(forge, self.tid, plan, editor))
        proof = child / 'stop.json'
        original = forge._read_json(proof)
        self.assertEqual(original['state'], 'settled')
        forge._atomic_json(proof, dict(original, state='unresolved'))
        self.assertFalse(forge_mesh_runtime._branch_stopped(forge, self.tid, plan, editor))

    def test_nested_readers_return_exact_evidence_and_addressed_mail(self):
        plan = [{"id": "lead", "role": "scout", "brief": "mesh-lead"}]
        planned = forge.swarm(self.tid, "plan", plan=json.dumps(plan), max_parallel=1)
        self.assertEqual(set(self.nodes()), {"lead"}, planned)
        self.assertEqual(forge_swarm.load(self.directory)["max_parallel"], 1)
        started = forge.swarm(self.tid, "start")
        lead = self.nodes()["lead"]["agent_id"]
        self.assertTrue(lead, started)
        agents = self.directory / "agents"
        deadline = time.monotonic() + 30
        while not forge._root_released(self.tid, lead):
            if time.monotonic() >= deadline:
                logs = {p.name: forge._tail(p / "supervisor.log", 2500) for p in agents.glob("agent-*")}
                self.fail(f"single slot did not make progress: {self.nodes()} {logs}")
            time.sleep(.05)

        forge.swarm(self.tid, "status")
        nodes = self.nodes()
        failures = {p.name: forge._tail(p / "supervisor.log", 2500) for p in agents.glob("agent-*")
                    if (forge._read_json(p / "result.json", {}) or {}).get("status") != "done"}
        self.assertFalse(failures, failures)
        self.assertEqual(set(nodes), {"lead", "mapper", "leaf"}, nodes)
        self.assertEqual({p.name for p in agents.glob("agent-*")}, {n["agent_id"] for n in nodes.values()})
        wires, pids = {}, set()
        for name, parent, role, calls, parked in (
                ("lead", "", "scout", 4, set()), ("mapper", "lead", "scout", 3, {"lead"}),
                ("leaf", "mapper", "reviewer", 2, {"lead", "mapper"})):
            node = nodes[name]
            unit = agents / node["agent_id"]
            req = forge._read_json(unit / "request.json")
            result = forge._read_json(unit / "result.json")
            self.assertEqual(result["status"], "done", result)
            self.assertEqual((node.get("parent_id", ""), req["role"]), (parent, role))
            self.assertEqual(node["status"], "awaiting_acceptance")  # observation is not disposition
            self.assertFalse(node.get("mesh_wait"))
            self.assertTrue(forge._root_released(self.tid, unit.name))
            pids.add(req["supervisor_pid"])
            wire = (unit / "wire.jsonl").read_text(encoding="utf-8")
            rows = wires[name] = [json.loads(line) for line in wire.splitlines()]
            self.assertEqual(len(rows), calls, name)
            for row in rows:
                self.assertEqual(row["pid"], req["supervisor_pid"])
                self.assertEqual(set(row["parked"]), parked, name)
                self.assertIn("mesh", row["tools"])
                self.assertNotIn("edit", row["tools"])
        self.assertEqual(len(pids), 3)
        self.assertNotIn(os.getpid(), pids)
        sent, = observations(wires["leaf"][-1]["messages"])[0]
        self.assertEqual((sent["state"], sent["target"]), ("sent", "lead"))
        self.assertNotIn(NOTE, repr(wires["mapper"]))  # addressed to lead, not to the leaf's parent
        for caller, child in (("lead", "mapper"), ("mapper", "leaf")):
            results, mail = observations(wires[caller][2]["messages"])
            spawn, wait = results
            self.assertEqual((spawn["state"], spawn["target"]), ("spawned", child))
            self.assertEqual((wait["state"], wait["targets"]), ("ready", [child]))
            raw = (agents / nodes[child]["agent_id"] / "result.json").read_bytes()
            page = wait["answers"][child]
            self.assertEqual(page["result_sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(page["text"], json.loads(raw)["result"])
            if caller == "lead":
                note, = mail
                self.assertEqual((note["node_id"], note["agent_id"], note["target"], note["message"]),
                                 ("leaf", nodes["leaf"]["agent_id"], "lead", NOTE))
        read = observations(wires["lead"][-1]["messages"])[0][-1]
        self.assertEqual((read["text"], read["next_offset"], read["result_sha256"]),
                         ("лето", 5, nodes["leaf"]["result_sha256"]))
        self.assertEqual(forge._read_json(agents / lead / "result.json")["result"],
                         f"map: {ANSWER} | {NOTE} | лето")


if __name__ == "__main__":
    if ENABLED and len(sys.argv) == 3 and sys.argv[1] == "--request":
        raise SystemExit(process_entry(Path(sys.argv[2])))
    unittest.main()
