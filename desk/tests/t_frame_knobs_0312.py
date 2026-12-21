# -*- coding: utf-8 -*-
"""Рычаги сборки контекста издания (03.12.2026, слово владельца: «отступить от религии
маленького контекста» — осознание себя на Hélène как у живого Праксис).

Проверяется на `boot.env_knobs` — ровно то, чем харнесс кормит ядро до его импорта:
  * тело карты памяти едет в каждом ходе (PRAXIS_FRAME_INDEX_BODY=on);
  * досье присутствующих едут целиком (PRAXIS_DOSSIER_FRAME_CHARS=0);
  * ленту комнаты порт не режет и не задирает: потолка в порту нет (ядро с 13.09 держит комнаты
    без потолка знаков), а PRAXIS_TAPE_CHARS — рычаг только чужой лички — порт не задаёт вовсе
    (адверсарное ревью 03.12: первая правка ставила его в 40 000 и раздувала чужие лички в семь
    раз, комнату не меняя);
  * своя библиотека и ориентир по комнате по умолчании включены и снимаются рычагами
    PRAXIS_SELF_LIBRARY / PRAXIS_ROOM_ORIENTATION, в том числе словом владельца в helene.json;
  * прежние решения издания на месте: стабильная голова, LAST_N=80, бюджет без обреза;
  * слово владельца в helene.json (`env`) сильнее порта: значение побеждает, null снимает рычаг.

Запуск:  python tests/t_frame_knobs_0312.py
"""
from __future__ import annotations

import os
import sys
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
import boot  # noqa: E402
import room_orientation  # noqa: E402
import self_map  # noqa: E402

CONFIG = {"agent": {"name": "Synthetic"}}
OFFS = ("PRAXIS_SELF_LIBRARY", "PRAXIS_ROOM_ORIENTATION")


class FrameKnobs(unittest.TestCase):
    def test_the_context_levers_of_the_edition(self):
        knobs = boot.env_knobs(CONFIG, None)
        self.assertEqual(knobs["PRAXIS_FRAME_INDEX_BODY"], "on")
        self.assertEqual(knobs["PRAXIS_DOSSIER_FRAME_CHARS"], "0")

    def test_the_room_tape_is_not_touched_and_a_strangers_private_chat_is_not_widened(self):
        knobs = boot.env_knobs(CONFIG, None)
        self.assertNotIn("PRAXIS_GROUP_TAPE_CHARS", knobs, "комната — потолок ядра: 0, без потолка знаков")
        self.assertNotIn("PRAXIS_TAPE_CHARS", knobs, "чужая личка — бюджет ядра (5 500), не в семь раз больше")

    def test_earlier_decisions_stay(self):
        knobs = boot.env_knobs(CONFIG, None)
        for name, value in (("PRAXIS_FRAME_HEAD_STABLE", "1"), ("PRAXIS_FRAME_HEAD_STABLE_RUNS", "1"),
                            ("PRAXIS_FRAME_SHADOW", "on"), ("PRAXIS_LAST_N", "80"),
                            ("PRAXIS_CONTEXT_BUDGET", "0"), ("PRAXIS_SLEEP_CYCLE", "on"),
                            ("PRAXIS_STATE_COUNTERS_SPLIT", "1"), ("PRAXIS_FRAME_TAIL_SPLIT", "1")):
            self.assertEqual(knobs[name], value, name)

    def test_the_library_and_the_orientation_are_on_by_default_and_off_by_lever(self):
        knobs = boot.env_knobs(CONFIG, None)
        for name in OFFS:
            self.assertNotIn(name, knobs, name + ": порт его не задаёт — модуль берёт своё «вкл»")
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in OFFS:
                os.environ.pop(name, None)
            boot.apply_env(knobs, where="тест")
            try:
                self.assertTrue(self_map.enabled(), "своя библиотека стоит в каждом ходе")
                self.assertTrue(room_orientation.enabled(), "ориентир по комнате работает")
                boot.apply_env({name: "off" for name in OFFS}, where="тест")
                self.assertFalse(self_map.enabled())
                self.assertFalse(room_orientation.enabled())
            finally:
                for name in tuple(os.environ):
                    if name in knobs or name in OFFS:
                        os.environ.pop(name, None)
        with mock.patch.dict(os.environ, {name: "off" for name in OFFS}):
            # Рычаг читается при каждом ходе, а не один раз на импорте: слово владельца в
            # helene.json доходит до модуля и после старта.
            self.assertFalse(self_map.enabled())
            self.assertFalse(room_orientation.enabled())

    def test_the_owner_word_in_the_config_wins_and_null_removes(self):
        knobs = boot.env_knobs({**CONFIG, "env": {
            "PRAXIS_DOSSIER_FRAME_CHARS": "6000", "PRAXIS_FRAME_INDEX_BODY": None,
            "PRAXIS_GROUP_TAPE_CHARS": "40000", "PRAXIS_TAPE_CHARS": "12000",
            "PRAXIS_SELF_LIBRARY": "off", "PRAXIS_ROOM_ORIENTATION": "off"}}, None)
        self.assertEqual(knobs["PRAXIS_DOSSIER_FRAME_CHARS"], "6000", "прежний потолок возвращается одной строкой")
        self.assertNotIn("PRAXIS_FRAME_INDEX_BODY", knobs, "null — не задавать: ядро берёт своё")
        self.assertEqual(knobs["PRAXIS_GROUP_TAPE_CHARS"], "40000", "комнате владелец может поставить потолок")
        self.assertEqual(knobs["PRAXIS_TAPE_CHARS"], "12000", "и чужой личке — свой")
        self.assertEqual(knobs["PRAXIS_SELF_LIBRARY"], "off")
        self.assertEqual(knobs["PRAXIS_ROOM_ORIENTATION"], "off")

    def test_a_broken_env_block_keeps_the_port_defaults(self):
        for broken in ([], "PRAXIS_FRAME_INDEX_BODY=off", 5, None):
            knobs = boot.env_knobs({**CONFIG, "env": broken}, None)
            self.assertEqual(knobs["PRAXIS_FRAME_INDEX_BODY"], "on", broken)
            self.assertEqual(knobs["PRAXIS_DOSSIER_FRAME_CHARS"], "0", broken)
            self.assertNotIn("PRAXIS_TAPE_CHARS", knobs, broken)


if __name__ == "__main__":
    unittest.main(verbosity=2)
