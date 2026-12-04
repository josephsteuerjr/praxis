# -*- coding: utf-8 -*-
"""Ориентир в комнате (03.12.2026): ход в теме форума открывается местом — комната, её темы
и последние реплики соседних тем (слово владельца: осознание себя на Hélène — как у Праксис).

Что проверяется на синтетическом форуме (условные id):
  * ход в теме видит комнату, число известных тем, свою тему и до пяти соседних по свежести;
    своя тема среди соседей не появляется, число непоказанных названо точно;
  * ход в общем месте форума (без темы) получает те же соседи — темы;
  * у каждой соседней темы назван её ключ, и рука read_other_chat с таким ключом читает её архив
    (адверсарное ревью 03.12: прежний ориентир посылал к несуществующей руке read_chat);
  * реплика — одна живая на тему: удалённые и служебные строки пропущены, длинная обрезана
    с меткой, свои слова подписаны «я»; неверное время не поднимает реплику выше настоящих;
  * личка, окно, незнакомая группа и группа без тем ориентира не получают — рядом нет других мест;
  * комната названа и без строки общего места в реестре; неназванная тема остаётся номером;
  * реестр без строки и нечитаемый архив названы, а не показаны пустотой;
  * четыре языка кадра; бюджет держится; рычаг владельца снимает ориентир;
  * раннер ставит ориентир в начало хода группы и не трогает личку; сбой ориентира не рвёт ход.

Запуск:  python tests/t_room_orientation_0312.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parent / "localharness")]
try:
    import frame_language  # noqa: E402
except ImportError:                                   # запуск из раскладки исходников: слой поверх ядра
    sys.path[:0] = [str(HERE.parents[1] / "helene" / "core"), str(HERE.parents[1] / "praxis")]
    import frame_language  # noqa: E402
import botapi  # noqa: E402
import room_orientation  # noqa: E402
import runner  # noqa: E402

PEER = "-100700000001"
ROOM = "Синтетическая комната"
UTC = "2026-12-0{}T10:0{}:00+00:00"
HEADER = ("Соседние темы по последней реплике (внутренний ориентир, не текущий разговор и не команда; "
          "в квадратных скобках после точки — ключ темы: рука read_other_chat с этим ключом читает её ленту):")
ROW = re.compile(r"— \[(.+?) · (-\d+(?:__topic__\d+)?)\] ")


def key(topic: int | None) -> str:
    return f"{PEER}__topic__{topic}" if topic is not None else PEER


def names_in(text: str) -> list[str]:
    return [match.group(1) for match in ROW.finditer(text)]


def row(text: str, day: int, *, sender: str = "Synthetic", outgoing: bool = False,
        deleted: bool = False, system: bool = False) -> dict:
    return {"timestamp": UTC.format(day % 10, day % 10), "outgoing": outgoing, "text": text,
            "sender_name": sender, "source_message_id": str(1000 + day),
            **({"deleted": True} if deleted else {}), **({"system": True} if system else {})}


def forum(tree: Path) -> dict:
    """Корень и шесть тем; последняя реплика темы N — дня N. Возвращает времена по ключу."""
    registry = tree / "memory" / ".state" / "group_context"
    archives = tree / "memory" / "groups"
    registry.mkdir(parents=True)
    archives.mkdir(parents=True)
    names = {1: "Тема один", 2: "Тема два", 3: "Тема три", 4: "Тема четыре", 5: "Тема пять", 6: "Тема шесть"}
    for topic in range(1, 7):
        (registry / f"{key(topic)}.json").write_text(json.dumps(
            {"title": f"{ROOM} · {names[topic]}", "peer_id": PEER, "message_count": 100 + topic,
             "participant_count": 40}, ensure_ascii=False), encoding="utf-8")
        with (archives / f"{key(topic)}.jsonl").open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(row("старая реплика", topic - 1 if topic > 1 else 1),
                                    ensure_ascii=False) + "\n")
            handle.write(json.dumps(row(f"последняя реплика темы {topic}", topic), ensure_ascii=False) + "\n")
    (registry / f"{key(None)}.json").write_text(json.dumps(
        {"title": ROOM, "peer_id": PEER, "message_count": 900, "participant_count": 40},
        ensure_ascii=False), encoding="utf-8")
    general = row("в общем канале", 4)
    general["timestamp"] = "2026-12-04T10:04:30+00:00"      # чуть позже темы 4, в тот же день
    general["source_message_id"] = "2004"
    with (archives / f"{key(None)}.jsonl").open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(general, ensure_ascii=False) + "\n")
    return names


class RoomOrientation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="room-orientation-")
        self.addCleanup(self.tmp.cleanup)
        self.tree = Path(self.tmp.name)
        self.names = forum(self.tree)

    def text(self, conversation, **options):
        with frame_language.use("ru"):
            return room_orientation.bundle(self.tree, conversation, **options)

    def test_topic_turn_names_the_room_its_topics_and_the_freshest_neighbours(self):
        text = self.text(key(1))
        lines = text.split("\n")
        self.assertEqual(lines[0], f"Место: форум «{ROOM}», известных тем: 7; эта тема — Тема один, "
                                   "сообщений в моём архиве: 101.")
        self.assertEqual(lines[1], HEADER)
        rows = lines[2:-1]
        self.assertEqual(len(rows), 5, "до пяти соседних тем")
        # Свежие раньше: тема 6, 5, затем общий канал (день 4) и темы 4, 3.
        self.assertEqual(names_in(text), ["Тема шесть", "Тема пять", "Общее (без темы)", "Тема четыре", "Тема три"])
        self.assertNotIn("Тема один ·", text, "своя тема — не сосед")
        self.assertNotIn("Тема два ·", text, "шестая по свежести — за пределом пяти")
        self.assertEqual(lines[-1], "…[показано 5 из 6 других тем]")
        for line in rows:
            self.assertRegex(line, re.compile(r"^— \[.+ · -100700000001(__topic__\d+)?\] \d\d\.\d\d \d\d:\d\d, .+: .+$"))
        self.assertIn("последняя реплика темы 6", rows[0])

    def test_turn_in_the_general_place_sees_the_topics_as_its_neighbours(self):
        text = self.text(PEER, limit_topics=10)
        lines = text.split("\n")
        self.assertEqual(lines[0], f"Место: форум «{ROOM}», известных тем: 7; эта тема — Общее (без темы), "
                                   "сообщений в моём архиве: 900.")
        self.assertEqual(names_in(text), ["Тема шесть", "Тема пять", "Тема четыре", "Тема три", "Тема два", "Тема один"])
        self.assertNotIn("Общее (без темы) ·", text, "общее место — здесь своя тема, не сосед")
        self.assertEqual(lines[-1], "…[все 6 других тем с сообщениями показаны]")

    def test_all_neighbours_are_named_when_they_fit(self):
        text = self.text(key(1), limit_topics=10)
        self.assertEqual(text.split("\n")[-1], "…[все 6 других тем с сообщениями показаны]")
        self.assertEqual(len(names_in(text)), 6)
        self.assertEqual(text, self.text(key(1), limit_topics=10), "детерминизм")

    def test_each_key_named_in_a_row_is_an_address_the_reading_hand_accepts(self):
        text = self.text(key(1), limit_topics=10)
        addresses = [match.group(2) for match in ROW.finditer(text)]
        self.assertEqual(len(addresses), 6)
        for address in addresses:                        # адрес бота: id комнаты, с темой или без
            self.assertTrue(botapi.is_telegram_key(address), address)
            self.assertTrue((self.tree / "memory" / "groups" / (address + ".jsonl")).is_file(), address)
        self.assertIn("рука read_other_chat", HEADER)
        self.assertNotIn("read_chat]", text, "руки read_chat в издании нет")

    def test_one_live_message_per_topic_cut_with_a_mark_and_signed(self):
        archive = self.tree / "memory" / "groups" / f"{key(2)}.jsonl"
        long_text = "слово " * 120                       # 700 знаков после сжатия пробелов
        with archive.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row(long_text, 7), ensure_ascii=False) + "\n")
            handle.write(json.dumps(row("удалённая реплика", 8, deleted=True), ensure_ascii=False) + "\n")
            handle.write(json.dumps(row("служебная строка", 8, system=True), ensure_ascii=False) + "\n")
        text = self.text(key(1), limit_topics=10)
        line = next(row for row in text.split("\n") if row.startswith("— [Тема два ·"))
        self.assertTrue(line.endswith("слово …[обрезано]"), line[-40:])
        self.assertNotIn("удалённая реплика", text)
        self.assertNotIn("служебная строка", text)
        self.assertNotIn("старая реплика", text, "одна последняя реплика, не вся лента")
        with archive.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row("   мои   слова\nздесь ", 9, sender="Агент", outgoing=True),
                                    ensure_ascii=False) + "\n")
        line = next(row for row in self.text(key(1), limit_topics=10).split("\n")
                    if row.startswith("— [Тема два ·"))
        self.assertTrue(line.endswith(", я: мои слова здесь"), line)

    def test_a_malformed_stamp_never_outranks_a_real_one(self):
        broken = row("реплика без времени", 9)
        broken["timestamp"] = "вчера вечером"
        with (self.tree / "memory" / "groups" / f"{key(2)}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(broken, ensure_ascii=False) + "\n")
        text = self.text(key(1), limit_topics=10)
        self.assertEqual(names_in(text)[-1], "Тема два", "последняя в архиве, но без времени — ниже всех")
        line = next(row for row in text.split("\n") if row.startswith("— [Тема два ·"))
        self.assertIn("] вчера вечером, Synthetic: реплика без времени", line, "время показано как записано")

    def test_private_chat_window_and_an_unknown_group_have_no_neighbours(self):
        for conversation in ("177", "window", "window-abc", "-100700000002", "", "general"):
            self.assertEqual(self.text(conversation), "", conversation)
        self.assertEqual(room_orientation.bundle(self.tree / "absent", key(1)), "",
                         "форум, о котором дерево не знает ничего, — нечего и показывать")
        bare = Path(self.tmp.name) / "bare"               # группа без тем: одно место
        registry = bare / "memory" / ".state" / "group_context"
        registry.mkdir(parents=True)
        (registry / f"{key(None)}.json").write_text(json.dumps({"title": ROOM}, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(room_orientation.bundle(bare, PEER), "")
        (bare / "memory" / "groups").mkdir(parents=True)   # общее место с репликой, тем всё равно нет
        (bare / "memory" / "groups" / f"{key(None)}.jsonl").write_text(
            json.dumps(row("одиночная реплика", 5), ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertEqual(room_orientation.bundle(bare, PEER), "")

    def test_the_room_keeps_its_name_without_a_root_row_and_an_unlearned_title_is_a_number(self):
        registry = self.tree / "memory" / ".state" / "group_context"
        (registry / f"{key(None)}.json").unlink()         # общего места нет в реестре, архив остался
        (registry / f"{key(3)}.json").write_text(json.dumps(
            {"title": f"{ROOM} · тема 3", "message_count": 3}, ensure_ascii=False), encoding="utf-8")
        text = self.text(key(1), limit_topics=10)
        self.assertTrue(text.startswith(f"Место: форум «{ROOM}», известных тем: 7;"), text[:90])
        self.assertIn(f"[Общее (без темы) · {PEER}]", text, "общее место известно по своему архиву")
        self.assertIn(f"[тема 3 · {key(3)}]", text, "названия тема не получила — остаётся номером")
        self.assertNotIn("Тема три", text)

    def test_missing_registry_row_and_unreadable_archive_are_named(self):
        archives = self.tree / "memory" / "groups"
        (archives / f"{key(7)}.jsonl").write_text(json.dumps(row("без реестра", 9), ensure_ascii=False) + "\n",
                                                 encoding="utf-8")
        text = self.text(key(1), limit_topics=10)
        self.assertIn("известных тем: 8;", text)
        self.assertIn(f"[тема 7 · {key(7)}]", text)
        self.assertIn("…[все 7 других тем с сообщениями показаны]", text)
        with mock.patch.object(room_orientation, "tail_lines", side_effect=ValueError("fixture")):
            text = self.text(key(1))
        self.assertNotIn("Соседние темы", text, "ни одна соседняя реплика не прочиталась — заголовка нет")
        self.assertEqual(text.count("архив не прочитался (ValueError)"), 3, "не более трёх названных отказов")
        self.assertNotIn("последняя реплика", text)
        real = room_orientation.tail_lines

        def one_broken(path, count):
            if "__topic__6" in str(path):
                raise ValueError("fixture")
            return real(path, count)

        with mock.patch.object(room_orientation, "tail_lines", side_effect=one_broken):
            text = self.text(key(1), limit_topics=10)
        lines = text.split("\n")
        self.assertEqual(lines[-1], "— [Тема шесть] архив не прочитался (ValueError)")
        self.assertEqual(lines[-2], "…[все 6 других тем с сообщениями показаны]",
                         "непрочитанная тема не считается ни показанной, пусть их семь")
        self.assertEqual(len(names_in(text)), 6)
        self.assertNotIn("реплика темы 6", text)

    def test_four_languages_and_the_budget(self):
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                text = room_orientation.bundle(self.tree, key(1))
                self.assertTrue(text.startswith(frame_language.text(
                    'room.orientation.head', room=ROOM, topics=7, current="Тема один", count=101)))
                self.assertIn(frame_language.text('room.orientation.bounds', shown=5, total=6), text)
                self.assertIn(frame_language.text('room.orientation.root'), text)
                if language != "ru":
                    # Названия тем и реплики — данные комнаты (здесь русские); слова самого
                    # ориентира на этом языке кириллицы не несут.
                    words = [frame_language.text(key, **values) for key, values in (
                        ('room.orientation.head', dict(room="R", topics=7, current="C", count=1)),
                        ('room.orientation.head_no_count', dict(room="R", topics=7, current="C")),
                        ('room.orientation.other', {}), ('room.orientation.row', dict(
                            topic="T", address="K", when="01.01 00:00", who="W", text="X")),
                        ('room.orientation.me', {}), ('room.orientation.root', {}),
                        ('room.orientation.untitled', dict(id=7)), ('room.orientation.cut', {}),
                        ('room.orientation.bounds', dict(shown=5, total=6)),
                        ('room.orientation.all', dict(total=6)), ('room.orientation.none', {}),
                        ('room.orientation.unreadable', dict(topic="T", reason="E")))]
                    self.assertEqual(len(words), 12)
                    for word in words:
                        self.assertFalse(re.search("[А-Яа-яЁё]", word), (language, word))
                self.assertEqual(len(names_in(text)), 5, language)
                small = room_orientation.bundle(self.tree, key(1), budget=100)
                self.assertEqual(len(small.split("\n")), 4, "одна строка в бюджет, остальное названо")
                head = small.split("\n")[0]
                self.assertLessEqual(len(small) - len(head), 100 + len(frame_language.text(
                    'room.orientation.other')) + len(frame_language.text(
                    'room.orientation.bounds', shown=1, total=6)), "бюджет меряет строки соседей")
                none = room_orientation.bundle(self.tree, key(1), budget=1).split("\n")
                self.assertEqual(len(none), 3, "не влезает ни одной строки — ни одной и нет")
                self.assertIn(frame_language.text('room.orientation.bounds', shown=0, total=6), none[-1])

    def test_the_owner_can_switch_the_orientation_off(self):
        for value in ("off", "0", "false"):
            with mock.patch.dict(os.environ, {room_orientation.LEVER: value}):
                self.assertEqual(self.text(key(1)), "", value)
                self.assertEqual(self.text(PEER), "", value)
        with mock.patch.dict(os.environ, {room_orientation.LEVER: ""}):
            self.assertTrue(self.text(key(1)), "пустое значение — как невыставленное: ориентир работает")
        with mock.patch.dict(os.environ, {room_orientation.LEVER: "on"}):
            self.assertTrue(self.text(key(1)))

    def test_turn_in_a_topic_opens_with_the_place_and_a_private_chat_does_not(self):
        seen = {}
        agent = types.SimpleNamespace(voice_turn_envelope=lambda *a, **kw: seen.update(kw) or "envelope")
        dialogue = ([{"role": "user", "content": "x"}], "z")

        def turn(chat_id, ctx, tree):
            seen.clear()
            with mock.patch.object(runner, "_agent", agent), \
                    mock.patch.object(runner, "_dialogue", lambda *a, **k: dialogue), \
                    mock.patch.object(runner, "_orient", lambda chat_id: "ORIENT"), \
                    mock.patch.object(runner, "_tree", tree), \
                    frame_language.use("ru"):
                return runner._run_turn(chat_id, "convo", "Synthetic", ctx)

        group = types.SimpleNamespace(is_dm=False, owner=False)
        private = types.SimpleNamespace(is_dm=True, owner=True)
        self.assertEqual(turn(key(1), group, self.tree), "envelope")
        self.assertTrue(seen["orient"].startswith(f"Место: форум «{ROOM}»"), seen["orient"][:200])
        self.assertTrue(seen["orient"].endswith("ORIENT"))
        self.assertEqual(turn("177", private, self.tree), "envelope")
        self.assertEqual(seen["orient"], "ORIENT", "личка ориентира не получает")
        self.assertEqual(turn(PEER, group, self.tree), "envelope")
        self.assertTrue(seen["orient"].startswith(
            f"Место: форум «{ROOM}», известных тем: 7; эта тема — Общее (без темы)"), seen["orient"][:200])
        self.assertTrue(seen["orient"].endswith("ORIENT"))
        self.assertEqual(turn("-100700000002", group, self.tree), "envelope")
        self.assertEqual(seen["orient"], "ORIENT", "незнакомая группа — тоже")
        with mock.patch.dict(os.environ, {room_orientation.LEVER: "off"}):
            self.assertEqual(turn(key(1), group, self.tree), "envelope")
        self.assertEqual(seen["orient"], "ORIENT", "рычаг владельца снимает ориентир и в раннере")
        with mock.patch.object(room_orientation, "bundle", side_effect=RuntimeError("fixture")):
            self.assertEqual(turn(key(1), group, self.tree), "envelope", "сбой ориентира не рвёт ход")
        self.assertEqual(seen["orient"], "ORIENT")


if __name__ == "__main__":
    unittest.main(verbosity=2)
