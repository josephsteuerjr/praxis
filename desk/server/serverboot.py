# -*- coding: utf-8 -*-
"""Надзор за харнессом Hélène на сервере (Linux, Docker) — то, что на Windows
делает оболочка `helene.exe`: поднять канал и раннер, перезапускать упавших,
дать окну ключ.

Запуск: python server/serverboot.py --config /opt/helene/helene.json

Что делает:
  * ключ канала — `data/.serverboot/desk-token` (заводится, если нет; до 1.2.5 лежал в
    `data/memory/.state/`, оттуда переезжает) — уходит
    каналу в HELENE_TOKEN и печатается один раз строкой для окна:
    в helene.json на ПК владельца — {"mode": "remote", "base": "https://…", "key": "…"};
  * канал `app/deskapp.py <port>` слушает 0.0.0.0 внутри контейнера, наружу её
    выпускает compose на 127.0.0.1:<port>, а в мир — Caddy/Tailscale владельца;
  * раннер `app/localharness/runner.py --config helene.json` — тот же, что на
    Windows: ограды AppContainer здесь нет, границей служит сам контейнер
    (режим `interactive`), тела руки `computer` нет (`body.launch` на Linux
    говорит об этом сам);
  * реле подписки ChatGPT (`helene-relay`, Linux-бинарь рядом с конфигом) —
    третьим ребёнком, когда `relay.enabled`, ровно как оболочка на Windows:
    дом реле `data/relay` (там же приезжает `local_auth` из архива переноса),
    порт из `relay.port`, ключ петли из `model.key`. Реле живёт В ТОМ ЖЕ
    контейнере, что и харнесс, потому что слушает только `127.0.0.1` — и
    поэтому `model.base_url` вида `http://127.0.0.1:5011` из перенесённого
    агента верен на сервере БЕЗ правки;
  * упавший ребёнок поднимается с растущей паузой (1…60 с); код выхода 2/3
    раннера (нет дерева / кривой конфиг) перезапуском не лечится — надзор
    говорит это в лог и ждёт правки;
  * говорит о себе окну (`deskd/control.py`): каждые три секунды пишет записку
    «жив, вот дети» и разбирает просьбы владельца — перезапустить агента, реле
    или весь харнесс. Просьбу КЛАДЁТ канал, исполняет надзор: трогать процессы
    вправе только он. «Перезапустить всё» в контейнере — это выход надзора,
    контейнер поднимет его сам; вне контейнера выходить некуда, и дети
    перезапускаются на месте (расписка говорит, что именно вышло);
  * SIGTERM/SIGINT — гасит детей и выходит.

Вывод детей — `data/deskapp.log`, `data/runner.log` и `data/relay.log`, как на
Windows.

Права в контейнере (1.2.5, отчёт Йоны — агента Дмитрия, 29.09): «агент может исполнять команды
с правами root в том же контейнере, где находятся код, секреты и канал входящих сообщений
владельца». Так и было: всё жило под root, shell агента читал ключ окна и клал записки
«от владельца» сам. Теперь, если образ знает пользователей (`server/Dockerfile`):
  * раннер и руки агента — `helene` (не root): его дом `data/` и код `tree/` (самоправка
    остаётся), `app/` и `helene.json` — только чтение; ключа окна в его среде нет;
  * канал — `desk`: своя папка `data/.channel` (0700) — спаренные устройства и журнал
    записок владельца (`deskd/inbox_seal.py`), раннер сверяет с ним каждую записку;
    `helene.json` — его (Настройки окна);
  * надзор и реле — root: ключ окна в `data/.serverboot` (0700), дом реле `data/relay`
    (вход в ChatGPT) агенту и каналу не прочесть — видно только, есть ли вход, и журналы;
  * `data/` — root, sticky: чужие записи в нём агент не переименует и не подменит.
Образ старый (пользователей нет) или надзор не root — всё как раньше, с предупреждением.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from supervisor_policy import decide_exit


def _utc() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_config(path: Path) -> dict:
    raw = path.read_bytes()
    if raw[:3] == b"\xef\xbb\xbf":
        raw = raw[3:]
    cfg = json.loads(raw.decode("utf-8"))
    if not isinstance(cfg, dict):
        raise SystemExit(f"{path}: верхний уровень должен быть объектом")
    return cfg


def _tree(config: Path, cfg: dict) -> Path:
    tree = Path(str(cfg.get("tree") or "data"))
    return tree if tree.is_absolute() else (config.parent / tree).resolve()


#: Папка надзора (root, 0700): ключ окна. Папка канала (desk, 0700): устройства, журнал записок.
KEEP_DIR = ".serverboot"
CHANNEL_DIR = ".channel"
AGENT_USER, DESK_USER = "helene", "desk"


def _desk_token(tree: Path) -> str:
    """Ключ окна. С 1.2.5 — в `data/.serverboot/desk-token`, куда агенту хода нет; прежний
    `memory/.state/desk-token` (его читал shell агента) переезжает и удаляется."""
    path = tree / KEEP_DIR / "desk-token"
    old = tree / "memory" / ".state" / "desk-token"
    for source in (path, old):
        try:
            token = source.read_text("utf-8").strip()
        except OSError:
            continue
        if token:
            if source == old:
                _keep_token(path, token)
                try:
                    old.unlink()
                except OSError:
                    pass
            return token
    token = secrets.token_urlsafe(32)
    _keep_token(path, token)
    return token


def _keep_token(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)


def accounts() -> "dict | None":
    """Пользователи агента и канала, если образ их знает и надзор — root."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return None
    try:
        import pwd
        agent, desk = pwd.getpwnam(AGENT_USER), pwd.getpwnam(DESK_USER)
    except (ImportError, KeyError):
        return None
    return {"agent": agent.pw_uid, "desk": desk.pw_uid, "gid": agent.pw_gid,
            "agent_home": agent.pw_dir, "desk_home": desk.pw_dir}


def _own(path: Path, uid: int, gid: int) -> int:
    """Дерево — во владение uid:gid, группе — чтение и запись; ссылки не разыменовываются.
    -> сколько записей поправлено."""
    fixed = 0

    def one(p: str, is_dir: bool) -> None:
        nonlocal fixed
        try:
            st = os.lstat(p)
        except OSError:
            return
        import stat as _st
        if _st.S_ISLNK(st.st_mode):
            if st.st_uid != uid or st.st_gid != gid:
                os.lchown(p, uid, gid)
                fixed += 1
            return
        want = (st.st_mode | (0o2070 if is_dir else 0o060)) & 0o7777
        if st.st_uid != uid or st.st_gid != gid:
            os.lchown(p, uid, gid)
            fixed += 1
        if (st.st_mode & 0o7777) != want:
            os.chmod(p, want)

    if not path.exists() and not path.is_symlink():
        return 0
    one(str(path), path.is_dir() and not path.is_symlink())
    if path.is_dir() and not path.is_symlink():
        for base, dirs, files in os.walk(path, followlinks=False):
            for name in dirs:
                one(os.path.join(base, name), not os.path.islink(os.path.join(base, name)))
            for name in files:
                one(os.path.join(base, name), False)
    return fixed


def _set(path: Path, uid: int, gid: int, dmode: int, fmode: int, *, keep_exec=False) -> None:
    """Дерево — во владение uid:gid ровно с такими правами; ссылки не разыменовываются."""
    import stat as _st

    def one(p: str) -> None:
        st = os.lstat(p)
        os.lchown(p, uid, gid)
        if not _st.S_ISLNK(st.st_mode):
            mode = dmode if _st.S_ISDIR(st.st_mode) else fmode
            if keep_exec and st.st_mode & 0o111:
                mode |= 0o110
            os.chmod(p, mode)

    one(str(path))
    if path.is_dir() and not path.is_symlink():
        for base, dirs, files in os.walk(path, followlinks=False):
            for name in dirs + files:
                one(os.path.join(base, name))


def seal_relay(home: Path, gid: int) -> None:
    """Дом реле: всё — root и только root, кроме двух вещей для группы данных. Канал
    показывает, есть ли вход в ChatGPT (`local_auth/auth.json`) — папку входа можно пройти,
    но не прочесть и не перечислить; и журналы реле (`logs/`) — группе на чтение."""
    _set(home, 0, 0, 0o700, 0o600)
    os.chown(home, 0, gid)
    os.chmod(home, 0o750)
    auth = home / "local_auth"
    if auth.is_dir() and not auth.is_symlink():
        os.chmod(auth, 0o711)
    logs = home / "logs"
    if logs.is_dir() and not logs.is_symlink():
        _set(logs, 0, gid, 0o2750, 0o640)


def separate(tree: Path, code: Path, config: Path, who: dict) -> str:
    """Права по ролям (см. шапку). Идемпотентно; на каждом старте, до подъёма детей. -> итог."""
    gid, agent, desk = who["gid"], who["agent"], who["desk"]
    os.chown(tree, 0, gid)
    os.chmod(tree, 0o3775)
    keep = tree / KEEP_DIR
    keep.mkdir(exist_ok=True)
    os.chown(keep, 0, 0)
    os.chmod(keep, 0o700)
    channel = tree / CHANNEL_DIR
    channel.mkdir(exist_ok=True)
    # Устройства — данные канала: прежний `memory/.state/devices.json` переезжает к нему.
    old_devices, new_devices = tree / "memory" / ".state" / "devices.json", channel / "devices.json"
    if old_devices.is_file() and not new_devices.exists():
        os.replace(old_devices, new_devices)
    _own(channel, desk, gid)
    os.chmod(channel, 0o700)
    relay = tree / "relay"
    if relay.exists():
        seal_relay(relay, gid)
    fixed = 0
    for entry in tree.iterdir():
        if entry.name in (KEEP_DIR, CHANNEL_DIR, "relay", ".owner-stop") or entry.name.endswith((".log", ".log.1")):
            continue
        fixed += _own(entry, agent, gid)
    fixed += _own(code, agent, gid)
    # Private imports may leave app/ at 0700. Both roles need to read it;
    # neither should own the other one's entry point.
    application = config.parent / 'app'
    if application.is_dir() and not application.is_symlink():
        _set(application, 0, gid, 0o750, 0o640, keep_exec=True)
    # Настройки окна пишет канал; агент (раннер) читает через группу, но не пишет.
    os.chown(config, desk, gid)
    os.chmod(config, 0o640)
    return f"агент — {AGENT_USER}, канал — {DESK_USER}; поправлено записей: {fixed}"


#: Код выхода движка «перезапусти меня» — тот же, что в `localharness/runner.py`,
#: `shell/src/main.rs` и `svc/src/main.rs`.
RESTART_EXIT_CODE = 42

#: Имя Linux-бинаря реле в поставке (рядом с `helene-relay.exe` для Windows).
RELAY_NAME = "helene-relay"
RELAY_PORT_DEFAULT = 5011


def _relay_block(cfg: dict) -> dict:
    block = cfg.get("relay")
    return block if isinstance(block, dict) else {}


def _relay_port(cfg: dict) -> int:
    try:
        return int(_relay_block(cfg).get("port") or RELAY_PORT_DEFAULT)
    except (TypeError, ValueError):
        return RELAY_PORT_DEFAULT


def _port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def looks_like_local_relay(cfg: dict) -> bool:
    """Смотрит ли мозг агента в локальное реле (адрес на петле с портом реле)."""
    url = str((cfg.get("model") or {}).get("base_url") or "")
    port = _relay_port(cfg)
    return any(f"//{host}:{port}" in url for host in ("127.0.0.1", "localhost"))


class Child:
    def __init__(self, key: str, name: str, argv: list[str], env: dict, cwd: Path, log_path: Path,
                 user: "int | None" = None, group: "int | None" = None,
                 umask: "int | None" = None):
        # `key` — то имя, которым ребёнка зовут снаружи (просьба из окна,
        # `deskd/control.py`): «раннер» переводится, `runner` — нет.
        self.key, self.name = key, name
        self.argv, self.env, self.cwd, self.log_path = argv, env, cwd, log_path
        self.user, self.group, self.umask = user, group, umask
        self.proc: subprocess.Popen | None = None
        self.falls: list[float] = []
        self.retry_at = 0.0
        self.halted = ""
        self.since_utc = ""

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def spawn(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.log_path.stat().st_size > 5 * 1024 * 1024:
                os.replace(self.log_path, self.log_path.with_suffix(".log.1"))
        except OSError:
            pass
        # Журнал открывает root, а папка — агента: без O_NOFOLLOW подложенная ссылка на месте
        # журнала повела бы запись root куда угодно.
        fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o644)
        out = os.fdopen(fd, "ab")
        extra = {}
        if self.user is not None:
            extra = {"user": self.user, "group": self.group, "extra_groups": [], "umask": 0o002}
        elif self.umask is not None:
            extra = {"umask": self.umask}
        # Bind speech IPC to this physical spawn, including automatic retries.
        # Keep the plan argv stable so a restart cannot accumulate generations.
        argv = self.argv + ["--generation", secrets.token_hex(16)] if self.key == "xtts" else self.argv
        with out:
            self.proc = subprocess.Popen(argv, env=self.env, cwd=str(self.cwd),
                                         stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                         start_new_session=True, **extra)
        self.since_utc = _utc()
        print(f"[serverboot] {self.name} поднят, pid {self.proc.pid}", flush=True)

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None:
                try:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                    self.proc.wait()
            # The bridge can die or exit before its Codex CLI.
            if self.key == 'codex_voice':
                os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            self.proc.wait()


def child_env(base: dict, tree: Path, token: str) -> dict:
    """Среда детей: дерево, ключ канала — и метка «надзор здесь я».

    HELENE_SUPERVISOR: движок с 1.1.0 сам берёт просьбы окна о перезапуске (на Windows и
    Mac надзор — окно или служба), и в контейнере это были две руки на одном столе:
    «перезапусти реле» брал движок и отвечал «реле держит не движок». По метке движок
    стол не трогает; рука обновления по ней же понимает, что она на сервере.
    """
    env = dict(base, HELENE_TREE=str(tree), HELENE_TOKEN=token, PYTHONUTF8="1",
               PYTHONUNBUFFERED="1", HELENE_HOST=base.get("HELENE_HOST", "0.0.0.0"),
               HELENE_SUPERVISOR="serverboot")
    env.pop("PRAXIS_DESK_TOKEN", None)
    env.pop("RELAY_API_KEY", None)
    from localharness import voice_bridge
    voice_bridge.scrub(env)
    return env


def settle(child: Child, now: float) -> str:
    """Ребёнок вышел — решить, что дальше. -> как это названо в журнале.

    Три исхода: код 42 от раннера — его собственная просьба «перезапусти меня» (так он
    выходит между ходами), поднимаем сразу и без счёта падений; код 2/3 раннера — нет
    дерева или кривой конфиг, перезапуск не лечит, надзор ждёт правки; всё прочее —
    падение, и пауза перед подъёмом растёт.
    """
    code = child.proc.poll() if child.proc is not None else None
    if child.key == 'codex_voice':
        child.stop()
    child.proc = None
    decision = decide_exit(key=child.key, name=child.name, code=code, now=now,
                           falls=tuple(child.falls), retry_at=child.retry_at,
                           halted=child.halted, restart_code=RESTART_EXIT_CODE)
    child.falls = list(decision.falls)
    child.retry_at = decision.retry_at
    child.halted = decision.halted
    print(f"[serverboot] {decision.note}", flush=True)
    return decision.note


def relay_child(base: Path, cfg: dict, tree: Path, env: dict, *, check_port: bool = True) -> "Child | None":
    """Реле подписки ChatGPT третьим ребёнком — то же, что делает оболочка.

    Молчания здесь быть не должно ни в одном исходе: агент с провайдером
    `chatgpt` без живого реле НЕМ, и до 0.5.2 сервер именно так его и принимал —
    архив переноса привозил `data/relay/local_auth` и `model.base_url` на
    петлю, а поднимать реле на той стороне было нечем.
    """
    from localharness.standalone_relay import audio_enabled
    if not (_relay_block(cfg).get("enabled") or (cfg.get("images") or {}).get("enabled") is True or audio_enabled(cfg)):
        if looks_like_local_relay(cfg):
            print("[serverboot] ⚠ мозг агента смотрит в локальное реле, но relay.enabled "
                  "не стоит — реле не поднимаю, и модель отвечать не будет", flush=True)
        return None
    pinned = os.environ.get('HELENE_PINNED_RELAY', '')
    default = Path(pinned) if pinned else base / RELAY_NAME
    exe = Path((os.environ.get("HELENE_RELAY") or "").strip() or default)
    if not exe.is_file():
        exe=base/"relay-product/praxis-relay-headless"
    if not exe.is_file():
        print(f"[serverboot] ⚠ relay.enabled, но реле рядом нет ({exe}) — агент с подпиской "
              "ChatGPT будет нем. Собери Linux-бинарь реле в поставку "
              "(installer/build_dist.py) и пересобери образ", flush=True)
        return None
    port = _relay_port(cfg)
    if check_port and _port_busy(port):
        # Своё реле в петлю перезапусков, а весь мозг — в ЧУЖОЕ реле: ровно то,
        # от чего оболочка отказывается на Windows.
        print(f"[serverboot] ⚠ порт реле {port} уже занят — своё реле не поднимаю; "
              f"освободи порт или смени relay.port", flush=True)
        return None
    home = tree / "relay"
    home.mkdir(parents=True, exist_ok=True)
    relay_env = dict(env)
    for secret in ("RELAY_API_KEY", "HELENE_TOKEN", "PRAXIS_DESK_TOKEN"):
        relay_env.pop(secret, None)
    relay_env["RELAY_PORT"] = str(port)
    relay_env["RELAY_LOG_DIR"] = str(home / "logs")
    relay_env["RELAY_LOCAL"] = "1"
    relay_env["RELAY_AUTH_DIR"] = str(home / "local_auth")
    relay_env["RELAY_TYPED_TERMINAL"] = "field"
    app = base / str(cfg.get("app") or "app/deskapp.py")
    harness = app.parent / "localharness"
    if not harness.is_dir():
        harness = Path(__file__).resolve().parent.parent / "localharness"
    if str(harness) not in sys.path:
        sys.path.insert(0, str(harness))
    from relay_network import environment
    relay_env.update(environment(_relay_block(cfg)))
    # Инструкции: без этого реле кладёт перед конституцией агента 23 КБ чужого
    # системного промпта («ты кодинг-агент Codex CLI») — то же значение, что
    # ставит оболочка (shell/src/main.rs::spawn_relay).
    instructions = str(_relay_block(cfg).get("instructions") or "").strip() or "minimal"
    relay_env["RELAY_INSTRUCTIONS"] = instructions
    key = str(_relay_block(cfg).get("key") or ((cfg.get("model") or {}).get("key") if _relay_block(cfg).get("enabled") else "") or "").strip()
    if key:
        # Ключ мозга = ключ петли: реле требует его Bearer-ом на /chat/completions.
        relay_env["RELAY_API_KEY"] = key
    from localharness import voice_bridge
    voice_bridge.configure(relay_env, cfg)
    return Child("relay", "реле", [str(exe), "serve"], relay_env, home, tree / "relay.log")


def xtts_child(base: Path, cfg: dict, tree: Path, env: dict,
               user: int | None = None, group: int | None = None) -> "Child | None":
    voice = cfg.get("voice") or {}
    if not isinstance(voice, dict) or voice.get("speak") is not True:
        return None
    app = base / str(cfg.get("app") or "app/deskapp.py")
    if str(voice.get('voice') or 'xtts') != 'xtts':return None
    sys.path.insert(0,str(app.parent))
    from localharness.xtts_install import runtime_for
    from localharness.voice import voices_dir
    from localharness.component_store import reference_path
    python = Path(env.get("HELENE_XTTS_PYTHON") or (runtime_for(base)/"bin/python3"))
    worker = app.parent / "localharness/speech_worker.py"
    engine = worker.with_name("xtts_tts_worker.py")
    model = voices_dir(tree)
    if not python.is_file() or not worker.is_file() or not engine.is_file() or not all(
            (model / name).is_file() for name in ("config.json", "model.pth", "vocab.json", "speakers_xtts.pth")):
        print("[serverboot] XTTS включён, но Linux runtime, worker или модель не установлены; "
              "голос недоступен, другие дети продолжают работать", flush=True)
        return None
    worker_env = {key: env[key] for key in ("PATH", "HOME", "LANG", "HELENE_XTTS_PYTHON") if key in env}
    # owner_stop must observe the container's latch, not the account's desktop
    # XDG latch. Tree-local Pause and request leases use the same client contract.
    worker_env.update(PYTHONUTF8="1", PYTHONUNBUFFERED="1",
                      HELENE_SUPERVISOR="serverboot", HELENE_TREE=str(tree))
    return Child("xtts", "XTTS", [str(python), "-u", str(worker), "--home",
                 str(tree / "memory/.state/xtts"), "--model", str(model), "--tree", str(tree), "--device",
                 str(voice.get("tts_device") or "cpu"), '--speaker', str(voice.get('tts_speaker') or 'Ana Florence'),
                 '--language', str(voice.get('tts_language') or 'ru'), '--reference', str(reference_path(tree, voice['tts_reference'])) if voice.get('tts_reference') else ''],
                 worker_env, tree, tree / "xtts.log",
                 user=user, group=group)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config = Path(args.config).resolve()
    cfg = _read_config(config)
    base = config.parent
    from check_target import check as check_server_target
    check_server_target(base)
    tree = _tree(config, cfg)
    tree.mkdir(parents=True, exist_ok=True)
    # A PID in harness.lock is container-local. Serialize on the actual bind
    # mount BEFORE removing that file, including across container namespaces.
    import fcntl
    fd = os.open(tree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return supervise(config, cfg, tree)
    finally:
        os.close(fd)


def supervise(config, cfg, tree):
    base = config.parent
    import emergency_stop
    emergency_stop.prepare(tree)
    emergency_stop.consume(tree)
    port = int(cfg.get("port") or 8094)
    app = base / str(cfg.get("app") or "app/deskapp.py")
    runner = base / str(cfg.get("runner") or "app/localharness/runner.py")
    if not app.is_file() or not runner.is_file():
        raise SystemExit(f"нет канала или раннера: {app} / {runner}")
    token = _desk_token(tree)
    # Замок дерева прошлого контейнера. В свежем контейнере живого раннера нет по
    # построению (его поднимает только этот надзор, и он ещё ничего не поднял),
    # а pid в замке — из ДРУГОГО пространства процессов: новый раннер получает
    # тот же pid 8, `boot.claim_tree` видит «живого» владельца и выходит с кодом
    # 3. Найдено на VPS автора 06.09 при пересоздании контейнера. Снимаем
    # замок здесь, до подъёма детей; сам харнесс с 0.3.1 тоже считает замок с
    # чужим именем хоста брошенным.
    stale = tree / "memory" / ".state" / "harness.lock"
    if stale.exists():
        try:
            stale.unlink()
            print(f"[serverboot] снят замок дерева прошлого контейнера: {stale}", flush=True)
        except OSError as exc:
            print(f"[serverboot] замок дерева не снят ({exc}) — раннер может отказаться", flush=True)
    sys.path.insert(0,str(app.parent))
    env = child_env(os.environ, tree, token)
    env["HELENE_CONFIG"] = str(config)
    code = base / str(cfg.get("code") or "tree")
    who = accounts()
    if who is not None:
        try:
            print(f"[serverboot] права по ролям: {separate(tree, code, config, who)}", flush=True)
        except OSError as exc:
            raise SystemExit(f'[serverboot] права по ролям не встали ({exc}) — запуск отменён') from exc
    else:
        print("[serverboot] ⚠ образ без пользователей helene/desk (или надзор не root) — агент "
              "работает под root, как до 1.2.5; пересобери образ из поставки 1.2.5+", flush=True)
    os.environ['HELENE_SUPERVISOR'] = 'serverboot'
    from localharness.server_components import prepare as prepare_components
    prepare_components(base, tree)
    channel_env, runner_env = dict(env), dict(env)
    remote_controller = secrets.token_urlsafe(32)
    channel_env['HELENE_REMOTE_CONTROLLER_TOKEN'] = remote_controller
    runner_env['HELENE_REMOTE_CONTROLLER_TOKEN'] = remote_controller
    channel_env["HELENE_SERVER_AUTH_IMPORT"] = "1"
    runner_env.pop("HELENE_TOKEN", None)   # ключ окна агенту не нужен, а код агента читает среду
    channel_user = runner_user = group = None
    if who is not None:
        channel_env.update(HELENE_DESK_STATE=str(tree / CHANNEL_DIR), HELENE_INBOX_SEALED="1",
                           HOME=who["desk_home"], USER=DESK_USER)
        runner_env.update(HELENE_INBOX_SEALED="1", HOME=who["agent_home"], USER=AGENT_USER)
        channel_user, runner_user, group = who["desk"], who["agent"], who["gid"]
    # A stopped deployment only starts the channel. It must not pass updater
    # health checks while incapable of opening its own Life profile.
    if emergency_stop.stopped(tree):
        from localharness import life_storage
        if life_storage.enrolled(tree):
            access = {'user': runner_user, 'group': group, 'extra_groups': [], 'umask': 0o002} if who else {}
            subprocess.run([sys.executable, '-I', '-B', str(base / 'server/life_admission.py'), str(base)],
                           check=True, timeout=120, **access)
    children = []
    # Реле первым: пока оно не слушает, первый же ход агента с подпиской
    # ChatGPT уходит в никуда. Порядок тот же, что в плане оболочки.
    relay = relay_child(base, cfg, tree, env)
    if relay is not None:
        if who is not None:
            # Вход в ChatGPT, который реле перепишет, не должен стать читаемым для группы:
            # новые файлы реле — без чтения для других (журналы группе отдаёт setgid logs/).
            seal_relay(tree / "relay", who["gid"])
            relay.umask = 0o027
        children.append(relay)
        if channel_user is not None:
            from localharness import voice_bridge
            bridge = voice_bridge.launch(relay.env, cfg, settings=os.environ)
            if bridge is not None:
                argv, bridge_env = bridge
                children.append(Child('codex_voice', 'Codex Voice', argv, bridge_env, app.parent,
                                      tree / 'codex-voice.log', user=channel_user, group=group))
    speech = xtts_child(base, cfg, tree, runner_env, user=runner_user, group=group)
    if speech is not None:
        children.append(speech)
    children += [
        Child("channel", "канал", [sys.executable, "-u", str(app), str(port)], channel_env, app.parent,
              tree / "deskapp.log", user=channel_user, group=group),
        Child("runner", "раннер", [sys.executable, "-u", str(runner), "--config", str(config)], runner_env,
              runner.parent, tree / "runner.log", user=runner_user, group=group),
    ]
    # Управление из окна: протокол и обе его стороны живут в `deskd/control.py`,
    # рядом с каналом — иначе они разъезжаются молча. Импорт поздний, потому что
    # путь к нему знает конфиг (`app`), а не эта папка.
    sys.path.insert(0, str(app.parent))
    try:
        from deskd import control  # noqa: PLC0415 — путь известен только здесь
    except ImportError as exc:
        control = None
        print(f"[serverboot] ⚠ управление из окна недоступно: {exc}", flush=True)

    public = os.environ.get("HELENE_PUBLIC_URL", "").strip()
    print("[serverboot] ключ окна хранится в data/.serverboot/desk-token; в журналы не выводится", flush=True)
    started_utc = _utc()
    stopping = False

    def restart(child: Child) -> tuple[bool, str]:
        """Поднять ребёнка заново по просьбе владельца, забыв прежние падения.

        Счётчик падений обнуляется намеренно: пауза перед подъёмом растёт,
        чтобы не молотить упавшего в петле, а нажатая кнопка — это новое
        обстоятельство, и ждать минуту после неё было бы враньём про «сейчас».
        """
        if child.key == "relay":
            try:
                fresh = relay_child(base, _read_config(config), tree, env, check_port=False)
            except (OSError, ValueError):
                return False, "настройки реле не применены: конфиг или исходящий маршрут некорректен"
            if fresh is None:
                return False, "настройки реле не применены: реле выключено или бинарь отсутствует"
            if any(child.env.get(k) != fresh.env.get(k) for k in ('PRAXIS_VOICE_KEY', 'PRAXIS_VOICE_BRIDGE_PORT')):
                return False, 'Настройки Codex Voice изменились; перезапусти весь серверный харнесс'
            child.argv, child.env, child.cwd = fresh.argv, fresh.env, fresh.cwd
        child.stop()
        child.proc = None
        child.falls = []
        child.halted = ""
        child.retry_at = 0.0
        try:
            child.spawn()
            return True, f"{child.name} перезапущен, pid {child.proc.pid}"
        except OSError as exc:
            child.retry_at = time.monotonic() + 10
            return False, f"{child.name} не поднялся: {exc}"

    def serve_request(request: dict) -> bool:
        """Исполнить просьбу окна. True — надзору пора выйти (перезапуск всего)."""
        target = str(request.get("target") or "")
        action = str(request.get("action") or "")
        if action != "restart":
            control.receipt(tree, request, False, f"такого действия надзор не знает: {action}")
            return False
        if target == "all":
            if Path("/.dockerenv").exists():
                # Расписка пишется ДО выхода: канал сейчас умрёт вместе со всеми,
                # и написать её будет некому и некуда.
                control.receipt(tree, request, True,
                                "гашу харнесс целиком — контейнер поднимет его заново")
                print("[serverboot] просьба владельца: перезапустить всё — выхожу, "
                      "контейнер поднимется сам", flush=True)
                return True
            results = [restart(child) for child in children]
            control.receipt(tree, request, all(ok for ok, _ in results),
                            "надзор запущен не в контейнере, выходить некуда — "
                            "перезапустил детей на месте: " + "; ".join(note for _, note in results))
            return False
        picked = next((child for child in children if child.key == target), None)
        if picked is None:
            control.receipt(tree, request, False,
                            f"здесь нет такого ребёнка: {target} "
                            f"(есть: {', '.join(child.key for child in children)})")
            return False
        ok, note = restart(picked)
        print(f"[serverboot] просьба владельца: {note}", flush=True)
        control.receipt(tree, request, ok, note)
        return False

    def _stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    from deskd import relay_auth, relay_control
    relay_auth.prepare(tree, who["desk"] if who else None, who["gid"] if who else None)
    subscription_control = relay_control.start(tree, config,
        uid=who['desk'] if who else None, gid=who['gid'] if who else None,
        stopped=lambda: emergency_stop.stopped(tree))
    was_stopped = emergency_stop.consume(tree)
    for child in children:
        if not was_stopped or child.key == "channel":
            try:
                child.spawn()
            except OSError as exc:
                if child.key != 'codex_voice':
                    raise
                child.retry_at = time.monotonic() + 30
                print(f'[serverboot] Codex Voice не поднялся: {exc}', flush=True)

    def activate_auth(save):
        picked = next((child for child in children if child.key == "relay"), None)
        if picked is None:
            save()
            return False
        picked.stop()
        picked.proc = None
        try:
            save()
        finally:
            restart(picked)
        return picked.alive()

    next_cycle = 0.0
    while not stopping:
        time.sleep(.5)
        stopped_now = emergency_stop.consume(tree)
        if stopped_now:
            if not was_stopped:
                print("[serverboot] аварийный стоп сохранён; гашу агентские процессы", flush=True)
                for child in children:
                    if child.key != "channel": child.stop(); child.proc = None
                if Path("/.dockerenv").exists():
                    # PID1 exit kills even detached descendants in this one
                    # installation namespace. Docker restarts into the latch;
                    # only the authenticated channel is brought back.
                    for child in children: child.stop()
                    return 5
            was_stopped = True
            if time.monotonic() < next_cycle: continue
            next_cycle = time.monotonic() + 3
            if control is not None:
                request = control.take_request(tree)
                if request: control.receipt(tree, request, False, "Аварийный стоп включён; перезапуск не снимает его")
                control.beat(tree, "serverboot", started_utc,
                    [{"id": child.key, "name": child.name, "alive": child.alive(),
                      "pid": child.proc.pid if child.proc is not None else None,
                      "halted": child.key != "channel"} for child in children])
            channel = next((child for child in children if child.key == "channel"), None)
            if channel is not None and not channel.alive(): channel.spawn()
            continue
        if was_stopped:
            print("[serverboot] стоп снят владельцем; возвращаю надзор", flush=True)
            was_stopped = False
        if time.monotonic() < next_cycle: continue
        next_cycle = time.monotonic() + 3
        now = time.monotonic()
        reader = tree / "memory/.control/desk_inbox/.reader.json"
        try:
            state = json.loads(reader.read_text(encoding="utf8"))
            idle = state.get("busy") is False and time.time() - reader.stat().st_mtime < 45
        except (OSError, ValueError):
            idle = not any(child.key == "runner" and child.alive() for child in children)
        relay_auth.apply_pending(tree, idle=idle, activate=activate_auth,
                                 uid=who["desk"] if who else None,
                                 gid=who["gid"] if who else None,
                                 running=lambda: any(child.key == "relay" and child.alive() for child in children))
        if control is not None:
            # Сначала просьба, потом записка о себе — и в записке уже виден
            # новый pid перезапущенного ребёнка. В обратном порядке окно ещё
            # три секунды показывало бы старого, сразу после своей же кнопки.
            request = control.take_request(tree)
            if request and serve_request(request):
                stopping = True
                continue
            # Записка — единственный признак «надзор жив» для окна: ни pid, ни
            # имя хоста в контейнере для этого не годятся.
            control.beat(tree, "serverboot", started_utc,
                         [{"id": child.key, "name": child.name, "alive": child.alive(),
                           "pid": child.proc.pid if child.proc is not None else None,
                           "since_utc": child.since_utc, "falls": len(child.falls),
                           "halted": child.halted} for child in children])
        for child in children:
            if child.alive() or child.halted:
                continue
            if child.proc is not None:
                settle(child, now)
                continue
            if now >= child.retry_at:
                try:
                    child.spawn()
                except OSError as exc:
                    child.retry_at = now + 30
                    print(f"[serverboot] {child.name} не поднялся: {exc}", flush=True)
    for child in children:
        child.stop()
    subscription_control.shutdown()
    subscription_control.server_close()
    print("[serverboot] остановлен", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
