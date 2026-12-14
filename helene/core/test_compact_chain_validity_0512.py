"""05.12.2026 — валидность свёртки без упорядоченных листьев; для rolling-цепочки — линейно.

Блокер кандидата 7991a7f5 (задача d32e7c5c): `_filter_compact_graph` спрашивал полную
резолюцию каждой свёртки места, и на цепочке с одним событием на поколение это Σ i —
Θ(n²). На 2856 поколениях полный пробник не вернулся из подготовки refresh за 360 с
(диагностика координатора); на стенде исполнителя (Windows) — 1489 с, 32,66 млн
посещений узла, четыре раза под замком места по 285–322 с. После правки тот же пробник —
194 с, 31 426 посещений, дольше всех замок держится 7,3 с; из этих 194 с около 168 с —
запись и перечитывание 2856 файлов на Windows.

Что закреплено здесь:

1. ОПТИМИЗИРОВАННЫЙ И ПРЕЖНИЙ РЕЗОЛВЕР ОДИНАКОВЫ. Прежний — это `_resolve_compact` и
   `_resolve_compact_node`: их строки не менялись (`memory_provenance.py` отличается от
   кандидата 6640458a только добавлением — одна строка импорта и один блок после
   `compact_coverage`), они по-прежнему отвечают публичным `compact_evidence`/`compact_coverage`
   и остаются путём для узлов с несколькими детьми. Прежний фильтр воспроизведён здесь дословно
   (`previous_filter`).
2. Отдельно: цепочка с одним предшественником, ярусная свёртка с несколькими детьми,
   цикл, общий и сдвоенный лист, пропавший источник, правка/текущая ревизия Telegram,
   неверные event_count, границы времени и линия ревизии, кромки tier/depth.
3. Валидность не спрашивает полных листьев без нужды: на цепочке — ноль обходов и один
   визит на поколение, на ярусном узле — ровно один обход.
4. Основания переносятся и снимаются переносом вместе с ответом; протухшая ссылка на
   место в пути не используется.
5. Случайные графы: новый и прежний ответ совпадают в обоих режимах для каждого узла —
   пакетом (дети раньше родителей и в трёх перемешанных порядках) и по одному в
   случайном порядке, когда вниз приходится идти до первого доказанного узла.
6. Листья показных свёрток и «событие → кандидаты» в снимке refresh строятся по
   требованию и отвечают то же, что прежние, построенные все сразу.
7. Потоки (06.12.2026, после первого прогона центра на Linux): пакет, доказавший часть
   цепочки и встретивший чужие готовые ответы, не оставляет в индексе частичный путь;
   запись о валидности не видна раньше своего пути; опубликованный путь не заменяется
   более коротким. Оба окна строятся событиями, а не удачей планировщика.
8. (06.12.2026, rework по независимому ревью) Позиции целей у кандидатов замены считаются
   без листьев свёртки — тем же ответом, что полный список листьев, и без обхода: группа,
   цели которой унаследовала длинная показная цепочка, стоит поколение, а не поколение,
   взятое столько раз, сколько у него листьев. Листья запоминаются только для той свёртки,
   которую спросили.

Запуск:  python praxis_test.py test_compact_chain_validity_0512 -v
"""
from __future__ import annotations

import contextlib
import random
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import memory_life as ml
import memory_provenance as mp
from test_coverage_vs_current import Base, ROOM

CHAT = "-100777"
KIND = "validity"
PATH = "path"
FIELDS = ("valid", "automatic", "direct", "first_ts", "last_ts")


def E(k: int) -> str:
    return f"evt-20260926T{k // 3600:02d}{k // 60 % 60:02d}{k % 60:02d}000000Z-{k:08x}"


def C(k: int) -> str:
    return f"cmp-20260926T{k // 3600:02d}{k // 60 % 60:02d}{k % 60:02d}000000Z-{k:08x}"


def number(compact_id: str) -> int:
    return int(compact_id[-8:], 16)


def stamp(k: int) -> str:
    return f"2026-09-26T{k // 3600:02d}:{k // 60 % 60:02d}:{k % 60:02d}Z"


class Graph:
    """Synthetic evidence of one place: event rows and compact headers, no files.

    A header is written HONESTLY from its sources (leaf count, time bounds), so a test
    that then damages exactly one thing knows which rule answers."""

    def __init__(self, chat: str = CHAT) -> None:
        self.chat = chat
        self.events: dict[str, dict] = {}
        self.compacts: dict[str, dict] = {}
        self.current: set[str] = set()
        self.places: dict[str, str] = {}
        self.leaves: dict[str, list[str]] = {}

    def event(self, k: int, *, chat: str | None = None, current: bool = True,
              kind: str = "conversation_message", source: str = "self", **extra) -> str:
        event_id = E(k)
        row = {"schema": "praxis.life.event.v1", "id": event_id, "chat_id": chat or self.chat,
               "kind": kind, "source": source, "ts": stamp(k), "direction": "in"}
        row.update(extra)
        self.events[event_id] = row
        self.current.discard(event_id)
        if current:
            self.current.add(event_id)
        return event_id

    def telegram(self, k: int, message: int, *, revision: str = "", current: bool = True) -> str:
        """A Telegram message revision: `message`, `message:edit:1` or `message:delete`."""
        source_id = f"{message}:{revision}" if revision else str(message)
        return self.event(k, source="telegram", source_id=source_id,
                          dedupe_key=f"telegram:{self.chat}:{source_id}:in", current=current)

    def record(self, k: int, events, children, *, tier: int, depth: int) -> str:
        """Write or rewrite compact k from the sources it names right now."""
        leaves = [leaf for child in children for leaf in self.leaves.get(str(child), [])]
        leaves += [str(event_id) for event_id in events]
        self.leaves[C(k)] = leaves
        rows = [self.events[event_id] for event_id in leaves if event_id in self.events]
        self.compacts[C(k)] = {
            "chat_id": self.chat, "source_event_ids": [str(event_id) for event_id in events],
            "source_compact_ids": [str(child) for child in children], "tier": tier, "depth": depth,
            "event_count": len(leaves), "first_ts": min((r["ts"] for r in rows), default=""),
            "last_ts": max((r["ts"] for r in rows), default=""), "legacy": False, "degraded": False,
        }
        return C(k)

    def leaf(self, k: int, events) -> str:
        return self.record(k, events, [], tier=1, depth=1)

    def roll(self, k: int, child: str, events) -> str:
        below = self.compacts[child]
        return self.record(k, events, [child], tier=below["tier"], depth=below["depth"] + 1)

    def join(self, k: int, children) -> str:
        below = [self.compacts[child] for child in children if child in self.compacts]
        return self.record(k, [], children, tier=max(x["tier"] for x in below) + 1,
                           depth=max(x["depth"] for x in below) + 1)

    def chain(self, length: int, *, per_node: int = 1, first_event: int = 1) -> list[str]:
        """An events-only compact, then `length - 1` generations of one predecessor each."""
        number_ = first_event
        made = [self.leaf(1, [self.event(number_ + offset) for offset in range(per_node)])]
        number_ += per_node
        for n in range(2, length + 1):
            made.append(self.roll(n, made[-1], [self.event(number_ + offset)
                                                for offset in range(per_node)]))
            number_ += per_node
        return made

    def parsed(self) -> dict[str, tuple[dict, str]]:
        return {cid: (meta, "recap") for cid, meta in self.compacts.items()}

    def index(self) -> dict:
        """A fresh index every time: a memo of a previous check must not leak into the next."""
        return {"events": dict(self.events), "compacts": dict(self.compacts),
                "current_event_ids": frozenset(self.current), "places": dict(self.places)}


def full_walk(compact_id: str, graph: Graph, require_current: bool) -> dict:
    """The previous resolver, verbatim: the full walk over an index without any memo."""
    return mp._memoized_resolution(compact_id, graph.index(), require_current=require_current)


def previous_filter(parsed: dict, evidence: dict, *, presentable: bool) -> dict:
    """`memory_life._filter_compact_graph` as it was in candidate 6640458a, verbatim."""
    strict_compacts = evidence.get("compacts") or {}
    resolve = (mp.compact_evidence if presentable
               else mp.compact_coverage)
    parsed = {
        compact_id: item
        for compact_id, item in parsed.items()
        if strict_compacts.get(compact_id) == item[0]
        and resolve(compact_id, evidence).get("valid") is True
    }
    events = evidence.get("events") or {}
    current_event_ids = set(evidence.get("current_event_ids") or ())
    resolved: dict[str, bool] = {}
    for compact_id in sorted(parsed, key=lambda cid: parsed[cid][0]["depth"]):
        meta = parsed[compact_id][0]
        ok = True
        if meta["source_event_ids"]:
            for event_id in meta["source_event_ids"]:
                row = events.get(event_id)
                if (not isinstance(row, dict)
                        or row.get("schema") != "praxis.life.event.v1"
                        or row.get("id") != event_id
                        or (presentable and event_id not in current_event_ids)
                        or not mp.same_conversation(row.get("chat_id"), meta["chat_id"],
                                                    evidence.get("places"))
                        or row.get("kind") != "conversation_message"):
                    ok = False
                    break
        resolved[compact_id] = ok and all(resolved.get(child_id, False)
                                          for child_id in meta["source_compact_ids"])
    return {compact_id: item for compact_id, item in parsed.items() if resolved[compact_id]}


@contextlib.contextmanager
def counted():
    """Visits of the node generator and the full walks of the previous resolver."""
    numbers = {"visits": 0, "walks": []}
    node, walk = mp._resolve_compact_node, mp._resolve_compact

    def visit(*args, **kwargs):
        numbers["visits"] += 1
        return node(*args, **kwargs)

    def full(compact_id, evidence, stack, *, require_current=True):
        numbers["walks"].append(str(compact_id))
        return walk(compact_id, evidence, stack, require_current=require_current)

    with mock.patch.object(mp, "_resolve_compact_node", visit), \
            mock.patch.object(mp, "_resolve_compact", full):
        yield numbers


def shaped(answer: dict) -> tuple:
    return tuple(answer.get(name) for name in FIELDS)


def carried_into(target: dict, source: dict) -> None:
    """The real carry of `claim_evidence_index` between two synthetic indexes."""
    mp._carry_resolutions(source, target)


def paths_of(index: dict) -> list:
    return [value for key, value in (index.get(mp._RESOLUTION_MEMO_KEY) or {}).items()
            if isinstance(key, tuple) and key[0] == PATH and isinstance(value, mp._PathProof)]


def grow(graph: Graph, index: dict, parent: str, k: int) -> str:
    """One more rolling generation, written into the graph and into the live index in place."""
    event_id = graph.event(k)
    compact_id = graph.roll(k, parent, [event_id])
    index["compacts"][compact_id] = graph.compacts[compact_id]
    index["events"][event_id] = graph.events[event_id]
    index["current_event_ids"] = frozenset(graph.current)
    return compact_id


def assert_paths_consistent(case: unittest.TestCase, index: dict) -> None:
    """What the index must keep whatever the threads did.

    A proven node's record names that very node inside a published path of its own mode
    (never a path that is missing), and every published path is well formed: one answer
    and one growing count per node, as many leaves as the top node counts."""
    memo = index.get(mp._RESOLUTION_MEMO_KEY) or {}
    for key, record in memo.items():
        if not (isinstance(key, tuple) and key[0] == KIND and isinstance(record, dict)):
            continue
        if not record.get("valid") or "_path" not in record:
            continue
        proof = memo.get(record["_path"])
        case.assertIsInstance(proof, mp._PathProof,
                              f"{key[1]}: its validity refers to a path that is not published")
        case.assertEqual(record["_path"][2], key[2], f"{key[1]}: a path of another mode")
        at = record["_at"]
        case.assertTrue(0 <= at < len(proof.nodes) and proof.nodes[at] == key[1],
                        f"{key[1]}: its place in the path names another node")
        case.assertTrue(proof.results[at]["valid"], key[1])
    for key, proof in memo.items():
        if not isinstance(proof, mp._PathProof):
            continue
        case.assertEqual((len(proof.nodes), len(proof.results), len(proof.counts)),
                         (len(proof.nodes),) * 3, str(key))
        case.assertEqual(len(set(proof.nodes)), len(proof.nodes), str(key))
        case.assertEqual(list(proof.counts), sorted(proof.counts), str(key))
        case.assertEqual(proof.counts[-1], len(proof.leaves), str(key))


def exclusion_of_batches() -> object:
    """The lock that lets one proving batch run at a time, if the code has one."""
    return getattr(mp, "_VALIDITY_LOCK", None)


def assert_agrees(case: unittest.TestCase, graph: Graph, *, label: str = "") -> None:
    """Every node in both modes: batch, one by one in random order, and both graph filters."""
    for mode in (True, False):
        parsed = graph.parsed()
        proved = mp.compact_validity_batch(parsed, graph.index(), require_current=mode)
        alone, order = graph.index(), list(parsed)
        random.Random(len(order) * 7 + mode).shuffle(order)
        for compact_id in parsed:
            old = full_walk(compact_id, graph, mode)
            new = proved[compact_id]
            case.assertEqual(new["valid"], old["valid"],
                             f"{label} {compact_id} mode={mode}: optimized against previous")
            if old["valid"]:
                case.assertEqual(shaped(new), shaped(old), f"{label} {compact_id} mode={mode}")
            again = mp.compact_validity(compact_id, alone, require_current=mode)
            case.assertEqual(again["valid"], old["valid"],
                             f"{label} {compact_id} mode={mode}: one by one")
        new = ml._filter_compact_graph(parsed, graph.index(), presentable=mode)
        old = previous_filter(parsed, graph.index(), presentable=mode)
        case.assertEqual(list(new), list(old), f"{label} filter mode={mode}: same order")
        case.assertTrue(all(new[key] is old[key] for key in old), f"{label} filter mode={mode}")
        # The same batch with parents asked before children: the proof then has to walk
        # down to the first proven node and climb back. Same answers, whatever the order.
        for shuffle in range(3):
            labels = list(range(len(parsed)))
            random.Random(shuffle * 31 + mode).shuffle(labels)
            relabelled = {cid: (dict(meta, depth=labels[index]), "")
                          for index, (cid, (meta, _recap)) in enumerate(parsed.items())}
            again = mp.compact_validity_batch(relabelled, graph.index(), require_current=mode)
            case.assertEqual({cid: answer["valid"] for cid, answer in again.items()},
                             {cid: proved[cid]["valid"] for cid in parsed},
                             f"{label} mode={mode}: batch order {shuffle}")


def random_graph(seed: int) -> Graph:
    """A small forest of leaves, rolling generations, tier folds and second parents,
    with one damaged header in about every fourth compact."""
    rng = random.Random(seed)
    graph = Graph()
    tips: list[str] = []
    next_event, next_compact = [100], [0]

    def events(count: int) -> list[str]:
        made = [graph.event(next_event[0] + offset) for offset in range(count)]
        next_event[0] += count
        return made

    def fresh() -> int:
        next_compact[0] += 1
        return next_compact[0]

    def damage(meta: dict) -> None:
        choice = rng.randrange(12)
        own = meta["source_event_ids"]
        if choice == 0:
            meta["event_count"] += rng.choice((-1, 1))
        elif choice == 1:
            meta["first_ts"] = stamp(rng.randint(1, 99))
        elif choice == 2:
            meta["last_ts"] = stamp(rng.randint(1, 99))
        elif choice == 3 and own:
            meta["source_event_ids"] = own + [rng.choice(sorted(graph.events))]
        elif choice == 4 and own:
            meta["source_event_ids"] = own[:-1] + [E(99_999)]
        elif choice == 5 and own:
            graph.current.discard(own[0])
        elif choice == 6:
            meta["tier"] += rng.choice((-1, 1))
        elif choice == 7:
            meta["depth"] += rng.choice((-1, 1))
        elif choice == 8:
            meta["legacy"] = True
        elif choice == 9:
            meta["source_compact_ids"] = [C(99_999)]
        elif choice == 10:
            meta["chat_id"] = "-100999"
        elif choice == 11 and rng.random() < 0.5:
            meta["source_compact_ids"] = [C(next_compact[0] + 1)]   # its successor: a cycle?

    for _ in range(rng.randint(4, 36)):
        roll = rng.random()
        if not tips or roll < 0.25:
            made = graph.leaf(fresh(), events(rng.randint(1, 3)))
        elif roll < 0.62:
            child = tips[-1] if rng.random() < 0.7 else rng.choice(sorted(graph.compacts))
            made = graph.roll(fresh(), child, events(rng.randint(0, 2)))
        elif roll < 0.80 and len(tips) >= 2:
            children = rng.sample(tips, rng.randint(2, min(3, len(tips))))
            made = graph.join(fresh(), children)
            for child in children:
                tips.remove(child)
        else:
            made = graph.roll(fresh(), rng.choice(sorted(graph.compacts)), events(rng.randint(1, 3)))
        tips.append(made)
        if rng.random() < 0.25:
            damage(graph.compacts[made])
    return graph


class SameAnswerAsTheFullWalk(unittest.TestCase):
    """Every node, both modes: the optimized answer is the previous answer."""

    def test_single_predecessor_chain_matches_the_full_walk(self):
        graph = Graph()
        chain = graph.chain(64, per_node=2)
        assert_agrees(self, graph, label="single-predecessor chain")
        for mode in (True, False):
            index = graph.index()
            proved = mp.compact_validity_batch(graph.parsed(), index, require_current=mode)
            self.assertTrue(all(proved[cid]["valid"] for cid in chain))
            # One path holds every generation: a leaf is stored once, not once per ancestor.
            proofs = paths_of(index)
            self.assertEqual(len(proofs), 1)
            self.assertEqual(tuple(proofs[0].nodes), tuple(chain))
            self.assertEqual(len(proofs[0].leaves), 128)
            self.assertEqual(tuple(proofs[0].counts), tuple(2 * n for n in range(1, 65)))

    def test_branching_tier_node_takes_the_full_walk_and_agrees(self):
        graph = Graph()
        first = graph.leaf(1, [graph.event(1), graph.event(2)])
        second = graph.leaf(2, [graph.event(3)])
        tier = graph.join(3, [first, second])
        graph.roll(4, tier, [graph.event(4)])
        again = graph.roll(5, C(4), [graph.event(5), graph.event(6)])
        assert_agrees(self, graph, label="tier over two leaves, then rolling")
        with counted() as numbers:
            for mode in (True, False):
                proved = mp.compact_validity_batch(graph.parsed(), graph.index(),
                                                   require_current=mode)
        self.assertEqual(numbers["walks"], [tier, tier],
                         "only the node with several children is walked in full")
        self.assertTrue(all(answer["valid"] for answer in proved.values()))
        self.assertEqual(len(mp.compact_evidence(again, graph.index())["leaves"]), 6)

    def test_cycle_is_invalid_for_every_node_on_and_above_it(self):
        graph = Graph()
        base = graph.leaf(1, [graph.event(1)])
        first = graph.roll(2, base, [graph.event(2)])
        # A header may name a successor: the proof has to close the loop, not run around it.
        graph.compacts[first]["source_compact_ids"] = [C(3)]
        graph.record(3, [graph.event(3)], [first], tier=1, depth=3)
        above = graph.roll(4, C(3), [graph.event(4)])
        assert_agrees(self, graph, label="two-node cycle")
        for mode in (True, False):
            proved = mp.compact_validity_batch(graph.parsed(), graph.index(), require_current=mode)
            self.assertTrue(proved[base]["valid"], "the compact below the cycle keeps its own proof")
            for compact_id in (first, C(3), above):
                self.assertFalse(proved[compact_id]["valid"], f"{compact_id} mode={mode}")
            self.assertFalse(full_walk(above, graph, mode)["valid"])

    def test_shared_and_duplicate_leaves_are_refused_like_the_full_walk(self):
        graph = Graph()
        shared = graph.event(1)
        left = graph.leaf(1, [shared, graph.event(2)])
        right = graph.leaf(2, [shared, graph.event(3)])
        tier = graph.join(3, [left, right])            # the children share a leaf
        rolled = graph.roll(4, tier, [graph.event(4)])
        assert_agrees(self, graph, label="tier over children sharing a leaf")
        for mode in (True, False):
            proved = mp.compact_validity_batch(graph.parsed(), graph.index(), require_current=mode)
            self.assertTrue(proved[left]["valid"] and proved[right]["valid"])
            self.assertFalse(proved[tier]["valid"] or proved[rolled]["valid"], f"mode={mode}")

        other = Graph()
        base = other.leaf(1, [other.event(1)])
        twin = other.roll(2, base, [other.event(2)])
        # A generation naming an event that already lies under its own predecessor.
        repeated = other.roll(3, twin, [E(1)])
        above = other.roll(4, repeated, [other.event(3)])
        assert_agrees(self, other, label="duplicate leaf inside a rolling chain")
        for mode in (True, False):
            proved = mp.compact_validity_batch(other.parsed(), other.index(), require_current=mode)
            self.assertTrue(proved[base]["valid"] and proved[twin]["valid"])
            self.assertFalse(proved[repeated]["valid"], f"mode={mode}: the repeated leaf")
            self.assertFalse(proved[above]["valid"], f"mode={mode}: and everything above it")

    def test_missing_source_is_refused_and_the_refusal_has_grounds(self):
        graph = Graph()
        chain = graph.chain(12)
        hidden = graph.compacts[chain[6]]["source_event_ids"][0]
        del graph.events[hidden]
        graph.current.discard(hidden)
        above = graph.roll(40, chain[-1], [graph.event(40)])
        assert_agrees(self, graph, label="one source event missing")
        index = graph.index()
        for mode in (True, False):
            proved = mp.compact_validity_batch(graph.parsed(), index, require_current=mode)
            self.assertTrue(all(proved[cid]["valid"] for cid in chain[:6]))
            self.assertFalse(any(proved[cid]["valid"] for cid in (*chain[6:], above)))
            # The refusal is stored with what it rests on: the absent event is among the grounds.
            self.assertIn(hidden, index[mp._RESOLUTION_DEPS_KEY][(KIND, chain[-1], mode)][0])

    def test_telegram_revision_follows_the_two_modes(self):
        graph = Graph()
        original = graph.telegram(1, 500)
        edited = graph.telegram(2, 500, revision="edit:1")
        deleted_from = graph.telegram(4, 501)
        graph.telegram(3, 501, revision="delete")
        graph.current.discard(original)
        graph.current.discard(deleted_from)
        stale = graph.leaf(1, [original, deleted_from, graph.telegram(5, 502)])
        rolled = graph.roll(2, stale, [edited, graph.telegram(6, 503)])
        assert_agrees(self, graph, label="edited and deleted Telegram messages")
        covered = mp.compact_coverage(rolled, graph.index())
        self.assertTrue(covered["valid"])
        self.assertEqual(sorted(covered["superseded"]), sorted([original, deleted_from]))
        self.assertFalse(mp.compact_evidence(rolled, graph.index())["valid"])

    def test_wrong_event_count_time_bounds_and_lineage_are_refused(self):
        """One damaged header in the middle of a chain: it and everything above it."""
        def damaged(fix):
            graph = Graph()
            chain = graph.chain(9, first_event=101)      # stamps 00:01:41 … 00:01:49
            broken, rewrite = fix(graph, chain)          # where it stops being valid, what to rewrite
            for cid in chain[rewrite:]:                  # every header but the damaged one stays honest
                meta = graph.compacts[cid]
                graph.record(number(cid), meta["source_event_ids"], meta["source_compact_ids"],
                             tier=meta["tier"], depth=meta["depth"])
            return graph, chain, broken

        def count(graph, chain):
            graph.compacts[chain[4]]["event_count"] += 1
            return 4, 5

        def bounds(name):
            def fix(graph, chain):
                graph.compacts[chain[4]][name] = stamp(900)
                return 4, 5
            return fix

        def lineage(graph, chain):
            # Generation 5 folds two revisions of ONE message; count and bounds stay honest.
            old = graph.telegram(3, 700)
            graph.telegram(4, 700, revision="edit:1")
            graph.current.discard(old)
            graph.compacts[chain[4]]["source_event_ids"] = [old, E(4)]
            return 4, 4

        def not_current(graph, chain):
            graph.current.discard(graph.compacts[chain[3]]["source_event_ids"][0])
            return 3, 3

        def schema(graph, chain):
            graph.events[graph.compacts[chain[2]]["source_event_ids"][0]]["schema"] = "other.v1"
            return 2, 2

        for name, fix in (("event_count", count),
                          ("first_ts", bounds("first_ts")), ("last_ts", bounds("last_ts")),
                          ("lineage", lineage), ("not_current", not_current), ("schema", schema)):
            with self.subTest(defect=name):
                graph, chain, broken = damaged(fix)
                assert_agrees(self, graph, label=name)
                for mode in (True, False):
                    proved = mp.compact_validity_batch(graph.parsed(), graph.index(),
                                                       require_current=mode)
                    self.assertTrue(all(proved[cid]["valid"] for cid in chain[:broken]),
                                    f"{name} mode={mode}: below the damage")
                    self.assertFalse(any(proved[cid]["valid"] for cid in chain[broken:]),
                                     f"{name} mode={mode}: from the damage upward")

    def test_edge_rules_are_kept(self):
        def depth(graph, chain):
            graph.compacts[chain[3]]["depth"] += 1

        def tier(graph, chain):
            graph.compacts[chain[3]]["tier"] = 2

        def legacy(graph, chain):
            graph.compacts[chain[2]]["legacy"] = True

        def other_conversation(graph, chain):
            graph.compacts[chain[2]]["chat_id"] = "-100999"
            graph.events[graph.compacts[chain[2]]["source_event_ids"][0]]["chat_id"] = "-100999"

        def events_only_depth(graph, chain):
            graph.compacts[chain[0]]["depth"] = 2

        def unknown_child(graph, chain):
            graph.compacts[chain[4]]["source_compact_ids"] = [C(99)]

        def untyped(graph, chain):
            graph.compacts[chain[3]]["tier"] = "1"

        for name, fix in (("depth", depth), ("tier", tier), ("legacy_child", legacy),
                          ("other_conversation", other_conversation),
                          ("events_only_not_depth_one", events_only_depth),
                          ("unknown_child", unknown_child), ("untyped_tier", untyped)):
            with self.subTest(edge=name):
                graph = Graph()
                fix(graph, graph.chain(6))
                assert_agrees(self, graph, label=name)

    def test_random_graphs_agree_node_by_node(self):
        for seed in range(48):
            with self.subTest(seed=seed):
                assert_agrees(self, random_graph(seed), label=f"seed {seed}")


class ValidityAsksForNoLeafProof(unittest.TestCase):
    """The graph filters need validity only: nothing orders leaves unless asked."""

    def test_a_chain_costs_one_visit_per_generation_and_no_full_walk(self):
        graph = Graph()
        graph.chain(1500)
        parsed = graph.parsed()
        with counted() as numbers:
            for mode in (True, False):
                index = graph.index()
                proved = mp.compact_validity_batch(parsed, index, require_current=mode)
        self.assertTrue(all(answer["valid"] for answer in proved.values()))
        self.assertEqual(numbers["walks"], [],
                         "validity of a chain asked for a full ordered leaf proof")
        # Every generation once per mode. The previous filter visits 2 251 500 per mode here.
        self.assertEqual(numbers["visits"], 3000)
        # Grounds of a batch are ONE pair of sets shared by its records, and one path
        # holds the chain: nothing grows with the number of ancestors.
        deps = index[mp._RESOLUTION_DEPS_KEY]
        self.assertLessEqual(len({id(pair) for pair in deps.values()}), 2)
        self.assertEqual(len(paths_of(index)), 1)
        self.assertEqual([key for key in index[mp._RESOLUTION_MEMO_KEY] if len(key) == 2], [])

    def test_a_batch_extending_a_proven_path_shares_its_widened_grounds(self):
        """06.12, ревью (пункт 3). Пакет доказывает длинную цепочку поверх уже доказанного
        начала — так бывает на каждом первом снимке места с длинной цепочкой. Прежде каждая
        запись получала собственное объединение «спрошенное ∪ основания пути», а оно шириной
        во всю цепочку: n записей × n членов на пакет."""
        graph = Graph()
        chain = graph.chain(300)
        parsed, index = graph.parsed(), graph.index()
        beginning = {cid: parsed[cid] for cid in chain[:20]}
        for mode in (True, False):
            proved = mp.compact_validity_batch(beginning, index, require_current=mode)
            self.assertTrue(all(answer["valid"] for answer in proved.values()))
        self.assertTrue(all(answer["valid"]
                            for answer in mp.compact_validity_batch(parsed, index).values()))
        deps, memo = index[mp._RESOLUTION_DEPS_KEY], index[mp._RESOLUTION_MEMO_KEY]
        path_key = [key for key in memo if key[0] == PATH and key[2] is True][0]
        grown = [(KIND, cid, True) for cid in chain[20:]]
        # The 280 new records and the path they extended hold ONE pair of grounds.
        self.assertEqual(len({id(deps[key]) for key in (*grown, path_key)}), 1)
        self.assertEqual(sorted(len(deps[key][0]) for key in (*grown, path_key)), [300] * 281)
        # The beginning keeps the pair it was proven with; the whole index holds few pairs.
        self.assertLessEqual(len({id(pair) for pair in deps.values()}), 8)
        # Widening only adds: a record still falls when anything it rested on changes.
        answer = mp.compact_validity(chain[-1], index, require_current=True)
        self.assertTrue(answer["valid"])
        graph.current.discard(graph.compacts[chain[250]]["source_event_ids"][0])
        later = graph.index()
        carried_into(later, index)
        self.assertTrue(mp.compact_validity(chain[240], later, require_current=True)["valid"],
                        "a generation below the changed source keeps its proof")
        self.assertFalse(mp.compact_validity(chain[-1], later, require_current=True)["valid"],
                         "the changed source still reaches the tip")

    def test_the_graph_filter_visits_each_generation_once(self):
        """Through the product's own filter, with nothing mocked: one visit per generation
        and per mode. The filter of candidate 6640458a needs 120 x 121 / 2 = 7260 per mode."""
        graph = Graph()
        graph.chain(120)
        parsed = graph.parsed()
        with counted() as numbers:
            graphs = [ml._filter_compact_graph(parsed, graph.index(), presentable=mode)
                      for mode in (True, False)]
        self.assertEqual([list(graph_) for graph_ in graphs], [list(parsed), list(parsed)])
        self.assertLessEqual(numbers["visits"], 2 * len(parsed), numbers["visits"])
        self.assertLessEqual(len(numbers["walks"]), 0, numbers["walks"])

    def test_graph_filters_on_a_chain_never_enter_the_full_resolvers(self):
        graph = Graph()
        graph.chain(120)
        parsed = graph.parsed()
        with counted() as numbers, \
                mock.patch.object(mp, "compact_evidence",
                                  side_effect=AssertionError("the strict reader was entered")), \
                mock.patch.object(mp, "compact_coverage",
                                  side_effect=AssertionError("the coverage reader was entered")):
            graphs = [ml._filter_compact_graph(parsed, graph.index(), presentable=mode)
                      for mode in (True, False)]
        self.assertEqual((numbers["walks"], numbers["visits"]), ([], 240))
        self.assertEqual([list(graph_) for graph_ in graphs], [list(parsed), list(parsed)])

    def test_one_call_on_a_cold_index_walks_the_chain_once(self):
        graph = Graph()
        chain = graph.chain(300)
        index = graph.index()
        with counted() as numbers:
            answer = mp.compact_validity(chain[-1], index, require_current=True)
        self.assertTrue(answer["valid"])
        self.assertEqual((numbers["walks"], numbers["visits"]), ([], 300))
        self.assertEqual(len(paths_of(index)[0].nodes), 300)

    def test_public_full_proofs_are_untouched_by_a_validity_batch(self):
        graph = Graph()
        chain = graph.chain(24)
        index = graph.index()
        mp.compact_validity_batch(graph.parsed(), index, require_current=True)
        strict = mp.compact_evidence(chain[-1], index)
        self.assertEqual(strict["leaves"], [E(k) for k in range(24, 0, -1)])
        self.assertEqual(strict["superseded"], [])
        self.assertIs(index[mp._RESOLUTION_MEMO_KEY][(chain[-1], True)], strict)
        self.assertIs(mp.compact_validity(chain[-1], index, require_current=True), strict)
        # The batch writes under keys of its own; a full reader never meets a record without leaves.
        for key, answer in index[mp._RESOLUTION_MEMO_KEY].items():
            if len(key) == 2:
                self.assertIn("leaves", answer)
            else:
                self.assertIn(key[0], (KIND, PATH))
                if isinstance(answer, dict):
                    self.assertNotIn("leaves", answer)
                else:
                    self.assertEqual(tuple(answer.nodes), tuple(chain))

    def test_a_new_generation_extends_the_carried_path_by_one_node(self):
        graph = Graph()
        chain = graph.chain(40)
        first = graph.index()
        parsed = graph.parsed()
        for mode in (True, False):
            mp.compact_validity_batch(parsed, first, require_current=mode)
        graph.roll(60, chain[-1], [graph.event(500)])
        second = graph.index()
        carried_into(second, first)             # what an unrelated append leaves in place
        with counted() as numbers:
            for mode in (True, False):
                proved = mp.compact_validity_batch(graph.parsed(), second, require_current=mode)
        self.assertEqual((numbers["walks"], numbers["visits"]), ([], 2),
                         "the new generation only, once per mode")
        self.assertTrue(all(answer["valid"] for answer in proved.values()))
        self.assertEqual(sorted(len(proof.nodes) for proof in paths_of(second)), [41, 41])
        self.assertTrue(all(len(proof.leaves) == 41 for proof in paths_of(second)))

    def test_a_second_parent_starts_its_own_path_and_leaves_the_first_alone(self):
        graph = Graph()
        chain = graph.chain(30)
        first = graph.index()
        mp.compact_validity_batch(graph.parsed(), first, require_current=True)
        original = paths_of(first)[0]
        graph.roll(50, chain[9], [graph.event(301)])      # a second parent above a middle node
        second = graph.index()
        carried_into(second, first)
        self.assertTrue(mp.compact_validity(C(50), second, require_current=True)["valid"])
        proofs = paths_of(second)
        self.assertEqual(sorted(len(proof.nodes) for proof in proofs), [11, 30])
        self.assertIs([proof for proof in proofs if len(proof.nodes) == 30][0], original)
        started = [proof for proof in proofs if len(proof.nodes) == 11][0]
        self.assertEqual(started.nodes, tuple(chain[:10]) + (C(50),))
        self.assertEqual(started.counts, tuple(range(1, 12)))
        # Rolling on from the tip still extends the first path; a third parent of the
        # middle node gets a path of its own again.
        graph.roll(51, chain[-1], [graph.event(302)])
        third = graph.index()
        carried_into(third, second)
        with counted() as numbers:
            self.assertTrue(mp.compact_validity(C(51), third, require_current=True)["valid"])
            graph.roll(52, chain[9], [graph.event(303)])
            fourth = graph.index()
            carried_into(fourth, third)
            self.assertTrue(mp.compact_validity(C(52), fourth, require_current=True)["valid"])
        self.assertEqual(numbers["visits"], 2)
        self.assertEqual(sorted(len(proof.nodes) for proof in paths_of(fourth)), [11, 11, 31])
        assert_agrees(self, graph, label="two parents above a middle node")

    def test_a_record_whose_path_was_dropped_falls_back_to_the_full_walk(self):
        graph = Graph()
        chain = graph.chain(20)
        first = graph.index()
        mp.compact_validity_batch(graph.parsed(), first, require_current=True)
        graph.roll(60, chain[-1], [graph.event(300)])
        second = graph.index()
        carried_into(second, first)                 # an unrelated append: everything travels
        self.assertTrue(mp.compact_validity(C(60), second, require_current=True)["valid"])
        # The new generation's own event vanishes. Its record and the extended path go
        # with it; the twenty older records stay, and the tip is answered by the full walk.
        del graph.events[E(300)]
        graph.current.discard(E(300))
        third = graph.index()
        carried_into(third, second)
        memo = third[mp._RESOLUTION_MEMO_KEY]
        self.assertNotIn((KIND, C(60), True), memo)
        self.assertEqual(paths_of(third), [])
        self.assertIn((KIND, chain[-1], True), memo)
        with counted() as numbers:
            answer = mp.compact_validity(C(60), third, require_current=True)
        self.assertFalse(answer["valid"])
        self.assertEqual(numbers["walks"], [C(60)])
        assert_agrees(self, graph, label="tip whose own event vanished")

    def test_a_place_that_no_longer_names_its_node_is_not_trusted(self):
        graph = Graph()
        chain = graph.chain(12)
        first_index = graph.index()
        mp.compact_validity_batch(graph.parsed(), first_index, require_current=True)
        tip = chain[-1]
        first = graph.roll(50, tip, [graph.event(300)])
        graph.roll(51, tip, [graph.event(301), graph.event(303)])
        index = graph.index()
        carried_into(index, first_index)
        self.assertTrue(mp.compact_validity(first, index, require_current=True)["valid"])
        # Two threads prove two parents of one tip at once; the one written last replaced
        # the stored path under the same key. The place `first` points at now holds a
        # different compact, and nothing may be built on it as if it were still `first`.
        parent = graph.roll(52, first, [graph.event(302)])
        later = graph.index()
        carried_into(later, index)
        memo = later[mp._RESOLUTION_MEMO_KEY]
        stored = [key for key in memo if isinstance(key, tuple) and key[0] == PATH][0]
        proof = memo[stored]
        other = full_walk(C(51), graph, True)
        memo[stored] = mp._PathProof(proof.nodes[:-1] + (C(51),), proof.results[:-1] + (other,),
                                     proof.counts, proof.leaves)
        with counted() as numbers:
            answer = mp.compact_validity(parent, later, require_current=True)
        self.assertEqual(numbers["walks"], [C(52)], "the stale place is not built upon")
        self.assertEqual(shaped(answer), shaped(full_walk(C(52), graph, True)))
        assert_agrees(self, graph, label="a parent of a node whose place was replaced")

    def test_an_unknown_compact_is_a_refusal_with_its_own_grounds(self):
        graph = Graph()
        graph.chain(5)
        index = graph.index()
        unknown = C(999)
        self.assertFalse(mp.compact_validity(unknown, index)["valid"])
        self.assertFalse(mp.compact_evidence(unknown, graph.index())["valid"])
        self.assertIn(unknown, index[mp._RESOLUTION_DEPS_KEY][(KIND, unknown, True)][1])
        graph.leaf(999, [graph.event(77)])
        later = graph.index()
        carried_into(later, index)                  # the compact appeared: the refusal goes
        self.assertNotIn((KIND, unknown, True), later.get(mp._RESOLUTION_MEMO_KEY) or {})
        self.assertTrue(mp.compact_validity(unknown, later)["valid"])

    def test_two_threads_proving_one_cold_chain_agree(self):
        graph = Graph()
        graph.chain(300)
        index, parsed = graph.index(), graph.parsed()

        def prove(_):
            proved = mp.compact_validity_batch(parsed, index, require_current=True)
            return all(answer["valid"] for answer in proved.values())

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(prove, range(8))), [True] * 8)
        # Threads that started before the first one was written may each leave a path
        # of its own; every path is linear and all of them travel and drop together.
        proofs = paths_of(index)
        self.assertTrue(1 <= len(proofs) <= 8, len(proofs))
        self.assertTrue(all(len(proof.nodes) == 300 for proof in proofs))
        self.assertTrue(all(answer["valid"] for proof in proofs for answer in proof.results))
        assert_paths_consistent(self, index)
        if exclusion_of_batches() is not None:
            self.assertEqual(len(proofs), 1, "batches go one at a time: one path proves the chain")

    # ---- 06.12.2026: the inter-thread windows the centre's Linux run caught ---------------
    # The tests below build the windows with events, not with luck, so they are red on the
    # code that had them and stay green whatever the scheduler does.

    def test_a_batch_held_midway_leaves_no_partial_path_when_another_finishes_first(self):
        """Batch B has proven 120 nodes on a path of its own and is held there; batch A
        proves the whole chain; B is released. That is the red test of the centre: B's own
        partial path stayed `extended` and was published next to A's complete one."""
        graph = Graph()
        graph.chain(300)
        index, parsed = graph.index(), graph.parsed()
        who = threading.local()
        held, release = threading.Event(), threading.Event()
        visits = {"A": 0, "B": 0}
        failures: list = []
        node = mp._resolve_compact_node

        def counting(*args, **kwargs):
            kind = getattr(who, "kind", "")
            if kind:
                visits[kind] += 1
                if kind == "B" and visits["B"] == 120:
                    held.set()
                    if not release.wait(30):
                        failures.append(AssertionError("the held batch was never released"))
            return node(*args, **kwargs)

        def worker(kind):
            who.kind = kind
            try:
                mp.compact_validity_batch(parsed, index, require_current=True)
            except Exception as error:                # reported by the test, not lost in the thread
                failures.append(error)
                release.set()

        with mock.patch.object(mp, "_resolve_compact_node", counting):
            later = threading.Thread(target=worker, args=("B",))
            later.start()
            self.assertTrue(held.wait(30), "batch B never reached its hold")
            earlier = threading.Thread(target=worker, args=("A",))
            earlier.start()
            lock = exclusion_of_batches()
            if lock is not None and not lock.acquire(blocking=False):
                release.set()               # one batch at a time: A can only run after B
            else:
                if lock is not None:
                    lock.release()
                earlier.join(60)            # the code that had the window: A commits while B is held
                self.assertFalse(earlier.is_alive())
                release.set()
            later.join(60)
            earlier.join(60)
        self.assertFalse(later.is_alive() or earlier.is_alive())
        self.assertEqual(failures, [], "a batch thread failed or was never released")
        proofs = paths_of(index)
        self.assertEqual([len(proof.nodes) for proof in proofs], [300],
                         "one complete path, whatever the order of the two commits was")
        assert_paths_consistent(self, index)
        if exclusion_of_batches() is not None:
            self.assertEqual(visits["A"], 0, "the second batch finds every answer already there")

    def test_a_validity_record_is_never_visible_before_its_path(self):
        """A reader that arrives while another batch is writing its answers sees either
        nothing or everything. The writer is held right after its first write into the memo;
        a new generation proven in that moment must cost one visit, not a full walk."""
        graph = Graph()
        graph.chain(300)
        index, parsed = graph.index(), graph.parsed()
        written, release = threading.Event(), threading.Event()
        who = threading.local()
        visits = []
        node = mp._resolve_compact_node

        failures: list = []

        class Observed(dict):
            writes = 0

            def update(self, *args, **kwargs):
                super().update(*args, **kwargs)
                self.writes += 1
                if self.writes == 1:
                    written.set()
                    if not release.wait(30):
                        failures.append(AssertionError("the writer was never released"))

        index[mp._RESOLUTION_MEMO_KEY] = Observed()

        def counting(*args, **kwargs):
            if getattr(who, "kind", "") == "reader":
                visits.append(args[0])
            return node(*args, **kwargs)

        def writer():
            who.kind = "writer"
            try:
                mp.compact_validity_batch(parsed, index, require_current=True)
            except Exception as error:                # reported by the test, not lost in the thread
                failures.append(error)
                release.set()

        with mock.patch.object(mp, "_resolve_compact_node", counting):
            thread = threading.Thread(target=writer)
            thread.start()
            self.assertTrue(written.wait(30), "the writer never wrote")
            who.kind = "reader"
            lock = exclusion_of_batches()
            if lock is not None and not lock.acquire(blocking=False):
                release.set()               # the writer is inside its one write: nothing is torn
                thread.join(60)
            else:
                if lock is not None:
                    lock.release()
                # The code that had the window: the records are in the memo, their path is not.
            answer = mp.compact_validity(grow(graph, index, C(300), 900), index,
                                         require_current=True)
            release.set()
            thread.join(60)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [], "the writer thread failed or was never released")
        self.assertTrue(answer["valid"])
        self.assertEqual(len(visits), 1,
                         "a record was visible before its path: the new generation fell back to a full walk")
        self.assertEqual([len(proof.nodes) for proof in paths_of(index)], [301],
                         "the new generation extends the published path")
        assert_paths_consistent(self, index)

    def test_an_interleaved_batch_does_not_publish_the_path_it_left_behind(self):
        """The same window without threads and without the exclusion: batch B is driven by
        hand, proves 120 nodes, a whole batch of another thread lands, B goes on and commits.
        The path B left behind for the published one is not published; nothing in the index
        points to it."""
        graph = Graph()
        graph.chain(300)
        index, parsed = graph.index(), graph.parsed()
        order = sorted(parsed, key=lambda cid: parsed[cid][0]["depth"])
        late = mp._ValidityBatch(index, True)
        for compact_id in order[:120]:
            self.assertTrue(late.prove(compact_id)["valid"])
        early = mp.compact_validity_batch(parsed, index, require_current=True)
        self.assertTrue(all(answer["valid"] for answer in early.values()))
        for compact_id in order[120:]:
            self.assertTrue(late.prove(compact_id)["valid"])
        late.commit()
        self.assertEqual([len(proof.nodes) for proof in paths_of(index)], [300],
                         "the partial path was published next to the complete one")
        assert_paths_consistent(self, index)

    def test_a_published_path_is_never_replaced_by_an_older_shorter_one(self):
        """Two batches hold the same published path. The one that adds two generations
        commits first; the one that adds one commits last and must not shrink the path."""
        graph = Graph()
        chain = graph.chain(300)
        index, parsed = graph.index(), graph.parsed()
        mp.compact_validity_batch(parsed, index, require_current=True)
        key = [key for key, proof in index[mp._RESOLUTION_MEMO_KEY].items()
               if isinstance(proof, mp._PathProof)]
        self.assertEqual(len(key), 1)
        first = grow(graph, index, chain[-1], 900)
        second = grow(graph, index, first, 901)
        short = mp._ValidityBatch(index, True)
        self.assertTrue(short.prove(first)["valid"])
        long_ = mp._ValidityBatch(index, True)
        for compact_id in (first, second):
            self.assertTrue(long_.prove(compact_id)["valid"])
        long_.commit()
        self.assertEqual(len(index[mp._RESOLUTION_MEMO_KEY][key[0]].nodes), 302)
        short.commit()
        self.assertEqual(len(index[mp._RESOLUTION_MEMO_KEY][key[0]].nodes), 302,
                         "a published path was replaced by an older, shorter one")
        assert_paths_consistent(self, index)

    def test_batch_order_does_not_change_the_answers(self):
        graph = random_graph(7)
        honest = {}
        for mode in (True, False):
            proved = mp.compact_validity_batch(graph.parsed(), graph.index(), require_current=mode)
            honest[mode] = {cid: answer["valid"] for cid, answer in proved.items()}
        self.assertTrue(any(honest[True].values()) and not all(honest[True].values()))
        for seed in range(8):
            order = list(range(len(graph.compacts)))
            random.Random(seed).shuffle(order)
            relabelled = {cid: (dict(meta, depth=order[index]), "")
                          for index, (cid, meta) in enumerate(graph.compacts.items())}
            for mode in (True, False):
                proved = mp.compact_validity_batch(relabelled, graph.index(), require_current=mode)
                self.assertEqual({cid: answer["valid"] for cid, answer in proved.items()},
                                 honest[mode], f"seed {seed} mode={mode}")


def real_chain(case, depth: int):
    """A rolling chain of `depth` generations on the real life journal, two hot rows left."""
    rows = [case._msg(i, f"synthetic {i}") for i in range(1, depth + 3)]
    chain = [case._compact(rows[:1], summary="first recap")]
    for n, row in enumerate(rows[1:depth], 2):
        chain.append(ml._write_compact(
            ROOM, {"summary": f"recap {n}"}, tier=1, depth=n,
            source_events=[row["id"]], source_compacts=[chain[-1]["id"]],
            event_count=n, continued=False, first_ts=rows[0]["ts"], last_ts=row["ts"]))
    return rows, chain


class RecordsTravelWithTheirGrounds(Base):
    """The index is rebuilt on every append: a record travels while its grounds are untouched."""

    def test_rebuild_of_a_real_chain_visits_each_generation_once(self):
        """Nothing mocked and no new name: the place rebuild of candidate 6640458a needs
        60 x 61 / 2 = 1830 visits per mode on this chain, both times under the place lock."""
        _rows, chain = real_chain(self, 60)
        ids = [meta["id"] for meta in chain]
        with counted() as numbers:
            state = ml.rebuild_state(ROOM)
        self.assertEqual([meta["id"] for meta in state["frontier"]], ids[-1:])
        self.assertLessEqual(numbers["visits"], 2 * len(ids), numbers["visits"])
        self.assertEqual(numbers["walks"], [])

    def _graphs(self, evidence):
        parsed, _legacy = ml._parse_place_compacts(ROOM)
        with counted() as numbers:
            graphs = [ml._filter_compact_graph(parsed, evidence, presentable=mode)
                      for mode in (True, False)]
        return parsed, graphs, numbers

    def test_an_unrelated_append_carries_every_record_and_costs_no_visit(self):
        _rows, chain = real_chain(self, 24)
        ids = [meta["id"] for meta in chain]
        before = self._evidence()
        parsed, graphs, numbers = self._graphs(before)
        self.assertEqual([list(graph_) for graph_ in graphs], [ids, ids])
        memo = before[mp._RESOLUTION_MEMO_KEY]
        self.assertEqual(sorted(key[0] for key in memo).count(KIND), 48)
        self.assertEqual(sorted(key[0] for key in memo).count(PATH), 2)
        self.assertEqual([key for key in memo if len(key) == 2], [],
                         "the graph filters left no full proof behind")
        self._msg(900, "unrelated message")
        after = self._evidence()
        self.assertIsNot(after, before)
        carried = after[mp._RESOLUTION_MEMO_KEY]
        for key, value in memo.items():
            self.assertIs(carried.get(key), value, key)
        parsed, graphs, numbers = self._graphs(after)
        self.assertEqual((numbers["visits"], numbers["walks"]), (0, []))
        self.assertEqual([list(graph_) for graph_ in graphs], [ids, ids])

    def test_an_edit_recomputes_the_place_once_and_changes_only_the_show(self):
        _rows, chain = real_chain(self, 24)
        ids = [meta["id"] for meta in chain]
        before = self._evidence()
        self._graphs(before)
        memo = before[mp._RESOLUTION_MEMO_KEY]
        self.assertEqual([key for key in memo if (KIND, ids[0], True) == key], [(KIND, ids[0], True)])
        # Grounds of one batch are shared by all its records: an edit of message 6, which
        # every batch asked about, drops both batches of the place, and the rebuild inside
        # the edit proves them again — once, in one visit per generation at most.
        with counted() as numbers:
            self._edit(6, "revised sixth")
        self.assertEqual(numbers["walks"], [])
        self.assertLessEqual(numbers["visits"], 2 * len(ids))
        after = self._evidence()
        recomputed = after[mp._RESOLUTION_MEMO_KEY]
        for generation, cid in enumerate(ids, 1):
            show, covered = (recomputed[(KIND, cid, True)], recomputed[(KIND, cid, False)])
            self.assertEqual(shaped(covered), shaped(memo[(KIND, cid, False)]),
                             f"{cid}: an edit does not undo a fold")
            self.assertTrue(covered["valid"], cid)
            self.assertEqual(show["valid"], generation < 6, cid)
            if show["valid"]:
                self.assertEqual(shaped(show), shaped(memo[(KIND, cid, True)]), cid)
        paths = {key[2]: value for key, value in recomputed.items() if key[0] == PATH}
        self.assertEqual(tuple(paths[False].nodes), tuple(ids))
        self.assertTrue(all(answer["valid"] for answer in paths[False].results))
        # The show stops at the first refusal; above it every generation is a refusal of its own.
        self.assertEqual(tuple(paths[True].nodes), tuple(ids[:6]))
        self.assertTrue(all(answer["valid"] for answer in paths[True].results[:5]))
        self.assertEqual([key[0] for key in recomputed if key[0] == PATH], [PATH, PATH])
        refused = recomputed[(KIND, ids[-1], True)]
        self.assertFalse(refused["valid"])
        self.assertTrue(all(recomputed[(KIND, cid, True)] is refused for cid in ids[6:]))

    def test_a_missing_source_coming_back_recomputes(self):
        rows, chain = real_chain(self, 10)
        ids = [meta["id"] for meta in chain]
        self._graphs(self._evidence())
        hidden = rows[6]["id"]                     # under generations 7 … 10
        day = ml.EVENTS_DIR / "1970-01-01.jsonl"
        lines = day.read_text(encoding="utf-8").splitlines(keepends=True)
        kept = [line for line in lines if hidden not in line]
        self.assertEqual(len(kept), len(lines) - 1)
        day.write_text("".join(kept), encoding="utf-8")
        broken = self._evidence()
        parsed, graphs, numbers = self._graphs(broken)
        self.assertEqual([list(graph_) for graph_ in graphs], [ids[:6], ids[:6]])
        self.assertGreater(numbers["visits"], 0)
        with day.open("a", encoding="utf-8") as stream:
            stream.write([line for line in lines if hidden in line][0])
        healed = self._evidence()
        # The refusal rested on the absent event; its return takes the refusal away.
        healed_memo = healed.get(mp._RESOLUTION_MEMO_KEY) or {}
        self.assertNotIn((KIND, ids[6], True), healed_memo)
        self.assertNotIn((KIND, ids[9], False), healed_memo)
        parsed, graphs, numbers = self._graphs(healed)
        self.assertEqual([list(graph_) for graph_ in graphs], [ids, ids])
        self.assertGreater(numbers["visits"], 0)


class TelegramEditOfAnOldMessage(Base):
    def test_coverage_keeps_the_fold_the_show_drops_it_and_both_match_the_previous_filter(self):
        rows, chain = real_chain(self, 40)
        ids = [meta["id"] for meta in chain]
        revised = self._edit(6, "edited sixth")
        evidence = self._evidence()
        parsed, _legacy = ml._parse_place_compacts(ROOM)
        shown = ml._filter_compact_graph(parsed, evidence, presentable=True)
        covered = ml._filter_compact_graph(parsed, evidence, presentable=False)
        self.assertEqual(list(previous_filter(parsed, evidence, presentable=True)), list(shown))
        self.assertEqual(list(previous_filter(parsed, evidence, presentable=False)), list(covered))
        self.assertEqual(list(shown), ids[:5], "показ строго к текущей ревизии")
        self.assertEqual(list(covered), ids, "правка не отменяет того, что событие свёрнуто")
        for cid in ids[5:]:                        # the previous full resolver, node by node
            self.assertFalse(mp.compact_evidence(cid, evidence)["valid"], cid)
            proof = mp.compact_coverage(cid, evidence)
            self.assertTrue(proof["valid"], cid)
            self.assertEqual(proof["superseded"], [rows[5]["id"]])
        state = ml.rebuild_state(ROOM)
        self.assertEqual([m["id"] for m in state["frontier"]], [ids[4]])
        self.assertEqual([r["id"] for r in state["hot"]],       # the ring keeps tape order
                         [rows[40]["id"], rows[41]["id"], revised["id"]])
        self.assertNotIn(rows[5]["id"], [r["id"] for r in state["hot"]],
                         "старая ревизия остаётся свёрнутой")


class RefreshLeafIndexOnDemand(Base):
    """Leaves of the presentable compacts and «event → candidates» are built when asked."""

    def _eager(self, presentable):
        """The two indexes as `_refresh_snapshot` built them in candidate 6640458a."""
        leaves, candidates = {}, {}
        for compact_id in presentable:
            rows = ml._refresh_graph_leaves(compact_id, presentable, leaves)
            for event_id in set(rows):
                candidates.setdefault(event_id, set()).add(compact_id)
        return leaves, candidates

    def _assert_same_as_eager(self, snapshot):
        presentable = snapshot["presentable"]
        leaves, candidates = self._eager(presentable)
        lazy_leaves = snapshot["presentable_leaves"]
        lazy_candidates = snapshot["candidate_by_event"]
        events = (*snapshot["events"], "evt-20260926T000001000000Z-00000000")
        for compact_id in (*presentable, "cmp-20260926T000001000000Z-00000000"):
            self.assertEqual(lazy_leaves.get(compact_id), leaves.get(compact_id), compact_id)
        for event_id in events:
            self.assertEqual(lazy_candidates.get(event_id, ()), candidates.get(event_id, set()))
        for stamp in ("", "20260101T000000000Z", "99999999T999999999Z"):
            before = ml._RefreshCandidatesBefore(lazy_candidates, stamp)
            for event_id in events:
                self.assertEqual(
                    before.get(event_id, ()),
                    {cid for cid in candidates.get(event_id, ())
                     if cid.split("-", 2)[1] <= stamp},
                    f"stamp {stamp!r}")

    def test_a_place_without_debt_builds_no_leaf_index(self):
        _rows, _chain = real_chain(self, 30)
        snapshot = ml._refresh_snapshot(ROOM)
        self.assertEqual((len(snapshot["presentable"]), snapshot["unresolved_groups"]), (30, []))
        self.assertEqual((snapshot["presentable_leaves"]._memo, snapshot["candidate_by_event"]._memo),
                         ({}, {}), "без просроченной группы листья никому не нужны")
        self._assert_same_as_eager(snapshot)
        self.assertEqual(len(snapshot["presentable_leaves"]._memo), 30)   # asked by the check above

    def test_a_place_with_a_receipt_answers_what_the_eager_index_did(self):
        originals = [self._msg(i, f"original {i}") for i in range(1, 4)]
        stale = self._compact(originals)
        self._edit(1, "revised first", ts=100)
        self._edit(3, "revised last", ts=101)
        self._msg(4, "hot tail", ts=102)
        selected = ml.prepare_authored_fold(ROOM, compact_id=stale["id"], limit=2)
        partial = ml.apply_authored_fold(ROOM, selected["selection"], "Partial refresh.")
        self.assertTrue(partial["ok"], partial)
        hot = ml.prepare_authored_fold(ROOM, source_kind="hot", limit=1)
        rolled = ml.apply_authored_fold(ROOM, hot["selection"], "Full rolling recap.")
        self.assertTrue(rolled["ok"], rolled)
        snapshot = ml._refresh_snapshot(ROOM)
        group = snapshot["groups"][snapshot["artifact_group"][stale["id"]]]
        self.assertEqual(group["receipt"]["replacement_compact_ids"], [partial["compact_id"]])
        self.assertEqual(group["receipt"]["remaining_count"], 1)      # the receipt's own view
        self.assertEqual(group["remaining_count"], 0)                 # the rolling recap closed it
        # 06.12: позиции кандидатов считаются без листьев — снимок никого не спрашивает о них;
        # проверка ниже спросит всех, чтобы сверить ответ с прежним, собранным заранее.
        self.assertEqual(len(snapshot["presentable_leaves"]._memo), 0, "the snapshot asked for no leaves")
        self._assert_same_as_eager(snapshot)

    def test_debt_of_a_stale_chain_still_names_the_superseded_revision(self):
        rows, chain = real_chain(self, 20)
        ids = [meta["id"] for meta in chain]
        self._edit(3, "revised third")
        debt = ml.refresh_debt(ROOM)
        self.assertEqual((debt["needs_refresh"], debt["presentable"]), (18, 2))
        sample = {row["compact_id"]: row for row in debt["sample"]}
        self.assertEqual(len(sample), 18)
        newest = sample[ids[-1]]
        self.assertEqual((newest["reason"], newest["superseded_event_ids"], newest["superseded_total"]),
                         ("superseded_source_revision", [rows[2]["id"]], 1))
        self.assertEqual(sample[ids[2]]["superseded_event_ids"], [rows[2]["id"]])
        self.assertNotIn(ids[1], sample, "generations below the edited message stay presentable")

    def test_a_stale_chain_with_a_presentable_successor_picks_the_same_replacements(self):
        _rows, chain = real_chain(self, 16)
        self._edit(1, "revised root")
        snapshot = ml._refresh_snapshot(ROOM)
        group = snapshot["groups"][snapshot["artifact_group"][chain[-1]["id"]]]
        self.assertEqual(group["target_error"], "")
        chosen, covered = ml._refresh_choose_replacements(group, snapshot)
        self.assertEqual((chosen, covered), ([], set()))
        selected = ml.prepare_authored_fold(ROOM, compact_id=chain[-1]["id"], limit=3)
        first = ml.apply_authored_fold(ROOM, selected["selection"], "First three, refreshed.")
        self.assertTrue(first["ok"], first)
        snapshot = ml._refresh_snapshot(ROOM)
        group = snapshot["groups"][snapshot["artifact_group"][chain[-1]["id"]]]
        leaves, candidates = self._eager(snapshot["presentable"])
        eager = dict(snapshot, presentable_leaves=leaves, candidate_by_event=candidates)
        for view in (snapshot, eager):
            chosen, covered = ml._refresh_choose_replacements(group, view)
            self.assertEqual((chosen, covered), ([first["compact_id"]], {0, 1, 2}))
        self.assertEqual(group["replacement_compact_ids"], [first["compact_id"]])
        self.assertEqual(group["remaining_count"], 13)


class PositionsOfReplacementCandidates(Base):
    """06.12.2026, ревью (пункт 3): просроченная группа, цели которой унаследовала длинная
    показная цепочка. Каждый кандидат замены спрашивал свои ЛИСТЬЯ — все, по числу
    унаследованных событий, — и на цепочке из n поколений это снова n²/2 (2856 — 4,1 млн
    ссылок на каждый снимок места). Позиции целей считаются теперь без листьев
    (`_refresh_target_positions`); здесь закреплено, что ответ тот же и что обхода нет."""

    def chain_on(self, generations):
        """Three folded messages, the first edited, a two-source refresh R, then k rolling
        generations on top of R — the scenario of the centre's residual measurement."""
        rows = [self._msg(i, f"original {i}") for i in range(1, 4)]
        stale = self._compact(rows)
        self._edit(1, "revised first", ts=100.0)
        selected = ml.prepare_authored_fold(ROOM, compact_id=stale["id"], limit=2)
        first = ml.apply_authored_fold(ROOM, selected["selection"], "First two, refreshed.")
        self.assertTrue(first["ok"], first)
        meta = ml.read_artifact_meta(ml.BASE / first["path"])
        low, high = str(min(meta["first_ts"], meta["last_ts"])), str(max(meta["first_ts"], meta["last_ts"]))
        predecessor, count = first["compact_id"], meta["event_count"]
        for n in range(1, generations + 1):
            row = self._msg(10_000 + n, f"later {n}", ts=200.0 + n)
            count += 1
            predecessor = ml._write_compact(
                ROOM, {"summary": f"rolling {n}"}, tier=1, depth=1 + n,
                source_events=[row["id"]], source_compacts=[predecessor],
                event_count=count, continued=False,
                first_ts=min(low, str(row["ts"])), last_ts=max(high, str(row["ts"])))["id"]
        return rows, stale, first, predecessor

    def group_of(self, stale):
        snapshot = ml._refresh_snapshot(ROOM)
        return snapshot, snapshot["groups"][snapshot["artifact_group"][stale["id"]]]

    def eager_view(self, snapshot):
        """The snapshot as the code before 05.12 built it: every leaf, every candidate, up front."""
        leaves, candidates = {}, {}
        for compact_id in snapshot["presentable"]:
            ml._refresh_graph_leaves(compact_id, snapshot["presentable"], leaves)
            for event_id in set(leaves[compact_id]):
                candidates.setdefault(event_id, set()).add(compact_id)
        return dict(snapshot, presentable_leaves=leaves, candidate_by_event=candidates)

    def assert_same_positions(self, snapshot, group):
        """Every compact of the place answers what the whole list of its leaves answers."""
        target_pos = {event_id: index for index, event_id in enumerate(group["target_ids"])}
        for compact_id in (*snapshot["presentable"], *snapshot["stale"]):
            leaves = ml._refresh_graph_leaves(compact_id, snapshot["coverage"], {})
            whole = [target_pos[event_id] for event_id in leaves if event_id in target_pos]
            whole = (set(whole) if whole == sorted(whole) and len(whole) == len(set(whole)) and whole
                     else None)
            if compact_id in snapshot["stale"]:
                whole = None                         # a stale compact is no replacement candidate
            self.assertEqual(
                ml._refresh_candidate_positions(compact_id, target_pos, snapshot["presentable_leaves"]),
                whole, compact_id)

    def test_positions_of_every_candidate_of_a_long_chain_cost_no_leaf_walk(self):
        _rows, stale, first, _tip = self.chain_on(200)
        asked = {"leaves": 0}
        original = ml._PresentableLeaves.get

        def counting(self, compact_id, default=None):
            found = original(self, compact_id, default)
            asked["leaves"] += len(found) if found else 0
            return found

        with mock.patch.object(ml._PresentableLeaves, "get", counting):
            snapshot, group = self.group_of(stale)
        self.assertEqual((group["remaining_count"], group["replacement_compact_ids"]),
                         (1, [first["compact_id"]]))
        self.assertLessEqual(asked["leaves"], 4 * len(snapshot["presentable"]),
                             f"leaves of a long chain were walked: {asked['leaves']}")

    def test_two_hundred_generation_refresh_measures_full_publication(self):
        _rows, stale, _first, _tip = self.chain_on(200)
        started = time.perf_counter()
        selected = ml.prepare_authored_fold(ROOM, compact_id=stale["id"], limit=2)
        self.assertTrue(selected["ok"], selected)
        out = ml.apply_authored_fold(ROOM, selected["selection"], "Refresh publication timing.")
        elapsed = time.perf_counter() - started
        print(f"FULL_PUBLICATION_200_SECONDS={elapsed:.3f}")
        self.assertTrue(out["ok"], out)
        self.assertLess(elapsed, 60.0, f"full publication stalled for {elapsed:.3f}s")

    def test_positions_answer_what_the_whole_leaves_answer(self):
        """Including a candidate whose targets come out of history order: it is no candidate."""
        rows = [self._msg(1, "c"), self._msg(2, "a"), self._msg(3, "b")]
        stale = self._compact(rows)                         # leaves c, a, b
        sibling = self._compact([rows[2]])                  # leaves b
        late = ml._write_compact(
            ROOM, {"summary": "an older message folded later"}, tier=1, depth=2,
            source_events=[rows[1]["id"]], source_compacts=[sibling["id"]], event_count=2,
            continued=False, first_ts=str(rows[1]["ts"]), last_ts=str(rows[2]["ts"]))
        self._edit(1, "revised c", ts=100.0)
        snapshot, group = self.group_of(stale)
        self.assertEqual([r["source_id"] for r in group["target_rows"]], ["1:edit:1", "2", "3"])
        self.assertEqual(sorted(snapshot["presentable"]), sorted([sibling["id"], late["id"]]))
        self.assert_same_positions(snapshot, group)
        for view in (snapshot, self.eager_view(snapshot)):
            self.assertEqual(ml._refresh_choose_replacements(group, view), ([sibling["id"]], {2}))

    def test_a_long_chain_picks_the_replacements_the_eager_index_picked(self):
        _rows, stale, first, _tip = self.chain_on(40)
        snapshot, group = self.group_of(stale)
        self.assert_same_positions(snapshot, group)
        eager = self.eager_view(snapshot)
        self.assertEqual((group["covered_positions"], group["remaining_count"]), ({0, 1}, 1))
        self.assertEqual(ml._refresh_choose_replacements(group, snapshot),
                         ml._refresh_choose_replacements(group, eager))
        receipt = snapshot["events"][group["receipt"]["receipt_event_id"]]
        lazy = ml._refresh_validate_receipt(receipt, dict(group, receipt={}), snapshot)
        former = ml._refresh_validate_receipt(receipt, dict(group, receipt={}), eager)
        self.assertEqual((lazy is not None, former), (True, lazy))
        self.assertEqual(lazy["replacement_compact_ids"], [first["compact_id"]])

    def test_leaves_are_remembered_for_the_compact_asked_not_for_every_ancestor(self):
        """The stale side of the same snapshot: the root of a long stale chain is asked for its
        leaves; the generations below it are not stored once per size."""
        rows = [self._msg(i, f"synthetic {i}") for i in range(1, 123)]
        chain = [self._compact(rows[:1])]
        for n, row in enumerate(rows[1:121], 2):
            chain.append(ml._write_compact(
                ROOM, {"summary": f"recap {n}"}, tier=1, depth=n, source_events=[row["id"]],
                source_compacts=[chain[-1]["id"]], event_count=n, continued=False,
                first_ts=str(rows[0]["ts"]), last_ts=str(row["ts"])))
        ids = [meta["id"] for meta in chain]
        self._edit(1, "revised root")
        snapshot = ml._refresh_snapshot(ROOM)
        self.assertEqual(list(snapshot["coverage_leaves"]), ids[-1:], "the one stale root")
        self.assertEqual(sum(len(item) for item in snapshot["coverage_leaves"].values()), 121)
        # A second root above the same ancestor takes the leaves from the memo, not from a new walk.
        memo = dict(snapshot["coverage_leaves"])
        self.assertEqual(ml._refresh_graph_leaves(ids[9], snapshot["coverage"], memo),
                         tuple(r["id"] for r in rows[:10]))
        self.assertEqual(list(memo), [ids[-1], ids[9]])
        # The debt sample asks the leaves of the twenty newest stale compacts and names the
        # superseded source of each, as it did when every generation's leaves were kept.
        debt = ml.refresh_debt(ROOM)
        self.assertEqual((debt["needs_refresh"], debt["presentable"]), (121, 0))
        self.assertEqual([row["compact_id"] for row in debt["sample"]], ids[::-1][:20])
        for row in debt["sample"]:
            self.assertEqual((row["reason"], row["superseded_event_ids"], row["superseded_total"]),
                             ("superseded_source_revision", [rows[0]["id"]], 1), row["compact_id"])


    def test_the_first_snapshot_of_a_long_chain_shares_the_grounds_of_its_records(self):
        """The same on the real journal: the batch of the first snapshot proves the whole chain
        on top of the replacement's proven beginning; its records hold few pairs of grounds,
        not one pair per generation."""
        _rows, stale, _first, _tip = self.chain_on(60)
        snapshot, _group = self.group_of(stale)
        deps = snapshot["evidence"][mp._RESOLUTION_DEPS_KEY]
        records = [key for key in deps if key[0] == KIND]
        self.assertGreater(len(records), 120)
        self.assertLessEqual(len({id(pair) for pair in deps.values()}), 8,
                             f"{len({id(pair) for pair in deps.values()})} pairs of grounds "
                             f"for {len(records)} records")

if __name__ == "__main__":       # pragma: no cover
    unittest.main()
