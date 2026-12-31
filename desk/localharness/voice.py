# -*- coding: utf-8 -*-
"""Голос на Windows: локальный whisper на процессоре — и агент слышит.

До 0.5.2 расшифровки на Windows не было вовсе. На сервере она есть с 0.3.x
(та же коробка, что у Праксис: `faster-whisper`, модель на диске, всё
переменными `PRAXIS_STT_*`), а в поставке под Windows — ни библиотеки, ни
модели, и голосовое в Telegram или в окне превращалось в молчание.

Что здесь есть:

  * **Библиотека едет в рантайме.** `faster-whisper` (и ctranslate2, av,
    onnxruntime, numpy) ставятся в `runtime/` при сборке — поставка тяжелеет
    примерно на 170 МБ, зато голос работает без интернета и без чужого питона.
  * **Модель не едет и ехать не может.** Самая маленькая — 460 МБ, рабочая —
    1,6 ГБ; это не то, что кладут в архив продукта. Владелец выбирает модель в
    окне, и она скачивается один раз в `data/models/whisper` (`--get` ниже).
  * **Тому, что модели нет, положено быть видимым.** `state()` отвечает всей
    правдой: есть ли библиотека, скачана ли модель, сколько весит, и почему
    голос молчит, если молчит. Умолчание — fail-closed: не знаем — значит нет.

Что читает дерево (`live/media_audio.py`) и что мы ему ставим:

    PRAXIS_AUDIO_MODEL_DIR   <дерево>/models          (whisper — в подпапке)
    PRAXIS_STT_MODEL         путь к скачанной модели   (не имя: путь однозначен)
    PRAXIS_STT_LOCAL_FILES_ONLY=1                      скачивать на ходу нельзя
    PRAXIS_STT_LANGUAGE / COMPUTE_TYPE / CPU_THREADS / BEAM_SIZE / KEEP_LOADED

Ручки владельца — блок `voice` в `helene.json`:

    {"voice": {"enabled": true, "model": "turbo", "language": "ru",
               "keep_loaded": false}}

`keep_loaded` requests optional startup warmup. After any use the application
retains Whisper for thirty idle minutes; inference uses all available CPUs.

Исторический замер с фиксированными настройками (машина владельца,
10.09.2026, int8, 4 потока, 9,2 с русской речи):
`small` — загрузка модели с диска 3,8 с, расшифровка 3,9 с, но «реле на сервере»
расслышано как «Релена сервере»; `large-v3-turbo` — расшифровка 25 с и ни одной
ошибки.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import importlib
import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

if __name__ == '__main__' and not __package__:
    # The desktop launches this script directly for background voice jobs.
    # The parent app/ must be importable without inheriting a cwd/PYTHONPATH.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = 'localharness'

SCHEMA = "helene.voice.v1"
PROGRESS = "voice-download.json"
SPEECH_PROGRESS = "speech-download.json"
INSTALLED = "installed.json"

#: Модели, между которыми выбирает владелец. Размер — по факту скачивания на
#: 10.09.2026; он ЗАЯВЛЕННЫЙ и служит только для полосы прогресса и текста в
#: окне, а «скачана или нет» решается по манифесту, а не по числу байт.
CATALOG: dict[str, dict] = {
    "small": {
        "repo": "Systran/faster-whisper-small",
        "title": "small — быстрее и легче",
        "size_mb": 480,
        "note": "Компактнее large-v3-turbo. Может путаться в именах и редких словах.",
    },
    "turbo": {
        "repo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        "title": "large-v3-turbo — как на сервере",
        "size_mb": 1600,
        "note": "Крупнее small и требует больше памяти. Скорость зависит от процессора и длины записи.",
    },
}
DEFAULT_MODEL = "turbo"

# XTTS voices are model speakers or owner-supplied references, never Piper aliases.
VOICES = {"xtts": {"voice":"xtts", "title":"XTTS — локальный голос", "size_mb":0,
                   "note":"Отдельный локальный runtime и модель; без сетевого fallback."},
          "fish": {"voice":"fish", "title":"Fish — облачный голос", "size_mb":0,
                   "note":"Собственный API-ключ и оплата Fish. Без локальных весов и XTTS-worker."},
          "codex": {"voice":"codex", "title":"ChatGPT", "size_mb":0,
                    "note":"Голос аккаунта ChatGPT через настроенное реле."}}
DEFAULT_VOICE = "xtts"


def _utc() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".tmp-" + path.name)
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def block(cfg: dict) -> dict:
    got = cfg.get("voice")
    return got if isinstance(got, dict) else {}


def chosen_model(cfg: dict) -> str:
    name = str(block(cfg).get("model") or "").strip().lower()
    return name if name in CATALOG else DEFAULT_MODEL


def models_dir(tree: Path) -> Path:
    """Куда кладутся модели. Внутри — раскладка кэша Hugging Face, как её
    делает сам faster-whisper: своей мы не изобретаем, иначе он её не найдёт."""
    from localharness.component_store import model_path
    return model_path(tree, 'whisper')


def manifest(tree: Path) -> dict:
    """Что скачано на самом деле. Пусто — не скачано ничего."""
    value=_read(models_dir(tree) / INSTALLED)
    if value.get('relative_path'):
        relative=Path(value['relative_path'])
        if not relative.is_absolute() and '..' not in relative.parts:
            candidate=models_dir(tree)/relative
            if candidate.is_dir():value=dict(value,path=str(candidate.resolve()))
    recorded=Path(str(value.get('path') or ''))
    repo=value.get('repo')
    # download_model records an absolute cache path. A preserved/copied tree has
    # the same pinned snapshot under its own model store, not the old install.
    if isinstance(repo,str) and len(recorded.parts)>=3 and recorded.parts[-3:-1]==('models--'+repo.replace('/','--'),'snapshots'):
        candidate=models_dir(tree).joinpath(*recorded.parts[-3:])
        if (candidate/'model.bin').is_file() and candidate.resolve().is_relative_to(models_dir(tree).resolve()):
            value=dict(value,path=str(candidate.resolve()))
    return value


# --- движок голоса (1.2.1) ----------------------------------------------------
#
# 1.5.5: по просьбе владельца весь голосовой runtime снова входит в основную
# Windows-поставку, включая PyYAML. Прежняя папка voice/ не перекрывает его.
# Историческая совместимость: Егор27.09 попросил уменьшить установщик. С1.2.1
# на Windows движок (faster-whisper, piper, ctranslate2, onnxruntime, av, numpy — ~315 МБ,
# ~94 МБ сжатыми) не едет в установщике, а докачивается ВМЕСТЕ с моделью или голосом:
# один архив выпуска `Helene-voice-<версия>-windows.tar.zst`, сверенный по сумме из
# паспорта сборки (`helene-build.json` → `voice_pack`), а не по слову сети. Ложится в
# `<установка>/voice/site-packages`; `.pth` рантайма (build_dist: VOICE_PTH) добавляет
# папку в путь каждого процесса при старте, уже живым — `ensure_engine_path()`. Папки
# `voice/` нет в поставке, поэтому обновление переносит её как владельческую.
# На Mac и в сборках, где голос едет в рантайме, качать нечего: библиотека уже есть.

DEFAULT_RELEASES = "josephsteuerjr/praxis"


def install_root() -> Path:
    """Корень установки: `app/localharness/voice.py` → два уровня вверх."""
    env = os.environ.get("HELENE_ROOT")
    return Path(env) if env else Path(__file__).resolve().parents[2]


def engine_home(root: Path | None = None) -> Path:
    from localharness.component_store import path
    return path(root or install_root(), 'voice')


def engine_site(root: Path | None = None) -> Path:
    return engine_home(root) / "site-packages"


def engine_installed(root: Path | None = None) -> dict:
    return _read(engine_home(root) / INSTALLED)


def _same_python(recorded: str) -> bool:
    parts = str(recorded or "").split(".")
    return len(parts) >= 2 and parts[:2] == [str(sys.version_info.major), str(sys.version_info.minor)]


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _engine_stale(root: Path | None = None) -> str:
    have = engine_installed(root)
    if have.get("python") and not _same_python(str(have["python"])):
        return f"движок голоса стоит от другого питона ({have['python']})"
    if not engine_site(root).is_dir():
        return ""
    want = pack_record(root).get("dists")
    if not isinstance(want, dict) or not want:
        return ""
    got = have.get("dists")
    if not isinstance(got, dict):
        # Перенос из старого runtime не записывал версии в installed.json.
        # Читаем metadata без импорта тяжёлых библиотек и загрузки модели.
        from importlib.metadata import distributions
        got = {str(d.metadata.get("Name") or "").lower().replace("_", "-"): d.version
               for d in distributions(path=[str(engine_site(root))])}
    if any(str(got.get(name) or "") != str(version) for name, version in want.items()):
        return "для этой версии программы нужен обновлённый движок голоса"
    return ""


def ensure_engine_path(root: Path | None = None) -> bool:
    """Скачанный после старта процесса движок — в путь, кэш импорта — заново. Движок от
    другого питона в путь не ставится (и убирается, если его добавил `.pth`): его .pyd
    всё равно не загрузятся, а find_spec соврал бы «есть». -> папка движка в пути."""
    site_dir = engine_site(root)
    mine = _norm(str(site_dir))
    if _read(Path(root or install_root()) / 'helene-build.json').get('voice_runtime') is True:
        # The current runtime owns these modules. An old downloaded bundle
        # must not override its compiled extensions or transitive libraries.
        sys.path[:] = [p for p in sys.path if _norm(p) != mine]
        importlib.invalidate_caches()
        return False
    if not site_dir.is_dir() or _engine_stale(root):
        sys.path[:] = [p for p in sys.path if _norm(p) != mine]
        return False
    if all(_norm(p) != mine for p in sys.path):
        sys.path.append(str(site_dir))
    importlib.invalidate_caches()
    return True


def pack_record(root: Path | None = None) -> dict:
    """Что паспорт этой установки говорит об архиве движка. Пусто — движок в рантайме."""
    root=Path(root or install_root())
    application=_read(root/'python-app.json')
    if 'whisper' in (application.get('extensions') or {}):
        if (root/'app/component-downloads.json').is_file():
            if __package__:from . import component_downloads
            else:import component_downloads
            manifest=component_downloads.load(root)
            if 'whisper' in manifest.get('unavailable',{}):
                return {'unavailable':manifest['unavailable']['whisper']}
            row=component_downloads.select(manifest,['whisper'])[0]
            return dict(row,format='helene-component-zip.v1',version=str(application['version']))
        return {'format':'helene-component-zip.v1','name':'Helene-components-whisper.zip',
                'version':str(application['version'])}
    passport = _read(root / "helene-build.json")
    if passport.get('voice_runtime') is True:
        return {}
    rec = passport.get("voice_pack")
    return dict(rec, version=str(passport.get("version") or "")) if isinstance(rec, dict) else {}


def _windows_pack_supported() -> bool:
    return sys.platform == "win32"


def _engine_missing(what: str, fallback: str) -> dict:
    rec = pack_record()
    if rec.get('unavailable'):
        return {'present':False,'downloadable':False,'why':rec['unavailable']}
    if rec.get('format')=='helene-component-zip.v1':
        return {'present':False,'downloadable':True,'why':'Whisper — отдельное загружаемое расширение'}
    if rec.get("name", "").endswith("-windows.tar.zst") and not _windows_pack_supported():
        return {"present": False, "downloadable": False,
                "why": f"в серверном рантайме нет {what}; Windows-движок сюда не подходит — обнови зависимости серверной поставки"}
    if rec.get("name") and rec.get("sha256"):
        size = round(int(rec.get("bytes") or 0) / 1024 / 1024)
        stale = _engine_stale()
        why = (f"{stale} — скачается заново"
               if stale else f"движок голоса ещё не скачан (~{size} МБ)")
        return {"present": False, "downloadable": True, "size_mb": size, "why": why}
    return {"present": False, "downloadable": False, "why": f"в рантайме нет {what} — {fallback}"}


def _pack_url(root: Path, rec: dict) -> str:
    override = os.environ.get("HELENE_VOICE_PACK_URL", "").strip()
    if override:
        return override
    if rec.get('offline_only'):return ''  # Supplied archive/cache, never guessed release URLs.
    if rec.get('url'):return rec['url']
    from localharness.desktop_layout import state
    api = str((_read(state(root) / "helene.json").get("update") or {}).get("url") or "")
    m = re.search(r"repos/([^/\s]+)/([^/\s]+)/releases", api)
    repo = f"{m.group(1)}/{m.group(2)}" if m else DEFAULT_RELEASES
    return f"https://github.com/{repo}/releases/download/v{rec['version']}/{rec['name']}"


def fetch_engine(root: Path | None = None, on_bytes=None) -> dict:
    """Скачать и поставить движок голоса. Стоит и годен — ничего не делает.

    ⚠ Порядок против полуустановки: архив качается в `.part`, сверяется по сумме из
    паспорта, распаковывается в `.new` (фильтр `data`: ни абсолютных путей, ни `..`), и
    только потом `.new` встаёт на место прежнего. Оборванная закачка или чужой файл не
    оставляют движка, который выглядит поставленным.
    """
    import tarfile  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415
    import importlib.util  # noqa: PLC0415

    root = Path(root or install_root())
    provided = ensure_engine_path(root) or _read(root / 'helene-build.json').get('voice_runtime') is True
    if provided and importlib.util.find_spec("faster_whisper") is not None and importlib.util.find_spec('yaml') is not None:
        return {"state": "present"}
    rec = pack_record(root)
    if rec.get("name", "").endswith("-windows.tar.zst") and not _windows_pack_supported():
        raise SystemExit("Windows-движок голоса не подходит этой системе; нужны зависимости серверной поставки")
    if not rec.get("name") or (not rec.get("sha256") and rec.get('format')!='helene-component-zip.v1'):
        raise SystemExit("в этой сборке движок голоса едет в рантайме — качать нечего")
    # Assemble a new engine away from every pinned/running environment.
    from localharness.component_store import work_area
    home = work_area('voice',uuid.uuid4().hex)
    published = home / 'published'; published.mkdir()
    tag = f"{os.getpid()}-{int(time.time())}"
    part, fresh, old = home / f".part-{tag}", home / f".new-{tag}", home / f".old-{tag}"
    total = int(rec.get("bytes") or 0)
    url = _pack_url(root, rec)
    digest = hashlib.sha256()
    got = 0
    installed_new = False
    committed = False
    try:
        content=fresh
        if rec.get('format')=='helene-component-zip.v1':
            if __package__:from . import python_updates
            else:import python_updates
            rec['sha256']=rec.get('sha256') or python_updates.asset_sha(url)
            if rec.get('url') or rec.get('offline_only'):
                if __package__:from . import component_downloads
                else:import component_downloads
                download_path=component_downloads.cache_dir(root)/component_downloads.cache_name(rec)
            else:download_path=part
            if rec.get('offline_only'):
                downloaded=component_downloads.fetch(root,component_downloads.load(root),['whisper'])[0]
            else:
                downloaded=python_updates._download(url,download_path,rec['sha256'],
                    (lambda value:on_bytes(value['bytes'],value.get('total_bytes') or 0)) if on_bytes else None)
            got=downloaded['bytes'];python_updates._extract(download_path,fresh,prefix='Helene/voice/')
            content=fresh/'Helene/voice'
        else:
            with urllib.request.urlopen(url, timeout=300) as src, part.open("wb") as sink:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:break
                    sink.write(chunk);digest.update(chunk);got += len(chunk)
                    if on_bytes:on_bytes(got,total)
            if digest.hexdigest() != str(rec["sha256"]).lower():
                raise SystemExit("архив движка голоса не сошёлся по сумме с паспортом — скачанное удалено")
            with tarfile.open(part, mode="r:zst") as tar:tar.extractall(fresh,filter="data")
        meta = _read(content / "voice-pack.json")
        if not (content / "site-packages").is_dir():
            raise SystemExit("в архиве движка нет site-packages")
        if meta.get("python") and not _same_python(str(meta["python"])):
            raise SystemExit(f"движок собран под питон {meta['python']}, а здесь "
                             f"{sys.version_info.major}.{sys.version_info.minor}")
        site_dir = published / 'site-packages'
        if site_dir.exists():
            os.replace(site_dir, old)
        os.replace(content / "site-packages", site_dir)
        installed_new = True
        result = {"schema": SCHEMA, "source": "download", "version": rec.get("version", ""),
                  "python": str(meta.get("python") or rec.get("python") or ""),
                  "sha256": rec["sha256"], "bytes": got, "dists": meta.get("dists") or {},
                  "got_utc": _utc()}
        _write(published / INSTALLED, result)
        from localharness.component_store import import_directory, pin
        reference, _ = import_directory(published, program=root)
        pin(root, 'voice', reference)
        committed = True
    except BaseException:
        # The previous engine stays recoverable until its new receipt is durable.
        # A failed rename or full disk must not erase an otherwise working voice.
        if installed_new:
            os.replace(published / 'site-packages', fresh / "site-packages")
        if old.exists():
            os.replace(old, published / 'site-packages')
        raise
    finally:
        for leftover in (part, fresh, *([old] if committed else [])):
            if leftover.is_dir():
                shutil.rmtree(leftover, ignore_errors=True)
            elif leftover.exists():
                with contextlib.suppress(OSError):
                    leftover.unlink()
    ensure_engine_path(root)
    return result


def library() -> dict:
    """Есть ли чем расшифровывать. Импорта модели здесь нет: он тянет за собой
    десятки мегабайт и полсекунды на каждый вызов. С 1.2.1 «нет» бывает двух видов:
    движок можно докачать (`downloadable`) или сборка вовсе без голоса."""
    import importlib.util  # noqa: PLC0415 — нужен только здесь

    ensure_engine_path()
    if importlib.util.find_spec("faster_whisper") is not None:
        if importlib.util.find_spec('yaml') is None:
            result = _engine_missing('PyYAML (yaml)', 'обнови полную установку Hélène')
            result['why'] = 'В движке голоса отсутствует yaml (PyYAML). ' + result['why']
            return result
        return {"present": True, "why": ""}
    return _engine_missing("faster-whisper", "поставка собрана без голоса")


def dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def chosen_voice(cfg: dict) -> str:
    selected = str(block(cfg).get('voice') or 'xtts')
    if selected not in VOICES: raise ValueError('Unsupported speech provider')
    return selected


def voices_dir(tree: Path) -> Path:
    from localharness.component_store import model_path
    return model_path(tree, 'xtts')


def speech_library() -> dict:
    # A preserved authored tree may also contain an unrelated xtts_install.py.
    from localharness.xtts_install import runtime_for
    python = Path(os.environ.get("HELENE_XTTS_PYTHON") or runtime_for(install_root()) / ("python.exe" if os.name == "nt" else "bin/python3"))
    from localharness.component_store import path
    metadata=_read(path(install_root(),'components/xtts')/'xtts-bundle.json').get('runtime') or {}
    cuda=(bool(metadata['cuda_build']) if 'cuda_build' in metadata else None) if not os.environ.get('HELENE_XTTS_PYTHON') else None
    unavailable=None
    server = os.environ.get('HELENE_SUPERVISOR') == 'serverboot'
    if server and not (install_root()/'python-app.json').is_file():
        # A transferred server kit has the desktop's model catalogue, not its
        # native Windows interpreter. Never feed that map into a Linux install.
        unavailable='Для XTTS на VPS нужен совместимый Linux runtime и модель; Windows-компонент сюда не устанавливается.'
    elif (install_root()/'app/component-downloads.json').is_file():
        if __package__:from . import component_downloads
        else:import component_downloads
        unavailable=component_downloads.load(install_root()).get('unavailable',{}).get('xtts')
    return {"present": python.is_file(), "python":str(python),
            "why":"" if python.is_file() else (unavailable or "XTTS runtime не установлен"),
            "downloadable":not bool(unavailable),'cuda_supported':cuda}


def worker_live(home: Path, ready: dict, *, require_ready=True):
    """A retained ready file is metadata, not proof that its old PID still owns IPC."""
    if (require_ready and ready.get('ready') is not True) or type(ready.get('pid')) is not int or ready['pid']<=0:return False
    try:
        import psutil
    except ImportError:return None
    try:
        process=psutil.Process(ready['pid']);args=process.cmdline()
        if os.name=='nt':
            # Retained process metadata can still be readable during Windows
            # termination. A signalled OS handle is authoritative, even then.
            try:
                process.wait(timeout=0)
                return False
            except psutil.TimeoutExpired:pass
        selected=next((args[i+1] for i,arg in enumerate(args[:-1]) if arg=='--home'),None)
        if selected is None:selected=next((arg.split('=',1)[1] for arg in args if arg.startswith('--home=')),None)
        worker = any(Path(arg).name == 'speech_worker.py' for arg in args)
        if worker:
            generation = next((args[i+1] for i,arg in enumerate(args[:-1]) if arg == '--generation'), None)
            identity=ready.get('process_identity') or {}
            if (not isinstance(identity,dict) or identity.get('adapter')!='psutil-v1' or identity.get('pid')!=ready['pid']
                    or type(identity.get('birth')) not in (float,int)):return None
            if process.create_time()!=identity['birth']:return False
            return (ready.get('schema') == 2 and generation == ready.get('generation')
                    and isinstance(generation, str) and len(generation) == 32 and all(c in '0123456789abcdef' for c in generation)
                    and selected is not None and Path(selected).resolve() == home.resolve())
        # Legacy metadata may be shown, but the application request client never
        # admits the old unbound protocol (no generation in its ready record).
        return any(Path(arg).name=='xtts_tts_worker.py' for arg in args) and selected is not None and Path(selected).resolve()==home.resolve()
    except psutil.NoSuchProcess:return False
    except (psutil.AccessDenied,OSError,ValueError):return None


def download_progress(path):
    value=_read(Path(path))
    if value.get('state')=='running' and value.get('worker'):
        if __package__:from .component_install_job import alive
        else:from component_install_job import alive
        observed=alive(value['worker']);value['active']=observed
        if observed is False:
            value.update(state='failed',note='Загрузка прервана. Можно повторить; кеш сохранён.',
                         error='Загрузка прервана. Можно повторить; кеш сохранён.')
    return value or None


def speech_state(tree: Path, cfg: dict) -> dict:
    tree = Path(tree)
    if chosen_voice(cfg) == 'codex':
        from localharness import codex_speech, speech_protocol
        flags = block(cfg)
        enabled = flags.get('speak') is True
        model = speaker = why = ''
        try:
            speaker = codex_speech.name(flags.get('codex_voice'))
            model, _ = codex_speech.client(cfg, tree, synthesis=True)
        except codex_speech.VoiceError as exc:
            why = exc.code
        if not enabled:
            why = 'voice_disabled'
        paused = speech_protocol.blocked(tree)
        return {'enabled': enabled, 'voice': 'codex',
                'catalog': [dict(value, id=key, installed=key == 'codex' and bool(model))
                            for key, value in VOICES.items()],
                'library': {'present': bool(model), 'downloadable': False, 'why': why},
                'ready': not why, 'why': why, 'worker_ready': not why and not paused,
                'worker_phase': 'paused' if paused else 'ready' if not why else 'off',
                'model': model, 'speaker': speaker, 'language': '', 'download': None, 'dir': '',
                'voice_note_ready': not why and not paused,
                'fish': {'configured': (tree/'memory/.secrets/fish/api-key').is_file()}}
    if chosen_voice(cfg) == 'fish':
        from localharness import fish_speech, speech_protocol
        enabled = block(cfg).get('speak') is True
        configured = fish_speech.key_path(tree).is_file()
        why = ''
        try: fish_speech.profile(block(cfg))
        except ValueError as exc: why = str(exc)
        if not configured: why = 'Добавь собственный API-ключ Fish'
        if not enabled: why = 'голос агента выключен'
        paused = speech_protocol.blocked(tree)
        return {'enabled': enabled, 'voice': 'fish',
            'catalog': [dict(value, id=key, installed=configured if key=='fish' else False) for key,value in VOICES.items()],
            'library': {'present': True, 'downloadable': False, 'why': ''},
            'ready': not bool(why), 'why': why, 'worker_ready': not bool(why) and not paused,
            'worker_phase': 'paused' if paused else 'ready' if not why else 'off',
            'model': str(block(cfg).get('fish_model') or ''), 'dir': '',
            'speaker': str(block(cfg).get('fish_voice') or ''), 'language': '', 'download': None,
            'fish': {'configured': configured, 'models': list(fish_speech.MODELS),
                     'last_request':fish_speech.latest(tree)},
            'voice_note_ready': not bool(why) and not paused}
    lib = speech_library()
    model = voices_dir(tree)
    ready_model = all((model / name).is_file() for name in ("config.json", "model.pth", "vocab.json", "speakers_xtts.pth"))
    enabled = bool(block(cfg).get("speak"))
    catalog = _read(model / 'voices.json')
    worker = _read(tree / 'memory/.state/xtts/ready.json')
    live=worker_live(tree/'memory/.state/xtts',worker,require_ready=False)
    if __package__:from . import speech_protocol
    else:import speech_protocol
    status=worker or _read(tree/'memory/.state/xtts/state.json')
    configured=block(cfg)
    chosen=speech_protocol.selection({'speaker':configured.get('tts_speaker'),'language':configured.get('tts_language'),
        'reference':configured.get('tts_reference')},tree)
    selected_ready=(live is True and worker.get('ready') is True and worker.get('selection_key')==speech_protocol.selection_key(chosen)
                    and worker.get('reference_stamp')==speech_protocol.reference_stamp(chosen))
    phase='off' if not enabled else status.get('phase','not_started')
    if enabled and speech_protocol.blocked(tree):phase='paused'
    elif live is True and not selected_ready and phase not in ('loading','warming_voice','error'):phase='warming_voice'
    elif phase in ('ready','busy','loading','warming_voice') and live is not True:phase='unknown' if live is None else 'not_started'
    speakers = (worker.get('speakers') if live else None) or catalog.get('speakers') or []
    languages = (worker.get('languages') if live else None) or catalog.get('languages') or []
    why = "голос агента выключен" if not enabled else lib["why"] if not lib["present"] else "XTTS модель не установлена" if not ready_model else ""
    return {"enabled":enabled,"voice":"xtts","catalog":[dict(value,id=key,installed=ready_model if key=='xtts' else False) for key,value in VOICES.items()],
            "library":lib,"model":str(model),"dir":str(model),"ready":not bool(why),"why":why,
            "download":download_progress(tree / "memory/.state" / SPEECH_PROGRESS),
            "speaker":str(block(cfg).get("tts_speaker") or "Ana Florence"),
            "language":str(block(cfg).get("tts_language") or "ru"),
            "speakers":speakers,"languages":languages,"worker_ready":selected_ready if live is True else live,
            "worker_phase":phase,'worker_error':str(status.get('error') or ''),
            'model_identity':status.get('model_identity'),'voice_identity':status.get('voice_identity'),
            'device_actual':status.get('device'),
            "generation":worker.get('generation') if live is True else None,
            "voice_note_ready":selected_ready and worker.get('ogg_opus') is True,
            "device":str(block(cfg).get('tts_device') or 'cpu'),
            'fish': {'configured': (tree/'memory/.secrets/fish/api-key').is_file(),
                     'models': ['s2.1-pro', 's2.1-pro-free', 's2-pro', 'drama-3', 's1']}}


def preview(tree: Path, cfg: dict, request: dict, timeout=90, *, configuration=None, stopped=lambda: False):
    """One local sample via the supervised worker, never a Telegram delivery."""
    import base64
    if __package__:
        from . import speech_client
    else:
        from localharness import speech_client
    text=str(request.get('text') or 'Привет. Это мой голос. Настройки можно изменить.')
    if not 1<=len(text.strip())<=300:raise ValueError('Образец: от 1 до 300 символов')
    selection={key:request[name] for name,key in (('speaker','tts_speaker'),
               ('language','tts_language'),('reference','tts_reference'), ('voice','voice'),
               ('fish_model','fish_model'),('fish_voice','fish_voice'),('fish_delivery','fish_delivery')) if name in request}
    # A local receipt survives a dropped HTTP reply. Bind the audio to the
    # profile revision, current key file, original proposal and fixed utterance.
    fish = selection.get("voice", block(cfg).get("voice")) == "fish"
    identity = request.get("request_id")
    if fish and identity:
        from localharness import fish_speech
        import time
        fish_speech._identity(identity)
        stat = fish_speech.key_path(tree).stat()
        stamp = [stat.st_ino, stat.st_mtime_ns, stat.st_size]
        fingerprint = hashlib.sha256(json.dumps(
            [identity, text, selection, block(cfg), cfg.get("_speech_epoch"), stamp],
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        cache = fish_speech.home(tree) / ("sample-" + identity + ".json")
        if request.get("recover") is True or cache.is_file():
            if cache.is_symlink() or not cache.is_file():
                raise ValueError("sample_unavailable")
            data = _read(cache)
            if (not data or data.get("stamp") != fingerprint or time.time() > data.get("until", 0)
                    or not block(cfg).get("speak") or stopped()
                    or (configuration and configuration() != cfg)
                    or fish_speech.status(tree, identity).get("cancelled")
                    or fish_speech.ipc.blocked(tree)):
                raise ValueError("sample_expired")
            return data["result"]
    elif request.get("recover") is True:
        raise ValueError("sample_unavailable")
    audio=speech_client.synthesize(text, Path(tree), Path(tree)/'media/tts-preview',
            configuration=configuration or (lambda: cfg), stopped=stopped, selection=selection,
            format='wav', timeout=timeout, request_id=request.get('request_id'))
    try:
        audio.check()
        if audio.path.stat().st_size>8*1024*1024:raise ValueError('Образец слишком велик')
        result={'mime':'audio/wav','base64':base64.b64encode(audio.path.read_bytes()).decode('ascii')}
        if "_speech_epoch" in cfg:
            result["speech_epoch"] = str(cfg["_speech_epoch"])
        audio.check()
        if fish and identity:
            fish_speech._private(cache, json.dumps(dict(stamp=fingerprint, until=time.time()+1800,
                                                        result=result)).encode())
            for old in cache.parent.glob("sample-*.json"):
                try:
                    if old.stat().st_mtime < time.time() - 1800:
                        old.unlink(missing_ok=True)
                except OSError:
                    pass
            audio.check()
        return result
    finally:
        audio.path.unlink(missing_ok=True)


def stt_state(tree: Path, cfg: dict) -> dict:
    """Recognition-only availability; synthesis is a separate lane."""
    tree = Path(tree)
    if block(cfg).get('recognition') == 'codex':
        from localharness import codex_speech
        enabled = block(cfg).get('enabled') is True
        model = why = ''
        try:
            model, _ = codex_speech.client(cfg, tree, synthesis=False)
        except codex_speech.VoiceError as exc:
            why = exc.code
        if not enabled:
            why = 'voice_disabled'
        return {'schema': SCHEMA, 'enabled': enabled, 'model': model, 'recognition': 'codex',
                'catalog': [dict(spec, id=key, installed=False) for key, spec in CATALOG.items()],
                'library': {'present': bool(model), 'downloadable': False, 'why': why},
                'installed': {}, 'dir': '', 'download': None, 'ready': not why, 'why': why}
    want = chosen_model(cfg)
    lib = library()
    have = manifest(tree)
    ready_model = bool(have.get("path")) and Path(str(have.get("path"))).is_dir()
    if not ready_model and os.environ.get("HELENE_SUPERVISOR") == "serverboot":
        external = Path(os.environ.get("PRAXIS_STT_MODEL") or "/nonexistent-model")
        if external.is_dir() and (external / "model.bin").is_file() and (external / "config.json").is_file():
            have = {"model": "server:" + external.name, "path": str(external), "source": "server-volume"}
            ready_model = True
    enabled = bool(block(cfg).get("enabled"))
    out = {
        "schema": SCHEMA,
        "enabled": enabled,
        "model": want,
        "catalog": [dict(spec, id=key, installed=(have.get("model") == key and ready_model))
                    for key, spec in CATALOG.items()],
        "library": lib,
        "installed": have if ready_model else {},
        "dir": str(models_dir(tree)),
        "download": download_progress(Path(tree) / "memory" / ".state" / PROGRESS),
    }
    if not enabled:
        out["ready"] = False
        out["why"] = "голос выключен владельцем"
    elif not lib["present"]:
        out["ready"] = False
        out["why"] = lib["why"] + (" — скачается вместе с моделью" if lib.get("downloadable") else "")
    elif not ready_model:
        out["ready"] = False
        out["why"] = "модель не скачана — голосовые не расшифровываются"
    elif have.get("model") != want:
        out["ready"] = True
        out["why"] = (f"работает модель «{have.get('model')}»; выбранную «{want}» ещё нужно скачать")
    else:
        out["ready"] = True
        out["why"] = ""
    return out


def state(tree: Path, cfg: dict) -> dict:
    """Combined UI projection; recognition callers do not inspect synthesis."""
    out = stt_state(tree, cfg)
    out["speech"] = speech_state(tree, cfg)
    out["speech_epoch"] = str(cfg.get("_speech_epoch", ""))
    return out


def env_for(tree: Path, cfg: dict) -> dict:
    """Recognition environment from one availability observation."""
    return _stt_env(tree, cfg, stt_state(tree, cfg))


def _stt_env(tree: Path, cfg: dict, said: dict) -> dict:
    if not said["ready"] or said.get('recognition') == 'codex':
        return {}
    have = said["installed"]
    voice = block(cfg)
    # Owner selects maximum throughput: use every CPU available to this process.
    counter = getattr(os, 'process_cpu_count', os.cpu_count)
    threads = str(max(1, counter() or os.cpu_count() or 1))
    return {
        "PRAXIS_AUDIO_MODEL_DIR": str(Path(tree) / "models"),
        # Путь, а не имя: имя разрешается через кэш Hugging Face и молча
        # промахивается, если раскладка кэша сменилась между версиями.
        "PRAXIS_STT_MODEL": str(have["path"]),
        "PRAXIS_STT_LOCAL_FILES_ONLY": "1",
        "PRAXIS_STT_DEVICE": "cpu",
        "PRAXIS_STT_COMPUTE_TYPE": str(voice.get("compute_type") or "int8"),
        "PRAXIS_STT_CPU_THREADS": threads,
        "PRAXIS_STT_BEAM_SIZE": str(voice.get("beam_size") or 5),
        "PRAXIS_STT_LANGUAGE": str(voice.get("language") or "ru"),
        # The application releases the model after thirty idle minutes.
        "PRAXIS_STT_KEEP_LOADED": "1",
    }


def speech_env_for(tree: Path, cfg: dict) -> dict:
    said = speech_state(tree, cfg)
    # Older authored MediaAudio accepts only its original backend names. The
    # application speech_bridge owns actual dispatch, reading live selection;
    # this compatibility value neither starts XTTS nor selects a fallback.
    return {"PRAXIS_TTS_BACKEND":"xtts" if said["ready"] else "disabled",
            'HELENE_SPEECH_PROVIDER':chosen_voice(cfg),
            "HELENE_TTS_REASON":said["why"],
            "HELENE_XTTS_HOME":str(Path(tree) / "memory/.state/xtts"),
            "HELENE_XTTS_SPEAKER":said["speaker"],"HELENE_XTTS_LANGUAGE":said["language"],
            "HELENE_XTTS_REFERENCE":str(block(cfg).get("tts_reference") or ""),
            "PRAXIS_TTS_OUTPUT_DIR":str(Path(tree) / "media/tts")}


def apply_stt(tree: Path, cfg: dict) -> dict:
    """Recognition configuration does not inspect or initialize synthesis."""
    said = stt_state(tree, cfg)
    for key, value in _stt_env(tree, cfg, said).items():
        os.environ[key] = value
    return said


def apply(tree: Path, cfg: dict) -> dict:
    """Apply both lanes at boot; recognition-only callers use apply_stt."""
    said = apply_stt(tree, cfg)
    # Речь ставится теми же правилами и ТЕМ ЖЕ вызовом: две точки применения
    # разъехались бы на первой же правке, и одна половина голоса поднималась бы
    # без другой молча.
    for key, value in speech_env_for(tree, cfg).items():
        os.environ[key] = value
    return said


# --- скачивание --------------------------------------------------------------


def fetch(tree: Path, model: str, *, quiet: bool = False) -> dict:
    """Скачать модель в дерево, рассказывая о ходе дела файлом прогресса.

    Прогресс считается по РАЗМЕРУ ПАПКИ, а не по счётчику библиотеки: у
    huggingface_hub он менялся от версии к версии, а папка растёт одинаково во
    всех. Число «сколько всего» — заявленное в каталоге, поэтому проценты
    приблизительны, и окно так их и называет.
    """
    tree = Path(tree)
    model = str(model or "").strip().lower() or DEFAULT_MODEL
    if model not in CATALOG:
        raise SystemExit(f"нет такой модели: {model} (есть: {', '.join(CATALOG)})")
    spec = CATALOG[model]
    # A different model publishes a new immutable object; previous snapshots
    # and running recognizers keep their pinned directory through rollback.
    from localharness.component_store import work_area
    dest = work_area('whisper',hashlib.sha256(spec['repo'].encode()).hexdigest())
    dest.mkdir(parents=True, exist_ok=True)
    progress_path = tree / "memory" / ".state" / PROGRESS
    total = int(spec["size_mb"]) * 1024 * 1024
    started = _utc()
    progress_lock=threading.Lock();terminal=False
    if __package__:from .component_install_job import identity
    else:from component_install_job import identity
    worker=identity()

    def say(state_name: str, note: str, got: int, *, of: int | None = None, what: str = "") -> None:
        nonlocal terminal
        with progress_lock:
            if terminal and state_name=='running':return
            if state_name in ('done','failed'):terminal=True
            _write(progress_path, {
                "schema": SCHEMA, "model": what or model, "repo": spec["repo"],
                "state": state_name, "note": note,
                "worker":worker,
                "got_bytes": got, "total_bytes": total if of is None else of,
                "started_utc": started, "updated_utc": _utc(),
            })

    # 1.2.1: движок голоса — первым, той же полосой: владелец нажал одну кнопку.
    lib = library()
    if not lib["present"]:
        if not lib.get("downloadable"):
            say("failed", lib["why"], 0)
            raise SystemExit(lib["why"])
        say("running", "качаю движок голоса…", 0, of=0, what="движок голоса")
        if not quiet:
            print(f"сначала движок голоса (~{lib.get('size_mb')} МБ)", flush=True)
        try:
            fetch_engine(on_bytes=lambda got, of: say(
                "running", "качаю движок голоса…", got, of=of, what="движок голоса"))
        except SystemExit as exc:
            say("failed", f"движок голоса не встал: {exc}", 0, what="движок голоса")
            raise
        except Exception as exc:  # noqa: BLE001 — причина обязана доехать до окна
            say("failed", f"движок голоса не скачался: {type(exc).__name__}: {exc}"[:400], 0,
                what="движок голоса")
            raise SystemExit(f"движок голоса не скачался: {exc}")

    base = dir_size(dest)
    say("running", "качаю…", 0)
    if not quiet:
        print(f"качаю {spec['repo']} (~{spec['size_mb']} МБ) в {dest}", flush=True)

    result: dict = {}
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(2.0):
            got = max(0, dir_size(dest) - base)
            say("running", "качаю…", got)
            if not quiet:
                print(f"  {got / 1e6:.0f} из ~{spec['size_mb']} МБ", flush=True)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        from faster_whisper.utils import download_model  # noqa: PLC0415

        path = download_model(spec["repo"], cache_dir=str(dest), local_files_only=False)
        result = {
            "schema": SCHEMA, "model": model, "repo": spec["repo"],
            "path": str(Path(path).resolve()),
            "relative_path": Path(path).resolve().relative_to(dest.resolve()).as_posix(),
            "bytes": dir_size(Path(path)),
            "got_utc": _utc(),
        }
        _write(dest / INSTALLED, result)
        from localharness.component_store import import_directory, pin
        reference, _ = import_directory(dest)
        pin(tree, 'models/whisper', reference)
        result = manifest(tree)
        say("done", "модель на месте", max(0, dir_size(dest) - base))
        if not quiet:
            print(f"готово: {path}", flush=True)
    except ImportError as exc:
        missing = str(getattr(exc, 'name', '') or 'зависимость голоса')
        say("failed", f"Не загрузилась библиотека голоса {missing}. Обнови полную установку Hélène.", 0)
        raise SystemExit(f"Не загрузилась библиотека голоса {missing}; требуется полная установка Hélène")
    except Exception as exc:  # noqa: BLE001 — причина обязана доехать до окна
        say("failed", f"{type(exc).__name__}: {exc}"[:400], max(0, dir_size(dest) - base))
        raise SystemExit(f"модель не скачалась: {exc}")
    finally:
        stop.set()
        watcher.join(timeout=3)
    return result


def fetch_voice(tree: Path, voice_id: str, *, quiet: bool = False) -> dict:
    if voice_id!='xtts':raise ValueError('Only the XTTS component can be installed')
    tree = Path(tree)
    progress = tree / 'memory/.state' / SPEECH_PROGRESS
    if __package__:from .component_install_job import identity
    else:from component_install_job import identity
    worker=identity()
    def publish(value):_write(progress,dict(value,worker=worker))
    publish({'state':'running','voice':'xtts','at':_utc(),'note':'Подготавливаю XTTS'})
    try:
        from localharness.xtts_install import install,runtime_for
        program=install_root();runtime=runtime_for(program)
        python=runtime/('python.exe' if os.name=='nt' else 'bin/python3')
        from localharness.component_store import path as component_path
        if not (component_path(program,'components/xtts')/'xtts-bundle.json').is_file() or not python.is_file():
            if __package__:from . import component_downloads
            else:import component_downloads
            def report(value):
                stage=value.get('stage','preparing')
                note='Скачиваю XTTS' if stage=='downloading' else 'Устанавливаю XTTS'
                publish({'state':'running','voice':'xtts','at':_utc(),'phase':stage,'note':note,
                    'got_bytes':value.get('bytes',0),'total_bytes':value.get('total_bytes',0)})
            # Same pinned release/cache/overlay consumer as the Components card.
            # It installs into this selected profile before returning.
            if __package__:from .component_install_job import inline
            else:from component_install_job import inline
            result=inline(program,'xtts',tree,report)
        else:
            result = install(tree,program=program)
    except Exception as exc:
        publish({'state':'failed','voice':'xtts','at':_utc(),'error':str(exc)})
        raise
    publish({'state':'done','voice':'xtts','at':_utc(),'note':'XTTS установлен; применяется перезапуском'})
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="голос: состояние и скачивание модели")
    ap.add_argument("--tree", required=True, help="папка данных агента")
    ap.add_argument("--get", metavar="МОДЕЛЬ", help=f"скачать модель слуха ({', '.join(CATALOG)})")
    ap.add_argument("--get-voice", metavar="ГОЛОС",
                    help=f"скачать голос синтеза ({', '.join(VOICES)})")
    ap.add_argument("--get-engine", action="store_true",
                    help="скачать только движок голоса (Windows, 1.2.1+)")
    ap.add_argument("--config", default="", help="helene.json — для состояния")
    args = ap.parse_args()
    tree = Path(args.tree).resolve()
    if args.get_engine:
        print(json.dumps(fetch_engine(), ensure_ascii=False))
        return 0
    if args.get:
        fetch(tree, args.get)
        return 0
    if args.get_voice:
        fetch_voice(tree, args.get_voice)
        return 0
    cfg = _read(Path(args.config)) if args.config else {}
    print(json.dumps(state(tree, cfg), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
