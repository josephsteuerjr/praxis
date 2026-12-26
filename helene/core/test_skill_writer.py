"""Edition port of the mirror's writer suite, with the same eight filesystem/turn scenarios.

The edition ships a reviewed four-language body map, not the server CODEMAP.md.
New skills require purpose and trigger; existing legacy skills may still be edited.
Use the edition's named from_note and localized captions, retaining raw receipts.
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
from types import SimpleNamespace
from unittest import mock

import agent
import frame_language
import self_map
import tool_report
import llm
import media
import resident_skills
import run_context
import run_manager
import run_resume
import skill_catalog
import skill_writer
from test_layer7 import Base


class SkillWriterTests(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(frame_language.use('ru'))
        self.enterContext(mock.patch.object(agent.selfgit, 'tracked_paths', side_effect=set))
        self.manager = run_manager.RunManager(self.tmp)
        self.enterContext(mock.patch.object(agent, "_RUN_MANAGER", self.manager))
        self.enterContext(mock.patch.object(agent, "_MEDIA_SPOOL", media.MediaSpool(self.tmp / "workspace/media")))
        self.enterContext(mock.patch.object(agent.workshop, "BASE", self.tmp))
        self.enterContext(mock.patch.object(agent, "_reindex"))
        self.snapshot = self.enterContext(mock.patch.object(agent.selfgit, "snapshot_paths", return_value="fixture"))
        self.enterContext(mock.patch.object(agent.immune, "enqueue"))
        self.enterContext(mock.patch.object(agent.social, "owner_id", return_value="100"))
        self.enterContext(mock.patch.dict(os.environ, PRAXIS_WORK_LOOP="off", PRAXIS_CHAT_REPLY_HAND="off"))
        self.skills = agent.SKILLS_DIR
        self.body = self.skills / "fixture.md"
        self.resident = self.skills / "fixture" / "resident.md"
        self.metadata = self.resident.with_name("skill.json")
        self.index = self.skills / "INDEX.md"
        self.journal = self.tmp / "memory" / ".state" / "skill-write.pending.json"

    @staticmethod
    def response(tool_name=None, **args):
        blocks = [{"type": "tool_use", "name": tool_name, "input": args,
                   "id": "fixture-action"}] if tool_name else []
        return SimpleNamespace(blocks=blocks, text="" if tool_name else "done",
                               stop_reason="tool_use" if tool_name else "end_turn")

    @staticmethod
    def args():
        return {"name": "Fixture", "content": "FULL PROCEDURE SENTINEL",
                "purpose": "Example purpose", "trigger": "Read on fixture changes",
                "domains": ["work"], "resident": "RESIDENT SENTINEL"}

    def call(self, kind, responses, *, is_dm=True):
        ctx = agent.ChannelContext(chat_id="100", room_id="100", principal_id="100",
                                   owner=True, is_dm=is_dm, known=True, addressed=True)
        current = agent._create_durable_run(
            ctx=ctx, kind=kind, goal="Check skill writing", conversation="Synthetic input",
        )
        with run_context.bind_run(current), mock.patch.object(llm, "chat", side_effect=responses):
            agent._voice("Synthetic input", [], "Fixture", ctx=ctx)
        rows = list(self.manager.events(current.run_id))
        systems = [llm.system_text(run_resume.read_full_json_result(
            self.manager, current.run_id, row["result"])["system"]) for row in rows
            if row["kind"] == "model_input"]
        refs = [row["result"] for row in rows if row["kind"] == "tool_result"]
        results = [run_resume.read_full_result_bytes(self.manager, current.run_id, ref,
                                                      max_bytes=200_000).decode() for ref in refs]
        return systems, results

    def test_authored_domains_and_updates_reach_the_next_saved_provider_input(self):
        (self.tmp / "CODEMAP.md").write_text("COMPLETE CODEMAP SENTINEL", encoding="utf-8")
        (self.skills / "legacy").mkdir()
        (self.skills / "legacy" / "resident.md").write_text("LEGACY ALWAYS SENTINEL", encoding="utf-8")
        (self.skills / "legacy.md").write_text("# A legacy skill", encoding="utf-8")
        inputs, writes = self.call("chat_turn", [self.response("write_skill", **self.args()), self.response()])
        self.assertEqual(len(inputs), 2)
        for system in inputs:
            self.assertNotIn("Example purpose", system)
            self.assertIn("LEGACY ALWAYS SENTINEL", system)
        self.assertEqual(len(writes), 1)
        receipt = json.loads(writes[0].splitlines()[-1])
        self.assertEqual(receipt['snapshot'], 'fixture')
        self.snapshot.assert_called_once_with([row['path'] for row in receipt['files']], 'write_skill: fixture')
        self.assertEqual(receipt["domains"], ["work"])
        self.assertEqual({row["path"] for row in receipt["files"]}, {
            "soul/skills/fixture.md", "soul/skills/fixture/skill.json",
            "soul/skills/fixture/resident.md", "soul/skills/INDEX.md",
        })
        for row in receipt["files"]:
            self.assertEqual(row["after_sha256"],
                             hashlib.sha256((self.tmp / row["path"]).read_bytes()).hexdigest())
        material = self.resident.with_name("guide.md")
        material.write_text("MATERIAL SENTINEL", encoding="utf-8")

        work, results = self.call("task_window", [
            self.response("write_skill", name="Fixture", domains=["wake"]), self.response(),
        ])
        self.assertEqual(len(work), 2)
        update = json.loads(results[0].splitlines()[-1])
        self.assertEqual(update['domains'], ['wake'])
        self.assertEqual([row['path'] for row in update['files']], ['soul/skills/fixture/skill.json'])
        self.assertEqual(update['files'][0]['after_sha256'], hashlib.sha256(self.metadata.read_bytes()).hexdigest())
        self.assertTrue(all("RESIDENT SENTINEL" in system for system in work))
        self.assertTrue(all("резидентность: work" in system for system in work))
        subsequent_work, _ = self.call("task_window", [self.response()])
        wake, _ = self.call("wake", [self.response()])
        self.assertNotIn("RESIDENT SENTINEL", subsequent_work[0])
        self.assertIn("RESIDENT SENTINEL", wake[0])
        for system in [subsequent_work[0], wake[0]]:
            self.assertNotIn("COMPLETE CODEMAP SENTINEL", system)
            self.assertTrue(self_map.body_map())
            for expected in (self_map.body_map(), "LEGACY ALWAYS SENTINEL", "Example purpose",
                             "Read on fixture changes", "soul/skills/fixture.md", "резидентность: wake"):
                self.assertIn(expected, system)
            self.assertNotIn("FULL PROCEDURE SENTINEL", system)
            self.assertNotIn("MATERIAL SENTINEL", system)
        for path, text in (("soul/skills/fixture.md", "FULL PROCEDURE SENTINEL"),
                           ("soul/skills/fixture/guide.md", "MATERIAL SENTINEL")):
            _, result = self.call("chat_turn", [self.response("fs_read", path=path), self.response()])
            self.assertIn(text, result[0])
        agent.tool_write_skill("Fixture", domains=["group"])
        group, _ = self.call("chat_turn", [self.response()], is_dm=False)
        direct, _ = self.call("chat_turn", [self.response()])
        self.assertIn("RESIDENT SENTINEL", group[0])
        self.assertNotIn("RESIDENT SENTINEL", direct[0])
        agent.tool_write_skill("Fixture", domains=["always"])
        direct, _ = self.call("chat_turn", [self.response()])
        self.assertIn("RESIDENT SENTINEL", direct[0])
        agent.tool_write_skill("Fixture", resident="")
        wake, _ = self.call("wake", [self.response()])
        self.assertNotIn("RESIDENT SENTINEL", wake[0])
        self.assertIn("резидентность: выключена", wake[0])
        self.assertFalse(self.resident.exists())
        self.assertEqual(json.loads(self.metadata.read_bytes())["domains"], [])
        self.assertEqual(material.read_text(), "MATERIAL SENTINEL")

    def image(self):
        return {path: (path.read_bytes(), path.stat().st_mode)
                for path in (self.body, self.metadata, self.resident, self.index)}

    def test_validation_and_partial_io_failure_preserve_previous_bytes_and_modes(self):
        agent.tool_write_skill(**self.args())
        if os.name == "posix":
            self.body.chmod(0o640)
            self.metadata.chmod(0o644)
        before = self.image()
        self.snapshot.reset_mock()
        invalid = agent.tool_write_skill("Fixture", "new body", domains=["always", "chat"])
        self.assertIn("отклонена", invalid)
        self.assertEqual(self.image(), before)
        publish = skill_writer._publish

        def fail_metadata(path, value):
            if path == self.metadata:
                raise PermissionError("fixture metadata write failure")
            return publish(path, value)

        slot = tool_report.new()
        token = tool_report.attach(slot)
        try:
            with mock.patch.object(skill_writer, "_publish", side_effect=fail_metadata):
                refused = agent.tool_write_skill("Fixture", "new body", domains=["wake"])
        finally:
            tool_report.detach(token)
        self.assertEqual(slot['outcome'], 'failed')
        self.assertEqual(refused, frame_language.text('skills.write_failed', error_type='PermissionError'))
        self.assertIn("прервана", refused)
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.image(), before)
        self.snapshot.assert_not_called()

    def test_legacy_update_and_explicit_disable_remain_available(self):
        self.resident.parent.mkdir()
        self.resident.write_text("legacy scratch")
        self.assertFalse(self.body.exists())
        agent.tool_write_skill("Fixture", "legacy procedure", from_note="")
        self.assertFalse(self.metadata.exists())
        self.assertIn("legacy scratch", resident_skills.render(self.skills, domain="wake")[0])
        self.assertIn("Записан навык", agent.tool_write_skill("Fixture", domains=[]))
        self.assertFalse(self.resident.exists())
        self.assertFalse(self.metadata.exists())
        self.assertIn("legacy procedure", self.body.read_text())

    def test_interrupted_write_is_reported_then_recovered_and_external_change_is_kept(self):
        agent.tool_write_skill(**self.args())
        before = self.image()
        publish = skill_writer._publish

        class Cut(BaseException):
            pass

        def cut(path, value):
            if path == self.metadata:
                raise Cut()
            return publish(path, value)

        with mock.patch.object(skill_writer, "_publish", side_effect=cut), self.assertRaises(Cut):
            agent.tool_write_skill("Fixture", "partial body", domains=["wake"])
        self.assertTrue(self.journal.exists())
        persona = agent._persona_text()
        self.assertIn(frame_language.text('skills.write_pending'), persona)
        self.assertNotIn('Example purpose', persona)
        self.assertNotIn('RESIDENT SENTINEL', persona)
        self.assertEqual(before[self.metadata][0], self.metadata.read_bytes())
        other = dict(name="Other", content="independent", purpose="independent", trigger="independent")
        self.assertIn("Записан навык", agent.tool_write_skill(**other))
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.body.read_bytes(), before[self.body][0])
        self.assertIn("Example purpose", skill_catalog.render(self.skills))

        with mock.patch.object(skill_writer, "_publish", side_effect=cut), self.assertRaises(Cut):
            agent.tool_write_skill("Fixture", "partial body", domains=["wake"])
        self.body.write_text("new self-authored text", encoding="utf-8")
        result = agent.tool_write_skill(**other)
        self.assertEqual(result, frame_language.text('skills.write_pending'))
        self.assertEqual(self.body.read_text(), "new self-authored text")
        self.assertEqual(self.metadata.read_bytes(), before[self.metadata][0])
        self.assertTrue(self.journal.exists())

    def test_conflicting_equal_bytes_before_publication_survive_rollback(self):
        agent.tool_write_skill(**self.args())
        before = self.image()
        publish = skill_writer._publish

        def compete(path, value):
            if path == self.journal:
                self.body.write_text("# Fixture\n\nnew body\n", encoding="utf-8")
            return publish(path, value)

        with mock.patch.object(skill_writer, "_publish", side_effect=compete):
            result = agent.tool_write_skill("Fixture", "new body", domains=["wake"])
        self.assertIn("конфликт записи", result)
        self.assertEqual(self.body.read_text(), "# Fixture\n\nnew body\n")
        for path in (self.index, self.resident, self.metadata):
            self.assertEqual(path.read_bytes(), before[path][0])
        self.assertFalse(self.journal.exists())

    def test_served_group_k_stays_frozen_until_the_next_model_turn(self):
        (agent.SOUL_DIR / "VOICE.md").write_text("VOICE FIXTURE", encoding="utf-8")
        with mock.patch.object(agent.frame_shadow, "BASE", self.tmp), \
                mock.patch.object(agent.frame_serve, "enabled", return_value=True):
            arguments = self.args()
            arguments["domains"] = ["group"]
            agent.tool_write_skill(**arguments)
            group, results = self.call("chat_turn", [
                self.response("write_skill", name="Fixture", domains=["chat"]), self.response(),
            ], is_dm=False)
            next_group, _ = self.call("chat_turn", [self.response()], is_dm=False)
            dm, _ = self.call("chat_turn", [self.response()])
        self.assertEqual(len(group), 2)
        self.assertEqual(json.loads(results[0].splitlines()[-1])['domains'], ['chat'])
        for system in [*group, *next_group, *dm]:
            self.assertIn("[frame v6 canary:", system)
        for system in group:
            self.assertIn("RESIDENT SENTINEL", system)
            self.assertIn("резидентность: group", system)
        self.assertNotIn("RESIDENT SENTINEL", next_group[0])
        self.assertIn("RESIDENT SENTINEL", dm[0])

    def test_corrupt_structured_resident_is_reported_without_injecting_text(self):
        agent.tool_write_skill(**self.args())
        self.resident.write_bytes(b"PARTIAL SENTINEL\xffBAD")
        text, entries = resident_skills.render(self.skills, domain="work")
        self.assertNotIn("PARTIAL SENTINEL", text)
        self.assertEqual(entries[0]["refused"], "UnicodeDecodeError")
        self.assertIn("постоянная часть не прочитана", skill_catalog.render(self.skills))

    def test_existing_named_posix_permissions_survive_replacement(self):
        if not hasattr(os, "setxattr"):
            self.skipTest("POSIX ACL unavailable")
        agent.tool_write_skill(**self.args())
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in (
            (1, 6, 0xFFFFFFFF), (2, 4, os.getuid() + 1), (4, 0, 0xFFFFFFFF),
            (16, 4, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF),
        ))
        try:
            os.setxattr(self.body, "system.posix_acl_access", acl)
        except OSError as exc:
            if exc.errno not in skill_writer._NO_ACL:
                raise
            self.skipTest("filesystem does not support POSIX ACL")
        before = self.body.stat()
        result = agent.tool_write_skill("Fixture", "updated body")
        self.assertIn("Записан навык", result)
        self.assertEqual(os.getxattr(self.body, "system.posix_acl_access"), acl)
        self.assertEqual((self.body.stat().st_mode, self.body.stat().st_gid),
                         (before.st_mode, before.st_gid))
        os.removexattr(self.body, "system.posix_acl_access")
        try:
            os.setxattr(self.skills, "system.posix_acl_default", acl)
        except OSError as exc:
            if exc.errno not in skill_writer._NO_ACL:
                raise
            self.skipTest("filesystem does not support a default POSIX ACL")
        result = agent.tool_write_skill("Fixture", "updated again")
        self.assertIn("Записан навык", result)
        with self.assertRaises(OSError) as caught:
            os.getxattr(self.body, "system.posix_acl_access")
        self.assertIn(caught.exception.errno, skill_writer._NO_ACL)
        self.assertEqual(self.body.stat().st_mode, before.st_mode)
