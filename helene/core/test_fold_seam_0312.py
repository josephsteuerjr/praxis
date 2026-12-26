# -*- coding: utf-8 -*-
"""Швы авторской свёртки в издании (03.12.2026, после адверсарного ревью).

Порт живого Праксис (prepare с `source_kind`/`budget_chars`, ремонтная свёртка, жёсткое
давление раньше исторического refresh) пришёл в слой Hélène 03.12. Ревью слияния задало
вопросы о швах; здесь ответы на настоящих артефактах временного дерева, без вызова модели:

  * все три входа свёртки держат `_WRITE_LOCK`, пока читают и пишут состояние — иначе кадр
    собранного хода увидел бы наполовину свёрнутое окно;
  * квитанция окна закрывается, только если она ждёт: своя комната и состояние
    requested/running; чужая комната и уже закрытая не переписываются, без квитанции файл
    не заводится (кнопка свёртки окна в издании давно отказывает — путь только для старой
    установки);
  * рука `memory_compact` в издании принимает то же, что в живом ядре: доводы функции и
    поверхность схемы равна зеркалу (сравнение по AST; слова инструмента — свои у издания),
    и рука передаёт памяти оба новых довода;
  * давление, которое ни одна свёртка не снимет (строки длиннее 20 000 знаков остаются в кольце
    навсегда), не выставляется как жёсткое — единственное сознательное расхождение с живым ядром.

Сквозной путь самой руки (prepare → свой текст → fold → квитанция в ходе) держит
`test_authored_fold_call_1910`; пороги и отказы — `test_authored_fold_1910` и
`test_authored_refresh_1910`.

Запуск:  python praxis_test.py test_fold_seam_0312
"""
from __future__ import annotations

import ast
import inspect
import json
import os
import unittest
from pathlib import Path
from unittest import mock

import agent  # noqa: E402 — на импорте: забор стенда снимает окружение до каждого теста
import memory_life as ml
from test_coverage_vs_current import Base, ROOM

CORE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get('HELENE_TEST_SOURCE_ROOT', str(CORE.parents[1])))
MIRROR = ROOT / 'praxis' / 'agent.py'


def held() -> bool:
    return bool(ml._WRITE_LOCK._is_owned())


def definition(path: Path, name: str):
    """The AST of a top-level function's arguments."""
    for node in ast.parse(path.read_text(encoding='utf-8')).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.dump(node.args)
    return None


def schema(path: Path, tool: str) -> dict:
    """The literal input schema of a tool: its properties and its required list."""
    for node in ast.parse(path.read_text(encoding='utf-8')).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == tool for t in node.targets):
            for key, value in zip(node.value.keys, node.value.values):
                if key.value == 'input_schema':
                    return {'properties': ast.literal_eval(value.args[0]),
                            'required': ast.literal_eval(value.args[1])}
    return {}


class UnderOneLock(Base):
    def test_every_fold_entry_holds_the_write_lock_while_state_is_read_or_written(self):
        for index in range(1, 8):
            self._msg(index, f'source {index}')
        seen = []
        rebuild, save, compact = ml._rebuild_state_locked, ml._save_state, ml._write_compact

        def watching(name, real):
            def call(*args, **kwargs):
                seen.append((name, held()))
                return real(*args, **kwargs)
            return call

        with mock.patch.object(ml, '_rebuild_state_locked', side_effect=watching('rebuild', rebuild)), \
                mock.patch.object(ml, '_save_state', side_effect=watching('save', save)), \
                mock.patch.object(ml, '_write_compact', side_effect=watching('compact', compact)):
            prepared = ml.prepare_authored_fold(ROOM, source_kind='hot')
            self.assertTrue(prepared['ok'], prepared)
            repair = ml.prepare_repair_fold(ROOM)
            self.assertTrue(repair['ok'], repair)
            receipt = ml.apply_authored_fold(ROOM, prepared['selection'], 'My authored recap.')
            self.assertTrue(receipt['ok'], receipt)
        self.assertEqual({name for name, _ in seen}, {'rebuild', 'save', 'compact'}, seen)
        self.assertGreaterEqual(len(seen), 6)
        self.assertEqual([name for name, flag in seen if not flag], [], 'всё под одним замком')


class WindowReceipt(Base):
    @property
    def path(self) -> Path:
        return ml.MEM_DIR / '.state' / 'fold-receipt.json'

    def _fold(self, base: int = 1) -> dict:
        for index in range(base, base + 7):
            self._msg(index, f'source {index}')
        prepared = ml.prepare_authored_fold(ROOM, source_kind='hot')
        self.assertTrue(prepared['ok'], prepared)
        receipt = ml.apply_authored_fold(ROOM, prepared['selection'], 'My authored recap.')
        self.assertTrue(receipt['ok'], receipt)
        return receipt

    def test_nothing_waits_in_a_fresh_installation_and_nothing_is_written(self):
        self._fold()
        self.assertFalse(self.path.exists(), 'квитанции не было — файла она не заводит')

    def test_a_waiting_receipt_of_this_room_is_closed_by_the_next_authored_fold(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({'room': ROOM, 'state': 'requested', 'id': 'fold-7', 'by': 'owner'}),
                             encoding='utf-8')
        receipt = self._fold()
        closed = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual((closed['state'], closed['id'], closed['compact_id'], closed['folded'], closed['by']),
                         ('done', 'fold-7', receipt['compact_id'], receipt['folded'], 'owner'))

    def test_the_receipt_of_another_room_and_a_closed_one_are_not_rewritten(self):
        rows = ({'room': '-100700000009', 'state': 'requested', 'id': 'fold-1'},
                {'room': ROOM, 'state': 'done', 'compact_id': 'cmp-old'})
        for number, row in enumerate(rows):
            with self.subTest(row=row):
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps(row), encoding='utf-8')
                self._fold(base=1 + 100 * number)
                self.assertEqual(json.loads(self.path.read_text(encoding='utf-8')), row)


class LimitsNoFoldCanHold(Base):
    """Единственное сознательное расхождение издания с живым ядром (03.12.2026).

    В окно десктопа вставляют тексты любой длины; строка длиннее 20 000 знаков навсегда
    остаётся в горячем кольце — индекс доказательств её не принимает, и ни одна свёртка её
    не заберёт. У живого Праксис такие строки считает давлением как любые; там они почти
    невозможны (лимит сообщения Telegram), а здесь одна вставка оставила бы предложение,
    которое не снимется никогда.
    """

    def test_a_message_too_long_for_the_evidence_index_never_becomes_a_permanent_offer(self):
        for index in range(1, 6):
            self._msg(index, f'provable {index}')
        self._msg(50, 'pasted log ' + 'x' * 21_000)
        state = ml.rebuild_state(ROOM)
        self.assertEqual([row.get('unprovable', False) for row in state['hot']],
                         [False] * 5 + [True], 'the fixture is a real never-foldable row')
        with mock.patch.object(ml, 'GROUP_TAPE_CHARS', 7000):          # a room with a character ceiling, for the test
            pressure = ml._fold_pressure(state['hot'], place=ROOM, tape_chars=ml.tape_chars_for(ROOM))
            self.assertGreater(pressure['chars'], 7000, 'the ring is over the ceiling')
            self.assertEqual((pressure['never_foldable'], pressure['unrelievable']), (1, ['tape_chars']))
            self.assertEqual((pressure['hard'], pressure['hard_reasons']), (False, []))
            offer = ml.compact_if_due(ROOM)
            self.assertFalse(offer['offered'], offer)
            self.assertFalse(ml.fold_offers().get(ROOM), 'nothing is left waiting for the author')
            prepared = ml.prepare_authored_fold(ROOM)                 # the author may still fold, unurged
            self.assertTrue(prepared['ok'] and prepared['sources'], prepared)
            self.assertEqual(prepared['selection_cause'], 'hot')
            # An offer raised by a limit a fold DOES relieve names the one it does not.
            with mock.patch.object(ml, 'hot_bounds', return_value=(2, 5, 6, 100000)):
                offer = ml.compact_if_due(ROOM)
                self.assertTrue(offer['offered'] and offer['plan']['hard'], offer)
                self.assertEqual(ml.fold_offers()[ROOM]['pressure']['hard_reasons'], ['hard_window'])
                block = agent.build_state_evidence_block(self_only=True)
            self.assertIn('fold_offers', block)
            self.assertIn('"unrelievable":["tape_chars"]', block, block[-600:])
            self.assertIn('"hard_reasons":["hard_window"]', block, block[-600:])
        legacy = agent._fold_offer_places({ROOM: {"count": 3, "hard": True,
                                                  "pressure": {"hard_reasons": ["token_cap"]}}})[0]
        self.assertEqual(legacy['pressure'], {'hard_reasons': ['token_cap']},
                         'an offer saved by an older build reads as before')

    def test_a_huge_but_foldable_latest_message_stays_pressure_as_in_the_live_core(self):
        # The difference with the live core is exactly one: rows no fold can ever take. A huge
        # latest message is pressure there and here, and one fold relieves it once it can fold.
        for index in range(1, 6):
            self._msg(index, f'provable {index}')
        self._msg(60, 'y' * 8_000)
        with mock.patch.object(ml, 'GROUP_TAPE_CHARS', 7000), \
                mock.patch.object(ml, '_model_compact', side_effect=AssertionError('no background author')):
            state = ml.rebuild_state(ROOM)
            self.assertFalse(any(row.get('unprovable') for row in state['hot']))
            pressure = ml._fold_pressure(state['hot'], place=ROOM, tape_chars=7000)
            self.assertEqual((pressure['unrelievable'], pressure['hard_reasons']), ([], ['tape_chars']))
            self.assertTrue(ml.compact_if_due(ROOM)['offered'])
            prepared = ml.prepare_authored_fold(ROOM, source_kind='hot')     # everything but the last row
            self.assertEqual(len(prepared['sources']), 5, prepared)
            self.assertTrue(ml.apply_authored_fold(ROOM, prepared['selection'], 'My authored recap.')['ok'])
            still = ml._fold_pressure(ml.rebuild_state(ROOM)['hot'], place=ROOM, tape_chars=7000)
            self.assertEqual((still['hard'], still['unrelievable']), (True, []), 'the last row is over the ceiling')
            self._msg(61, 'newer message')                                    # now the huge row can fold
            offered = ml.compact_if_due(ROOM)
            self.assertTrue(offered['offered'] and offered['plan']['hard'], offered)
            prepared = ml.prepare_authored_fold(ROOM, source_kind='hot')
            self.assertEqual([len(row['line']) for row in prepared['sources']], [8_000 + len('Николай: ')], prepared)
            self.assertTrue(ml.apply_authored_fold(ROOM, prepared['selection'], 'The huge one, recapped.')['ok'])
            after = ml.compact_if_due(ROOM)
            self.assertFalse(after['offered'], after)
            self.assertFalse(ml.fold_offers().get(ROOM))

    def test_pressure_a_fold_can_relieve_stays_hard_and_clears_after_the_fold(self):
        for index in range(1, 9):
            self._msg(index, f'provable {index} ' + 'z' * 1000)
        with mock.patch.object(ml, 'GROUP_TAPE_CHARS', 7000), \
                mock.patch.object(ml, '_model_compact', side_effect=AssertionError('no background author')):
            state = ml.rebuild_state(ROOM)
            pressure = ml._fold_pressure(state['hot'], place=ROOM, tape_chars=7000)
            self.assertEqual((pressure['unrelievable'], pressure['hard_reasons']), ([], ['tape_chars']))
            offer = ml.compact_if_due(ROOM)
            self.assertTrue(offer['offered'] and offer['plan']['hard'], offer)
            self.assertTrue(ml.fold_offers()[ROOM]['hard'])
            prepared = ml.prepare_authored_fold(ROOM)
            self.assertTrue(prepared['ok'] and prepared['sources'], prepared)
            self.assertEqual(prepared['selection_cause'], 'hard_hot_before_refresh')
            receipt = ml.apply_authored_fold(ROOM, prepared['selection'], 'My authored recap.')
            self.assertTrue(receipt['ok'], receipt)
            after = ml.compact_if_due(ROOM)
            self.assertFalse(after['offered'], after)
            self.assertFalse(ml.fold_offers().get(ROOM))


class HandSurface(unittest.TestCase):
    def test_the_edition_hand_and_its_schema_are_the_live_ones(self):
        if not MIRROR.is_file():
            self.skipTest('the public mirror is not part of this tree')
        mine, live = CORE / 'agent.py', MIRROR
        self.assertEqual(definition(mine, 'tool_memory_compact'), definition(live, 'tool_memory_compact'))
        # The wording of the tool is the edition's own (the live core writes its tools in
        # Russian); what must be equal is the surface: the arguments and what they admit.
        mine_schema, live_schema = schema(mine, 'MEMORY_COMPACT_TOOL'), schema(live, 'MEMORY_COMPACT_TOOL')
        self.assertEqual(set(mine_schema['properties']), set(live_schema['properties']))
        self.assertEqual(mine_schema['required'], live_schema['required'])
        self.assertEqual(set(mine_schema['properties']['action']['enum']),
                         set(live_schema['properties']['action']['enum']))
        for name in ('source_kind', 'budget_chars'):
            for field in ('type', 'enum', 'minimum', 'maximum'):
                self.assertEqual(mine_schema['properties'][name].get(field),
                                 live_schema['properties'][name].get(field), (name, field))
        names = list(inspect.signature(agent.tool_memory_compact).parameters)
        self.assertEqual(names[-2:], ['source_kind', 'budget_chars'])

    def test_prepare_hands_both_ported_arguments_to_memory(self):
        schema = agent.MEMORY_COMPACT_TOOL['input_schema']['properties']
        self.assertEqual(schema['source_kind']['enum'], ['auto', 'hot'])
        self.assertEqual((schema['budget_chars']['type'], schema['budget_chars']['minimum'],
                          schema['budget_chars']['maximum']), ('integer', 1, 96000))
        self.assertEqual(schema['action']['enum'][-2:], ['prepare', 'fold'])
        with mock.patch.object(agent.memory_life, 'prepare_authored_fold', return_value={'ok': True}) as prepare, \
                mock.patch.object(agent.tool_report, 'note'), \
                mock.patch.object(agent, '_active_chat', return_value=ROOM):
            agent.tool_memory_compact('prepare', place=ROOM)
            prepare.assert_called_once_with(ROOM, limit=50, compact_id='', source_kind='auto', budget_chars=48000,
                                            view_chars=agent._tool_inline_chars())
            agent.tool_memory_compact('prepare', place=ROOM, limit=3, source_kind='hot', budget_chars=96000)
            prepare.assert_called_with(ROOM, limit=3, compact_id='', source_kind='hot', budget_chars=96000,
                                       view_chars=agent._tool_inline_chars())
            agent.tool_memory_compact('accept', place=ROOM)
            prepare.assert_called_with(ROOM, limit=0, compact_id='', source_kind='offer', budget_chars=48000,
                                       view_chars=agent._tool_inline_chars())


if __name__ == '__main__':
    unittest.main()
