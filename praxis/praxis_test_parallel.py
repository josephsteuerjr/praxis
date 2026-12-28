"""Раскладка гейта по процессам: тот же набор тестов, но не в одну очередь.

Зачем. Полный прогон — 2822 теста, и unittest гонит их СТРОГО последовательно: на
четырёхъядерной машине занято 20% процессора, шесть минут стены. За сегодняшние сутки
гейт гонялся полтора десятка раз; это часы ожидания на ровном месте.

Как. Модули раскладываются по N процессам, каждый со своей одноразовой базой
(`_sandbox.activate_if_testing` уже даёт её на процесс — суффикс случайный, проверено).
Процесс на ШАРД, а не на модуль: импорт `agent`/`llm`/`telethon` стоит секунды, и платить
его на каждый модуль дороже, чем выиграть на параллели.

⚠ Главное, чего здесь боимся. Раскладка меняет то, КТО С КЕМ делит процесс, — а значит
может и вскрыть, и спрятать межтестовую протечку. Сегодня такая уже ловилась дважды
(`test_serverd_timeout` вешал `addCleanup` на незапущенный patcher и течь шла в соседей;
`test_rails_truth` не возвращал `core.subagents` в `sys.modules`). Поэтому здесь есть
`--verify`: прогнать последовательно и параллельно и сравнить МНОЖЕСТВА падений. Если они
разошлись — это находка, а не повод «ну оно же зелёное».

Балансировка. После каждого прогона длительности модулей пишутся в
`.praxis_test_durations.json`, и следующая раскладка ведёт по ним «жадным» разложением
(самые долгие — первыми, каждый в самый свободный шард). Первый прогон идёт вслепую,
поровну по числу модулей.

Запуск:
    python praxis_test_parallel.py                 # столько процессов, сколько ядер минус один
    python praxis_test_parallel.py --jobs 4
    python praxis_test_parallel.py --verify        # + контрольный последовательный прогон
    python praxis_test_parallel.py test_turns test_rails_truth
    python -I -B praxis_test_parallel.py --battery --jobs 8 --result-json /tmp/battery.json

`--battery` — отдельный вход selfdev: всё дерево из cwd, unittest + pytest,
доказательство по идентификаторам, без чтения и записи истории длительностей.
Режимы выше по-прежнему запускают только unittest из каталога раннера.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent
DURATIONS = REPO / ".praxis_test_durations.json"
RUNNER = REPO / "praxis_test.py"

# «Ran 2822 tests in 370.123s» и хвост «FAILED (failures=1, skipped=1)» / «OK».
_RAN = re.compile(r"^Ran (\d+) tests? in ([\d.]+)s", re.M)
_OUTCOME = re.compile(r"^(OK|FAILED)(?: +\((.*)\))? *$", re.M)
_SHARD_RESULT = "#shard-result "


def discover_modules() -> list[str]:
    """Имена тест-модулей — те же, что взял бы `discover`."""
    return sorted(
        p.stem for p in REPO.glob("test_*.py")
        if p.is_file() and not p.name.startswith("test__")
    )


def _load_durations() -> dict[str, float]:
    try:
        return json.loads(DURATIONS.read_text(encoding="utf-8"))
    except Exception:
        return {}


def shard(modules: list[str], jobs: int) -> list[list[str]]:
    """Жадная раскладка по известным длительностям: длинные первыми, каждый — в самый лёгкий шард.

    Без истории раскладка идёт поровну по счёту — это заведомо хуже, но честно: первый
    прогон и не может знать, что `test_pass23_2` идёт минуту, а `test_turns` секунду.
    """
    known = _load_durations()
    ordered = sorted(modules, key=lambda m: -known.get(m, 0.0))
    buckets: list[list[str]] = [[] for _ in range(jobs)]
    weights = [0.0] * jobs
    for name in ordered:
        i = weights.index(min(weights))
        buckets[i].append(name)
        # Неизвестному модулю даём средний вес, иначе все безвестные слипнутся в один шард.
        weights[i] += known.get(name, (sum(known.values()) / len(known)) if known else 1.0)
    return [b for b in buckets if b]


def run_shard_here(names: list[str]) -> int:
    """Дочерний вход: собрать набор из перечисленных модулей и прогнать.

    ⚠ Здесь стоял `praxis_test.py -q <модули>`, и это была ошибка с ценой в 750 тестов.
    `unittest` при перечислении ИМЁН роняет ВЕСЬ прогон на первой же ошибке импорта, а
    `discover` записывает её одним падением и идёт дальше. `test_multimodal` импортирует
    `mtproto_runner`, тот на уровне модуля строит клиент Telegram — и в дочернем процессе
    без ключей шард умирал целиком, отчитываясь нулём тестов. Суммарное число молча
    падало с 2891 до 2139, а «падений стало меньше» читалось как хорошая новость.
    Повторяем поведение discover: плохой импорт — это ОДНО падение, а не немота шарда.
    """
    import praxis_test  # noqa: F401 — импорт активирует песочницу ДО импорта тестов
    import unittest

    loader = unittest.TestLoader()
    suites = []
    for name in names:
        try:
            tests = loader.loadTestsFromName(name)
        except Exception as exc:  # noqa: BLE001 — любой отказ импорта равен падению теста
            message = f"{type(exc).__name__}: {exc}"

            class _ImportFailure(unittest.TestCase):
                pass

            def _fail(self, _name=name, _msg=message):
                self.fail(f"модуль {_name} не импортировался: {_msg}")

            setattr(_ImportFailure, f"test_import_{name}", _fail)
            _ImportFailure.__qualname__ = _ImportFailure.__name__ = name
            _ImportFailure.__module__ = name
            tests = unittest.TestSuite([_ImportFailure(f"test_import_{name}")])
        suites.append((name, tests))

    module_seconds: dict[str, float] = {}

    def run_modules(result):
        for name, suite in suites:
            if result.shouldStop:
                break
            started = time.perf_counter()
            # Each suite runs at unittest's top level: its own class and module
            # fixtures close once, inside the timed interval. unittest leaves
            # the previous class cursor set even after that teardown.
            suite(result)
            result._previousTestClass = None
            if result.shouldStop:
                # Even the last suite can stop before it runs all its tests.
                break
            module_seconds[name] = module_seconds.get(name, 0.0) + (
                time.perf_counter() - started
            )

    result = unittest.TextTestRunner(verbosity=1).run(run_modules)
    ok = result.wasSuccessful()
    # TestResult retains full identities for subtests, import/fixture errors and
    # unexpected successes. Human-readable FAIL/ERROR headings are not a protocol.
    failures = [test.id() for test, _ in result.failures + result.errors]
    failures.extend(test.id() for test in result.unexpectedSuccesses)
    lines = [f"#module-seconds {name} {seconds:.3f}"
             for name, seconds in sorted(module_seconds.items())]
    lines.append(_SHARD_RESULT + json.dumps({
        "tests": result.testsRun, "ok": ok, "failures": sorted(set(failures)),
        "skipped": [case.id() for case, _ in result.skipped],
    }))
    # A test may have printed a fragment without a terminating newline.
    print("\n" + "\n".join(lines), flush=True)
    return 0 if ok else 1


_MODSECS = re.compile(r"^#module-seconds (\S+) (\d+(?:\.\d+)?)$", re.M)


def _read_shard_result(stdout: str) -> tuple[dict, list[tuple[str, str]]]:
    lines = stdout.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith(_SHARD_RESULT):
            break
    else:
        return {}, []
    try:
        result = json.loads(lines[i][len(_SHARD_RESULT):])
    except ValueError:
        return {}, []
    if not (isinstance(result, dict) and type(result.get("tests")) is int
            and type(result.get("ok")) is bool and isinstance(result.get("failures"), list)
            and isinstance(result.get('skipped'), list)
            and all(isinstance(name, str) and name for name in result["failures"] + result['skipped'])):
        return {}, []
    measured = []
    while i and (match := _MODSECS.fullmatch(lines[i - 1])):
        measured.append(match.groups())
        i -= 1
    return result, measured


def run_shard(names: list[str], index: int) -> dict:
    started = time.monotonic()
    env = dict(os.environ)
    # Каждому процессу — своя одноразовая база. PRAXIS_BASE намеренно НЕ ставим:
    # _sandbox игнорирует унаследованный и заводит свой, а пиннинг сделал бы шарды
    # соседями по одному каталогу — ровно то, от чего изоляция и защищает.
    env.pop("PRAXIS_BASE", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    try:
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--run-shard", ",".join(names)],
            cwd=str(REPO), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        stdout, stderr, returncode = proc.stdout or "", proc.stderr or "", proc.returncode
    except OSError as exc:
        stdout, stderr, returncode = "", str(exc), None
    report, measurements = _read_shard_result(stdout)
    tests = report.get("tests", 0)
    failures = report.get("failures", [])
    timings = {name: float(value) for name, value in measurements}
    outcome = _OUTCOME.findall(stderr)
    problem = ""
    if not report:
        problem = "нет итоговой записи шарда"
    elif returncode != (0 if report["ok"] else 1):
        problem = "код процесса не соответствует результату unittest"
    elif tests <= 0:
        problem = "не выполнено ни одного теста"
    elif set(timings) != set(names) or len(timings) != len(measurements):
        problem = "нет ровно одного измерения на каждый модуль шарда"
    elif report["ok"] == bool(failures):
        problem = "вердикт unittest не соответствует списку падений"
    return {
        "index": index,
        "modules": names,
        "tests": tests,
        "seconds": round(time.monotonic() - started, 1),
        "ok": not problem and report["ok"],
        "complete": not problem,
        "detail": problem or (outcome[-1][1] if outcome else ""),
        "failures": failures,
        "skipped": report.get('skipped', []),
        "module_seconds": timings,
        "returncode": returncode,
        "blob": stdout + "\n" + stderr,
    }


def run_serial(names: list[str]) -> dict:
    return run_shard(names, -1)


def _save_durations(results: list[dict]) -> None:
    """Обновляем историю по полным измерениям, без вымышленных средних по шарду."""
    known = _load_durations()
    for row in results:
        for name, seconds in row["module_seconds"].items():
            known[name] = round((known.get(name, seconds) + seconds) / 2, 2)
    try:
        DURATIONS.write_text(json.dumps(known, ensure_ascii=False, indent=1, sort_keys=True),
                             encoding="utf-8")
    except Exception:
        pass


def _show_incomplete(rows: list[dict]) -> None:
    for row in rows:
        print(f"\n⚠ ШАРД {row['index']} НЕПОЛОН (код {row['returncode']}): "
              f"{row['detail']}\n{row['blob'][-1200:]}", file=sys.stderr)
    print("ПРОГОН НЕДЕЙСТВИТЕЛЕН: выполнение набора не подтверждено", file=sys.stderr)


def main() -> int:
    if "--battery" in sys.argv or "--battery-worker" in sys.argv:
        # -I excludes *both* the checkout and this pinned harness directory.
        sys.path.insert(0, str(REPO))
        # The script normally exists only as __main__. Resolve ordinary
        # imports to this very copy too, before adding the candidate path.
        sys.modules['praxis_test_parallel'] = sys.modules[__name__]
        import _praxis_battery
        return _praxis_battery.main(Path(__file__).resolve())
    if "--run-shard" in sys.argv:
        return run_shard_here(sys.argv[sys.argv.index("--run-shard") + 1].split(","))

    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("modules", nargs="*", help="тест-модули; пусто — все")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--verify", action="store_true",
                    help="прогнать ЕЩЁ и последовательно, сравнить множества падений")
    args = ap.parse_args()

    modules = args.modules or discover_modules()
    jobs = max(1, min(args.jobs, len(modules)))
    buckets = shard(modules, jobs)

    print(f"модулей {len(modules)}, процессов {len(buckets)}", file=sys.stderr)
    if not buckets:
        print("ПРОГОН НЕДЕЙСТВИТЕЛЕН: нет модулей для запуска", file=sys.stderr)
        return 2
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=len(buckets)) as pool:
        results = list(pool.map(lambda pair: run_shard(*pair),
                                [(names, i) for i, names in enumerate(buckets)]))
    wall = time.monotonic() - started

    total = sum(r["tests"] for r in results)
    failures = sorted({f for r in results for f in r["failures"]})
    print()
    for r in sorted(results, key=lambda x: -x["seconds"]):
        mark = "OK " if r["ok"] else "КРАСНЫЙ"
        print(f"  шард {r['index']}: {r['tests']:>4} учтено, пропусков {len(r['skipped'])} за {r['seconds']:>6.1f}с  {mark}"
              f"  ({len(r['modules'])} модулей, дольше всех: {r['modules'][0] if r['modules'] else '—'})")
    print(f"\nВСЕГО {total} тестов за {wall:.1f}с стены; пропусков {sum(len(r['skipped']) for r in results)}")
    if failures:
        print(f"ПАДЕНИЙ {len(failures)}:")
        for name in failures:
            print("  ", name)

    # Сумма по шардам обязана сойтись с числом модулей: молчаливо потерянный шард
    # выглядел бы как «стало меньше падений».
    covered = Counter(name for r in results for name in r["modules"])
    if covered != Counter(modules):
        print("ПРОГОН НЕДЕЙСТВИТЕЛЕН: состав шардов не совпал с запрошенными модулями",
              file=sys.stderr)
        return 2
    incomplete = [r for r in results if not r["complete"]]
    if incomplete:
        _show_incomplete(incomplete)
        return 2
    _save_durations(results)

    if args.verify:
        print("\n— контрольный последовательный прогон —", file=sys.stderr)
        ser = run_serial(modules)
        if not ser["complete"]:
            _show_incomplete([ser])
            return 2
        same = set(ser["failures"]) == set(failures)
        print(f"последовательно: {ser['tests']} тестов за {ser['seconds']}с, "
              f"падений {len(ser['failures'])}")
        if not same:
            only_par = sorted(set(failures) - set(ser["failures"]))
            only_ser = sorted(set(ser["failures"]) - set(failures))
            print("⚠ МНОЖЕСТВА ПАДЕНИЙ РАЗОШЛИСЬ — это находка, а не шум:")
            if only_par:
                print("  падает ТОЛЬКО параллельно (шарды поссорились):", *only_par)
            if only_ser:
                print("  падает ТОЛЬКО последовательно (соседство по процессу прячет "
                      "или создаёт дефект):", *only_ser)
            return 3
        if ser["tests"] != total:
            print(f"⚠ РАЗНОЕ ЧИСЛО ТЕСТОВ: параллельно {total}, последовательно {ser['tests']}")
            return 3
        print(f"сошлось: то же число тестов и те же падения; "
              f"ускорение {ser['seconds'] / max(wall, 0.1):.1f}×")

    if all(r["ok"] for r in results):
        print("падений нет")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
