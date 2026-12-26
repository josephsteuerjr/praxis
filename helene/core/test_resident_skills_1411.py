"""Постоянные навыки (14.11): постоянная часть навыка стоит в кадре, материалы — по потребности.

Что закреплено:
- нет постоянных частей — персона байт-в-байт прежняя, секция объявлена отсутствующей;
- есть — текст стоит между VOICE и CURRENT, ровно один раз, с адресом источника;
- порядок детерминирован, пустой файл не считается, ссылка не читается;
- потолок не режет текст посередине, а называет непоместившееся;
- тень видит то же, что живой кадр; capabilities называют механизм, навык и материалы,
  а снимок замечает новую постоянную часть без рестарта;
- поставленный навык living-prose (если он лежит в её soul) влезает в потолок и не
  ссылается мимо своих файлов.

Запуск:  python praxis_test.py test_resident_skills_1411 -v
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent
import capabilities
import frame_language
import frame_shadow
import frame_trace
import llm
import resident_skills
import run_context
import self_map
import self_model
import self_wake_library

REPO = Path(__file__).resolve().parent

CURRENT = (
    "# Кто я сейчас\n\nRESIDENT_CURRENT_SENTINEL. Я меняю представление о себе только "
    "из проверяемого опыта и сохраняю прежнюю версию как evidence.\n\n"
    "## Как я действую\n\nДовожу действие до наблюдаемого результата и называю остаток.\n"
)


class _NoCallClient:
    def __init__(self):
        self.messages = self

    def create(self, **kw):
        raise AssertionError("постоянные навыки не зовут модель")


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.soul = self.base / "soul"
        self.skills = self.soul / "skills"
        self.skills.mkdir(parents=True)
        (self.soul / "SOUL.md").write_text("# Soul\n\ntruth\n", encoding="utf-8")
        (self.soul / "VOICE.md").write_text("# Voice\n\nVOICE_SENTINEL\n", encoding="utf-8")
        (self.soul / "self.md").write_text("# Legacy self\n\n" + "old evidence " * 30 + "\n",
                                           encoding="utf-8")
        self_model.SelfModel(self.base).migrate(reason="test", compact_text=CURRENT)
        env = {k: v for k, v in os.environ.items() if k != resident_skills.ENV_MAX}
        self.patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(agent, "BASE", self.base),
            mock.patch.object(agent, "SOUL_DIR", self.soul),
            mock.patch.object(agent, "SKILLS_DIR", self.skills),
            mock.patch.object(agent, "MEM_DIR", self.base / "memory"),
            mock.patch.object(frame_shadow, "BASE", self.base),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def skill(self, slug: str, resident: str | None = None, *, materials=(), skill_file=True):
        if skill_file:
            (self.skills / f"{slug}.md").write_text(f"# {slug}\n", encoding="utf-8")
        folder = self.skills / slug
        if resident is not None or materials:
            folder.mkdir(exist_ok=True)
        if resident is not None:
            (folder / "resident.md").write_text(resident, encoding="utf-8")
        for name in materials:
            (folder / name).write_text("материал\n", encoding="utf-8")
        return folder

    def persona_rows(self):
        with frame_trace.capture():
            persona = agent._persona_text()
            rows = [r for r in frame_trace.sections() if r["name"].startswith("persona.")]
        return persona, rows


class PersonaPlace(Home):
    def test_no_resident_part_keeps_persona_bytes_and_declares_absence(self):
        before, rows = self.persona_rows()
        names = [r["name"] for r in rows]
        self.assertEqual(names.count("persona.resident_skills"), 1)
        row = next(r for r in rows if r["name"] == "persona.resident_skills")
        self.assertFalse(row["included"])
        self.assertEqual(row["reason"], "empty")
        current = self_model.current_prompt(self.base)
        self.assertIn("RESIDENT_CURRENT_SENTINEL", current)
        # 03.12.2026 (слово владельца): между постоянными частями и CURRENT стоит своя
        # библиотека — карта тела и каталог навыков с диска (`self_map`). Постоянных частей нет —
        # остальная персона байт-в-байт та же, какую собирают её части.
        library = self_map.render(self.skills)
        expected = ("# Soul\n\ntruth\n" + "\n\n---\n# Voice\n\nVOICE_SENTINEL\n"
                    + "\n\n---\n" + library + "\n\n---\n" + current)
        self.assertEqual(before, expected)
        # Папка навыка без resident.md (её конвенция, как praxis-translation-check/) —
        # тоже не постоянная часть; растёт только каталог навыков.
        self.skill("translation", materials=("check.py",))
        after, _ = self.persona_rows()
        self.assertEqual(after, before.replace(library, self_map.render(self.skills)))
        _, rows_after = self.persona_rows()
        self.assertFalse(next(r for r in rows_after if r["name"] == "persona.resident_skills")["included"])

    def test_resident_part_stands_between_voice_and_current_once(self):
        self.skill("living-prose", "## Живая речь\n\nRESIDENT_SENTINEL\n\n",
                   materials=("workshop.md",))
        persona, rows = self.persona_rows()
        self.assertEqual(persona.count("RESIDENT_SENTINEL"), 1)
        self.assertLess(persona.index("VOICE_SENTINEL"), persona.index("RESIDENT_SENTINEL"))
        self.assertLess(persona.index("RESIDENT_SENTINEL"),
                        persona.index("RESIDENT_CURRENT_SENTINEL"))
        self.assertIn("\n\n---\n## Живая речь\n\nRESIDENT_SENTINEL\n"
                      "[из: soul/skills/living-prose/resident.md · навык целиком и материалы: "
                      "soul/skills/living-prose.md, по потребности]\n\n---\n", persona)
        # The library follows the resident parts and precedes the current record, exactly once.
        library = self_map.render(self.skills)
        self.assertEqual(persona.count(library), 1)
        self.assertLess(persona.index("RESIDENT_SENTINEL"), persona.index(library))
        self.assertLess(persona.index(library), persona.index("RESIDENT_CURRENT_SENTINEL"))
        names = [r["name"] for r in rows]
        self.assertEqual(names, ["persona.soul", "persona.voice", "persona.resident_skills",
                                 "persona.self_library", "persona.self_current"])
        self.assertTrue(next(r for r in rows if r["name"] == "persona.self_library")["included"])
        row = next(r for r in rows if r["name"] == "persona.resident_skills")
        self.assertTrue(row["included"])

    def test_roster_names_the_section(self):
        self.assertIn("persona.resident_skills", frame_trace.SYSTEM_ROSTER)
        roster = list(frame_trace.SYSTEM_ROSTER)
        self.assertLess(roster.index("persona.voice"), roster.index("persona.resident_skills"))
        self.assertLess(roster.index("persona.resident_skills"),
                        roster.index("persona.self_current"))

    def test_shadow_constitution_sees_the_same_part(self):
        base = "# Soul\n\ntruth\n\n\n---\n# Voice\n\nVOICE_SENTINEL\n"
        # The shadow's K zone carries the library too (03.12.2026), as the live persona does:
        # constitution, voice, [resident parts], library — in that order.
        k0 = frame_shadow._zone_k()
        self.assertEqual(k0, base + "\n\n---\n" + self_map.render(self.skills))
        self.skill("living-prose", "RESIDENT_SENTINEL")
        k1 = frame_shadow._zone_k()
        self.assertTrue(k1.startswith(base + "\n\n---\nRESIDENT_SENTINEL\n[из: "))
        self.assertTrue(k1.endswith("\n\n---\n" + self_map.render(self.skills)))
        self.assertEqual(agent._persona_text().replace("\n\n---\n" + self_model.current_prompt(self.base), ""),
                         k1)
        coverage = frame_shadow._coverage([{"name": "persona.resident_skills",
                                            "included": True, "chars": 10}])
        self.assertEqual((coverage["covered"], coverage["todo"], coverage["unknown"]), (1, 0, 0))


class Rendering(Home):
    def test_order_empty_and_missing_skill_file(self):
        self.skill("б-второй", "ВТОРОЙ")
        self.skill("A-first", "ПЕРВЫЙ")
        self.skill("empty", "  \n\n")
        self.skill("lonely", "ОДИНОКИЙ", skill_file=False)
        text, rows = resident_skills.render(self.skills)
        self.assertEqual([r["slug"] for r in rows], ["A-first", "lonely", "б-второй"])
        self.assertLess(text.index("ПЕРВЫЙ"), text.index("ОДИНОКИЙ"))
        self.assertLess(text.index("ОДИНОКИЙ"), text.index("ВТОРОЙ"))
        self.assertIn("[из: soul/skills/lonely/resident.md · файла навыка "
                      "soul/skills/lonely.md нет]", text)
        self.assertNotIn("empty", text)
        self.assertEqual(text, resident_skills.render(self.skills)[0], "детерминизм")

    def test_cap_names_what_did_not_fit_and_never_cuts_text(self):
        self.skill("a", "А" * 50)
        self.skill("b", "Б" * 500)
        self.skill("c", "В" * 50)
        text, rows = resident_skills.render(self.skills, limit=300)
        self.assertIn("А" * 50, text)
        self.assertIn("В" * 50, text)
        self.assertNotIn("Б", text.replace("«b»", ""))
        self.assertIn("⚠ Постоянная часть навыка «b» (500 знаков) не поместилась", text)
        self.assertIn("soul/skills/b/resident.md", text)
        self.assertEqual([r["in_frame"] for r in rows], [True, False, True])
        unlimited, _ = resident_skills.render(self.skills, limit=0)
        self.assertIn("Б" * 500, unlimited)

    def test_env_cap(self):
        self.assertEqual(resident_skills.max_chars(), resident_skills.DEFAULT_MAX_CHARS)
        for raw, expected in (("0", 0), ("1200", 1200), ("мусор", 0), ("-5", 0)):
            with mock.patch.dict(os.environ, {resident_skills.ENV_MAX: raw}):
                self.assertEqual(resident_skills.max_chars(), expected, raw)

    @unittest.skipIf(os.name == "nt", "symlink fixture is POSIX")
    def test_symlink_is_refused_not_read(self):
        outside = self.base / "outside.md"
        outside.write_text("ЧУЖОЕ", encoding="utf-8")
        (self.skills / "linked").mkdir()
        (self.skills / "linked" / "resident.md").symlink_to(outside)
        text, rows = resident_skills.render(self.skills)
        self.assertNotIn("ЧУЖОЕ", text)
        self.assertEqual(rows[0]["refused"], "symlink")
        self.assertIn("не прочитана (symlink)", text)

    def test_fingerprint_moves_on_add_edit_remove(self):
        f0 = resident_skills.fingerprint(self.skills)
        folder = self.skill("x", "один")
        f1 = resident_skills.fingerprint(self.skills)
        self.assertNotEqual(f0, f1)
        (folder / "resident.md").write_text("один и ещё два", encoding="utf-8")
        f2 = resident_skills.fingerprint(self.skills)
        self.assertNotEqual(f1, f2)
        (folder / "resident.md").unlink()
        self.assertEqual(resident_skills.fingerprint(self.skills), f0)


class SituationSkills(Home):
    def write_meta(self, slug, domains, *, trigger="when this situation matches — read first"):
        (self.skills / slug / "skill.json").write_text(json.dumps({
            "schema": "praxis.skill.v1", "purpose": "useful outcome",
            "trigger": trigger, "domains": domains,
        }, ensure_ascii=False), encoding="utf-8")

    def test_legacy_resident_is_always_and_domains_select_exact_situations(self):
        self.skill("legacy", "LEGACY")
        self.skill("social", "GROUP RULE")
        self.write_meta("social", ["group"])
        self.skill("focus", "WORK RULE")
        self.write_meta("focus", ["work", "wake"])
        for domain, expected in (("chat", {"legacy"}), ("group", {"legacy", "social"}),
                                 ("work", {"legacy", "focus"}), ("wake", {"legacy", "focus"})):
            text, rows = resident_skills.render(self.skills, domain=domain)
            included = {row["slug"] for row in rows if row["in_frame"]}
            self.assertEqual(included, expected, domain)
            for marker in ("LEGACY", "GROUP RULE", "WORK RULE"):
                self.assertEqual(marker in text, marker == "LEGACY" or
                                 (marker == "GROUP RULE" and domain == "group") or
                                 (marker == "WORK RULE" and domain in {"work", "wake"}))

    def test_actual_persona_and_shadow_use_channel_and_run_kind(self):
        self.skill("social", "GROUP ONLY")
        self.write_meta("social", ["group"])
        self.skill("focus", "WORK ONLY")
        self.write_meta("focus", ["work"])
        group = agent.ChannelContext(is_dm=False)
        persona = agent._persona_text(ctx=group)
        self.assertIn("GROUP ONLY", persona)
        self.assertNotIn("WORK ONLY", persona)
        self.assertIn("GROUP ONLY", frame_shadow._zone_k(ctx=group))
        run = run_context.RunContext.create(kind="task_window", goal="investigate",
                                            principal_id="praxis:self", scope="owner")
        with run_context.bind_run(run):
            persona = agent._persona_text()
            self.assertIn("WORK ONLY", persona)
            self.assertNotIn("GROUP ONLY", persona)

    def test_bad_metadata_disables_only_that_resident_and_never_the_turn(self):
        self.skill("broken", "MUST NOT LEAK")
        (self.skills / "broken" / "skill.json").write_text("{bad", encoding="utf-8")
        self.skill("legacy", "STILL HERE")
        text, rows = resident_skills.render(self.skills, domain="work")
        self.assertNotIn("MUST NOT LEAK", text)
        self.assertIn("STILL HERE", text)
        broken = next(row for row in rows if row["slug"] == "broken")
        self.assertTrue(broken["refused"].startswith("metadata:"))
        self.assertTrue(agent._persona_text())

    def test_new_metadata_becomes_the_catalog_trigger_not_an_about_summary(self):
        self.skill("focused", "WORK")
        self.write_meta("focused", ["work"], trigger="before editing — open this or lose the guard")
        rows = {row["name"]: row for row in capabilities._skills_list(self.skills / "INDEX.md")}
        row = rows["focused"]
        self.assertEqual(row["line"], "before editing — open this or lose the guard")
        self.assertEqual(row["purpose"], "useful outcome")
        self.assertEqual(row["domains"], ["work"])


class Capabilities(Home):
    def setUp(self):
        super().setUp()
        (self.skills / "INDEX.md").write_text(
            "| Skill | About |\n|---|---|\n"
            "| [living-prose](living-prose.md) | живая русская речь |\n"
            "| [email](email.md) | мой ящик |\n", encoding="utf-8")
        self.skill("email")
        self.saved = [(capabilities, "BASE", capabilities.BASE),
                      (capabilities, "SKILLS_INDEX", capabilities.SKILLS_INDEX)]
        capabilities.BASE = self.base
        capabilities.SKILLS_INDEX = self.skills / "INDEX.md"
        self.cache = dict(capabilities._CACHE)
        capabilities._CACHE.update(fp=None, snap=None)
        llm.use_test_client(_NoCallClient())
        self.addCleanup(llm.clear_test_clients)

    def tearDown(self):
        for module, key, value in self.saved:
            setattr(module, key, value)
        capabilities._CACHE.clear()
        capabilities._CACHE.update(self.cache)
        super().tearDown()

    def test_plain_skills_keep_their_old_rows(self):
        self.skill("living-prose")
        rows = {r["name"]: r for r in capabilities._skills_list()}
        self.assertEqual(rows["email"], {"name": "email", "title": "email", "line": "мой ящик"})
        self.assertEqual(rows["living-prose"], {"name": "living-prose", "title": "living-prose",
                                                "line": "живая русская речь"})

    def test_resident_skill_row_names_frame_and_materials(self):
        self.skill("living-prose", "ОПОРА", materials=("workshop.md", "sources.md"))
        rows = {r["name"]: r for r in capabilities._skills_list()}
        row = rows["living-prose"]
        self.assertEqual(row["line"], "живая русская речь")
        self.assertEqual(row["resident"]["path"], "soul/skills/living-prose/resident.md")
        self.assertTrue(row["resident"]["in_frame"])
        self.assertEqual(row["materials"], ["soul/skills/living-prose/sources.md",
                                            "soul/skills/living-prose/workshop.md"])
        self.assertNotIn("resident", rows["email"])

    def test_owner_describe_names_mechanism_skill_and_materials(self):
        empty = capabilities.describe("owner")
        cap = resident_skills.max_chars() or frame_language.text('skills.unlimited')
        how = frame_language.text('skills.resident_how', cap=cap)
        self.assertIn(frame_language.text('skills.resident_none', how=how), empty)
        self.skill("living-prose", "ОПОРА", materials=("workshop.md",))
        text = capabilities.describe("owner")
        self.assertIn("постоянные навыки: living-prose (в кадре, 5 зн.) — живая русская речь; "
                      "материалы по потребности: soul/skills/living-prose/workshop.md", text)

    def test_audience_describes_do_not_list_skills(self):
        self.skill("living-prose", "ОПОРА", materials=("workshop.md",))
        for scope in ("group", "known"):
            self.assertNotIn("постоянные навыки", capabilities.describe(scope), scope)

    def test_snapshot_notices_new_resident_part_without_restart(self):
        self.skill("living-prose")
        first = capabilities.snapshot()
        self.assertNotIn("resident", {r["name"]: r for r in first["skills"]}["living-prose"])
        self.skill("living-prose", "ОПОРА")
        second = capabilities.snapshot()
        self.assertIn("resident", {r["name"]: r for r in second["skills"]}["living-prose"])


SHIPPED = REPO / "soul" / "skills" / "living-prose"


@unittest.skipUnless((SHIPPED / "resident.md").is_file(), "living-prose не поставлен в этот soul")
class ShippedLivingProse(unittest.TestCase):
    LINK = re.compile(r"\]\(([^)#]+)\)")

    def test_shipped_resident_is_present_in_full_by_default(self):
        text, rows = resident_skills.render(REPO / "soul" / "skills")
        row = next(r for r in rows if r["slug"] == "living-prose")
        self.assertTrue(row["in_frame"])
        self.assertTrue(row["skill_file"])
        self.assertIn(row["text"], text)

    def test_links_resolve_inside_the_skill(self):
        files = [REPO / "soul" / "skills" / "living-prose.md", *sorted(SHIPPED.glob("*.md"))]
        for path in files:
            for target in self.LINK.findall(path.read_text(encoding="utf-8")):
                if target.startswith(("http://", "https://")):
                    continue
                resolved = (path.parent / target).resolve()
                self.assertTrue(resolved.is_file(), f"{path.name}: {target}")
                self.assertTrue(resolved.is_relative_to((REPO / "soul" / "skills").resolve()))


if __name__ == "__main__":
    unittest.main()
