"""
Praxis — канал к моделям (PASS 8.0). Единственная точка вызова LLM во всём коде.

Два фреймворка (anthropic-протокол / openai-протокол), две ресурсные роли:
  * voice     — живой голос и основной агентный цикл;
  * evaluator — legacy-ключ вспомогательной модели: compact, memory/identity passes,
    privacy authority check и техническое второе мнение. Она не оценивает личность или речь.

Конфиг живёт в memory/llm.json (0600, gitignored, атомарная запись) и правится ТОЛЬКО
панелью (плитка «Мозг») и миграцией из env при первом старте. Горячий подхват: кэш по
mtime — панель (другой контейнер, тот же том) и голос видят правку без рестарта.

Фолбэк: на auth/429/5xx/timeout — один повтор на противоположном фреймворке, если там
есть ключ и у роли задан fallback_model. Событие — WARNING в лог + строка ей в дневник;
следующий успешный вызов на основном сбрасывает флаг. Смена ролей в конфиге — тоже
событие в дневник («мозг сменился») — её честное знание, на чём она думает.

Тестовый шов: _TEST_CLIENTS["anthropic"|"openai"] = фейк-клиент (None = «не настроено»);
сеть в тестах не нужна.
"""

from __future__ import annotations

import frame_language

import base64
import io
import datetime as _dt
import hashlib
import praxis_time
import json
import provider_observation
import logging
import os
import re
import tempfile
import threading
import contextvars as _cv
import contextlib
import threading
import time as _time
import tool_offerings
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

_PROVIDER_ADMISSION = _cv.ContextVar("provider_admission", default=None)
_BOUND_PROVIDER_CONFIG = _cv.ContextVar("bound_provider_config", default=None)


@contextlib.contextmanager
def bind_provider_config():
    import copy
    snapshot = copy.deepcopy(_config())
    token = _BOUND_PROVIDER_CONFIG.set(snapshot)
    try:
        yield
    finally:
        _BOUND_PROVIDER_CONFIG.reset(token)


@contextlib.contextmanager
def observe_live_provider_config():
    token = _BOUND_PROVIDER_CONFIG.set(None)
    try:
        yield
    finally:
        _BOUND_PROVIDER_CONFIG.reset(token)


@contextlib.contextmanager
def bind_provider_admission(check):
    """Run a durable caller's last admission check on the resolved route."""
    token = _PROVIDER_ADMISSION.set(check)
    try:
        yield
    finally:
        _PROVIDER_ADMISSION.reset(token)


_SINGLE_PROVIDER_ATTEMPT = _cv.ContextVar('single_provider_attempt', default=False)


@contextlib.contextmanager
def single_provider_attempt():
    """Let a durable executor own retries and preserve an unknown attempt."""
    token = _SINGLE_PROVIDER_ATTEMPT.set(True)
    try:
        yield
    finally:
        _SINGLE_PROVIDER_ATTEMPT.reset(token)


def _custody_client(client):
    options = getattr(client, 'with_options', None)
    if _SINGLE_PROVIDER_ATTEMPT.get() and callable(options):
        return options(max_retries=0)
    return client


log = logging.getLogger("praxis-llm")

BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
REPO = Path(__file__).resolve().parent
MEM_DIR = BASE / "memory"
CONFIG_PATH = MEM_DIR / "llm.json"
JOURNAL_DIR = MEM_DIR / "journal"
USAGE_PATH = MEM_DIR / ".state" / "usage.json"   # PASS 9.1: расход токенов по ролям/дням
USAGE_KEEP_DAYS = 60
# Схема записи расхода. 1 — до 27.08.2026: `in` значил РАЗНОЕ у разных фреймворков
# (anthropic — только свежие токены, openai — весь промпт ВМЕСТЕ с кэшем), и одна
# формула поверх общего ведра давала число, которое ничего не измеряет. 2 — `in`
# везде значит ОДНО: токены, НЕ пришедшие из кэша, то есть оплаченные полностью.
# Старые записи не переписываются: у них схемы нет, и доля кэша по ним не считается —
# «не знаю» честнее пересчитанного задним числом.
USAGE_SCHEMA = 2

FRAMEWORKS = ("anthropic", "openai")
ROLES = ("voice", "evaluator")
LLM_SERVICE_TIER_API = 1


def normalize_service_tier(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("service_tier must be auto, default or priority")
    tier = value.strip().lower()
    tier = "priority" if tier == "fast" else tier
    if tier not in ("auto", "default", "priority"):
        raise ValueError("service_tier must be auto, default or priority")
    return tier


def _request_service_tier(cli, value):
    tier = normalize_service_tier(value)
    family = _provider_family(cli)
    if family not in ("", "openai"):
        if tier == "priority":
            raise ValueError("Fast mode is unavailable for this provider")
        return None
    return tier


def _observed_service_tier(value):
    tier = value.get("service_tier") if isinstance(value, dict) else getattr(value, "service_tier", None)
    return tier if isinstance(tier, str) else None


def _service_tier_present(value):
    if isinstance(value, dict):
        return 'service_tier' in value
    fields = getattr(value, 'model_fields_set', None)
    if fields is not None:
        return 'service_tier' in fields or 'service_tier' in (getattr(value, 'model_extra', None) or {})
    return 'service_tier' in getattr(value, '__dict__', {})

_ROLE_RU = {"voice": "голос", "evaluator": "вспомогательная"}

# 2111: искусственных потолков не ставим — у моделей свои (порядка 128К).
# Дефолт достаётся только конфигам без явного max_tokens (свежие установки);
# 1024/400 убивали reasoning-модели до первого видимого символа («0 символов,
# блоков 0», инцидент агента 21.11). Свой потолок агент правит в llm.json.
DEFAULT_MAX_TOKENS = {"voice": 32768, "evaluator": 8192}

# Ошибки, на которых имеет смысл фолбэк (по имени класса — одинаковы у обоих SDK).
_FALLBACK_ERRORS = {
    "AuthenticationError", "RateLimitError", "APITimeoutError",
    "APIConnectionError", "InternalServerError", "TimeoutError",
}


class BrokenChannelError(RuntimeError):
    """Канал вернул не ответ. Общий предок двух РАЗНЫХ случаев — их нельзя мешать.

    Оба означают «фолбэк на другой фреймворк уместен», и только один из них означает
    «переспросить по тому же каналу безопасно». Различие живёт в потомках ниже.
    """


class EmptyResponseError(BrokenChannelError):
    """Пришло НИЧЕГО: ни текста, ни единого блока. Найдено живым 06.07: голос на gpt-5.5/
    relay молчал в пустоту (10/10 пустых), и фолбэк на glm не срабатывал, потому что
    _call_openai считал это успешным end_turn.

    ⭐ ЭТО РОВНО ТА ГРАНИЦА, ПОД КОТОРУЮ ОНА СОГЛАШАЛАСЬ 10.08 на повтор по своему каналу:
    «EmptyResponseError возникает только когда нет НИ текста, НИ блока; моё молчание так не
    выглядит никогда — оно едет либо тулом stay_silent, либо сентинелом-текстом, и то и
    другое непусто». Значит переспросить нечего поверх: её слова в этом ответе не было.
    Класс обязан оставаться настолько же узким, иначе согласие перестаёт покрывать код.
    """


    def __init__(self, *args, frame=None):
        super().__init__(*args)
        self._empty_frame = frame


class RunawayGenerationError(BrokenChannelError):
    """Relay ceiling: discard generated content, not actions already seen upstream."""
    code = 'runaway_generation'

    def __init__(self, message='runaway_generation', metrics=None, *, partial=None):
        import model_progress
        self.partial = partial
        self.metrics = model_progress.project(metrics)
        if message == 'runaway_generation' and self.metrics:
            counts = {k:self.metrics[k] for k in ('max_call_argument_bytes', 'longest_whitespace_run', 'attempt_ms', 'limits') if k in self.metrics}
            message += ': ' + json.dumps(counts, sort_keys=True)
        super().__init__(message)


class TornStreamError(BrokenChannelError):
    """Стрим НАЧАЛСЯ и оборвался ошибкой: что-то уже приехало, а finish_reason='error'.

    ⚠ 15.08. До сегодня этот случай носил имя EmptyResponseError и попадал в тот же повтор,
    хотя он ему прямо противоположен: здесь текст УЖЕ есть. Условие было дизъюнкцией
    (`stop_reason == "error" or (ни текста, ни блока)`), первый дизъюнкт срабатывал и при
    непустом тексте — в стриме сначала приезжают дельты, потом ошибка, — и повтор уходил
    ПОВЕРХ уже сказанного. Её согласие давалось на «повтор транспорта» при пустоте; здесь
    пустоты нет, и повторять по тому же каналу нельзя.

    Что приехало — не выбрасывается молча: кусок лежит в `.partial` (LLMResponse), чтобы
    следующий по пути мог решить его судьбу, а не узнать о нём из логов. Сегодня решает
    `chat()`: уходит на фолбэк-фреймворк (прежнее поведение этого случая) и НЕ переспрашивает
    свой канал. Отдать `.partial` наверх как готовую реплику нельзя: оборванная на полуслове
    фраза уезжала бы в Telegram как законченная — см. `_note_truncation`.

    Частый вид этого сбоя — codex-прокси, который «маскирует» апстрим-4xx/5xx под обычный
    чанк («Error: 400 …» в content). Такой текст не её, и в чат он не попадает: он уходит
    в сообщение ошибки, а ход идёт на фолбэк.
    """

    def __init__(self, message: str, partial=None):
        super().__init__(message)
        self.partial = partial

    @property
    def generation_started(self):
        partial = self.partial
        return isinstance(partial, LLMResponse) and bool(
            partial.text or partial.blocks or partial.continuation.get('payload')
            or _generation_observed(partial))


class RelayTerminalError(RuntimeError):
    """Реле назвало исход машинным кодом (`relay_terminal`) — это не ответ модели.

    25.09.2026. Реле подписки при исчерпанном лимите отдавало `finish_reason="error"` и
    английский текст «Both OpenAI subscriptions are currently unavailable…» ПРЯМО В
    content стрима. Движок читал это как оборванный стрим (TornStreamError), повторял,
    уходил на «фолбэк» в то же реле и в итоге показывал владельцу чужую диагностику как
    реплику агента. Под `RELAY_TYPED_TERMINAL=field` реле кладёт рядом с чанком
    структурный `relay_terminal` (код, слот, `resets_at`, попытки) — его читаем ДО
    choices и content, и он становится типизированной ошибкой.

    ⚠ НЕ потомок BrokenChannelError: повтор по тому же каналу здесь бессмыслен (лимит не
    рассосётся за секунду), а фолбэк уместен только на ДРУГОЙ эндпойнт — второе имя
    модели того же реле упирается в тот же счётчик.
    """

    code = "relay_terminal"

    def __init__(self, message: str, *, code: str = "", slot: str = "",
                 resets_at: float | None = None, attempts=None, synthetic: bool = False):
        super().__init__(message)
        if code:
            self.code = code
        self.slot = str(slot or "")
        self.resets_at = resets_at
        self.attempts = list(attempts or ())
        self.partial = None  # evidence from before the terminal; never a completed answer
        # Синтетический — поднят нами же по действующему удержанию эндпойнта, без
        # похода в реле: в brain-статистику как сбой не пишется.
        self.synthetic = bool(synthetic)


class QuotaExhaustedError(RelayTerminalError):
    """`subscription_window_exhausted`: окно подписки исчерпано до `resets_at`."""

    code = "subscription_window_exhausted"


class RelayNeedsLoginError(RelayTerminalError):
    """`subscription_needs_login`: подписка отвергла токены — нужен новый вход."""

    code = "subscription_needs_login"


class RelayUnavailableError(RelayTerminalError):
    """`subscriptions_unavailable`: слоты отказали по разным причинам (401 + лимит)."""

    code = "subscriptions_unavailable"


_RELAY_TERMINAL_CLASSES = {
    QuotaExhaustedError.code: QuotaExhaustedError,
    RelayNeedsLoginError.code: RelayNeedsLoginError,
    RelayUnavailableError.code: RelayUnavailableError,
}
#: Сколько держать эндпойнт закрытым, если реле не назвало час восстановления.
#: 15 минут — собственный cooldown роутера реле, а не догадка о вендоре.
QUOTA_HOLD_DEFAULT_SEC = float(os.getenv("PRAXIS_QUOTA_HOLD_SEC", "900") or 900)
#: Удержание эндпойнта: base_url (нормализованный) -> {"until", "code", "message",
#: "since", "framework"}. Пока действует — основная нога не зовётся, ход идёт на
#: запасного провайдера с ДРУГИМ эндпойнтом; истекло — пробуем снова.
_ENDPOINT_HOLD: dict[str, dict] = {}


def _endpoint_key(framework: str) -> str:
    """Адрес ноги для сравнения «то же реле или другое». Пусто — эндпойнт вендора."""
    try:
        base = str((_config().get("frameworks") or {}).get(framework, {}).get("base_url") or "")
    except Exception:
        base = ""
    return base.strip().lower().rstrip("/")


def _same_endpoint(framework_a: str, framework_b: str) -> bool:
    """Две ноги упираются в один эндпойнт — второй фреймворк лимит не обойдёт."""
    if framework_a == framework_b:
        return True
    a, b = _endpoint_key(framework_a), _endpoint_key(framework_b)
    return bool(a) and a == b


def _relay_terminal_of(chunk) -> dict | None:
    """`relay_terminal` из SSE-чанка реле (SDK кладёт незнакомые поля в model_extra)."""
    term = getattr(chunk, "relay_terminal", None)
    if term is None:
        extra = getattr(chunk, "model_extra", None)
        if isinstance(extra, dict):
            term = extra.get("relay_terminal")
    if term is None and isinstance(chunk, dict):
        term = chunk.get("relay_terminal")
    if term is None:
        return None
    if not isinstance(term, dict):
        term = {k: getattr(term, k, None)
                for k in ("code", "message", "slot", "resets_at", "resets_in_seconds", "attempts")}
    code = str(term.get("code") or "").strip()
    return dict(term, code=code) if code else None


def _terminal_error(term: dict) -> RelayTerminalError | None:
    """Типизированная ошибка по коду реле; коды апстрима (torn, upstream_error) остаются
    прежней механике (finish_reason=error → сторож ответа)."""
    cls = _RELAY_TERMINAL_CLASSES.get(str(term.get("code") or ""))
    if cls is None:
        return None
    resets_at = None
    try:
        if term.get("resets_at"):
            resets_at = float(term["resets_at"])
        elif term.get("resets_in_seconds") is not None:
            resets_at = _time.time() + max(0.0, float(term["resets_in_seconds"]))
    except (TypeError, ValueError):
        resets_at = None
    message = str(term.get("message") or cls.code)
    return cls(message, code=cls.code, slot=str(term.get("slot") or ""),
               resets_at=resets_at, attempts=term.get("attempts") or ())


def _hold_words(until: float | None) -> str:
    if not until:
        return "время восстановления неизвестно"
    try:
        # Её часы (`praxis_time`), не системный пояс: в контейнере он UTC, и «до 09:23»
        # означало бы 13:23 по Самаре (ревью 25.09, A1 F5).
        return "до " + praxis_time.local_from(float(until)).strftime("%H:%M")
    except (OverflowError, OSError, ValueError, TypeError):
        return "время восстановления неизвестно"


def _hold_endpoint(framework: str, err: RelayTerminalError) -> dict:
    """Закрыть эндпойнт ноги до `resets_at` (или на QUOTA_HOLD_DEFAULT_SEC) и записать
    состояние для окна: `memory/.state/quota.json`."""
    key = _endpoint_key(framework) or framework
    until = err.resets_at
    if isinstance(err, QuotaExhaustedError) and not until:
        until = _time.time() + QUOTA_HOLD_DEFAULT_SEC
    elif isinstance(err, RelayNeedsLoginError):
        # Вход делает владелец, и окно/служба перезапускают реле по маркеру за секунды:
        # держать 15 минут значило бы гонять ходы на запасного после уже сделанного
        # входа (A1 F8). Короткая пауза — и снова пробуем: реле отвечает мгновенно.
        until = until or (_time.time() + LOGIN_HOLD_SEC)
    elif not isinstance(err, QuotaExhaustedError):
        # Слоты отказали по-разному: само не восстановится — держим умеренно, чтобы не
        # долбить реле, но и не молчать вечно.
        until = until or (_time.time() + QUOTA_HOLD_DEFAULT_SEC)
    if isinstance(err, QuotaExhaustedError):
        words = "подписка исчерпана " + (
            _hold_words(err.resets_at) if err.resets_at
            else "— время восстановления неизвестно, попробую снова через %d мин"
            % max(1, int(QUOTA_HOLD_DEFAULT_SEC // 60)))
    elif isinstance(err, RelayNeedsLoginError):
        words = "подписка требует нового входа"
    else:
        # Словами по коду, а не английской диагностикой реле (A1 F3); её текст — в message.
        words = "подписки отказали по разным причинам (нужен вход / лимит)"
    hold = {"framework": framework, "endpoint": key, "code": err.code,
            "message": str(err)[:300], "slot": err.slot,
            "since": _time.time(), "until": until, "words": words}
    _ENDPOINT_HOLD[key] = hold
    _write_quota_state()
    return hold


#: Сколько держать эндпойнт после «нужен вход»: владелец входит, реле перезапускается по
#: маркеру за секунды — дальше пробуем каждую минуту.
LOGIN_HOLD_SEC = float(os.getenv("PRAXIS_LOGIN_HOLD_SEC", "60") or 60)
#: Без запасного на другом эндпойнте при действующем удержании в реле ходим не чаще
#: этого (A1 F4): не 30 отказов за час, а один пробный поход раз в пять минут.
HOLD_PROBE_EVERY_SEC = float(os.getenv("PRAXIS_HOLD_PROBE_SEC", "300") or 300)
_HOLD_JOURNALED: dict[str, tuple[str, float]] = {}


def _journal_hold_once(role: str, framework: str, held: dict) -> None:
    """Строка в дневник — при смене состояния (новое удержание или другой код), не на
    каждый ход (A1 F4: 30 ходов за час — 30 строк «подписка исчерпана»)."""
    key = str(held.get("endpoint") or framework)
    code = str(held.get("code") or "")
    prev = _HOLD_JOURNALED.get(key)
    now = _time.time()
    if prev and prev[0] == code and now - prev[1] < 1800:
        return
    _HOLD_JOURNALED[key] = (code, now)
    _journal("%s: %s (%s) — ходы идут на запасного провайдера, если он на другом "
             "эндпойнте" % (_ROLE_RU[role], held.get("words"), framework))


def _endpoint_hold(framework: str) -> dict | None:
    """Действующее удержание эндпойнта ноги или None (истёкшее снимается здесь же)."""
    key = _endpoint_key(framework) or framework
    hold = _ENDPOINT_HOLD.get(key)
    if not hold:
        return None
    if hold.get("until") and _time.time() >= float(hold["until"]):
        _ENDPOINT_HOLD.pop(key, None)
        _write_quota_state()
        return None
    return hold


def _release_endpoint(framework: str) -> None:
    key = _endpoint_key(framework) or framework
    if _ENDPOINT_HOLD.pop(key, None) is not None:
        _write_quota_state()


QUOTA_STATE_PATH = USAGE_PATH.parent / "quota.json"


def _write_quota_state() -> None:
    """Состояние удержаний — окну и панели. Никогда не роняет вызов."""
    try:
        QUOTA_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {"holds": list(_ENDPOINT_HOLD.values()), "at": _time.time()}
        tmp = QUOTA_STATE_PATH.with_name(".tmp-quota.json")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, QUOTA_STATE_PATH)
    except Exception:
        log.debug("quota.json не записался", exc_info=True)


def quota_state() -> dict:
    """Для STATE/окна: действующие удержания эндпойнтов, словами и с часом."""
    for key in list(_ENDPOINT_HOLD):
        hold = _ENDPOINT_HOLD[key]
        if hold.get("until") and _time.time() >= float(hold["until"]):
            _ENDPOINT_HOLD.pop(key, None)
    return {"holds": [dict(h) for h in _ENDPOINT_HOLD.values()]}


def _fallback_leg_elsewhere(rc: dict, fw: str) -> str:
    """Имя фреймворка запасной ноги, если она настроена и упирается в ДРУГОЙ эндпойнт;
    иначе пусто. Та же логика выбора `other`, что в chat()."""
    configured_fw = str(rc.get("framework") or fw)
    other = ((rc.get("fallback_framework") or "").strip()
             or ("openai" if _protocol(configured_fw) == "anthropic" else "anthropic"))
    if not (rc.get("fallback_model") or "").strip():
        return ""
    if _client_for(other) is None or _same_endpoint(fw, other):
        return ""
    return other

# Тестовый шов: {"anthropic": фейк, "openai": фейк}. Значение None = «не настроено».
_TEST_CLIENTS: dict[str, object] = {}

_CLIENTS: dict[str, tuple[tuple, object]] = {}   # framework -> ((base_url, key), sdk-клиент)
_CACHE: dict = {"mtime": None, "cfg": None}
_STATE: dict[str, dict] = {r: {"on_fallback": False, "last_error": ""} for r in ROLES}


@dataclass
class LLMResponse:
    """Нормализованный ответ модели (anthropic-форма блоков, независимо от фреймворка)."""
    text: str = ""
    blocks: list = field(default_factory=list)   # [{"type":"text"|"tool_use", ...}]
    stop_reason: str = "end_turn"                # "tool_use" | "end_turn" | "max_tokens" | ...
    usage: dict = field(default_factory=dict)    # {"in": int, "out": int}
    framework: str = ""
    model: str = ""
    # Local routing fact, not provider-reported usage: this logical call selected a
    # sighted replacement because the input contained pixels.
    vision: bool = False

    provider_observation: dict = field(default_factory=dict)
    continuation: dict = field(default_factory=dict)
    # Local selected configured connection ID, NOT a provider-reported physical
    # credential/account identity. Wire protocol and returned model stay separate.
    # Appended for positional compatibility; chat() binds it from its actual leg,
    # never a post-response config read. Low-level adapter calls leave it unknown.
    account_route: str = ""
    service_tier_requested: str | None = None
    service_tier: str | None = None
    final_seen: bool | None = None
    usage_seen: bool | None = None


def failure_facts(error: BaseException) -> dict:
    """Bounded protocol metadata. No exception messages, provider bodies or URLs."""
    facts = {}
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    if type(status) is int and 100 <= status <= 599:
        facts["http_status"] = status
    if getattr(error, "_attempt_fallback", False) is True:
        facts["fallback"] = True
        if getattr(error, '_primary_generation_started', False) is True:
            facts['primary_generation_started'] = True
    for name in ("model", "framework"):
        value = getattr(error, "_attempt_" + name, None)
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,120}", value) and "://" not in value:
            facts[name] = value
    partial = getattr(error, "partial", None) or getattr(error, "_empty_frame", None)
    if isinstance(partial, LLMResponse):
        if _generation_observed(partial):
            facts['generation_observed'] = True
            count = _partial_output_tokens(error)
            if count:
                facts['output_tokens'] = count
        facts.update(visible=bool(partial.text.strip()),
                     tools=sum(1 for b in partial.blocks if b.get("type") == "tool_use"),
                     fragments=sum(1 for b in partial.blocks if b.get("type") == "tool_use_fragment"),
                     final_seen=partial.final_seen, usage_seen=partial.usage_seen,
                     stop=partial.stop_reason if partial.stop_reason in
                     {"error", "end_turn", "tool_use", "max_tokens", "stop_sequence", "refusal"} else "other")
    return facts


@dataclass(frozen=True)
class Limits:
    # Bounded specialist loops only.  The main Praxis tool-loop does not consume this.
    max_tool_iters: int = 20


# --------------------------------------------------------------------------- #
#  Конфиг: миграция из env, атомарная запись, горячий подхват по mtime
# --------------------------------------------------------------------------- #

def _from_env() -> dict:
    """Собрать конфиг из env (миграция первого старта; .env остаётся бутстрапом транспорта)."""
    try:
        iters = max(1, min(300, int(os.getenv("PRAXIS_MAX_TOOL_ITERS", "20") or 20)))
    except ValueError:
        iters = 20
    return {
        "frameworks": {
            "anthropic": {"base_url": os.getenv("GLM_BASE_URL", "https://api.z.ai/api/anthropic"),
                          "api_key": os.getenv("GLM_API_KEY", "")},
            "openai": {"base_url": os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                       "api_key": os.getenv("OPENAI_API_KEY", "")},
        },
        "roles": {
            "voice": {"framework": "anthropic",
                      "model": os.getenv("GLM_VOICE_MODEL") or os.getenv("GLM_MODEL") or "glm-5.2",
                      "max_tokens": DEFAULT_MAX_TOKENS["voice"], "fallback_model": ""},
            "evaluator": {"framework": "anthropic",
                          "model": os.getenv("GLM_FIRSTPASS_MODEL")
                                   or os.getenv("GLM_GATEKEEPER_MODEL") or "glm-4.7",
                          "max_tokens": DEFAULT_MAX_TOKENS["evaluator"], "fallback_model": ""},
        },
        "limits": {"max_tool_iters": iters},
    }


def _normalize(cfg: dict) -> dict:
    """Дозаполнить пропуски дефолтами — конфиг руками/панелью не обязан быть полным."""
    base = _from_env()
    out = {"frameworks": {}, "roles": {}, "limits": dict(base["limits"])}
    supplied = cfg.get("frameworks") or {}
    for fw in dict.fromkeys((*FRAMEWORKS, *supplied)):
        cur = supplied.get(fw) or {}
        protocol = str(cur.get("protocol") or (fw if fw in FRAMEWORKS else ""))
        if protocol not in FRAMEWORKS:
            continue
        out["frameworks"][fw] = {"base_url": str(cur.get("base_url") or base["frameworks"].get(fw, {}).get("base_url") or ""),
                                 "api_key": str(cur.get("api_key") or ""), "protocol": protocol}
        for key in ("api_mode", "provider"):
            if cur.get(key):
                out["frameworks"][fw][key] = str(cur[key])
    for role in ROLES:
        cur = (cfg.get("roles") or {}).get(role) or {}
        d = base["roles"][role]
        fw = cur.get("framework") if cur.get("framework") in out["frameworks"] else d["framework"]
        try:
            mt = int(cur.get("max_tokens") or d["max_tokens"])
        except (TypeError, ValueError):
            mt = d["max_tokens"]
        out["roles"][role] = {"framework": fw, "model": str(cur.get("model") or d["model"]),
                              "max_tokens": mt, "fallback_model": str(cur.get("fallback_model") or "")}
        if str(cur.get("fallback_framework") or "").strip() in out["frameworks"]:
            out["roles"][role]["fallback_framework"] = str(cur.get("fallback_framework")).strip()
        # 19.08: ЕЁ фоновая ступень рассуждения (switch_brain action=reasoning).
        # Нормализация фиксированным набором ключей молча съедала бы её решение —
        # ровно класс HEADER_KEYS из реестра переноса днём раньше.
        effort = str(cur.get("reasoning_effort") or "").strip().lower()
        codex_role = str(out['frameworks'][fw].get('provider') or '').casefold() == 'relay'
        if codex_role and effort == 'none':
            pass  # Legacy saved preference means the model default, without a rewrite.
        elif effort in REASONING_EFFORTS or (codex_role and re.fullmatch(r'[a-z][a-z0-9_-]{0,31}', effort)):
            out["roles"][role]["reasoning_effort"] = effort
        tier = normalize_service_tier(cur.get("service_tier"))
        if tier is not None:
            out["roles"][role]["service_tier"] = tier
        # 09.09: зрячая замена текстовой модели на ход с изображением (vision_model) —
        # тот же класс: без строки здесь нормализация стирала бы ручку владельца.
        vision = str(cur.get("vision_model") or "").strip()
        if vision:
            out["roles"][role]["vision_model"] = vision
        # Framework/account-specific replacements. The legacy singular key stays
        # valid only for the configured primary leg; it must never leak to a
        # fallback using another framework/account.
        visions = cur.get("vision_models")
        if isinstance(visions, dict):
            clean_visions = {name: str(visions.get(name) or "").strip()
                             for name in out["frameworks"]
                             if str(visions.get(name) or "").strip()}
            if clean_visions:
                out["roles"][role]["vision_models"] = clean_visions
        # Perception changes are deploy migrations, never parse-time defaults.
        # Preserve only an explicitly authored boolean; absent stays legacy-off.
        if isinstance(cur.get("vision_prepass"), bool):
            out["roles"][role]["vision_prepass"] = cur["vision_prepass"]
    lim = cfg.get("limits") or {}
    try:
        out["limits"]["max_tool_iters"] = max(1, min(600, int(lim.get("max_tool_iters"))))  # 07.07: потолок 300->600, владелец хочет управлять сам
    except (TypeError, ValueError):
        pass
    # PASS 24 intentionally drops old evaluator/drift/window policy keys while normalizing.
    # They are neither hidden defaults nor compatibility vetoes.
    # PASS 9.1: опциональный прайс {"<model>": {"in_per_1m": X, "out_per_1m": Y}} — руками
    # в llm.json; без него панель честно показывает только токены. Пропускаем как есть,
    # чтобы запись конфига панелью не стирала блок.
    if isinstance(cfg.get("pricing"), dict):
        out["pricing"] = cfg["pricing"]
    # PASS 9.2: блок иммунитета (second_opinion — задел, дефолт false) — тоже пропускаем
    if isinstance(cfg.get("immune"), dict):
        out["immune"] = cfg["immune"]
    # Images are an independent resource, never a text/evaluator role.
    # Absent config stays disabled; deployment installs explicit values and receipt.
    if isinstance(cfg.get("clip_settings"), dict):
        out["clip_settings"] = {k: cfg["clip_settings"][k] for k in ("audio", "frames") if k in cfg["clip_settings"]}
    if isinstance(cfg.get("image_channel"), dict):
        out["image_channel"] = {key: str(cfg["image_channel"].get(key) or "") for key in ("base_url", "api_key")}
    if isinstance(cfg.get("images"), dict):
        import imagegen
        out["images"] = imagegen.normalize(cfg["images"])
    return out


def save_config(cfg: dict) -> None:
    """Атомарная запись конфига (tmp+replace), права 0600. Единственный писатель — панель/миграция."""
    cfg = _normalize(cfg)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:  # Windows/экзотика — не рельс, ключи и так вне git
        pass


def _journal(msg: str) -> None:
    """Строка ей в дневник (как selfdev): события канала — часть её честной непрерывности."""
    try:
        JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
        # ⚠ ДЕНЬ И ЧАС — ЕЁ, а не контейнера. `date.today()` и `datetime.now()` читают
        # СИСТЕМНЫЙ пояс, а в контейнере задан только PRAXIS_TZ: с 00:00 до 04:00 по
        # Самаре запись уходила во ВЧЕРАШНИЙ файл, а час внутри строки был UTC.
        # Имя файла и штамп строки берутся из ОДНОГО источника: иначе расхождение
        # переезжает внутрь файла, где его труднее заметить.
        p = JOURNAL_DIR / f"{praxis_time.day_key()}.md"
        if not p.exists():
            p.write_text(f"# {praxis_time.day_key()}\n\n", encoding="utf-8")
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"- {praxis_time.now():%H:%M} (s2) [канал] {msg}\n")
    except Exception:
        log.debug("journal llm не удался", exc_info=True)


def _diff_roles(old: dict, new: dict) -> list[str]:
    out = []
    if old.get("images") != new.get("images"):
        image = new.get("images") or {}
        out.append(f"изображения: {'включены' if image.get('enabled') else 'выключены'}, "
                   f"{image.get('model') or 'не настроены'}, качество {image.get('quality') or 'auto'}")
    for role in ROLES:
        o, n = (old.get("roles") or {}).get(role) or {}, (new.get("roles") or {}).get(role) or {}
        if (o.get("model"), o.get("framework")) != (n.get("model"), n.get("framework")):
            out.append(f"{_ROLE_RU[role]} {o.get('model')} → {n.get('model')} ({n.get('framework')})")
    return out


def _config_stamp():
    """Отпечаток файла конфига: время, размер и identity атомарно заменённого файла.

    Одного `st_mtime_ns` мало не в теории, а на этих машинах: шаг часов файла —
    миллисекунда на ext4 сервера и четыре в контейнере, замерено 28.08 (шесть
    записей подряд дают ДВА различных значения). Две записи внутри одного тика
    для кэша неразличимы, и чтение сразу после записи возвращает ПРЕЖНИЙ конфиг.

    Размер различает большинство правок внутри тика; identity файла закрывает и
    одинаковую длину после штатного ``tmp.replace``. Именно так это и ловилось:
    `test_relay_steps_project_to_glm_dialect` ставит ступени подряд, и `xhigh`
    (пять знаков) от `high` (четыре) кэш не отличал.

    ⚠ Это опирается на единственного штатного писателя ``save_config``, который
    всегда делает ``tmp.replace``. Внешняя перезапись *того же inode* с теми же
    временем и размером всё ещё неотличима; если такой писатель появится, ключ
    надо заменить на content hash или версию записи.

    ⚠⚠ И чего тут НЕ делать: заставить `save_config` обновлять кэш самому.
    Выглядит очевидным (писатель знает, что записал) и ломает её дневник:
    строка «мозг сменился» пишется, когда СМЕНУ ЗАМЕТИЛ `_config()`. Обновив
    кэш заранее, писатель лишает её уведомления о том, что мозг подменили.
    Пробовал 28.08 — `test_mtime_hot_reload_and_brain_change_journal` поймал.
    """
    try:
        st = CONFIG_PATH.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _config() -> dict:
    """Живой конфиг: перечитывается при смене отпечатка; нет файла — миграция из env."""
    snapshot = _BOUND_PROVIDER_CONFIG.get()
    if snapshot is not None:
        return snapshot
    mtime = _config_stamp()
    if mtime is None:
        if _CACHE["cfg"] is None or _CACHE["mtime"] is not None:
            # A first worker binds this exact route to its checkpoint. Give it
            # the same framework protocols that save_config and a cold reader see.
            _CACHE.update(mtime=None, cfg=_normalize(_from_env()))
            try:
                if os.environ.get('PRAXIS_LLM_READ_ONLY_CONFIG') != '1':
                    save_config(_CACHE["cfg"])
                _CACHE["mtime"] = _config_stamp()
                log.info("llm: конфиг мигрирован из env → %s", CONFIG_PATH)
            except OSError:
                log.warning("llm: конфиг из env не записался (работаю из памяти)", exc_info=True)
        return _CACHE["cfg"]
    if mtime == _CACHE["mtime"] and _CACHE["cfg"] is not None:
        return _CACHE["cfg"]
    try:
        stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        fresh = _normalize(stored)
    except Exception:
        log.warning("llm: llm.json не разобрался — работаю на последнем хорошем", exc_info=True)
        if _CACHE["cfg"] is None:
            _CACHE.update(mtime=mtime, cfg=_normalize(_from_env()))
        else:
            _CACHE["mtime"] = mtime
        return _CACHE["cfg"]
    if stored != fresh and os.environ.get('PRAXIS_LLM_READ_ONLY_CONFIG') != '1':
        # Normalisation is also the one-way migration boundary.  Retired
        # evaluator/drift/window policy must not linger in the durable file and
        # surprise a later process or operator merely because it is inert today.
        try:
            save_config(fresh)
            mtime = _config_stamp()
            log.info("llm: конфиг нормализован и устаревшие policy-поля удалены")
        except OSError:
            log.warning("llm: нормализованный конфиг не записался", exc_info=True)
    old = _CACHE["cfg"]
    if old is not None:
        for line in _diff_roles(old, fresh):
            _journal(f"мозг сменился: {line}")
            log.warning("llm: %s", line)
    _CACHE.update(mtime=mtime, cfg=fresh)
    return fresh


def web_search_backend() -> str | None:
    """Вернуть hosted-search backend, который реально умеет принять тул.

    z.ai использует Anthropic-shaped ``web_search_20250305``. Codex relay принимает
    Responses ``web_search`` через свой Chat-Completions compatibility edge, но это
    явная способность нашего деплоя: произвольному OpenAI-compatible URL такой тул
    посылать нельзя.
    """
    if os.getenv("PRAXIS_WEB_SEARCH", "0").lower() not in ("1", "true", "yes", "on"):
        return None
    try:
        framework = _config()["roles"]["voice"]["framework"]
    except Exception:
        return None
    if _protocol(framework) == "anthropic":
        return "anthropic"
    relay_native = os.getenv("PRAXIS_OPENAI_NATIVE_WEB_SEARCH", "0").lower()
    if _protocol(framework) == "openai" and relay_native in ("1", "true", "yes", "on"):
        return "openai"
    return None


def web_search_available() -> bool:
    """Единый источник правды для реального вызова и панели способностей."""
    return web_search_backend() is not None


def role_max_tokens(role: str) -> int:
    """Потолок токенов роли из конфига (для вызовов, которым нужен «размер голоса»)."""
    rc = (_config().get("roles") or {}).get(role) or {}
    try:
        return int(rc.get("max_tokens") or DEFAULT_MAX_TOKENS.get(role, 1024))
    except (TypeError, ValueError):
        return DEFAULT_MAX_TOKENS.get(role, 1024)


def limits() -> Limits:
    lim = _config().get("limits") or {}
    return Limits(max_tool_iters=int(lim.get("max_tool_iters", 20)))


def update_config(changes: dict) -> dict:
    """Слить изменения в конфиг (deep-merge по frameworks/roles/limits) и сохранить. -> новый конфиг.

    Путь ПИСАТЕЛЯ (панель/миграция/тесты): кэш обновляется напрямую, не через mtime —
    гранулярность файловых времён (Windows-тик ~15мс) не должна давать читать старое.
    Событие «мозг сменился» журналит ЧИТАТЕЛЬ (другой процесс) при mtime-перечитывании."""
    cfg = json.loads(json.dumps(_config()))  # глубокая копия
    for sect in ("frameworks", "roles"):
        for k, v in (changes.get(sect) or {}).items():
            if isinstance(v, dict):
                cfg.setdefault(sect, {}).setdefault(k, {}).update(v)
    if isinstance(changes.get("limits"), dict):
        cfg.setdefault("limits", {}).update(changes["limits"])
    if isinstance(changes.get("images"), dict):
        import imagegen
        cfg.setdefault("images", {}).update(imagegen.validate(changes["images"]))
    save_config(cfg)
    fresh = _normalize(cfg)
    try:
        _CACHE.update(mtime=_config_stamp(), cfg=fresh)
    except OSError:
        _CACHE.update(cfg=fresh)
    return fresh


def swap_fallback(role: str) -> dict:
    """06.07: поменять местами основную и запасную модели роли одним действием.

    chat() всегда считает fallback_model моделью ПРОТИВОПОЛОЖНОГО фреймворка от текущего —
    ручной свич framework в панели не переставлял model/fallback_model заодно, и после свича
    фолбэк бил в чужой протокол. Свап делает framework/model/fallback_model согласованными."""
    if role not in ROLES:
        raise ValueError(f"llm: неизвестная роль {role!r}")
    cfg = json.loads(json.dumps(_config()))
    rc = cfg["roles"][role]
    fb = (rc.get("fallback_model") or "").strip()
    if not fb:
        raise ValueError("нечего свапать — сначала задай fallback_model")
    other = (str(rc.get("fallback_framework") or "").strip()
             or ("openai" if _protocol(rc["framework"]) == "anthropic" else "anthropic"))
    primary = rc["framework"]
    rc["framework"], rc["model"], rc["fallback_model"] = other, fb, rc["model"]
    # свап меняет фреймворк местами — прибитый fallback_framework стал бы ложью
    rc["fallback_framework"] = primary
    save_config(cfg)
    fresh = _normalize(cfg)
    try:
        _CACHE.update(mtime=_config_stamp(), cfg=fresh)
    except OSError:
        _CACHE.update(cfg=fresh)
    _journal(f"{_ROLE_RU[role]}: своп основной/запасной ({other}/{fb})")
    return fresh


# --------------------------------------------------------------------------- #
#  Клиенты SDK (кэш на фреймворк; пересоздаются при смене base_url/ключа)
# --------------------------------------------------------------------------- #

def _openai_client(**options):
    from openai import OpenAI

    class WireClient(OpenAI):
        # The bundled SDK (3.35.1) coerces "7" to 7 before yielding an SSE
        # event. Keep that distinction on the parsed usage object only. SDK
        # copies made by with_options() preserve this subclass.
        def _process_response_data(self, *, data, **kwargs):
            parsed = super()._process_response_data(data=data, **kwargs)
            if isinstance(data, dict):
                nested = isinstance(data.get('response'), dict)
                raw = (data['response'] if nested else data).get('usage')
                if isinstance(raw, dict):
                    usage = getattr(getattr(parsed, 'response', None) if nested else parsed, 'usage', None)
                    for field in ('completion_tokens', 'output_tokens', 'prompt_tokens', 'input_tokens',
                                  'prompt_tokens_details', 'input_tokens_details'):
                        if field in raw and type(raw[field]) is not int and hasattr(usage, field):
                            object.__setattr__(usage, '_wire_' + field, raw[field])
            return parsed

    return WireClient(**options)


def _client_for(framework: str):
    """SDK-клиент фреймворка (или тестовый фейк). None — не настроен."""
    if framework in _TEST_CLIENTS:
        return _custody_client(_TEST_CLIENTS[framework])
    if os.environ.get("PRAXIS_TEST"):
        return None  # герметичность: в тестах сеть только через фейки (use_test_client)
    fw = (_config().get("frameworks") or {}).get(framework) or {}
    key, base_url = fw.get("api_key") or "", fw.get("base_url") or ""
    if not key:
        return None
    fp = (_protocol(framework), base_url, key)
    cached = _CLIENTS.get(framework)
    if cached and cached[0] == fp:
        return _custody_client(cached[1])
    if _protocol(framework) == "anthropic":
        import anthropic
        from urllib.parse import urlsplit
        # The Messages SDK appends /v1. Match the exact base accepted by
        # the model-list probe, without changing the saved key scope.
        address = urlsplit(base_url)
        if address.username or address.password or address.query or address.fragment:
            raise ValueError("Invalid Anthropic endpoint")
        base = base_url.rstrip("/")
        if address.hostname in {"api.kimi.com","api.kimi.ai"} and address.path.rstrip("/") == "/coding/v1":
            base = base[:-3]
        # Never forward a custom API key on redirects. The desktop probe also
        # requires the configured address to respond without redirection.
        factory = getattr(anthropic, "DefaultHttpxClient", None)
        options = {"http_client": factory(follow_redirects=False)} if factory else {}
        cli = anthropic.Anthropic(api_key=key, base_url=base, **options)
    else:
        cli = _openai_client(api_key=key, base_url=base_url)
    _CLIENTS[framework] = (fp, cli)
    return _custody_client(cli)


def configured(role: str = "voice") -> bool:
    """Есть ли живой канал для роли (ключ у её фреймворка / тестовый фейк)."""
    try:
        rc = (_config().get("roles") or {}).get(role) or {}
        return _client_for(rc.get("framework") or "anthropic") is not None
    except Exception:
        return False


# --------------------------------------------------------------------------- #
#  Трансляция anthropic-формы <-> openai-формы
# --------------------------------------------------------------------------- #

def system_text(system) -> str:
    """system-блоки (или строка) -> одна строка (cache_control отбрасывается)."""
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        return "\n\n".join(_system_block_texts(system))
    return str(system or "")


def _system_block_texts(system: list) -> list[str]:
    return [str(block.get("text", "")) for block in system if isinstance(block, dict)]


def _openai_strict_schema(schema: dict | None) -> dict:
    """OpenAI strict-mode (в т.ч. codex-relay) требует на КАЖДОЙ object-схеме: additionalProperties:
    false (ловили на recall, tools[0]) И required, перечисляющий ВСЕ ключи properties (ловили на
    remember, tools[1] — open_loop и другие опциональные поля не входили в required). Наши
    input_schema писаны под anthropic (там ничего из этого не нужно, required — только по-настоящему
    обязательные) — транслируем сюда, не трогая исходник. Поле, не бывшее required у anthropic,
    оборачивается в {anyOf: [<исходная схема>, {type: null}]} — модель явно шлёт null вместо
    пропуска ключа, сохраняя опциональность по смыслу; agent._voice отфильтровывает None перед
    вызовом тула, так что для самой реализации тула ничего не меняется. Рекурсивно — на случай
    вложенных object/array-схем."""
    s = dict(schema) if isinstance(schema, dict) else {"type": "object", "properties": {}}
    if s.get("type") == "object":
        props = s.get("properties") if isinstance(s.get("properties"), dict) else {}
        orig_required = set(s.get("required") or [])
        new_props = {}
        for k, v in props.items():
            fixed = _openai_strict_schema(v) if isinstance(v, dict) else v
            if k not in orig_required and isinstance(fixed, dict):
                fixed = {"anyOf": [fixed, {"type": "null"}]}
            new_props[k] = fixed
        s = dict(s, properties=new_props, required=list(new_props.keys()),
                **{"additionalProperties": False})
    items = s.get("items")
    if isinstance(items, dict):
        s = dict(s, items=_openai_strict_schema(items))
    return s


def tools_to_openai(tools: list | None) -> list | None:
    """Перевести функции и hosted web-search конкретного Codex relay."""
    if not tools:
        return None
    out = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "web_search":
            item = {"type": "web_search"}
            context_size = t.get("search_context_size")
            if context_size is not None:
                if context_size not in ("low", "medium", "high"):
                    raise ValueError("web_search.search_context_size must be low, medium, or high")
                item["search_context_size"] = context_size
            external = t.get("external_web_access")
            if external is not None:
                if not isinstance(external, bool):
                    raise ValueError("web_search.external_web_access must be boolean")
                item["external_web_access"] = external
            max_uses = t.get("max_uses")
            if max_uses is not None:
                if isinstance(max_uses, bool) or not isinstance(max_uses, int) or not 1 <= max_uses <= 10:
                    raise ValueError("web_search.max_uses must be an integer from 1 to 10")
                item["max_uses"] = max_uses
            out.append(item)
            continue
        if "input_schema" not in t:
            continue  # provider-specific server tool (например z.ai search)
        out.append({"type": "function", "function": {
            "name": t.get("name", ""), "description": t.get("description", ""),
            "parameters": _openai_strict_schema(t.get("input_schema"))}})
    return out or None


def tools_to_anthropic(tools: list | None) -> list | None:
    """Оставить Anthropic/function tools, отфильтровав relay-only hosted search.

    Последний tool в массиве получает cache_control: ephemeral, чтобы весь блок
    инструментных схем попал во второй cache breakpoint (первый — system-промпт).
    Это ~20-25k токенов, которые иначе платятся каждый ход заново.
    PRAXIS_PROMPT_CACHE=0 отключает (совместимо с _system в agent.py).
    """
    if not tools:
        return None
    out = [t for t in tools
           if isinstance(t, dict) and t.get("type") != "web_search"]
    if not out:
        return None
    if os.getenv("PRAXIS_PROMPT_CACHE", "1").lower() not in ("0", "false", "no"):
        last = dict(out[-1])
        last["cache_control"] = {"type": "ephemeral"}
        out[-1] = last
    return out


_VISION_MIME = {"image/jpeg", "image/png", "image/webp", "image/gif"}
_VISION_MAX_BYTES = int(float(os.getenv("PRAXIS_IMAGE_LLM_MB", "20")) * 1024 * 1024)


def _image_payload(block: dict) -> tuple[str, str]:
    """Канонический image-блок -> (mime, base64), единый для обоих адаптеров.

    Живой раннер передаёт проверенный MediaRef как {type:image,path,mime}. Форму source
    принимаем для совместимости с уже готовыми Anthropic-блоками и тестовыми вызовами.
    """
    source = block.get("source")
    if isinstance(source, dict) and source.get("type") == "base64":
        mime = str(source.get("media_type") or block.get("mime") or "").lower()
        data = str(source.get("data") or "")
        if mime not in _VISION_MIME or not data:
            raise ValueError("неподдерживаемый или пустой image-блок")
        if len(data) > ((_VISION_MAX_BYTES + 2) // 3) * 4 + 8:
            raise ValueError("изображение превышает локальный лимит")
        return mime, data
    path = Path(str(block.get("path") or ""))
    mime = str(block.get("mime") or block.get("media_type") or "").lower()
    if mime not in _VISION_MIME:
        raise ValueError(f"формат изображения {mime or '?'} не поддерживается моделью")
    try:
        size = path.stat().st_size
    except OSError as e:
        raise ValueError("файл изображения недоступен") from e
    if size <= 0 or size > _VISION_MAX_BYTES:
        raise ValueError("изображение пустое или превышает локальный лимит")
    return mime, base64.b64encode(path.read_bytes()).decode("ascii")


def messages_to_anthropic(messages: list, *, scope: str | None = None,
                       replay_thinking: bool = True) -> list:
    """Наша история -> Anthropic; локальные image/path превращаются в base64 source."""
    out: list[dict] = []
    for m in messages or []:
        replay = _replay(m, scope, "anthropic") if m.get("role") == "assistant" else None
        content = replay if replay is not None else m.get("content", "")
        message = {key: value for key, value in m.items()
                   if key not in ("provider_continuation", "continuation_unavailable")}
        if not isinstance(content, list):
            out.append(dict(message, content=content))
            continue
        blocks = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "image":
                mime, data = _image_payload(b)
                blocks.append({"type": "image", "source": {
                    "type": "base64", "media_type": mime, "data": data}})
            elif _is_image_block(b):
                raise ValueError("non-canonical image block reached anthropic adapter")
            elif isinstance(b, dict) and b.get("type") in SIGNED_THINKING_TYPES:
                # The exact provider tape carries its own route proof. Portable
                # history may carry legacy Kimi state only without an old route.
                if replay is not None or (replay_thinking and "provider_continuation" not in m
                                          and "continuation_unavailable" not in m):
                    blocks.append(b)
            else:
                blocks.append(b)
        out.append(dict(message, content=blocks))
    return out


def messages_to_openai(messages: list, *, scope: str | None = None) -> list:
    """Наша история (anthropic-форма, включая tool_use/tool_result) -> openai-сообщения."""
    out: list[dict] = []
    for m in messages or []:
        role, content = m.get("role", "user"), m.get("content", "")
        replay = _replay(m, scope, "chat_completions") if role == "assistant" else None
        if replay is not None:
            out.append(_wire_value(replay))
            continue
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        if role == "assistant":
            texts, calls = [], []
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    texts.append(str(b.get("text", "")))
                elif b.get("type") == "tool_use":
                    calls.append({"id": str(b.get("id", "")), "type": "function",
                                  "function": {"name": str(b.get("name", "")),
                                               "arguments": json.dumps(b.get("input") or {},
                                                                       ensure_ascii=False)}})
            msg: dict = {"role": "assistant", "content": "\n".join(t for t in texts if t) or None}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
            continue
        # user: tool_result-блоки становятся role=tool; image-блоки — Chat Completions
        # image_url с data URL. Текст без картинки оставляем строкой для совместимости.
        texts, multimodal = [], []
        has_image = False
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result":
                out.append({"role": "tool", "tool_call_id": str(b.get("tool_use_id", "")),
                            "content": str(b.get("content", ""))})
            elif b.get("type") == "text":
                text = str(b.get("text", ""))
                texts.append(text)
                multimodal.append({"type": "text", "text": text})
            elif b.get("type") == "image":
                mime, data = _image_payload(b)
                image_url: dict = {"url": f"data:{mime};base64,{data}"}
                detail = str(b.get("detail") or "").lower()
                if detail in ("low", "high", "original", "auto"):
                    image_url["detail"] = detail
                multimodal.append({"type": "image_url", "image_url": image_url})
                has_image = True
            elif _is_image_block(b):
                raise ValueError("non-canonical image block reached openai adapter")
        if has_image:
            out.append({"role": role, "content": multimodal})
        elif texts:
            out.append({"role": role, "content": "\n".join(texts)})
    return out


#: Ключ пометки «аргументы не прочитались как JSON». Здесь стояло `args = {}` — и для
#: руки, у которой все параметры опциональны (`check_email`, `my_agenda`,
#: `recent_turns`), пустой словарь это не ошибка, а ВЫПОЛНЕНИЕ ДРУГОГО ДЕЙСТВИЯ с
#: дефолтами: намерение модели исчезало без следа. На реле обрыв длинных `arguments`
#: реален, поэтому битый JSON теперь остаётся видимым фактом, а решение о нём
#: принимает тул-цикл, а не парсер.
MALFORMED_JSON_KEY = "__malformed_json__"
#: Сколько сырых знаков аргументов оставляем в пометке — для диагноза, не для хранения.
MALFORMED_JSON_KEEP = 2000


def is_malformed_json_input(call_input: object) -> bool:
    """Это блок, у которого аргументы не прочитались как JSON?"""
    return isinstance(call_input, dict) and MALFORMED_JSON_KEY in call_input


def _parse_critic_or_regular_args(raw):
    if getattr(_PROVIDER_ADMISSION.get(), 'review_wire', None) is not None:
        from forge_outcome import critic_object
        return critic_object(raw)
    return json.loads(raw)


def blocks_from_openai(msg) -> list:
    """openai message -> блоки anthropic-формы (text + tool_use, JSON-аргументы распарсены).

    Аргументы, которые не читаются как JSON-объект, НЕ подменяются пустым словарём:
    блок помечается `MALFORMED_JSON_KEY`, и исполнять его нечем (разбор — выше).
    """
    blocks: list[dict] = []
    text = getattr(msg, "content", None)
    if text:
        blocks.append({"type": "text", "text": str(text)})
    for tc in getattr(msg, "tool_calls", None) or []:
        fn = getattr(tc, "function", None)
        raw = getattr(fn, "arguments", "") or ""
        malformed = {MALFORMED_JSON_KEY: str(raw)[:MALFORMED_JSON_KEEP]}
        try:
            args = _parse_critic_or_regular_args(raw) if str(raw).strip() else (malformed if _PROVIDER_ADMISSION.get() else {})
        except Exception:
            args = malformed
        if not isinstance(args, dict):
            args = malformed
        blocks.append({"type": "tool_use", "id": str(getattr(tc, "id", "")),
                       "name": str(getattr(fn, "name", "")), "input": args})
    return blocks


# PASS: z.ai's web_search_20250305 emulation does NOT behave like real Anthropic's server tool
# (a single clean final text block). It returns the whole exchange inline as one response with
# content = [text(narrates the call, e.g. "🔍 Z.ai Built-in Tool... Executing on server..."),
# server_tool_use, text(dumps the RAW search-result JSON as "Output: ..."), tool_result,
# text(the actual clean synthesized answer)] — three "text"-typed blocks, two of them scaffolding.
# Naively joining every text block (as real Anthropic responses safely allow) leaked raw JSON into
# replies (observed live 05.07, see soul/skills/web_search_reader.md). An unrecognized block
# marks opaque server-side work. Only text after the LAST such block is genuine reply.
# When no such block is present (the overwhelming common case, incl. every existing client tool_use
# turn), this is a no-op and every text block is kept exactly as before.
# Thinking blocks are the replay state of a thinking model, not a server-tool
# boundary: every text stays, wherever the thinking stands (the mirror drops the
# text before a thinking block on models other than K3.1 Pro).
_KNOWN_BLOCK_TYPES = frozenset({"text", "tool_use", "thinking", "redacted_thinking"})
_SIGNED_THINKING_FIELDS = {"thinking": ("thinking", "signature"),
                           "redacted_thinking": ("data",)}
SIGNED_THINKING_TYPES = frozenset(_SIGNED_THINKING_FIELDS)


def _blocks_from_anthropic(resp, *, preserve_thinking: bool | None = None) -> list:
    if preserve_thinking is None:
        preserve_thinking = str(getattr(resp, "model", "") or "").strip().lower() == "k3.1-pro"
    known_types = _KNOWN_BLOCK_TYPES | SIGNED_THINKING_TYPES if preserve_thinking else _KNOWN_BLOCK_TYPES
    raw = getattr(resp, "content", None) or []
    last_opaque = -1
    for i, b in enumerate(raw):
        if getattr(b, "type", None) not in known_types:
            last_opaque = i
    blocks = []
    for i, b in enumerate(raw):
        t = getattr(b, "type", None)
        if t == "text":
            if i <= last_opaque:
                continue  # server-tool narration/raw-result scaffolding — not her voice
            blocks.append({"type": "text", "text": b.text})
        elif t == "tool_use":
            blocks.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
        elif preserve_thinking and t in SIGNED_THINKING_TYPES:
            fields = {key: getattr(b, key, None) for key in _SIGNED_THINKING_FIELDS[t]}
            # Only replay complete provider state; never synthesize a signature.
            if all(isinstance(value, str) and (key == "thinking" or value)
                   for key, value in fields.items()):
                blocks.append({"type": t, **fields})
    return blocks


def text_of(resp) -> str:
    """Текст ответа: понимает LLMResponse и сырые ответы anthropic-SDK (легаси-вызовы)."""
    if isinstance(resp, LLMResponse):
        return resp.text
    return "".join(b["text"] for b in _blocks_from_anthropic(resp)
                   if b["type"] == "text").strip()


# --------------------------------------------------------------------------- #
#  PASS 9.1: cost-meter — расход по ролям, копится в usage.json (STATE + панель «Расход»)
# --------------------------------------------------------------------------- #

def _usage_load() -> dict:
    try:
        data = json.loads(USAGE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}  # битый/нет — честный старт с нуля (это счётчик, не память)


def _add_coverage(bucket, usage):
    # Never upgrade old calls in an existing day to explicit cache misses.
    def count(key, n=1):
        bucket[key] = bucket.get(key, 0) + n
    count('measured_calls', int('in' in usage and 'out' in usage))
    paired = 'in' in usage and 'cache_read' in usage
    count('cache_known_calls', int(paired))
    if paired:
        count('cache_zero_calls', int(usage['cache_read'] == 0))
        count('cache_known_input', usage['in'] + usage['cache_read'] + usage.get('cache_creation', 0))
        count('cache_known_read', usage['cache_read'])
    if 'cache_read' in usage:
        count('cache_read', usage['cache_read'])
    if 'cache_creation' in usage:
        count('cache_creation', usage['cache_creation'])


def _usage_add(role: str, usage: dict, fallback: bool = False, model: str = "",
               vision: bool = False) -> None:
    """Прибавить успешный вызов. Ошибки записи НЕ роняют вызов модели — только debug-лог.

    PASS 18.5: model — по-модельный подразрез дня (день→роль→models→{in,out,calls}):
    панель ценит расход по ФАКТИЧЕСКОЙ модели, а не по текущей задним числом. Старые
    записи без models живы — формат обратносовместим.
    Известный допуск: read-modify-write из двух процессов (praxis и mailbot) без лока —
    редкие потерянные инкременты терпим, счётчик наблюдательный."""
    try:
        data = _usage_load()
        # ⚠ Сутки расхода — ЕЁ: иначе ночной расход ложится во вчерашний день,
        # а отсечка хранения срабатывает на четыре часа раньше срока.
        day = praxis_time.day_key()
        cutoff = praxis_time.day_key(praxis_time.today() - _dt.timedelta(days=USAGE_KEEP_DAYS))
        for k in [k for k in data if isinstance(k, str) and k < cutoff]:
            del data[k]  # ротация: 60 дней достаточно для панели и трендов
        # ⚠ Стамп ставится ТОЛЬКО новой записи. Запись, начатая старым кодом сегодня,
        # остаётся без схемы до конца суток: внутри неё семантики уже смешаны, и
        # никакая формула их не разделит. Ключ живёт ВНУТРИ записи роли, а не в дне:
        # день перебирают `.values()` и зовут `.get` — лишний скаляр рядом с ролями
        # уронил бы appetite и brain (там это ловится общим except и молча даёт ноль).
        d = data.setdefault(day, {}).setdefault(
            role, {"in": 0, "out": 0, "calls": 0, "fallback": 0, "schema": USAGE_SCHEMA})
        u_in = int((usage or {}).get("in", 0) or 0)
        u_out = int((usage or {}).get("out", 0) or 0)
        d["in"] = int(d.get("in", 0)) + u_in
        d["out"] = int(d.get("out", 0)) + u_out
        d["calls"] = int(d.get("calls", 0)) + 1
        d["fallback"] = int(d.get("fallback", 0)) + (1 if fallback else 0)
        if vision:
            d["vision"] = int(d.get("vision", 0)) + 1
        _add_coverage(d, usage or {})
        if model:
            # ⚠ ПОСЛЕДНИЙ РЕАЛЬНО ОТВЕТИВШИЙ. Замер 08.08: конфиг, манифест рельсов и
            # строка состояния втроём говорили `gpt-5.6-sol`, а из ста пятидесяти ходов
            # восемнадцать прошли на `gpt-5.6-terra`. Praxis честно пересказывала свой
            # кадр — неправду говорил кадр. Её слово: «формулировка "я на Sol" без
            # различения настроенного и наблюдённого действительно вводит меня в
            # заблуждение». Накопительная статистика по моделям была и раньше; не было
            # ФАКТА последнего ответа, а он, по её словам, не должен подменяться средним.
            d["last"] = {"model": str(model), "at": praxis_time.stamp(),
                         "vision": bool(vision)}
            m = d.setdefault("models", {}).setdefault(
                str(model), {"in": 0, "out": 0, "calls": 0, "schema": USAGE_SCHEMA})
            m["in"] += u_in
            m["out"] += u_out
            m["calls"] += 1
            if vision:
                m["vision"] = int(m.get("vision", 0)) + 1
            _add_coverage(m, usage or {})
        USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = USAGE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(USAGE_PATH)
    except Exception:
        log.debug("llm: usage не записался", exc_info=True)


def usage_days(n: int = 7) -> dict:
    """Расход за последние n дней: {день: {роль: {in,out,calls,fallback}}} (для панели)."""
    data = _usage_load()
    cutoff = praxis_time.day_key(praxis_time.today() - _dt.timedelta(days=max(0, n - 1)))
    return {day: v for day, v in sorted(data.items()) if isinstance(day, str) and day >= cutoff}


def usage_line() -> str:
    """Одна строка для STATE: расход основного и вспомогательного каналов за сегодня."""
    today = _usage_load().get(praxis_time.day_key()) or {}
    if not today:
        return ""

    def _k(v: int) -> str:
        return f"{v / 1000:.1f}к" if v >= 1000 else str(v)

    parts = []
    for role in ROLES:
        d = today.get(role)
        if not isinstance(d, dict) or not d.get("calls"):
            continue
        fb = f", фолбэков {d['fallback']}" if d.get("fallback") else ""
        # 02.08: не сырая пара r/c, а величина, которая действительно означает расход.
        # Кэшированный префикс провайдер уже держит; платит она за СВЕЖИЙ вход.
        #
        # ⚠ 27.08: прежняя строка делила `cr / in` и звала свежим `in − cr`. Это верно
        # ровно для openai, где `in` — ВЕСЬ промпт вместе с кэшем. У anthropic `in` —
        # только свежее, кэш лежит отдельно, и там `cr` бывает в пятнадцать раз больше
        # `in` (замер 26.08: glm `in` 849 137 при `cache_read` 13 205 312). Одна формула
        # поверх общего ведра занижала свежий вход в семь раз: 2,2 млн вместо 15,4 млн.
        # Со схемой 2 `in` везде значит одно — НЕ из кэша, — поэтому знаменатель полный:
        # `cr + in`, а свежее это сам `in`.
        cr = int(d.get("cache_read", 0))
        cc = int(d.get("cache_creation", 0))
        u_in = int(d.get("in", 0))
        if d.get("cache_known_calls") == d["calls"] and int(d.get("schema", 1)) >= USAGE_SCHEMA:
            total = cr + u_in
            share = f", кэш {100 * cr / total:.0f}%" if total else ""
            fresh = f", свежего входа {_k(u_in)}" if u_in else ""
            cache = f"{share}{fresh}"
            if cc:
                cache += f", записи в кэш {_k(cc)}"
        else:
            cache = ""
        parts.append(f"{_ROLE_RU[role]} {_k(int(d.get('in', 0)))}→{_k(int(d.get('out', 0)))} ток "
                     f"({d['calls']} выз.{fb}{cache})")
    return ", ".join(parts)


def pricing() -> dict:
    """Прайс из llm.json (опциональный, руками). Нет цен — панель показывает только токены."""
    p = _config().get("pricing")
    return p if isinstance(p, dict) else {}


# --------------------------------------------------------------------------- #
#  Вызовы фреймворков
# --------------------------------------------------------------------------- #

_OPENAI_COMPLETION_TOKENS_RE = re.compile(r"^(o\d|gpt-5)")


def _usage_field(usage, name):
    if isinstance(usage, dict):
        return usage.get(name)
    return getattr(usage, '__dict__', {}).get('_wire_' + name, getattr(usage, name, None))


@dataclass
class _OutputEvidence:
    """Cumulative observations, not deltas. A placeholder zero cannot undo output."""
    count: int | None = None
    hidden: bool = False

    def observe(self, value):
        if type(value) is int and value >= 0:
            if value or self.count is None:
                self.count = value
        elif isinstance(value, str) and re.fullmatch(r'[0-9]{1,20}', value) and int(value):
            # A compatibility server may stringify this counter. Enough to
            # fence replay, not a measured token count.
            self.hidden = True

    def apply(self, result):
        if self.hidden:
            result.provider_observation['hidden_output_received'] = True
        if self.count or (self.count == 0 and not self.hidden):
            result.usage['out'] = self.count
        else:
            result.usage.pop('out', None)
        return result


def _provider_action_observed(receipt):
    # Relay saw a hosted call even when its ID/status could not be projected.
    # Partial coverage alone (or an empty completion) makes no such claim.
    return bool(receipt.get('events')) or receipt.get('invalid_events') is True or receipt.get('truncated') is True


def _generation_observed(result):
    count = (result.usage or {}).get('out')
    return ((type(count) is int and count > 0)
            or _provider_action_observed(result.provider_observation or {})
            or (result.provider_observation or {}).get('hidden_output_received') is True)


def _partial_output_tokens(error):
    partial = getattr(error, 'partial', None)
    count = (getattr(partial, 'usage', None) or {}).get('out')
    return count if type(count) is int and count > 0 else 0


# ────────────────────── ОДИН сторож пустоты на все пути ──────────────────────
#
# ⚠ 15.08.2026. Контракт речи опирается на то, что пустой ответ модели ловится РАНЬШЕ
# цикла и не читается как «она решила замолчать». Проверка показала, что опора держалась
# на ОДНОМ пути из трёх:
#   * `_call_anthropic` не проверял пустоту ни одной строкой — собирал LLMResponse и отдавал
#     как есть, `stop_reason` по умолчанию 'end_turn'. Она может сама перевести голос на
#     anthropic рукой `switch_brain`, и опора исчезла бы МОЛЧА, без единого признака;
#   * `_call_openai` возвращал не-стриминговый ответ (единый объект с .choices[0].message)
#     РАНЬШЕ сторожа: любой openai-совместимый сервер с пустым message возвращался успешным
#     'end_turn';
#   * сам сторож был дизъюнкцией и путал два разных случая (см. TornStreamError).
# Поэтому сторож теперь один и зовётся на КАЖДОМ возврате обоих фреймворков.
#
# Explicit max_tokens is an incomplete generation, not an empty transport response.
# Preserve it even before the first visible block: server-side work may already have
# happened. The caller must persist its evidence and stop without success or replay.
# Other empty responses retain the existing narrow transport-retry contract.
def _guard_answer(out: LLMResponse, *, provider_error: str | None = None,
                  terminal: RelayTerminalError | None = None) -> LLMResponse:
    """Единственная проверка «это вообще ответ?». Возвращает ответ или поднимает свой класс."""
    if terminal is not None:
        terminal._openai_request_usage = out.usage
        if out.continuation.get('payload') or out.blocks or _generation_observed(out):
            out.stop_reason = 'error'
            terminal.partial = out
        raise terminal
    # An explicit SDK error frame is distinct from an empty physical read.
    # Preserve the original partial evidence even if it has no visible text.
    if provider_error is not None:
        raise TornStreamError(provider_error, partial=out)
    # An explicit budget stop is not transport emptiness, even if all tokens went
    # into hidden reasoning/server work. Retrying could repeat that work. Return
    # the incomplete response for the caller to persist and terminalize honestly.
    if str(out.stop_reason or "") == "max_tokens":
        return out
    has_answer = bool(out.text.strip()) or any(
        (b or {}).get("type") in {"tool_use", "tool_use_fragment"}
        for b in (out.blocks or ()))
    payload = out.continuation.get("payload")
    # Whitespace-only ordinary text carries no opaque provider state. Preserve
    # thinking/signature/unknown blocks on the non-retryable partial path.
    meaningful_payload = payload
    if out.continuation.get("format") == "anthropic" and isinstance(payload, list):
        meaningful_payload = [b for b in payload if not (
            isinstance(b, dict) and b.get("type") == "text"
            and not str(b.get("text") or "").strip()
            and set(b) <= {"type", "text"})]
    if (meaningful_payload or _generation_observed(out)) and (
            str(out.stop_reason or "") == "error" or not has_answer):
        # A normal terminal status does not make received opaque output empty.
        # Keep its evidence on the non-retryable partial-response path.
        raise TornStreamError(out.text[:200] or "provider output has no complete visible answer", partial=out)
    if not out.blocks and not out.text.strip():
        raise EmptyResponseError("пустой ответ (ни текста, ни инструмента)", frame=out)
    # ⚠ Три пути расходились ещё и ЗДЕСЬ, и это нашлось прогоном, а не глазами. Ответ из
    # одних пробелов на стриминговом пути был пустотой (`"".join(parts).strip()` съедал его
    # до нуля блоков), а на anthropic и на не-стриминговом openai проезжал наверх готовым
    # блоком без единого знака. Одно правило на три пути — значит и здесь одно: блок, в
    # котором нечего сказать, ответом не является. Инструмент — является всегда, даже без
    # текста: `stay_silent` это её решение, а не пустота канала.
    if not has_answer:
        raise EmptyResponseError("пустой ответ (блок есть, знаков в нём нет)", frame=out)
    if str(out.stop_reason or "") == "error":
        # Текст/блоки есть, но канал закончил ошибкой — оборванный стрим, НЕ пустота.
        log.warning("llm: стрим %s/%s оборван ошибкой уже после %d знаков и %d блоков — "
                    "это не пустой ответ, повтора по тому же каналу не будет",
                    out.framework or "?", out.model or "?", len(out.text or ""), len(out.blocks or ()))
        raise TornStreamError(out.text[:200] or "стрим оборван ошибкой", partial=out)
    return out


def _call_anthropic(cli, model: str, *, system, messages, tools, max_tokens, thinking,
                    reasoning_effort: str | None = None) -> LLMResponse:
    scope = _continuation_scope(cli, "anthropic", model)
    # K3.1 Pro: Preserved Thinking is always on and has no request `thinking`
    # field; the depth goes through output_config.effort and the signed blocks
    # come back on the wire (26.11).
    kimi = model.strip().lower() == "k3.1-pro"
    kw: dict = {"model": model, "max_tokens": max_tokens,
                "messages": messages_to_anthropic(messages, scope=scope,
                                          replay_thinking=kimi)}
    if system:
        kw["system"] = system
    anthropic_tools = tools_to_anthropic(tools)
    if anthropic_tools:
        kw["tools"] = anthropic_tools
    controls = _anthropic_controls(cli, model, thinking, reasoning_effort)
    if controls is None and kimi:
        # The model names Kimi whatever the host is, and its Messages contract holds:
        # an explicit budget is not sent as `thinking` (it only keeps the output ceiling),
        # the depth of the role goes through output_config.effort (low/high/max).
        controls = {}
        if thinking:
            kw["max_tokens"] = max(int(max_tokens), int(thinking) + 1024)
        elif reasoning_effort and str(reasoning_effort).strip().lower() in ("low", "high", "max"):
            kw["extra_body"] = {"output_config": {"effort": str(reasoning_effort).strip().lower()}}
    if controls is not None:
        kw.update(controls)
        if kw.get("thinking", {}).get("budget_tokens"):
            kw["max_tokens"] = max(int(max_tokens), int(thinking) + 1024)
        elif thinking and kimi:
            # No budget is sent for K3.1 Pro; the output ceiling keeps its room.
            kw["max_tokens"] = max(int(max_tokens), int(thinking) + 1024)
    elif thinking:
        kw["thinking"] = {"type": "enabled", "budget_tokens": int(thinking)}
        kw["max_tokens"] = max(int(max_tokens), int(thinking) + 1024)
    # PASS 10.0: всегда стримом — SDK кидает «Streaming is required for operations that
    # may take longer than 10 minutes» на больших max_tokens (ночные окна умирали, кап
    # сгорал впустую). get_final_message() возвращает тот же Message (blocks/usage/
    # stop_reason на месте). Фейки без .stream (легаси-тесты) идут через create.
    streamer = getattr(getattr(cli, "messages", None), "stream", None)
    if callable(streamer):
        import model_preview
        with streamer(**kw) as st:
            if model_preview.active() and callable(getattr(st, "__iter__", None)):
                # The window watches this call: read the deltas as they arrive. The
                # SDK accumulates the same events, so get_final_message is unchanged.
                model_preview.restart()
                names = {}
                for event in st:
                    etype = getattr(event, "type", "")
                    if etype == "content_block_start":
                        block = getattr(event, "content_block", None)
                        names[getattr(event, "index", None)] = getattr(block, "name", "") if getattr(block, "type", "") == "tool_use" else ""
                        continue
                    delta = getattr(event, "delta", None) if etype == "content_block_delta" else None
                    kind = getattr(delta, "type", "")
                    if kind == "text_delta":
                        model_preview.feed("text", getattr(delta, "text", None))
                    elif kind == "thinking_delta":
                        model_preview.feed("thinking", getattr(delta, "thinking", None))
                    elif kind == "input_json_delta" and names.get(getattr(event, "index", None)) == "reply":
                        model_preview.feed("reply_args", getattr(delta, "partial_json", None))
            resp = st.get_final_message()
    else:
        resp = cli.messages.create(**kw)
    usage = getattr(resp, "usage", None)
    output = _OutputEvidence()
    output.observe(_usage_field(usage, 'output_tokens'))
    _usage = {"schema": USAGE_SCHEMA}
    tokens = _usage_field(usage, "input_tokens")
    if type(tokens) is int and tokens >= 0:
        _usage["in"] = tokens
    # Anthropic cache metrics — видимость hit-rate и реальной экономии
    _cr = _usage_field(usage, "cache_read_input_tokens")
    _cc = _usage_field(usage, "cache_creation_input_tokens")
    if type(_cr) is int and _cr >= 0:
        _usage["cache_read"] = _cr
    # 13.09 (её reviewer на K1): ноль от провайдера — это «записи в кэш не было», и он
    # обязан доехать до леджера как 0, а не пропасть как «не сообщил» (-1). `if _cc:`
    # терял ровно это различие; проверяем на None, а не на истинность.
    if type(_cc) is int and _cc >= 0:
        _usage["cache_creation"] = _cc
    # Сторож общий с openai-путём: до 15.08 здесь его не было вовсе, и пустой ответ glm
    # уезжал наверх успешным 'end_turn' — то есть неотличимо от её решения промолчать.
    actual_model = str(getattr(resp, "model", None) or model)
    if actual_model != model:
        # Anthropic-compatible providers may accept one catalogue alias and serve another
        # model without an error. Preserve what the response says: usage/brain telemetry
        # downstream is explicitly defined as the actually observed backend, not config.
        log.warning("llm: запросила %s/%s, ответ пришёл от %s", "anthropic", model, actual_model)
    blocks = _blocks_from_anthropic(resp, preserve_thinking=kimi)
    return _guard_answer(output.apply(LLMResponse(
        text="".join(b["text"] for b in blocks if b["type"] == "text").strip(), blocks=blocks,
        stop_reason=str(getattr(resp, "stop_reason", None) or "error"),
        usage=_usage,
        framework="anthropic", model=actual_model,
        continuation={"scope": scope, "format": "anthropic",
                      "payload": _wire_value(getattr(resp, "content", None) or [])})))


_OPENAI_STOP = {"tool_calls": "tool_use", "stop": "end_turn", "length": "max_tokens"}


def _openai_reasoning_effort(thinking) -> str | None:
    """Бюджет thinking (токены, как у anthropic) -> ступень reasoning_effort релея.

    Релей по умолчанию шлёт effort=none (скорость), но когда код ЯВНО просит
    подумать (консолидация, ночные проходы) — глубина должна вернуться, иначе
    thinking на openai-пути так и остался бы молча съеденным."""
    if not thinking:
        return None
    budget = int(thinking)
    if budget <= 2048:
        return "low"
    if budget <= 8192:
        return "medium"
    return "high"


# Canonical role vocabulary, not a claim about every compatible endpoint.
# GLM and direct providers use max. The explicitly configured embedded relay has
# a narrower LOCAL integration policy; its retained donor binary is unqualified.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
EMBEDDED_RELAY_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")


class UnsupportedReasoningEffort(ValueError):
    """Local endpoint-policy refusal before SDK preparation, never a downshift."""

    def __init__(self, account: str, requested: str, supported=None):
        self.account = account
        self.requested = requested
        self.supported = tuple(supported) if supported is not None else EMBEDDED_RELAY_EFFORTS
        self.policy = "codex-model-catalog-v1"
        super().__init__(f"llm: account {account}: reasoning effort {requested!r} "
                         f"unsupported by local embedded-relay integration policy; "
                         f"supported: {', '.join(self.supported)}")


def _validate_endpoint_effort(account: str, thinking, reasoning_effort, model=None) -> None:
    spec = (_config().get("frameworks") or {}).get(account) or {}
    effort = _openai_reasoning_effort(thinking) or str(reasoning_effort or '').strip().lower()
    if str(spec.get("provider") or "").casefold() != "relay" or _protocol(account) != "openai" or not effort:
        return
    supported = EMBEDDED_RELAY_EFFORTS
    details = _catalog_models(account, spec)
    if details:
        row = details.get(str(model)) or {}
        levels = row.get('reasoning_efforts')
        if isinstance(levels, list):
            supported = tuple(level for level in levels if level in EMBEDDED_RELAY_EFFORTS)
    if effort not in supported:
        raise UnsupportedReasoningEffort(account, effort, supported)
# 25.08: проекция ступеней реле в словарь z.ai для glm-* (GLM-5.3: low/high/max,
# СЕРВЕРНЫЙ ДЕФОЛТ — max на каждый вызов; thinking обязателен и невыключаем,
# поэтому «none/minimal» глубже low не проецируются — выключить нечего).
_GLM_EFFORT = {"none": "low", "minimal": "low", "low": "low",
               "medium": "high", "high": "high", "xhigh": "max", "max": "max"}


def _is_glm(model: str) -> bool:
    return str(model or "").strip().lower().startswith("glm-")


def _effective_effort(thinking, role_effort) -> str | None:
    """Чья ступень едет в запрос. Явный thinking кода (просьба подумать в конкретном
    месте) сильнее фоновой ступени роли; ступень роли — ЕЁ рычаг (switch_brain
    action=reasoning), и неизвестное значение честно отбрасывается, а не угадывается."""
    explicit = _openai_reasoning_effort(thinking)
    if explicit:
        return explicit
    value = str(role_effort or "").strip().lower()
    return value if value in REASONING_EFFORTS else None


# Image capability is an allowlist. Unknown/empty names fail closed: passing pixels
# merely because a slug is unfamiliar is the dangerous direction. Keep the currently
# deployed GPT family and established Claude vision families sighted; for GLM retain
# only the explicitly verified shapes. glm-5.3v is not served by the provider catalog;
# glm-5.3-flash was verified sighted live (21.09, receipt in run d4cd73c0) and is
# allowlisted explicitly below — not as a default, but as a validated sighted slug.
# Keep each accepted family syntactically bounded. Prefix matching is not enough here:
# `gpt-5-text-only` or `claude-sonnet-text-only` must remain unknown and fail closed.
# GPT codenames are the sighted relay models actually deployed in this installation;
# the Claude shapes cover the established dated 3.x and numbered family slugs only.
# Established sighted families in deployment; cross-leg sighted relays are configured
# explicitly, e.g. roles.voice.vision_models = {"openai": "gpt-5.6-terra"}.
# One allowlist, two sibling files (helene/core ships as tree/llm.py; praxis/llm.py
# is its flat twin). They drifted in opposite directions and each green suite hid
# it: core knew the 2026-10-23 documented ids but not glm-5.4; praxis knew glm-5.4
# but had lost the ids (27b7fc8). Keep BOTH facts here, in both files, and pin
# them with test_vision_switch (sighted in both twins).
_SIGHTED_EXACT_IDS = frozenset({
    # glm-5.4: native image input on Z.ai Messages, live-verified 03.12.2026
    # (red/blue quadrants correct, 5x7 bitmap code read exactly, blank named blank;
    # one count error on 11 dense dots). Same family caveat as glm-5.3 applies to
    # glm-5.3 itself, which stays text-only below.
    'glm-5.4',
    # Official model/Anthropic-compatibility documentation checked 2026-10-23
    # (desk/docs/PROVIDER-SUPPORT.md). Exact IDs, not an assumption that every
    # compatible/local model supports vision.
    'gpt-5.4', 'minimax-m3.1-flash', 'minimax-m3', 'kimi-k3', 'deepseek-flash',
    'deepseek-v4-pro', 'qwen3.8-max',
})
_SIGHTED_GPT_RE = re.compile(
    r"(?i)^gpt-(?:4o(?:-mini)?|4\.\d+(?:-(?:mini|nano))?|"
    r"(?:5|6)(?:\.\d+)?-(?:sol|terra|luna|astra))$"
)
_SIGHTED_CLAUDE_RE = re.compile(
    r"(?i)^claude-(?:"
    r"3(?:[.-]\d+){0,2}-(?:sonnet|opus|haiku)(?:-\d{8})?|"
    r"(?:sonnet|opus|haiku)-\d+(?:-\d+)?(?:-\d{8})?"
    r")$"
)
_SIGHTED_GLM_V_RE = re.compile(r"(?i)^glm-\d+(?:\.\d+)?v(?:$|-flashx?$)")
# Live-verified 21.09.2026 by direct z.ai /api/anthropic probe (receipt run
# run-20260921T194915933494Z-d4cd73c0): glm-5.3-flash on this subscription DOES see
# pixels (200, correct red-square/blue-circle answer) while glm-5.3 and glm-4.5v
# hallucinate. flashx is NOT covered (1311, outside subscription).
_SIGHTED_GLM_FLASH_RE = re.compile(r"(?i)^glm-(?:4\.6|5(?:\.\d)?)-flash$")

# Бюджет изображений на ОДИН запрос по ногам (01.10). Числа из фактов, не из док:
# живые пробы glm-5.3-flash (рецепты desk-notes/evidence/UI-01.10/vision-canary-glm-*)
# — транспорт принимает и 10 картинок, но совместная точность падает с числом:
# 3 — стабильно, 4–5 — по одной ошибке, 10 — развал ответа. Кодекс-подписка
# закончилась, живой проверки openai-ноги больше нет: владельцем назначены
# статические 10 (спул и так даёт 10 на ход). ~5 МБ на картинку — общая прикидка
# обеих ног; крупнее — честным маркером, а не молчаливым отрезанием.
IMAGE_REQUEST_BUDGET: dict[str, int] = {"anthropic": 3, "openai": 10}
IMAGE_REQUEST_MAX_BYTES = 5 * 1024 * 1024
IMAGE_REQUEST_MAX_EDGE = 4096


def role_model(role: str = "voice") -> str:
    """Имя модели роли по конфигу (без ротации каталога): для честных сообщений в кадре."""
    try:
        return str(_config()["roles"][role].get("model") or "")
    except Exception:
        return ""


def accepts_images(role: str = "voice", model: str | None = None) -> bool:
    """Whether a model is in a deliberately verified sighted family."""
    name = str(model if model is not None else role_model(role) or "").strip()
    return bool(
        name.casefold() in _SIGHTED_EXACT_IDS
        or _SIGHTED_GLM_V_RE.fullmatch(name)
        or _SIGHTED_GLM_FLASH_RE.fullmatch(name)
        or _SIGHTED_GPT_RE.match(name)
        or _SIGHTED_CLAUDE_RE.match(name)
    )


def _catalog_has_model(framework: str, model: str) -> bool:
    """Validate against a known catalog; an unavailable catalog is not authorization."""
    available = _available_models(framework)
    return bool(available) and model in available


def _catalog_vision_candidates(framework: str) -> list[str]:
    """Sighted models actually served by a framework's catalog, most recent first.

    A missing/unavailable catalog returns [] — an unavailable catalog is not
    authorization (fail-closed, same rule as `_catalog_has_model`).
    """
    available = _available_models(framework)
    if not available:
        return []
    sighted = [m for m in available if accepts_images(model=m)]
    sighted.sort(key=_model_version_key, reverse=True)
    return sighted


def _model_version_key(model: str) -> tuple:
    """Numeric (major, minor) of a slug for version ordering; unknowns sort lowest."""
    m = re.match(r"(?i)^[a-z]+-(\d+)(?:\.(\d+))?", str(model or ""))
    if not m:
        return (-1, -1)
    return (int(m.group(1)), int(m.group(2) or 0))


def vision_model(role: str = "voice", model: str | None = None,
                 framework: str | None = None) -> str:
    """Validated sighted replacement for one effective framework/account leg.

    ``vision_models.<framework>`` is the cross-leg configuration. The legacy
    ``vision_model`` belongs only to the role's configured primary framework.
    There is NO hardcoded default anymore (glm-5.3-flash is retired as a default):
    without an explicit configuration the first sighted model of the requested
    framework's catalog is used (catalog is authority; provider does not list
    glm-5.3v — that mapping belongs in config, not in code), otherwise the
    OpenAI leg's catalog, otherwise fail closed with "".
    Catalog absence, a text-only/unknown candidate, or a missing catalog fails closed.
    """
    name = str(model if model is not None else role_model(role) or "").strip()
    if not name or accepts_images(model=name):
        return ""
    try:
        rc = _config()["roles"][role]
    except Exception:
        return ""
    primary_fw = str(rc.get("framework") or "")
    fw = str(framework or primary_fw)
    configured = ""
    by_framework = rc.get("vision_models")
    if isinstance(by_framework, dict):
        configured = str(by_framework.get(fw) or "").strip()
    if not configured and fw == primary_fw:
        configured = str(rc.get("vision_model") or "").strip()
    if configured:
        # An explicit choice is binding: no catalog-only substitution under it.
        if not accepts_images(model=configured):
            return ""
        return configured if _catalog_has_model(fw, configured) else ""
    # No explicit configuration: catalog-driven cross-leg pick, current framework first.
    for leg in (fw, "openai"):
        for candidate in _catalog_vision_candidates(leg):
            return candidate
    return ""


def can_see(role: str = "voice") -> bool:
    """Will pixels reach the configured primary model or a validated replacement?"""
    try:
        rc = _config()["roles"][role]
        framework = str(rc.get("framework") or "")
        model = _resolve_model(framework, str(rc.get("model") or ""))
    except Exception:
        return False
    return accepts_images(model=model) or bool(vision_model(role, model, framework))


_IMAGE_BLOCK_TYPES = frozenset({"image", "image_url", "input_image"})
_DATA_IMAGE_RE = re.compile(r"^data:([^;,]+);base64,([A-Za-z0-9+/=\r\n]+)$")


def _is_image_block(block) -> bool:
    return isinstance(block, dict) and str(block.get("type") or "") in _IMAGE_BLOCK_TYPES


def _has_image_blocks(messages) -> bool:
    """Detect every image block shape accepted by either transport adapter."""
    return any(_is_image_block(block)
               for message in (messages or []) if isinstance(message, dict)
               for block in ([*message.get("content", [])]
                             if isinstance(message.get("content"), list) else ()))


def _omit_image_blocks(messages, model: str):
    """Copy the tape and replace every image-bearing block with a payload-free fact."""
    marker = (f"[image omitted before model call: {model or 'text-only model'} "
              "does not accept images and no valid sighted replacement is configured; "
              "NO pixels are available, so do not describe them]")
    out = []
    for message in messages or []:
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            out.append(message)
            continue
        blocks = [({"type": "text", "text": marker} if _is_image_block(block) else block)
                  for block in message["content"]]
        out.append(dict(message, content=blocks))
    return out


def _canonicalize_image_blocks(messages):
    """Convert adapter-native image_url/input_image blocks to canonical images.

    Only data URLs are accepted here: remote URL fetching is not an adapter feature and
    must not be introduced implicitly. Invalid native shapes remain image-bearing and
    will be removed if the effective route is text-only; sighted calls reject them
    locally rather than forwarding an unnormalised payload.
    """
    out = []
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            out.append(message)
            continue
        blocks = []
        for block in content:
            if not _is_image_block(block) or block.get("type") == "image":
                blocks.append(block)
                continue
            raw = block.get("image_url")
            if isinstance(raw, dict):
                raw = raw.get("url")
            raw = str(raw or block.get("url") or "")
            match = _DATA_IMAGE_RE.fullmatch(raw)
            if not match:
                raise ValueError("image_url/input_image must contain a base64 data image")
            blocks.append({"type": "image", "source": {
                "type": "base64", "media_type": match.group(1).lower(),
                "data": match.group(2).replace("\r", "").replace("\n", ""),
            }})
        out.append(dict(message, content=blocks))
    return out


# ======================================================================================
# УЗКИЙ ВЗГЛЯД: одно обращение к зрячей модели вместо целого кадра.
#
# ЗАМЕР 16.09, комната <private-root-room>, ход с картинкой. Сейчас пиксели едут внутри её
# ОБЫЧНОГО кадра, и весь кадр уходит в зрячую модель:
#
#     схемы рук        75 612 знаков
#     system           22 342
#     эпоха E          26 820
#     лента            37 313
#     живой хвост      34 682
#     ИТОГО           196 770 знаков текста — чтобы посмотреть на одну картинку
#
# У зрячей модели свой префикс кэша, и ходы с картинкой редки, поэтому он почти всегда
# холодный. Счёт за сутки без астры: 10 ходов из 32 съели 471 693 свежих токена — ПОЛОВИНУ
# всего свежего. Каждый такой ход платит дважды: полный кадр во flash и остывший возврат.
#
# ЧТО ДЕЛАЕТ РЫЧАГ. Перед маршрутизацией пиксели уходят зрячей модели ОДНИМ узким
# обращением: только картинка и просьба описать, без её ленты, досье, хвоста и ста одной
# руки. Ответ встаёт в кадр текстом на место картинки, и её собственный ход идёт дальше на
# её модели, с полным контекстом и по тёплому префиксу.
#
# ⚠ ЧТО ЭТО МЕНЯЕТ ДЛЯ НЕЁ, ВСЛУХ. Под рычагом она пикселей больше НЕ ВИДИТ — она читает
# описание, сделанное другой моделью. Это обмен, а не чистый выигрыш: сейчас на ходе с
# картинкой она видит сама, но отвечает более слабой моделью; под рычагом отвечает своей,
# но глазами чужими. Подменённый блок говорит об этом прямо, чтобы она не приняла описание
# за собственное зрение.
#
# Издание: явно настроенный узкий взгляд сохраняет голос за её моделью. Если
# описание сорвалось, ни основная, ни запасная нога не получают пиксели/весь кадр:
# слепой голос получает явный маркер, а ответ отмечается как не видевший пикселей.
# Отсутствие vision_prepass оставляет старую маршрутизацию. Менять default вправе
# только миграция профиля с её видимым receipt; env 0/1 — отдельный явный override.
VISION_PREPASS_LEVER = "PRAXIS_VISION_PREPASS"
#: Защита от рекурсии: узкий вызов идёт через тот же `chat`, и второй раз смотреть нечего.
_IN_VISION_PREPASS = _cv.ContextVar("praxis_vision_prepass", default=False)
#: Потолок описания. Одна картинка — это абзац-другой, а не сочинение.
VISION_PREPASS_MAX_TOKENS = 1200

_VISION_PREPASS_SYS = (
    "You are the sighted leg of one agent. You get ONE image and nothing else from its "
    "context: no conversation, no people, no history. Describe only what is actually "
    "visible — objects, layout, colours, UI state, numbers — and transcribe every piece of "
    "text verbatim in its own language. Do not guess who sent it or why. If the image is "
    "unreadable or empty, say exactly that."
)
_VISION_PREPASS_ASK = "Опиши, что на этой картинке, и дословно перепиши весь текст на ней."

#: 05.10: глубина мышления узкого взгляда. Описание картинки — не её собственная мысль,
#: и glm-«high» роли voice не имеет права съедать потолок 1200 изнутри: за один вечер
#: 04.10 26 описаний были обрезаны до нуля или полуслова именно так.
VISION_PREPASS_EFFORT = "low"
#: 05.10: кэш описаний по контенту картинки. Одна и та же картинка в ленте комнаты
#: пересматривалась КАЖДОЙ итерацией хода (100 описаний одних и тех же стикеров за вечер):
#: файловый идемпотентный кэш под memory/.state, TTL честный — контент меняется редко,
#: но вечный кэш описаний лгал бы о комнате, где картинку заменили.
# 05.10: v2 — смена файла после гномьего ревью: в старом могли лежать записи,
# подписанные запрошенной моделью, а снятые другой (блокер №2), и «NO pixels»-тексты
# (блокер №1). Кэш — не память: чистый старт дешевле вычитания легаси.
VISION_PREPASS_CACHE = MEM_DIR / ".state" / "vision_prepass_cache_v2.json"
VISION_PREPASS_TTL_SEC = 14 * 24 * 3600


def _vision_cache_load() -> dict:
    try:
        raw = json.loads(VISION_PREPASS_CACHE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return {}


def _vision_cache_save(cache: dict) -> None:
    tmp_name: str | None = None
    try:
        VISION_PREPASS_CACHE.parent.mkdir(parents=True, exist_ok=True)
        # 05.10 (гном-ревью, неблокирующее): уникальный tmp вместо общего файла —
        # параллельные ходы с картинками не дерутся за один vision_prepass_cache.tmp
        # и не шумят WARNING-трейсбеками на os.replace.
        fd, tmp_name = tempfile.mkstemp(dir=str(VISION_PREPASS_CACHE.parent),
                                        prefix="vision_prepass_cache.",
                                        suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(cache, ensure_ascii=False))
        os.replace(tmp_name, VISION_PREPASS_CACHE)
        tmp_name = None
    except Exception:
        log.warning("узкий взгляд: кэш описаний не записан", exc_info=True)
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _vision_block_key(block: dict, model: str = "") -> str:
    """Стабильный ключ контента картинки: (модель, mime, пиксели).

    Модель входит в ключ: маркер подмены называет зрячую модель, и текст из кэша
    обязан быть снят именно ею — смена зрячей модели не подаёт чужое описание
    под новым именем.

    05.10 (гном-ревью, блокер): прежний ключ читал только block["source"], а живой
    прод-путь подаёт картинки в path-форме (фото из чата, computer-observe) — все
    они коллапсировали в ОДИН ключ, и вторая картинка получала чужое описание, ни
    разу не увидев зрячую модель. Ключ строится по фактическому контенту через
    _image_payload: path- и base64-форма одной картинки дают один ключ, разные
    файлы — разные. Контент недоступен — пустой ключ: под него ничего не пишется
    (chat() падает тем же чтением), читать нечего, prepass честно отступает.
    """
    payload = ""
    try:
        mime, data = _image_payload(block)
        payload = mime + "\x00" + data
    except Exception:
        pass
    if not payload:
        # 05.10 (гном-ревью, блокер №3): контент недоступен — общий сентинел, не
        # sha1(model+"\x00"): файл может появиться между ключом и chat(), и разные
        # картинки не должны склеиваться общим «пустым» ключом. Под сентинел никто
        # не пишет и никто не читает — prepass честно отступает (см. _look_once).
        return _VISION_UNAVAILABLE_KEY
    return hashlib.sha1(
        (str(model or "") + "\x00" + payload).encode("utf-8", "replace")
    ).hexdigest()


# Ключ недоступного контента: под него не пишется и не читается ничего.
_VISION_UNAVAILABLE_KEY = hashlib.sha1(b"__pixels_unavailable__").hexdigest()


def _vision_cache_get(key: str) -> str | None:
    """Описание из кэша; None — мимо (или протухло). Неудачные описания не кэшируем."""
    hit = _vision_cache_load().get(key)
    if not isinstance(hit, dict):
        return None
    # 05.10 (гном-ревью, блокер №4): одна битая запись ("ts": "2026-10-05") не имеет
    # права валить ход с картинкой: float() вне try убивал chat(). Битая ts = промах.
    try:
        ts = float(hit.get("ts") or 0)
    except (TypeError, ValueError):
        return None
    text = str(hit.get("text") or "")
    if not text or (_time.time() - ts) > VISION_PREPASS_TTL_SEC:
        return None
    if text.startswith(_NO_PIXELS_RESPONSE):
        # 05.10 (гном-ревью раунд-3, блокер №1): отравленная запись (не-описание)
        # читается как промах — какой бы путь её ни записал. ПРЕФИКСНЫЙ тест:
        # _mark_no_pixels_response ставит маркер В НАЧАЛО ответа; честное описание
        # скриншота может ЦИТИРОВАТЬ сентинел в середине (промпт сам требует
        # «дословно перепиши весь текст») — подстрочный тест отверг бы его.
        return None
    return text


def _vision_cache_put(key: str, text: str) -> None:
    if not text:
        return
    cache = _vision_cache_load()
    cache[key] = {"text": text[:6000], "ts": _time.time()}
    # 05.10: кэш живёт в одном файле и только растёт, если не чистить. При записи
    # выметаем протухшее и ограничиваем объём: редкая запись — дешёвая уборка,
    # частая — сама не даст файлу разжиреться.
    now = _time.time()
    def _ts(v):
        try:
            return float(v.get("ts") or 0)
        except (TypeError, ValueError):
            return 0.0
    cache = {k: v for k, v in cache.items()
             if isinstance(v, dict) and now - _ts(v) <= VISION_PREPASS_TTL_SEC}
    if len(cache) > 2000:
        keep = sorted(cache.items(), key=lambda kv: -_ts(kv[1]))[:2000]
        cache = dict(keep)
    _vision_cache_save(cache)


def vision_prepass_enabled(role: str = "voice") -> bool:
    """Explicit env override, then durable role setting; absent means legacy-off."""
    value = str(os.environ.get(VISION_PREPASS_LEVER) or "").strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return _config()["roles"][role].get("vision_prepass") is True


def _vision_prepass_marker(model: str, text: str) -> str:
    # 05.10 (гном-ревью, блокер №2): маркер обязан называть модель, которая ФАКТИЧЕСКИ
    # смотрела. Раньше сюда приходило запрошенное имя, а описание снимала другая
    # (фолбэк-нога) — текст подавался под чужим именем.
    return ("[эту картинку посмотрела зрячая модель " + str(model or "?")
            + " отдельным узким обращением: твоего кадра она не видела, и пикселей в "
            "ЭТОМ кадре нет — ниже её описание, а не твоё зрение]\n" + text)


def _describe_images_narrowly(role: str, framework: str, model: str, messages):
    """Заменить блоки-картинки описанием, снятым одним узким обращением к зрячей модели.

    Возвращает (лента, сколько описано). Ноль описанных — исходная лента;
    вызывающий код издания удаляет из неё пиксели при неудаче помощника.
    """
    if not _has_image_blocks(messages) or _IN_VISION_PREPASS.get():
        return messages, 0
    if accepts_images(model=model):
        return messages, 0            # её модель и так зрячая — смотреть нечем помогать
    sighted = vision_model(role, model, framework)
    if not sighted:
        return messages, 0
    try:
        canonical = _canonicalize_image_blocks(messages)
    except Exception:
        log.warning("узкий взгляд: картинка не привелась к канону — смотрю как раньше",
                    exc_info=True)
        return messages, 0
    out, described = [], 0
    token = _IN_VISION_PREPASS.set(True)
    try:
        for message in canonical:
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list) or not any(_is_image_block(b) for b in content):
                out.append(message)
                continue
            blocks = []
            for block in content:
                if not _is_image_block(block):
                    blocks.append(block)
                    continue
                text, author = _look_once(role, sighted, block)
                if not text:
                    # All-or-nothing: no partial visual account is promoted as complete.
                    return messages, 0
                blocks.append({"type": "text",
                               "text": _vision_prepass_marker(author, text)})
                described += 1
            out.append(dict(message, content=blocks))
    finally:
        _IN_VISION_PREPASS.reset(token)
    return (out, described) if described else (messages, 0)


def _look_once(role: str, sighted: str, block: dict) -> tuple[str, str]:
    """Одно обращение к зрячей модели: (описание, модель-автор). Пусто — не вышло.

    05.10: кэш по контенту (одна картинка в ленте — одно описание за TTL) и явная
    глубина мышления low — вспомогательный вызов не наследует glm-«high» роли voice,
    иначе мышление съедает потолок 1200 изнутри и описание режется до нуля.
    """
    key = _vision_block_key(block, sighted)
    if key == _VISION_UNAVAILABLE_KEY:
        # 05.10 (гном-ревью, блокер №3): контент недоступен — читать нечего и писать
        # некуда; картинка поедет прежним путём (зрячая подмена или честное снятие).
        return "", ""
    cached = _vision_cache_get(key)
    if cached is not None:
        return cached, sighted
    try:
        answer = chat(role, system=_VISION_PREPASS_SYS,
                      messages=[{"role": "user", "content": [
                          block, {"type": "text", "text": _VISION_PREPASS_ASK}]}],
                      max_tokens=VISION_PREPASS_MAX_TOKENS, model=sighted,
                      reasoning_effort=VISION_PREPASS_EFFORT)
    except Exception:
        log.warning("узкий взгляд упал — голос получит маркер без пикселей", exc_info=True)
        return "", ""
    text = str(getattr(answer, "text", "") or "").strip()
    if not text or text.startswith(_NO_PIXELS_RESPONSE):
        # 05.10 (гном-ревью раунд-3, блокер №1): не-описание («NO pixels…» в начале)
        # не имеет права стать кэшированным описанием. ПРЕФИКСНЫЙ тест: маркер ставится
        # в начало ответа; честное описание, цитирующее сентинел в середине, проходит.
        log.warning("узкий взгляд вернул пустое/без пикселей — голос получит маркер")
        return "", ""
    if str(getattr(answer, "stop_reason", "")) == "max_tokens":
        # Обрезанное описание хуже, чем поездка прежним путём: полукадр «на картинке
        # слева виден фрагм» хуже честного маркера. Не кэшируем и отступаем.
        log.warning("узкий взгляд обрезан потолком (%d симв.) — голос получит маркер, "
                    "обрезок не кэширую", len(text))
        return "", ""
    # 05.10 (гном-ревью, блокер №2): ключ и маркер — по модели, которая ФАКТИЧЕСКИ
    # ответила (resp.model после возможной ротации), иначе описание ляжет под чужим
    # именем и переживёт смену зрячей модели.
    answered = str(getattr(answer, "model", "") or "").strip() or sighted
    actual_key = key if answered == sighted else _vision_block_key(block, answered)
    _vision_cache_put(actual_key, text)
    return text, answered


def _route_image_leg(role: str, framework: str, model: str, messages, image_stats=None):
    """Return (effective_model, leg_messages, substituted, omitted) for one leg."""
    if not _has_image_blocks(messages):
        return model, messages, False, False
    if accepts_images(model=model):
        prepared = _sighted_messages(framework, messages, image_stats)
        return model, prepared, False, not _has_image_blocks(prepared)
    replacement = vision_model(role, model, framework)
    # ⚠ 20.09.2026. Замена должна принадлежать ЭТОЙ ноге. `vision_model` умеет отдать
    # зрячую модель СОСЕДНЕГО фреймворка — это её контракт, им пользуется кросс-нога
    # фолбэка, где фреймворк меняется вместе с моделью. Здесь он НЕ меняется: имя
    # `gpt-6-astra` уезжало на z.ai, та отвечала `400 [1211] Unknown Model`, и весь ход
    # с картинкой умирал. Три картинки владельца 20.09 (19:31, 20:25, 20:47) погибли
    # ровно так. Чужую модель снимаем и честно убираем пиксели: пусть скажет, что не
    # видит, — это лучше, чем немота.
    if replacement and not _catalog_has_model(framework, replacement):
        log.warning("llm: %s — зрячая замена %s не из каталога %s; снимаю пиксели",
                    _ROLE_RU[role], replacement, framework)
        replacement = ""
    if replacement:
        prepared = _sighted_messages(framework, messages, image_stats)
        return replacement, prepared, True, not _has_image_blocks(prepared)
    if image_stats is not None:
        count = sum(_is_image_block(block) for message in messages
                    if isinstance(message, dict) and isinstance(message.get("content"), list)
                    for block in message["content"])
        image_stats.update(input=count, prepared=0, omitted_route=count,
                           all_pixels_omitted=True)
    return model, _omit_image_blocks(messages, model), False, True


_IMAGE_BUDGET_MARKER = (
    "[image omitted before model call: the {framework} leg request budget keeps the "
    "last {kept} available images; this one was not shown "
    "and must not be described]")


def _image_block_bytes(block) -> int:
    """Encoded image size, without classifying an unreadable file as oversized."""
    source = block.get("source") if isinstance(block, dict) else None
    if isinstance(source, dict) and source.get("type") == "base64":
        return len(base64.b64decode(str(source.get("data") or ""), validate=True))
    try:
        return os.path.getsize(str(block.get("path") or ""))
    except OSError as error:
        raise ValueError("image file is unavailable") from error


def _bounded_image_derivative(payload: bytes) -> tuple[bytes, tuple[int, int]]:
    """A bounded static view for the request; never overwrite the archived original."""
    from PIL import Image, ImageOps
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            original = Image.open(io.BytesIO(payload))
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
            raise ValueError("image dimensions exceed the decoder safety limit") from error
        with original:
            if getattr(original, "n_frames", 1) != 1:
                raise ValueError("an animated original cannot be reduced to one static view")
            image = ImageOps.exif_transpose(original)
            image.thumbnail((IMAGE_REQUEST_MAX_EDGE, IMAGE_REQUEST_MAX_EDGE),
                            Image.Resampling.LANCZOS)
            if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                image = image.convert("RGB")
            for _attempt in range(8):
                buffer = io.BytesIO()
                image.save(buffer, format="JPEG", quality=85)
                data = buffer.getvalue()
                if len(data) <= IMAGE_REQUEST_MAX_BYTES:
                    return data, image.size
                image = image.resize((max(1, image.width * 3 // 4),
                                      max(1, image.height * 3 // 4)),
                                     Image.Resampling.LANCZOS)
    raise ValueError("a derivative could not fit the image request size limit")


def _sighted_messages(framework: str, messages, image_stats=None):
    """Prepare immutable wire views, retain originals, and distinguish omission reasons."""
    msgs = _canonicalize_image_blocks(messages)
    budget = int(IMAGE_REQUEST_BUDGET.get(_protocol(framework)) or 0)
    prepared, omitted, sizes, derivatives = {}, {}, {}, {}
    stats = {"input": 0, "prepared": 0, "resized": 0, "omitted_count": 0,
             "omitted_size": 0, "omitted_unavailable": 0, "source_bytes_known": 0,
             "prepared_bytes": 0, "all_pixels_omitted": False}
    for i, message in enumerate(msgs):
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for j, block in enumerate(content):
            if not _is_image_block(block):
                continue
            seat = (i, j)
            stats["input"] += 1
            size = 0
            try:
                size = _image_block_bytes(block)
                stats["source_bytes_known"] += size
                mime, encoded = _image_payload(block)
                payload = base64.b64decode(encoded, validate=True)
                if not payload or len(payload) > _VISION_MAX_BYTES:
                    raise ValueError("image is empty or exceeds the local source size limit")
                if len(payload) > IMAGE_REQUEST_MAX_BYTES:
                    payload, dimensions = _bounded_image_derivative(payload)
                    mime = "image/jpeg"
                    encoded = base64.b64encode(payload).decode("ascii")
                    derivatives[seat] = (
                        f"[image prepared before model call: {size}-byte original retained; "
                        f"this is a {len(payload)}-byte JPEG derivative, "
                        f"{dimensions[0]}x{dimensions[1]}; fine detail may be reduced]")
                prepared[seat] = dict(block, source={"type": "base64",
                                                     "media_type": mime, "data": encoded})
                sizes[seat] = len(payload)
            except (ValueError, OSError, ImportError) as error:
                reason = "size" if size > IMAGE_REQUEST_MAX_BYTES else "unavailable"
                stats["omitted_" + reason] += 1
                omitted[seat] = (
                    f"[image omitted before model call: {reason}; "
                    + (f"{size} bytes, request limit {IMAGE_REQUEST_MAX_BYTES}; "
                       "a bounded derivative could not be prepared; " if reason == "size" else "")
                    + "image payload unavailable; this one was not shown and must not be described]")
                log.warning("llm: %s image omitted: %s (%s)",
                            framework, reason, type(error).__name__)
    seats = list(prepared)
    dropped = set(seats[:-budget]) if budget > 0 and len(seats) > budget else set()
    kept = set(seats) - dropped
    stats.update(prepared=len(kept), resized=sum(seat in derivatives for seat in kept),
                 omitted_count=len(dropped), prepared_bytes=sum(sizes[seat] for seat in kept),
                 all_pixels_omitted=bool(stats["input"] and not kept))
    if image_stats is not None:
        image_stats.update(stats)
    out = []
    for i, message in enumerate(msgs):
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            out.append(message)
            continue
        blocks = []
        for j, block in enumerate(content):
            seat = (i, j)
            if seat in omitted:
                blocks.append({"type": "text", "text": omitted[seat]})
            elif seat in dropped:
                blocks.append({"type": "text", "text": _IMAGE_BUDGET_MARKER.format(
                    framework=framework, kept=budget)})
            elif seat in prepared:
                if seat in derivatives:
                    blocks.append({"type": "text", "text": derivatives[seat]})
                blocks.append(prepared[seat])
            else:
                blocks.append(block)
        out.append(dict(message, content=blocks))
    return out


_NO_PIXELS_RESPONSE = (
    "NO pixels were available to this model; image payloads were removed before the call. "
    "I cannot describe or verify the image."
)


def _mark_no_pixels_response(response: LLMResponse) -> LLMResponse:
    """Make central fail-closed sanitation visible in the returned and durable answer."""
    response.text = (_NO_PIXELS_RESPONSE + ("\n\n" + response.text if response.text else ""))
    response.blocks = ([{"type": "text", "text": _NO_PIXELS_RESPONSE}]
                       + list(response.blocks or ()))
    return response

# --------------------------------------------------------------- адрес кэша префикса
#
# ⭐ 10.08.2026. Реле берёт `prompt_cache_key` ИЗ ЗАПРОСА и только при его отсутствии
# считает свой `conversation_affinity = hash(model + messages[0])`
# (`/opt/relay/Code/src/core/chat_completions.rs:357-360`). Хэш байтов всего системного
# промпта делал ключ уникальным у 79 из 84 промптов за сутки — то есть апстрим считал
# почти каждый ход новым разговором.
#
# ЗАМЕР на 2 823 записанных кадрах (`*-model-input.log`, без единого вызова модели):
# общий префикс двух СОСЕДНИХ системных промптов — медиана 12 886 знаков (83,4%).
# Расходятся они ровно в двух местах: блок `Operational continuity: STATE, receipts…`
# и строка про аудиторию. Если считать соседей ВНУТРИ одной аудитории, общий префикс
# растёт: личка владельца 15 292 · публичная комната 15 747 · её собственный прогон 15 767 ·
# незнакомый собеседник 13 478. То есть ключ на АДРЕС даёт ~+2 400…+2 900 знаков
# (≈ +750 токенов) кэшируемого префикса на каждом первом вызове хода.
#
# ⚠ ЧЕСТНАЯ ГРАНИЦА. Ключ решает только МАРШРУТИЗАЦИЮ к кэшу. Само попадание требует
# совпадения байтов префикса, а его всё ещё рвёт подвижный блок состояния — это
# следующая ступень, и обещать «89,5 → 94,1%» здесь нельзя: та формула уже была
# опровергнута замером 09.08. Мера успеха — доля `cache_read` на ПЕРВЫХ вызовах ходов,
# A/B на её обычной жизни.
#
# Ключ — АДРЕС, а не хэш содержимого: маркер аудитории и `room_id`, то есть ровно те
# места, где по замеру расходятся соседние кадры. Не нашли адреса — ключ не шлём вовсе,
# и реле работает как раньше. Откат: `PRAXIS_CACHE_KEY=off`.
#
# ⚠⚠ 15.08.2026. ЛОВУШКА, КОТОРУЮ ЗДЕСЬ ЗАЛОЖИЛИ НЕВОЛЬНО, И ЧЕМ ОНА ОБЕЗВРЕЖЕНА.
# Адрес аудитории опознаётся АНГЛИЙСКИМИ ПОДСТРОКАМИ ПРОЗЫ её кадра — «private owner
# channel», «public room», «your own run». А план работ прямо предполагает переписать эти
# места от её лица по-русски. В день такой правки `cache_address` начнёт возвращать ""
# — молча, без ошибки и без лога: ключ просто перестанет уходить, реле вернётся к хэшу
# всего system, и кэш префикса умрёт БЕЗ СИМПТОМОВ. Прибор бы молчал, а молчание прибора
# в этом доме уже читали как факт о мире.
#
# Три вещи против этого, и ни одна не заменяет двух других:
#   1. `test_cache_address.py` СТРОИТ ЖИВОЙ КАДР через `agent.build_system_parts` для всех
#      четырёх аудиторий и требует непустого адреса на каждой. Своей копии литерала у
#      теста больше нет — переписали прозу, тест красный в тот же прогон.
#   2. Ниже — РОЗЕТКА под структурный ключ: если кадр однажды принесёт `audience_key=<тег>`,
#      адрес берётся оттуда и проза перестаёт быть несущей. Вилки пока нет (agent.py такого
#      поля не печатает), поэтому сегодня работает ветка прозы, и адрес БАЙТ-В-БАЙТ прежний
#      — это проверено прогоном на живых кадрах, а не обещано.
#   3. `_address_miss` кричит в лог, когда кадр большой, а адреса в нём нет: это симптом на
#      проде, а не только в прогоне тестов.
_CACHE_MARKS = (
    ("private owner channel", "owner"),
    ("public room", "room"),
    ("your own run", "run"),
    ("not in the kn", "guest"),
)
#: Теги живого разговорного кадра приходят и из прозы, и из будущей структурной розетки.
#: Технические свежие контексты Forge не проходят через agent.build_system_parts и потому
#: объявляют отдельный структурный адрес по роли. Держать их в `_CACHE_MARKS` нельзя:
#: там тест требует, чтобы каждому ПРОЗОВОМУ маркеру соответствовал живой основной кадр.
_CACHE_STRUCTURAL_TAGS = ("forge_scout", "forge_worker", "forge_reviewer", "forge_merger")
_FORGE_ADDRESS = _cv.ContextVar("forge_cache_address", default=None)


@contextlib.contextmanager
def forge_address(role: str, unit_scope: str):
    """Bind the actual unit identity across dispatch, retry and usage accounting."""
    token = _FORGE_ADDRESS.set((role, unit_scope))
    try:
        yield
    finally:
        _FORGE_ADDRESS.reset(token)
_CACHE_TAGS = tuple(dict.fromkeys(
    [tag for _, tag in _CACHE_MARKS] + list(_CACHE_STRUCTURAL_TAGS)))
_CACHE_ROOM_RE = re.compile(r"room_id=(-?\d+)")
#: Дополнительная область технического диалога. Сегодня её печатает Forge: роли мало,
#: потому что два scout-а разных задач иначе разделили бы affinity; scope — короткий digest
#: task_id+agent_id и потому стабилен внутри одного свежего контекста, но не склеивает соседей.
_CACHE_SCOPE_RE = re.compile(r"cache_scope=([a-z0-9_-]{1,32})")
#: Розетка (см. пункт 2 выше). Имя поля и словарь значений — то же, что у прозы, поэтому
#: включение структурного ключа не меняет НИ ОДНОГО существующего адреса.
#: ⚠ Ищется первое вхождение по всему кадру, а в кадре есть и написанное людьми (досье,
#: записки комнат). Значит чужой текст со строкой `audience_key=…` может увести адрес. Цена
#: этому — промах кэша, не власть и не приватность; ровно та же цена, что у `room_id=`,
#: который так живёт с самого начала. Поэтому поле полагается печатать в `state.channel_facts`
#: рядом с `room_id`, а не где придётся.
_CACHE_KEY_RE = re.compile(r"audience_key=([a-z_]{1,16})")
#: Кадр меньше этого — не кадр, а проба/техвызов; на них отсутствие адреса нормально.
_CACHE_FRAME_MIN = 2000
_ADDRESS_MISSES = {"n": 0}


def _address_miss(text: str) -> None:
    """Большой кадр без адреса — это симптом, а не тишина. Кричим один раз на процесс."""
    if len(text) < _CACHE_FRAME_MIN:
        return
    _ADDRESS_MISSES["n"] += 1
    if _ADDRESS_MISSES["n"] == 1:
        log.warning("llm: в системном кадре (%d знаков) не нашлось адреса кэша — ни "
                    "audience_key=, ни одного из маркеров %s. prompt_cache_key не уйдёт, "
                    "реле вернётся к хэшу всего system, кэш префикса умрёт. Скорее всего "
                    "кадр переписан, а маркеры остались прежними",
                    len(text), [n for n, _ in _CACHE_MARKS])


def cache_address(model: str, sys_text: str) -> str:
    """Стабильный адрес разговора для `prompt_cache_key`. Пусто — значит не шлём."""
    if (os.getenv("PRAXIS_CACHE_KEY") or "").strip().lower() in ("off", "0", "no", "false"):
        return ""
    unit = _FORGE_ADDRESS.get()
    if unit:
        role, scope = unit
        return f"praxis:{model or '?'}:forge_{role}:-:{scope}"
    text = sys_text or ""
    if not text:
        return ""
    # Структурный ключ сильнее прозы: он объявлен кадром прямо, а не опознан по словам.
    named = _CACHE_KEY_RE.search(text)
    mark = named.group(1) if named and named.group(1) in _CACHE_TAGS else ""
    if not mark:
        mark = next((tag for needle, tag in _CACHE_MARKS if needle in text), "")
    room = _CACHE_ROOM_RE.search(text)
    # scope принадлежит только объявленному техническому кадру. Чужая строка
    # `cache_scope=...` внутри досье/комнаты не должна менять обычный разговорный адрес.
    scope = (_CACHE_SCOPE_RE.search(text) if mark in _CACHE_STRUCTURAL_TAGS else None)
    if not mark and not room:
        _address_miss(text)
        return ""
    # ⚠ ЗНАЕМАЯ ДЫРА, И ОНА НЕ СИМПТОМ. Знакомый не-родственник в общей комнате не даёт НИ
    # ОДНОГО маркера аудитории (в кадре не выбрана ни одна из трёх веток) — адрес выходит
    # `-:<room_id>`. Он рабочий и по комнатам различается, поэтому кричать тут нельзя: это
    # был бы постоянный ложный крик в любой групповой переписке, а привыкшего к крику
    # прибора всё равно что нет. Ловит эту дыру тест на живом кадре, а не лог.
    if scope:
        return "praxis:%s:%s:%s:%s" % (
            model or "?", mark or "-", room.group(1) if room else "-", scope.group(1))
    # Существующие разговорные адреса сохраняются байт-в-байт: добавление технического
    # scope не должно одним релизом обнулить их тёплый кэш.
    return "praxis:%s:%s:%s" % (model or "?", mark or "-", room.group(1) if room else "-")


def _tool_cache_address(model: str, system: str, tools: list | None) -> str:
    address = cache_address(model, system)
    if not address or not any(tool.get("name") == "tool_profile" for tool in tools or ()):
        return address
    content = tool_offerings.content_fingerprint(tools)
    digest = hashlib.sha256(f"{address}\n{content}".encode("utf-8")).hexdigest()
    return f"praxis:profile:{digest[:44]}"


def _max_tokens_field(cli) -> str:
    """Имя потолка ответа — по АДРЕСАТУ клиента, не по имени модели.

    Настоящий OpenAI (`api.openai.com`) для нынешних моделей принимает только
    `max_completion_tokens` и отвечает 400 на `max_tokens` («Unsupported parameter:
    max_tokens is not supported with this model. Use max_completion_tokens instead»);
    реле и совместимые серверы объявляют `max_tokens`, а `max_completion_tokens`
    у реле в `ChatRequest` нет вовсе — serde выбросил бы его молча (тот самый год
    тишины, см. `_call_openai`). Различаем по хосту `base_url` клиента: имя модели у
    двух установок может быть ровно одно и то же, а требования — противоположные,
    потому что на том конце другой сервер (живой случай 19.09.2026, баг-репорт Arête).

    Признак один и жёсткий — хост `openai.com` (и поддомены). Это заплатка до
    «профиля провайдера», где адресат объявляет свои поля сам; но и профиль должен
    исходить из того же: спрашивать адресата, а не угадывать по имени модели.
    """
    try:
        host = (urlparse(str(getattr(cli, "base_url", "") or "")).hostname or "").lower()
    except (ValueError, TypeError, AttributeError):
        host = ""
    direct_openai = host == "openai.com" or host.endswith(".openai.com")
    return "max_completion_tokens" if direct_openai else "max_tokens"


class SpeedRequestRejected(RuntimeError):
    """A request-local rejection; it is not a hold on the ordinary Relay route."""


class SpeedStreamRejected(TornStreamError):
    """The speed request ended after output; preserve evidence without fallback."""


class SpeedRouteUnavailable(SpeedRequestRejected):
    """The actual versioned POST returned 404, not the ordinary route."""
    status_code = 404


OPENAI_CACHE_SPLIT = "split-v1"


def openai_cache_layout() -> str:
    """Only a deliberate operator opt-in changes the Chat Completions wire."""
    return OPENAI_CACHE_SPLIT if os.getenv("PRAXIS_OPENAI_CACHE_LAYOUT") == OPENAI_CACHE_SPLIT else "legacy"


def openai_request_body(model: str, *, system, messages, tools, layout: str, scope=None) -> tuple[dict, list[dict]]:
    """Shared request core for SDK dispatch and the Forge wire budget/replay."""
    texts = (_system_block_texts(system) if layout == OPENAI_CACHE_SPLIT and isinstance(system, list)
             else [system_text(system)])
    prefix = [{"role": "system", "content": text} for text in texts if text]
    body = {"model": model, "messages": prefix + messages_to_openai(messages, scope=scope), "stream": True,
            "stream_options": {"include_usage": True}}
    if schemas := tools_to_openai(tools):
        body["tools"] = schemas
    return body, prefix


def _cache_digest(value) -> str:
    # Keep object/array order, including nested tool schemas. Hash the SDK input
    # projection, not a reconstruction of SDK framing or of upstream tokens.
    digest = hashlib.sha256()
    for piece in json.JSONEncoder(separators=(",", ":")).iterencode(value):
        digest.update(piece.encode("ascii"))
    return digest.hexdigest()


def _openai_cache_probe(kw: dict, prefix: list[dict], system, endpoint, layout: str) -> dict:
    blocks = _system_block_texts(system) if isinstance(system, list) else [system_text(system)]
    tools = kw.get("tools", [])
    key = kw.get("prompt_cache_key") or kw.get("extra_body", {}).get("prompt_cache_key")
    return {
        "schema": 1, "layout": layout, "system_messages": len(prefix),
        "source_blocks": sum(bool(text) for text in blocks),
        "stable_system_sha256": (_cache_digest({"role": "system", "content": blocks[0]})
                                 if blocks and blocks[0] else None),
        "system_message_sha256": [_cache_digest(message) for message in prefix],
        "prefix_sha256": _cache_digest([tools, prefix[:1]]),
        "tools_sha256": _cache_digest(tools),
        "request_sha256": _cache_digest(kw),
        "endpoint_sha256": hashlib.sha256(str(endpoint or "").encode()).hexdigest(),
        "affinity_sha256": _cache_digest(key) if key else None,
    }


def _cache_probe_usage(probe: dict, usage: dict) -> dict:
    fresh, cached = usage.get("in"), usage.get("cache_read")
    return dict(probe, cached_tokens=cached, output_tokens=usage.get("out"),
                prompt_tokens=None if fresh is None else fresh + (cached or 0))


@contextlib.contextmanager
def _cache_observation(kw, prefix, system, cli, layout):
    # Measure the prepared SDK projection only. Never save its text or any
    # credentials. Unserializable diagnostic input cannot block a request.
    try:
        probe = _openai_cache_probe(kw, prefix, system, getattr(cli, 'base_url', ''), layout)
    except (TypeError, ValueError, RecursionError):
        probe = None
    def attach(result):
        if probe is not None:
            result.provider_observation['request_cache'] = _cache_probe_usage(probe, result.usage)
        return result
    try:
        yield attach
    except Exception as exc:
        if probe is not None:
            seen = getattr(exc, 'partial', None) or getattr(exc, '_empty_frame', None)
            usage = seen.usage if seen is not None else getattr(exc, '_openai_request_usage', {})
            exc.request_cache = _cache_probe_usage(probe, usage)
        raise


def _call_openai(cli, model: str, *, system, messages, tools, max_tokens, thinking,
                 reasoning_effort: str | None = None, service_tier: str | None = None,
                 _cache_layout: str | None = None) -> LLMResponse:
    scope = _continuation_scope(cli, "chat_completions", model)
    review_guard = getattr(_PROVIDER_ADMISSION.get(), 'review_wire', None)
    # A certified text critic has one canonical lowering. Replaying native
    # assistant envelopes (e.g. provider-added tool indexes) changes its wire.
    canonical = review_guard is not None and review_guard.canonical
    layout = _cache_layout or openai_cache_layout()
    kw, prefix = openai_request_body(model, system=system, messages=messages, tools=tools,
                                     layout=layout, scope=None if canonical else scope)
    sys_text = system_text(system)
    tier = _request_service_tier(cli, service_tier)
    if tier is not None:
        kw["service_tier"] = tier
    address = _tool_cache_address(model, sys_text, tools)
    if address:
        kw["extra_body"] = {"prompt_cache_key": address}
    effort = _effective_effort(thinking, reasoning_effort)
    if effort:
        # неизвестное SDK поле — только через extra_body; релей примет reasoning_effort
        # per-request поверх своего дефолта (none), чужой сервер молча проигнорирует
        kw.setdefault("extra_body", {})["reasoning_effort"] = effort
    # ⚠ 13.08.2026. ЗДЕСЬ ГОД ЛЕЖАЛО ПОЛЕ, КОТОРОЕ НИКТО НЕ ПРИНИМАЛ.
    # Ветка выбирала имя по имени модели: `^(o\d|gpt-5)` → `max_completion_tokens`. Все три
    # её модели (`gpt-5.6-terra`, `-luna`, `-sol`) матчатся, то есть ветка `max_tokens` не
    # исполнялась НИКОГДА. А у реле в `ChatRequest` поля `max_completion_tokens` нет, и
    # структура не помечена `deny_unknown_fields` — значит serde выбрасывал его молча.
    # Год тишины: ни ошибки, ни лога, ни красного теста.
    #
    # Правило, из которого теперь исходим (слова владельца): шлём то, что адресат ОБЪЯВИЛ.
    # Адресат сегодня — реле, оно объявляет `max_tokens`. Что реле делает с этим полем
    # дальше — отдельный вопрос (сегодня: не читает вовсе), и он не повод слать мимо.
    #
    # ⚠ КОГДА ЭТОТ ПУТЬ ПОВЕДЁТ К НАСТОЯЩЕМУ OpenAI — пересмотреть: reasoning-моделям там
    # нужен именно `max_completion_tokens`. Это работа «профиля провайдера», и она названа
    # отдельно; здесь важно не угадывать адресата по имени модели.
    #
    # 19.09.2026: повёл. У пользователя Элен 0.7.1 клиент смотрит прямо в api.openai.com,
    # мимо реле, и каждый запрос падал с 400 «Use max_completion_tokens instead». Имя поля
    # теперь выбирает адресат — по хосту `base_url` клиента (`_max_tokens_field`), путь
    # через реле не задет.
    kw[_max_tokens_field(cli)] = max_tokens
    with _cache_observation(kw, prefix, system, cli, layout) as observe:
        if review_guard is not None:
            review_guard(cli, kw)
        wire_start = _time.monotonic()
        resp = cli.chat.completions.create(**kw)
        # единый объект с .choices[0].message — не-стрим (фейк-клиент/обычный сервер): прежний разбор
        choices = getattr(resp, "choices", None)
        if choices and getattr(choices[0], "message", None) is not None:
            # ⚠ Этот return уходил ДО сторожа: openai-совместимый сервер, отдавший единый объект
            # с пустым message, возвращался успешным 'end_turn'. Теперь сторож один на оба разбора.
            result = _openai_from_completion(resp, model)
            payload = _openai_replay_message(resp.choices[0].message)
            typed = _terminal_error(_relay_terminal_of(resp) or {})
            if typed is not None:
                # Relay puts its own diagnosis in content. Structured tool and
                # reasoning fields are still evidence, never an admitted answer.
                payload.pop('content', None)
                result.text = ''
                result.blocks = [b for b in result.blocks if b.get('type') != 'text']
            # The assistant role alone is an empty envelope, not received output.
            if any(value.strip() if isinstance(value, str) else value
                   for key, value in payload.items() if key != "role"):
                result.continuation = {"scope": scope, "format": "chat_completions", "payload": payload}
            return observe(_guard_answer(result, terminal=typed))
        # итератор чанков (relay/реальный OpenAI stream); здоровье канала проверяет тот же сторож
        marks = [wire_start, None, None]
        result = _openai_from_stream(resp, model, speed_route=tier == "priority", marks=marks,
                                     sdk_base=getattr(cli, 'base_url', None))
        result._stream_ms = [round((v-wire_start)*1000, 3) if v is not None else None for v in marks[1:]]
        log.info("stream first_packet_ms=%s first_output_ms=%s", *result._stream_ms)
        if result.continuation:
            result.continuation["scope"] = scope
        return observe(_guard_answer(result))


def _note_truncation(out: "LLMResponse", role: str) -> None:
    """Ответ, обрезанный потолком max_tokens, обязан быть НАЗВАН — и назван С ВЛАДЕЛЬЦЕМ.

    ⚠ `stop_reason == "max_tokens"` объявлен в схеме ответа с самого начала, но не читала
    его ни одна строка кода. Фраза, оборванная на полуслове, уходила в Telegram как
    законченная; а если обрыв случался до первого готового блока — ход записывался как
    «промолчала сама», байт-в-байт как настоящее решение промолчать. На проде потолок
    сейчас щедрый (voice 32768), но дефолт в коде — 1024, и потерять `llm.json` значит
    получить обрыв на каждом длинном ответе, ничего об этом не узнав.

    ⚠ Отметка идёт ОТ ИМЕНИ РОЛИ. Слот в turns был один на процесс и доставался первому
    читателю: обрыв судьи приватности (та же `evaluator`, тот же поток, внутри её же
    хода) записывался в кольцо как «её ответ оборван». Владельца теперь несёт отметка.

    ⚠ И зовётся это из `chat()`, а не из `_call_openai`. `ping()` ходит к модели мимо
    `chat()` с `max_tokens=1` — то есть КАЖДАЯ проверка канала (`brain.py:208`) кончалась
    `stop_reason='max_tokens'` и клала отметку об обрыве на 1 символ, которую следующий
    её ход забирал как обрыв собственной фразы. Пинг — не ответ, и биографии у него нет.

    Полный ответ роли ОТМЕНЯЕТ её прежнюю отметку: это честный срок годности вместо
    гадания по часам (см. turns.clear_truncation).
    """
    truncated = str(getattr(out, "stop_reason", "")) == "max_tokens"
    if _IN_VISION_PREPASS.get():
        # 05.10: это ВСПОМОГАТЕЛЬНЫЙ вызов (узкий взгляд описывает картинку), не её
        # фраза. Писать его обрыв в кольцо ходов значило «ответ оборван» о ходе, где
        # её собственный ответ ещё не начинался: за вечер 04.10 кольцо набрало 26 таких
        # ложных «обрывов её фразы». Стирать чужую отметку успехом описания — тоже
        # нельзя: описание — не «полный ответ роли». Лог WARNING остаётся, биография
        # хода не трогается ни в одну сторону.
        if truncated:
            log.warning("обрыв вспомогательного узкого взгляда (%s, %d симв.) — в кольцо "
                        "не пишу: это не её фраза",
                        getattr(out, "model", "?"), len(out.text or ""))
        return
    if truncated:
        log.warning("ответ оборван потолком max_tokens (роль %s, %s): %d символов, "
                    "блоков %d — это НЕ законченная фраза",
                    role, getattr(out, "model", "?"),
                    len(out.text or ""), len(out.blocks or ()))
    try:
        import turns
        if truncated:
            turns.note_truncated(model=str(getattr(out, "model", "") or ""),
                                 chars=len(out.text or ""), owner=role)
        else:
            turns.clear_truncation(owner=role)
    except Exception:
        log.debug("обрыв ответа не записался в прожитый ход", exc_info=True)


def _openai_from_completion(resp, model: str) -> LLMResponse:
    choice = (getattr(resp, "choices", None) or [None])[0]
    msg = getattr(choice, "message", None)
    finish = str(getattr(choice, "finish_reason", None) or "error")
    blocks = blocks_from_openai(msg) if msg is not None else []
    usage = getattr(resp, "usage", None)
    served = getattr(resp, "model", None)
    observations = provider_observation.Collector()
    observations.merge(provider_observation.packet_of(resp))
    output = _OutputEvidence()
    output.observe(_usage_field(usage, 'completion_tokens'))
    return output.apply(LLMResponse(
        text="\n".join(b["text"] for b in blocks if b["type"] == "text").strip(),
        blocks=blocks, stop_reason=_OPENAI_STOP.get(finish, finish),
        usage=_openai_usage(_openai_usage_values(usage)),
        framework="openai", model=model, service_tier=_observed_service_tier(resp),
        provider_observation={**(observations.receipt() if observations.coverage != 'unknown' else {}),
                              **({'served_model': served} if isinstance(served, str) and served else {})},
        final_seen=bool(getattr(choice, "finish_reason", None)), usage_seen=usage is not None))


def _openai_fresh_in(usage, cached: int) -> int:
    """Вход, НЕ пришедший из кэша, — общая мера для обоих фреймворков (схема 2).

    27.08.2026. openai отдаёт `prompt_tokens` как ВЕСЬ промпт, включая кэшированный
    префикс (`prompt_tokens_details.cached_tokens` — его подмножество). anthropic
    отдаёт `input_tokens` уже БЕЗ кэша, отдельным полем `cache_read_input_tokens`.
    Мы клали и то и другое в одно имя `in`, и любое отношение поверх дневного ведра
    переставало быть величиной. Проверка на 4058 живых вызовах: у anthropic
    `cache_read > in` в 96.4% случаев, у openai — в 0.0%; двух семантик в одном поле
    хватило, чтобы свежий вход за сутки показался 2,2 млн вместо 15,4 млн.

    Здесь openai приводится к anthropic-смыслу: платим полностью за то, что вернулось
    НЕ из кэша. `max(0, …)` — на случай, если провайдер однажды посчитает иначе:
    отрицательного расхода не бывает, а тихо уехавший в минус счётчик заметить нечем.
    """
    total = int(getattr(usage, "prompt_tokens", 0) or 0)
    if not total and isinstance(usage, dict):
        total = int(usage.get("prompt_tokens", 0) or 0)
    return max(0, total - max(0, int(cached or 0)))


def _openai_cached_tokens(usage) -> int | None:
    """Only an explicit nonnegative integer is a provider cache observation."""
    value = _usage_field(_usage_field(usage, "prompt_tokens_details"), "cached_tokens")
    return value if type(value) is int and value >= 0 else None


def _openai_usage_values(usage, *, responses=False) -> dict:
    if responses:
        usage = {"prompt_tokens": _usage_field(usage, "input_tokens"),
                 "prompt_tokens_details": _usage_field(usage, "input_tokens_details")}
    values = {"prompt_tokens": _usage_field(usage, "prompt_tokens"),
              "cache_read": _openai_cached_tokens(usage)}
    # SSE snapshots may report a field independently. Missing does not erase it
    # and a later explicit zero does replace an earlier positive observation.
    return {name: tokens for name, tokens in values.items() if type(tokens) is int and tokens >= 0}


def _openai_usage(values: dict) -> dict:
    usage = {"schema": USAGE_SCHEMA}
    total, cached = values.get("prompt_tokens"), values.get("cache_read")
    if total is not None:
        if cached is not None and cached > total:
            cached = None  # impossible subset; no valid cache observation
        usage["in"] = _openai_fresh_in(values, cached)
    if cached is not None:
        usage["cache_read"] = cached
    if values.get("completion_tokens") is not None:
        usage["out"] = values["completion_tokens"]
    return usage


def _stream_transport_error(exc: Exception) -> bool:
    """Узкий класс физического обрыва HTTP/SSE при чтении уже открытого ответа.

    OpenAI SDK отдаёт такой сбой не как финальный SSE `finish_reason=error`, а голым
    исключением из итератора (`httpx.RemoteProtocolError`, иногда через `__cause__`).
    Не называем транспортом произвольную ошибку разбора: иначе баг нашего коллектора
    превратится в безобидный fallback и исчезнет из диагностики.
    """
    allowed = {
        ("httpx", "RemoteProtocolError"),
        ("httpcore", "RemoteProtocolError"),
        ("httpx", "ReadError"),
        ("httpcore", "ReadError"),
        ("httpx2", "RemoteProtocolError"),
        ("httpx2", "ReadError"),
        ("httpx", "ReadTimeout"),
        ("httpx2", "ReadTimeout"),
        ("httpcore", "ReadTimeout"),
    }
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        module = type(cur).__module__.split(".", 1)[0]
        if (module, type(cur).__name__) in allowed:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


# A versioned Relay speed request owns retries on the Relay side. Its named
# terminal is not permission to retry or buy a second response in Core.
_SPEED_RELAY_FAILURES = frozenset({"upstream_error", "speed_request_rejected", "upstream_torn"})


def _openai_from_stream(stream, model: str, *, speed_route: bool = False, marks=None, sdk_base=None) -> LLMResponse:
    """Собрать ответ из SSE-чанков openai-протокола (delta.content + delta.tool_calls)."""
    parts: list[str] = []
    tools_acc: dict[int, dict] = {}
    finish = "error"
    final_seen = invalid = usage_seen = False
    reasoning = {"reasoning_content": [], "reasoning": []}
    reasoning_details = []
    measured = {}
    output = _OutputEvidence()
    typed = None
    observations = provider_observation.Collector()
    served_models = set()
    speech_terminal = False
    actual_tier = None
    transport_error = None
    import model_preview
    model_preview.restart()
    speed_rejected = False

    try:
        for chunk in stream:
            if marks is not None and marks[1] is None:
                marks[1] = _time.monotonic()
            if _service_tier_present(chunk):
                actual_tier = _observed_service_tier(chunk)
            import model_progress
            progress = model_progress.packet_of(chunk)
            if progress:model_progress.emit(progress)
            observations.merge(provider_observation.packet_of(chunk))
            served = getattr(chunk, "model", None)
            progress_only = ((progress or getattr(chunk, 'id', None) == 'relay-generation')
                             and not getattr(chunk, 'choices', None))
            if not progress_only and isinstance(served, str) and served and len(served_models) < 2:
                served_models.add(served)
            u = _usage_field(chunk, 'usage')
            if u is not None:
                usage_seen = True
                measured.update(_openai_usage_values(u))
                output.observe(_usage_field(u, 'completion_tokens'))
            # 25.09: терминал реле — ДО choices и content. Диагностика лимита подписки
            # приходила текстом в content и читалась как ответ модели (см.
            # RelayTerminalError); типизированный код становится типизированной ошибкой,
            # а коды апстрима (torn/upstream_error) идут прежним путём finish_reason=error.
            term = _relay_terminal_of(chunk)
            if term is not None:
                if term.get('code') == 'runaway_generation':
                    close = getattr(stream, 'close', None)
                    if close is not None:
                        try:close()
                        except Exception:pass
                    # Do not parse or carry oversized arguments through the worker pipe.
                    receipt = observations.receipt()
                    partial = None
                    if _provider_action_observed(receipt):
                        partial = output.apply(LLMResponse(
                            framework='openai', model=model, stop_reason='error',
                            provider_observation=receipt, usage=_openai_usage(measured),
                            final_seen=final_seen, usage_seen=usage_seen, service_tier=actual_tier))
                    raise RunawayGenerationError(metrics=progress, partial=partial)
                if speed_route and term["code"] in _SPEED_RELAY_FAILURES:
                    speed_rejected = True
                    break
                typed = _terminal_error(term)
            chs = getattr(chunk, "choices", None) or []
            if not chs:
                if typed is not None:
                    break
                continue
            ch = chs[0]
            reason = getattr(ch, "finish_reason", None)
            if reason == 'tool_calls':
                # Only this Relay's terminal attestation proves the author.
                # Older relays echoed the requested model on progress chunks.
                speech_terminal = (not final_seen and served == model
                                   and getattr(chunk, 'relay_served_model', None) == model)
            if speed_route and reason in _SPEED_RELAY_FAILURES:
                speed_rejected = True
                break
            d = getattr(ch, "delta", None)
            if final_seen and (reason or getattr(d, "content", None) or getattr(d, "tool_calls", None)):
                invalid = True
            if d is not None:
                for key in reasoning:
                    value = getattr(d, key, None)
                    if isinstance(value, str) and value:
                        if final_seen: invalid = True
                        reasoning[key].append(value)
                        if typed is None:
                            model_preview.feed("thinking", value)
                details = getattr(d, "reasoning_details", None)
                if isinstance(details, list):
                    if final_seen and details: invalid = True
                    reasoning_details.extend(_wire_value(details))
                # Keep structured output sent beside the terminal, not the
                # terminal's diagnostic content or a preview of an aborted call.
                c = getattr(d, "content", None) if typed is None else None
                if marks is not None and marks[2] is None and (c or getattr(d, "tool_calls", None)):
                    marks[2] = _time.monotonic()
                if c:
                    parts.append(c)
                    model_preview.feed("text", c)
                for tc in getattr(d, "tool_calls", None) or []:
                    idx = int(getattr(tc, "index", 0) or 0)
                    slot = tools_acc.setdefault(idx, {"id": "", "name": "", "args": ""})
                    if getattr(tc, "id", None):
                        if slot["id"] and slot["id"] != tc.id: invalid = True
                        slot["id"] = tc.id
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            if slot["name"] and slot["name"] != fn.name: invalid = True
                            slot["name"] = fn.name
                        if getattr(fn, "arguments", None):
                            slot["args"] += fn.arguments
                            if typed is None and slot["name"] == "reply":
                                model_preview.feed("reply_args", fn.arguments)
            if typed is not None:
                break
            if reason:
                final_seen = True
                finish = "error" if reason in ("upstream_torn", "upstream_error") else reason
    except Exception as exc:
        if not _stream_transport_error(exc) and not (
                _is_network_error(exc) and (parts or tools_acc or any(reasoning.values())
                                            or reasoning_details or output.count or output.hidden
                                            or _provider_action_observed(observations.receipt()))):
            raise
        finish = "error"
        transport_error = exc
    if invalid or typed is not None or speed_rejected:
        finish = "error"
    result = _openai_stream_result(parts, tools_acc, finish, measured.get('prompt_tokens'),
                                   output.count, measured.get('cache_read'), model,
                                   observation={**observations.receipt(),
                                                **({"served_model": next(iter(served_models)) if len(served_models) == 1 else ""}
                                                   if served_models else {})})
    if sdk_base and finish == 'tool_calls' and speech_terminal and served_models == {model}:
        wire = getattr(stream, 'response', None)
        base = str(sdk_base).rstrip('/')
        address = urlparse(base)
        if (address.scheme == 'http' and address.hostname in ('localhost', '127.0.0.1')
                and address.username is None and not address.query and not address.fragment
                and address.path in ('', '/v1', '/v1/praxis-speed-v1')
                and not getattr(wire, 'history', None)
                and str(getattr(wire, 'url', '')) == base + '/chat/completions'):
            result.provider_observation['speech_relay_port'] = address.port
    output.apply(result)
    result.service_tier = actual_tier
    result.final_seen, result.usage_seen = final_seen, usage_seen
    payload = messages_to_openai([{"role": "assistant", "content": result.blocks}])[0]
    for key, fragments in reasoning.items():
        if fragments:
            payload[key] = "".join(fragments)
    if tools_acc:
        payload["tool_calls"] = [
            {"id": slot["id"] or f"call_{index}", "type": "function",
             "function": {"name": slot["name"], "arguments": slot["args"]}}
            for index, slot in sorted(tools_acc.items()) if slot["name"]]
    if reasoning_details:
        payload["reasoning_details"] = reasoning_details
    if result.blocks or any(reasoning.values()) or reasoning_details:
        result.continuation = {"format": "chat_completions", "payload": payload}
    if typed is not None or speed_rejected:
        started = bool(parts or result.continuation or _generation_observed(result))
        if typed is not None:
            if started:
                typed.partial = result
            typed._openai_request_usage = result.usage
            raise typed
        if started:
            raise SpeedStreamRejected("The Praxis speed stream failed after output began", partial=result)
        rejected = SpeedRequestRejected("Upstream rejected the Praxis speed request")
        rejected._openai_request_usage = result.usage
        raise rejected
    if transport_error is not None:
        try:
            return _guard_answer(result)
        except BrokenChannelError as broken:
            raise broken from transport_error
    return result


def _openai_stream_result(parts: list[str], tools_acc: dict[int, dict], finish: str,
                           u_in: int | None, u_out: int | None, u_cached: int | None, model: str,
                           observation: dict | None = None) -> LLMResponse:
    text = "".join(parts).strip()
    blocks: list[dict] = [{"type": "text", "text": text}] if text else []
    for idx in sorted(tools_acc):
        s = tools_acc[idx]
        if not s["name"]:
            if _PROVIDER_ADMISSION.get() or _OPENAI_STOP.get(finish, finish) in {"error", "max_tokens"}:
                # Начало tool-call уже приехало, даже если имя ещё не успело. Это не
                # исполнимый tool_use, но и не пустота: partial обязан удержать факт,
                # чтобы общий сторож дал TornStreamError, а не same-channel retry.
                blocks.append({"type": "tool_use_fragment", "id": s["id"] or f"call_{idx}",
                               "name": "", "arguments": s["args"]})
            continue
        malformed = {MALFORMED_JSON_KEY: str(s["args"])[:MALFORMED_JSON_KEEP]}
        try:
            args = _parse_critic_or_regular_args(s["args"]) if (s["args"] or "").strip() else (malformed if _PROVIDER_ADMISSION.get() else {})
        except Exception:
            args = malformed
        blocks.append({"type": "tool_use", "id": s["id"] or ("" if _PROVIDER_ADMISSION.get() else f"call_{idx}"),
                       "name": s["name"],
                       "input": args if isinstance(args, dict) else malformed})
    # ⚠ 15.08.2026, найдено враждебной сверкой. `finish_reason='error'` НЕ имеет права
    # спрятаться за `tool_use`. Прежний порядок («есть инструмент → значит tool_use»)
    # затирал признак обрыва, сторож его не видел и отдавал наверх ГОТОВЫЙ ход с рукой,
    # чьи аргументы приехали наполовину: обрезанный json не парсится и молча становится
    # `{}` (ниже). То есть оборванный стрим выглядел как её решение вызвать руку — ровно
    # та подмена, ради которой писан весь этот участок, только на другом пути.
    # Budget exhaustion likewise dominates even syntactically complete tool calls.
    mapped = _OPENAI_STOP.get(finish, finish)
    stop = (mapped if mapped in {"error", "max_tokens"}
            else "tool_use" if any(b["type"] == "tool_use" for b in blocks) else mapped)
    return LLMResponse(text=text, blocks=blocks, stop_reason=stop,
                       usage=_openai_usage({"prompt_tokens": u_in, "cache_read": u_cached,
                                            **({"completion_tokens": u_out} if u_out is not None else {})}),
                       framework="openai", model=model,
                       provider_observation=observation or {})


# --------------------------------------------------------------------------- #
#  Ротация наименований моделей: провайдеры переименовывают/выкатывают модели
#  (relay крутит gpt-5.x, z.ai — glm-*). Если заданное имя пропало из списка —
#  берём ближайшее живое (та же семья, старшая версия), не роняя ход. Кэш на TTL.
# --------------------------------------------------------------------------- #

# Publish IDs and capability cards together, with the exact route queried.
# A connection name can be reused while discovery is still in flight.
_MODELS_CACHE: dict[str, dict] = {}
_MODELS_TTL = float(os.getenv("PRAXIS_MODELS_TTL", "600"))


def _catalog_binding(framework: str, spec: dict) -> tuple:
    return (spec.get('protocol') or framework, str(spec.get('base_url') or '').rstrip('/'),
            hashlib.sha256(str(spec.get('api_key') or '').encode()).hexdigest(),
            spec.get('provider'), spec.get('api_mode'))


def _catalog_models(framework: str, spec: dict) -> dict | None:
    hit = _MODELS_CACHE.get(framework)
    if hit and hit['expires'] > _time.time() and hit['binding'] == _catalog_binding(framework, spec):
        return hit['models']
    return None


def _models_url(base_url: str, protocol: str = "anthropic") -> str:
    """Match the SDK base path; Anthropic alone appends its versioned resource path."""
    b = (base_url or "").rstrip("/")
    if protocol == "openai":
        return b + ("/models" if urlparse(b).path.strip("/") else "/v1/models")
    if b.endswith("/v1"):
        b = b[:-3]
    return b + "/v1/models"


def _available_models(framework: str) -> list[str]:
    """Список id моделей провайдера (кэш TTL). Под стендом сеть не трогаем вовсе."""
    # ⚠ 03.08.2026. У соседа по файлу (`_client_for`) шов PRAXIS_TEST есть, а здесь его
    # не было — и `panel.brain_catalog()` под тестом уходил ДВУМЯ живыми HTTPS-запросами
    # на api.z.ai и api.openai.com. Фейк-клиент спасал только там, где его успели
    # зарегистрировать; в `test_panel_organs` его нет вовсе. Ключей в окружении гейта
    # тоже нет (форж отдаёт подпроцессу белый список), так что запрос шёл с пустым
    # бирером на публичный адрес: стенд стучался наружу и ждал таймаута.
    if os.environ.get("PRAXIS_TEST") or framework in _TEST_CLIENTS:
        return []
    fw = (_config().get('frameworks') or {}).get(framework) or {}
    hit = _catalog_models(framework, fw)
    if hit is not None:
        return list(hit)
    binding = _catalog_binding(framework, fw)
    models = {}
    try:
        base, key = fw.get("base_url") or "", fw.get("api_key") or ""
        if base:
            import urllib.request
            req = urllib.request.Request(_models_url(base, binding[0]), headers={
                "Authorization": f"Bearer {key}", "x-api-key": key,
                "anthropic-version": "2023-06-01"})
            with urllib.request.urlopen(req, timeout=6) as response:
                data = json.loads(response.read())
            models = {str(row['id']): row for row in data.get('data', [])
                      if isinstance(row, dict) and row.get('id')}
    except Exception as e:
        log.debug("llm: список моделей %s не получить (%s)", framework, type(e).__name__)
    _MODELS_CACHE[framework] = dict(binding=binding, expires=_time.time() + _MODELS_TTL, models=models)
    return list(models)


def _pick_replacement(model: str, avail: list[str]) -> str:
    """Замена пропавшей модели: предпочесть ту же семью (буквенный префикс), старшую версию."""
    def fam(m: str) -> str:
        mm = re.match(r"^([a-zA-Z]+)", m or "")
        return mm.group(1).lower() if mm else ""

    def ver(m: str) -> list[int]:
        return [int(x) for x in re.findall(r"\d+", m or "")]

    pool = [m for m in avail if fam(m) == fam(model)] or avail
    return max(pool, key=ver) if pool else ""


def _resolve_model(framework: str, model: str) -> str:
    """Имя модели с учётом ротации: заданное живо — оставить; пропало — ближайшее живое."""
    # Discovery is not consent to silently replace a selected relay model.
    spec = (_config().get('frameworks') or {}).get(framework) or {}
    if str(spec.get('provider') or '').casefold() == 'relay':
        return model
    avail = _available_models(framework)
    if not avail:
        return model
    # Compatibility migration: an early UI exposed the generic gpt-5.6 alias,
    # but the Codex backend only serves concrete sol/terra/luna slugs. Prefer
    # sol deterministically when the relay's live model list proves it exists,
    # even if a stale discovery cache still advertises the rejected generic id.
    if _protocol(framework) == "openai" and model == "gpt-5.6" and "gpt-5.6-sol" in avail:
        pick = "gpt-5.6-sol"
    elif model in avail:
        return model
    else:
        pick = _pick_replacement(model, avail)
    # `_pick_replacement` can itself select the stale generic alias.  Normalize
    # the selected candidate too, otherwise a caller that resolves twice sees
    # two different models (`gpt-5.6` first, `gpt-5.6-sol` second).
    if _protocol(framework) == "openai" and pick == "gpt-5.6" and "gpt-5.6-sol" in avail:
        pick = "gpt-5.6-sol"
    if pick and pick != model:
        log.warning("llm: модель %s пропала у %s — ротация имени на %s", model, framework, pick)
        try:
            _journal(f"модель {model} пропала у {framework}, выбрана {pick} (ротация имён провайдера)")
        except Exception:
            pass
        return pick
    return model


def _resolve_fallback_model(primary_framework: str, primary_model: str,
                            fallback_framework: str, fallback_model: str) -> str:
    """Разрешить fallback так, чтобы он не схлопнулся обратно в ту же модель.

    Ротация имён полезна, когда провайдер переименовал модель, но опасна для явно
    заданного fallback: отсутствующий slug другого семейства мог ротироваться в
    текущую primary-модель. Тогда после обрыва мы не переключались, а повторяли тот
    же самый запрос тому же самому backend, хотя журнал называл это fallback.

    Если каталогу известна другая живая модель того же framework, выбираем её.
    Если другой модели нет, возвращаем пустую строку: вызывающий сохранит исходную
    ошибку вместо ложного повторного исполнения той же моделью.
    """
    resolved = _resolve_model(fallback_framework, fallback_model)
    if not _same_channel(primary_framework, primary_model, fallback_framework, resolved):
        return resolved

    primary = primary_model
    if resolved != primary:
        return resolved

    available: list[str] = []
    for candidate in _available_models(fallback_framework):
        normalized = _resolve_model(fallback_framework, candidate)
        if normalized != primary and normalized not in available:
            available.append(normalized)
    alternate = _pick_replacement(fallback_model, available)
    if alternate:
        log.warning(
            "llm: fallback %s/%s схлопнулся в primary %s — беру отличающуюся модель %s",
            fallback_framework, fallback_model, primary, alternate,
        )
        try:
            _journal(
                f"fallback {fallback_framework}/{fallback_model} совпал с primary {primary} "
                f"после ротации имени; выбрана отличающаяся модель {alternate}"
            )
        except Exception:
            pass
        return alternate

    log.error(
        "llm: fallback %s/%s схлопнулся в primary %s, другой живой модели нет",
        fallback_framework, fallback_model, primary,
    )
    return ""


def _fast_capability(framework, spec, model):
    models = _catalog_models(framework, spec)
    card = (models or {}).get(str(model)) or {}
    if 'service_tiers' not in card and 'additional_speed_tiers' not in card:
        return None
    tiers = card.get('service_tiers', card.get('additional_speed_tiers'))
    return isinstance(tiers, list) and any(
        (item.get('id') if isinstance(item, dict) else item) in ('priority', 'fast') for item in tiers)


def _fallback_tier(selected, cfg, fw, other, configured, resolved, substituted):
    # Hélène historically permits one accelerated Relay with two chosen models.
    # A separate API, another profile or an image substitute is a different purchase.
    if not selected or substituted or configured != resolved:
        return None
    profiles = cfg.get('frameworks') or {}
    primary, spare = profiles.get(fw) or {}, profiles.get(other) or {}
    if (primary.get('provider') != 'relay' or (primary.get('protocol') or fw) != 'openai'
            or _catalog_binding(fw, primary) != _catalog_binding(other, spare)):
        return None
    if selected == 'priority' and _fast_capability(other, spare, resolved) is False:
        return None
    return selected


def _call(framework: str, model: str, *, _resolved: bool = False, **kw) -> LLMResponse:
    import run_context
    context = run_context.current_run()
    worker = context is not None and not os.environ.get('PRAXIS_TEST') and framework not in _TEST_CLIENTS
    if worker and not _resolved:
        model = _resolve_model(framework, model)
    # Discovery lives here, not in the process that sends a frozen request.
    spec = (_config().get("frameworks") or {}).get(framework) or {}
    _validate_endpoint_effort(framework, kw.get("thinking"), kw.get("reasoning_effort"), model)
    tier = normalize_service_tier(kw.get("service_tier"))
    protocol = _protocol(framework)
    if tier == "priority" and str(spec.get("provider") or "").casefold() != "relay":
        raise ValueError("Fast mode requires a configured Codex subscription route")
    if tier == 'priority' and _fast_capability(framework, spec, model) is False:
        raise ValueError('Fast mode is unavailable for this Codex model')
    if protocol == "anthropic" and tier == "priority":
        raise ValueError("Fast mode requires an OpenAI transport")
    if worker:
        if protocol == 'openai':
            kw.setdefault('_cache_layout', openai_cache_layout())
        import model_step
        return model_step.call(framework, model, kw, _config(),
                               single_attempt=_SINGLE_PROVIDER_ATTEMPT.get())
    kw.pop('service_tier', None)
    cli = _client_for(framework)
    if cli is None:
        raise RuntimeError(f"llm: фреймворк {framework} не настроен (нет ключа)")
    if not _resolved:
        model = _resolve_model(framework, model)
    if protocol != "anthropic":
        tier = _request_service_tier(cli, tier)
        if tier is not None:
            kw["service_tier"] = tier
        mode = spec.get("api_mode")
        supports_responses = callable(getattr(getattr(cli, 'responses', None), 'create', None))
        if mode == 'responses' and not supports_responses:
            raise RuntimeError('llm: configured SDK does not support Responses; upgrade the OpenAI SDK')
    else:
        tier = None
    try:
        if protocol == "anthropic":
            response = _call_anthropic(cli, model, **kw)
        elif mode == "responses" or (not mode and supports_responses and _provider_family(cli) == "openai"):
            kw.pop('_cache_layout', None)
            response = _call_responses(cli, model, **kw)
        else:
            response = _call_openai(cli, model, **kw)
    except Exception as exc:
        if not isinstance(exc, ValueError):
            exc.service_tier_attempted = True
            exc.service_tier_requested = tier
            exc.service_tier_actual = getattr(getattr(exc, 'partial', None), 'service_tier', None)
        raise
    response.service_tier_requested = tier
    if framework != 'voice_primary' or spec.get('provider') != 'relay':
        response.provider_observation.pop('speech_relay_port', None)
    return response


def _fallbackable(e: Exception) -> bool:
    # A provider-side action can be the only evidence before a torn stream.
    # Neither a transport retry nor a second provider should repeat that work.
    if _provider_action_observed(getattr(getattr(e, 'partial', None), 'provider_observation', None) or {}):
        return False
    if isinstance(e, (SpeedRequestRejected, SpeedStreamRejected)):
        return False
    if isinstance(e, BrokenChannelError):
        # Вырожденный ответ канала — повод уйти на другой фреймворк. Оба вида: и пустота,
        # и оборванный стрим. Различаются они не здесь, а в повторе по СВОЕМУ каналу.
        return True
    if isinstance(e, RelayTerminalError):
        # Only a refusal before output may be routed to a different endpoint.
        return e.partial is None
    name = type(e).__name__
    if name in _FALLBACK_ERRORS:
        return True
    try:
        if int(getattr(e, "status_code", 0) or 0) >= 500:
            return True
    except (TypeError, ValueError):
        pass
    return isinstance(e, TimeoutError)


# ─────────────────── транспортный повтор на пустом ответе ───────────────────
# ⚠ 10.08.2026. Апстрим отвечает `200 OK`, начинает стрим и обрывает его событием
# `error` → `response.failed`: 14 обрывов на 4441 запрос за сутки. Реле отдаёт пустой
# стрим, `_call_openai` честно поднимает EmptyResponseError — и до сегодня ЕДИНСТВЕННЫМ
# ответом был фолбэк на ДРУГОЙ фреймворк. Повтора по своему каналу не было вовсе, а один
# обрыв убивает весь её ход вместе со всей сделанной в нём работой.
#
# ПОЧЕМУ ЭТО НЕ ПОВТОР ЕЁ РЕШЕНИЯ — и это главный вопрос, а не арифметика.
# EmptyResponseError поднимается ТОЛЬКО когда в стриме нет ни текста, ни единого блока
# (см. _call_openai ниже). Её молчание так не выглядит никогда: оно едет либо
# инструментом stay_silent — а это блок, — либо сентинелом-текстом. Значит повтор
# физически не может переспросить её поверх решения промолчать. Её слово 10.08: «это
# транспортный повтор, не повтор моего решения; дыры в рассуждении не вижу».
#
# ⚠ ЧЕГО ЭТО НЕ ОБЕЩАЕТ. Соблазнительный расчёт «0,3% в кубе = три случая на миллион»
# верен только при НЕЗАВИСИМОСТИ обрывов. Её же поправка того же дня: утренний кластер
# 10.08 (четыре обрыва за шестнадцать минут) показывает, что они бывают коррелированы.
# Поэтому: между попытками стоит ПАУЗА (коррелированный всплеск переживается временем, а
# не числом попыток), и никакой цифры надёжности здесь не заявляется.
EMPTY_RETRIES = max(0, int(os.getenv("PRAXIS_EMPTY_RETRIES", "2") or 0))
EMPTY_RETRY_PAUSE_SEC = float(os.getenv("PRAXIS_EMPTY_RETRY_PAUSE_SEC", "2.0") or 0.0)

# 05.10, слово владельца: «при проблемах с сетью — новые вызовы с тем же
# контекстом». До сегодня единственной реакцией на обрыв сети был фолбэк на
# ДРУГОЙ фреймворк; своего канала это не касалось вовсе. Здесь — транспортный
# ретрай тем же каналом и тем же контекстом для ошибок соединения/таймаута: от
# канала в этих случаях не приехало НИ байта ответа, переспрашивать не поверх
# сказанного. Пустой ответ — отдельная, уже существующая лестница выше;
# оборванный стрим (TornStreamError) этими ретраями не трогается никогда —
# граница та же, что у пустых: держит её тип исключения, а не память читателя.
NET_RETRIES = max(0, int(os.getenv("PRAXIS_NET_RETRIES", "2") or 0))
NET_RETRY_PAUSE_SEC = float(os.getenv("PRAXIS_NET_RETRY_PAUSE_SEC", "2.0") or 0.0)
# ⚠ Граница «ответа не было ВОВСЕ» держится на ИМЕНАХ классов обоих SDK. Живые
# пробы (адверсарное ревью 05.10): коннект-фаза у openai поднимает именно
# APIConnectionError, обрыв СРЕДИ стрима выходит голыми httpx-именами — и в
# этот набор НЕ попадает, так что частичный текст не переспрашивается никогда.
# Сменит SDK обёртку — первым звоночком должен стать этот набор, а не дубль.
_NET_ERROR_NAMES = {"APIConnectionError", "APITimeoutError", "TimeoutError"}


def _is_network_error(exc: BaseException) -> bool:
    """Ошибка ТРАНСПОРТА: ответа не было вовсе, повтор тем же контекстом безопасен.

    По имени класса — как `_FALLBACK_ERRORS` выше: у обоих SDK имена совпадают,
    встроенный TimeoutError входит сюда же.
    """
    return type(exc).__name__ in _NET_ERROR_NAMES


# ─────────────── призраки брошенных вызовов (терминальная остановка) ─────────
# 05.10: остановленный ход бросает вызов модели в фоне (model_watch), и тот
# доделывается вхолостую десятки минут — со своими сетевыми ретраями. Поздний
# СБОЙ такого призрака не имеет права трогать состояние канала: удержание
# эндпойнта, здоровье «мозга» и last_error принадлежат живым ходам, а не мёртвым
# (найдено адверсарным ревью 05.10: призрак упирался в лимит реле и запирал
# эндпойнт — следующий ход владельца молча получал синтетический отказ).
# Идентификаторы нитей даёт model_watch (on_abandon/on_settle); снимает пометку
# сама нить по завершении — ident переиспользуется новыми нитями.
_ABANDONED_THREADS: set[int] = set()


def abandon_call(ident: int) -> None:
    """Пометить нить вызова брошенной: её поздний сбой — фон, не событие канала."""
    _ABANDONED_THREADS.add(int(ident))


def settle_call(ident: int) -> None:
    """Брошенная нить доделалась — снять пометку до того, как ident переиспользуют."""
    _ABANDONED_THREADS.discard(int(ident))


def call_abandoned() -> bool:
    """Этот вызов — брошенный призрак? Только для гигиены состояния при сбое."""
    return threading.get_ident() in _ABANDONED_THREADS


def _call_retrying_net(fw: str, model: str, retries: int | None = None, **kw):
    """(ответ, сетевых повторов, пустых повторов). Сеть — тем же каналом и контекстом.

    Оборачивает `_call_retrying_empty`: каждая попытка — полный вызов со всеми
    его прежними правилами (включая повтор пустоты). Пауза между сетевыми
    попытками растёт — коррелированный всплеск переживается временем, не числом
    попыток (тот же вывод, что у пустых 10.08). Исчерпались — наверх уходит
    ПОСЛЕДНЯЯ ошибка, и её встречает прежний фолбэк-путь без единой правки.
    """
    attempt = 0
    while True:
        try:
            resp, empty_attempts = _call_retrying_empty(fw, model, retries=retries,
                                                        _resolved=True, **kw)
            return resp, attempt, empty_attempts
        except Exception as exc:
            # Призрак брошенного хода ретраев не гоняет: его ответ выброшен,
            # а каждая попытка — это живая сеть и живые деньги (ревью 05.10).
            if (_SINGLE_PROVIDER_ATTEMPT.get() or not _is_network_error(exc)
                    or attempt >= NET_RETRIES or call_abandoned()):
                raise
            attempt += 1
            _time.sleep(NET_RETRY_PAUSE_SEC * attempt)
            log.warning("llm: сеть на %s/%s (%s) — транспортный повтор %d из %d "
                        "тем же контекстом", fw, model, type(exc).__name__,
                        attempt, NET_RETRIES)


def _call_retrying_empty(fw: str, model: str, retries: int | None = None,
                         *, _resolved: bool = False, **kw):
    """(ответ, сколько повторов понадобилось). Повторяет ТОЛЬКО EmptyResponseError.

    Любая другая ошибка уходит наверх немедленно: 429 и падение авторизации по
    тому же каналу бессмысленны, а сеть/таймаут ловит своей лестницей
    `_call_retrying_net` (05.10) — затем прежний фолбэк-путь.

    ⭐ И `TornStreamError` — тоже «любая другая». Он НЕ потомок EmptyResponseError именно
    затем, чтобы сюда не попасть: там текст уже приехал, и повтор был бы переспросом
    поверх уже сказанного, а согласие 10.08 давалось на пустоту. Граница держится типом,
    а не памятью читателя.
    """
    last = None
    retries = EMPTY_RETRIES if retries is None else max(0, int(retries))
    if _SINGLE_PROVIDER_ATTEMPT.get():
        retries = 0
    for attempt in range(retries + 1):
        try:
            return _call(fw, model, _resolved=_resolved, **kw), attempt
        except EmptyResponseError as exc:
            last = exc
            if attempt >= retries:
                break
            _time.sleep(EMPTY_RETRY_PAUSE_SEC * (attempt + 1))
            log.warning("llm: пустой ответ %s/%s — повтор %d из %d по тому же каналу",
                        fw, model, attempt + 1, EMPTY_RETRIES)
    raise last


def _resolve_requested_model(role: str, requested: str) -> tuple[str, str]:
    """Resolve a per-call model without mutating the configured role.

    A bare model name is addressable when it appears either in a provider's live
    catalogue or in the configured main/fallback slots.  If both frameworks expose
    the same name, the role's configured framework wins. Otherwise only equivalent
    accounts may be inferred; distinct accounts require an explicit endpoint.
    Returning the resolved
    slug keeps the ordinary provider-rotation compatibility while callers can retain
    the original request separately as provenance.
    """
    requested = str(requested or "").strip()
    if not requested:
        raise ValueError("llm: пустой адрес модели")
    cfg = _config()
    rc = (cfg.get("roles") or {}).get(role) or {}
    matches: list[str] = []
    for framework in cfg.get("frameworks") or {}:
        names = set(_available_models(framework))
        for role_cfg in (cfg.get("roles") or {}).values():
            role_fw = str(role_cfg.get("framework") or "")
            if role_fw == framework and role_cfg.get("model"):
                names.add(str(role_cfg["model"]))
            fallback_fw = (str(role_cfg.get("fallback_framework") or "").strip()
                           or ("openai" if _protocol(role_fw) == "anthropic" else "anthropic"))
            if fallback_fw == framework and role_cfg.get("fallback_model"):
                names.add(str(role_cfg["fallback_model"]))
        if requested in names:
            matches.append(framework)
    if not matches:
        raise ValueError(f"llm: модель {requested!r} отсутствует в доступном каталоге")
    framework = str(rc.get("framework") or "")
    if framework not in matches:
        groups = {}
        for candidate in matches:
            spec = cfg["frameworks"][candidate]
            identity = (_protocol(candidate), str(spec.get("base_url") or "").rstrip("/"),
                        str(spec.get("api_key") or ""), str(spec.get("api_mode") or ""))
            groups.setdefault(identity, []).append(candidate)
        if len(groups) != 1:
            raise ValueError("Model has several configured accounts; choose an endpoint: " + ", ".join(matches))
        equivalent = next(iter(groups.values()))
        framework = next((fw for fw in equivalent if fw not in FRAMEWORKS), equivalent[0])
    return framework, _resolve_model(framework, requested)


@bind_provider_config()  # the next logical call, not half of this one, sees a hot change
def chat(role: str, *, system=None, messages: list, tools: list | None = None,
         max_tokens: int | None = None, thinking: int | None = None,
         end_after_spoken: bool = False, model: str | None = None,
         reasoning_effort: str | None = None,
         framework: str | None = None,
         service_tier: str | None = None, allow_fallback: bool = True) -> LLMResponse:
    """Вызов модели по роли, с необязательным адресным override без смены роли.

    Фолбэк на противоположный фреймворк — один повтор, честно в дневник.

    `end_after_spoken=True` — контракт v3 (17.08): в этом ходе реплика УЖЕ доставлена
    рукой, поэтому фолбэк обезоружен — вторая модель не смеет переисполнить принятое
    решение (луна слала ту же реплику заново — четыре копии за две минуты). Пустота
    получает ОДИН ретрай своим каналом (её решение №3) и затем читается как конец хода;
    оборванный стрим тоже закрывает ход сказанным, а не будит фолбэк."""
    if role not in ROLES:
        raise ValueError(f"llm: неизвестная роль {role!r}")
    cfg = _config()
    rc = cfg["roles"][role]
    requested_model = str(model or "").strip()
    if framework is not None:
        fw = str(framework).strip()
        if fw not in cfg.get("frameworks", {}):
            raise ValueError(f"llm: unknown explicit provider route {fw!r}")
        resolved_model = requested_model or str(rc["model"])
    elif requested_model:
        fw, resolved_model = _resolve_requested_model(role, requested_model)
    else:
        fw = rc["framework"]
        resolved_model = _resolve_model(fw, rc["model"])
    # Resolve the primary exactly once for this logical call.  Retries and fallback
    # comparison must use the model that was actually sent, not a fresh catalog
    # interpretation that may change between attempts.
    model = resolved_model
    image_stats = {}
    # Keep the caller's original image tape available to a different fallback leg.
    # Sanitising one text-only leg must not blind a later natively sighted leg.
    image_messages = messages
    # The caller's tape as it came: a natively sighted fallback leg reads the pixels themselves.
    original_messages = messages
    # Узкий взгляд — ДО маршрутизации: если картинку удалось описать одним обращением,
    # дальше едет обычная текстовая лента, и подмены модели не происходит вовсе.
    prepass_omitted = False
    if vision_prepass_enabled(role) and not _IN_VISION_PREPASS.get():
        described_messages, described = _describe_images_narrowly(role, fw, model, messages)
        if described:
            log.info("llm: %s — картинок описано узким взглядом: %d; ход остаётся на %s",
                     _ROLE_RU[role], described, model)
            messages = image_messages = described_messages
        elif _has_image_blocks(messages) and not accepts_images(model=model):
            # The auxiliary call failed or was unavailable. Sanitise the ORIGINAL tape
            # once for both legs: otherwise a fallback could re-send the full agent
            # frame to Flash even though the primary got only a no-pixels marker.
            image_messages = _omit_image_blocks(messages, model)
            prepass_omitted = True
            count = sum(_is_image_block(block) for message in messages
                        if isinstance(message, dict)
                        and isinstance(message.get('content'), list)
                        for block in message['content'])
            image_stats.update(input=count, prepared=0,
                               omitted_prepass=count,
                               all_pixels_omitted=True)
    model, messages, vision_used, pixels_omitted = _route_image_leg(
        role, fw, model, image_messages, image_stats)
    if framework is not None and requested_model and model != requested_model:
        raise ValueError("explicit model route cannot substitute a different image model")
    pixels_omitted = pixels_omitted or prepass_omitted
    if vision_used:
        log.info("llm: %s — image turn routed to %s/%s", _ROLE_RU[role], fw, model)
    elif pixels_omitted:
        log.warning("llm: %s — %s/%s has no valid sighted replacement; pixels removed",
                    _ROLE_RU[role], fw, model)
    mt = int(max_tokens or rc.get("max_tokens") or DEFAULT_MAX_TOKENS[role])
    # ЕЁ фоновая ступень рассуждения роли (switch_brain action=reasoning, 19.08).
    # Явный thinking вызывающего кода сильнее — правило в _effective_effort.
    # 05.10: и явный reasoning_effort вызывающего кода тоже сильнее роли. Вспомогательный
    # вызов (узкий взгляд и ему подобные) — не голос роли: его глубина мышления задаётся
    # самим вызовом, иначе glm-«high» роли съедает маленький потолок изнутри (26 описаний
    # за вечер резались о 1200 токенов до первого текстового блока).
    if reasoning_effort is not None:
        role_effort = str(reasoning_effort).strip().lower() or None
    else:
        role_effort = str(rc.get("reasoning_effort") or "").strip() or None
        if role_effort == 'none' and str((cfg.get('frameworks', {}).get(fw) or {}).get('provider') or '').casefold() == 'relay':
            role_effort = None
    selected_tier = normalize_service_tier(service_tier if service_tier is not None else rc.get("service_tier"))
    if service_tier is None and (fw != rc['framework'] or model != rc['model'] or vision_used
                                 or _IN_VISION_PREPASS.get() or (requested_model and requested_model != model)):
        selected_tier = None
    st = _STATE[role]
    t0 = _time.time()
    # Пауза до этого вызова — рядом с исходом. Префикс остывает ВРЕМЕНЕМ, и
    # проверяемая гипотеза именно такая: обрыв липнет к простою.
    _gap = _call_gap(role)
    # Отпечаток набора рук снимается ОДИН раз на вызов и едет во все три следа
    # этого хода — упавший вызов обязан быть сравним с удавшимся по тому же
    # признаку.
    _tools = tool_offerings.fingerprint(tools)[:16]
    # 13.09 (K1). Отпечаток system и адрес кэша — ОДИН раз на вызов, во все следы этого
    # хода. system здесь уже тот, что уйдёт на провод (`frame_serve.select` — в agent).
    _sys_text = system_text(system)
    _sys_len = len(_sys_text)
    _sys_sha = (hashlib.sha1(_sys_text.encode("utf-8", "replace")).hexdigest()[:8]
                if _sys_text else "")
    _key = _tool_cache_address(model, _sys_text, tools) if _protocol(fw) == "openai" else ""
    try:
        # 25.09: эндпойнт основной ноги закрыт лимитом подписки (RelayTerminalError ниже)
        # и есть запасная нога на ДРУГОМ эндпойнте — не ходим в реле за очередным
        # отказом, а сразу уходим на запасного. Нет другой ноги — идём как обычно: реле
        # само скажет, если окно ещё закрыто, и снимет удержание, если уже нет.
        _hold = _endpoint_hold(fw)
        if _hold is not None:
            _probe_due = (_time.time() - float(_hold.get("probed_at") or _hold.get("since") or 0)
                          >= HOLD_PROBE_EVERY_SEC)
            if _fallback_leg_elsewhere(rc, fw) or not _probe_due:
                # Есть другая нога — уходим на неё; нет — молчим синтетическим отказом и
                # пробуем реле не чаще раза в HOLD_PROBE_EVERY_SEC (A1 F4).
                raise _RELAY_TERMINAL_CLASSES.get(str(_hold.get("code")), RelayTerminalError)(
                    str(_hold.get("words") or _hold.get("message") or "эндпойнт удержан"),
                    code=str(_hold.get("code") or ""), slot=str(_hold.get("slot") or ""),
                    resets_at=_hold.get("until"), synthetic=True)
            _hold["probed_at"] = _time.time()
        if admit := _PROVIDER_ADMISSION.get():
            admit(fw, model)
            observe = getattr(getattr(admit, "review_wire", None), "adapter", None)
            if observe is not None:
                observe(model, system, messages, tools, mt)
        resp, net_retries, empty_retries = _call_retrying_net(
            fw, model, retries=(1 if end_after_spoken else None),
            system=system, messages=messages, tools=tools,
            max_tokens=mt, thinking=thinking, reasoning_effort=role_effort, service_tier=selected_tier)
        # Призрак брошенного хода доделался успешно? Расход запишем ниже честно
        # — поход в сеть был. Но удержание эндпойнта он снять не может: снимок
        # `_hold` принадлежит мёртвому ходу, а за это время живой ход мог
        # поставить своё — снять чужое было бы отравлением в обратную сторону.
        if _hold is not None and not call_abandoned():
            _release_endpoint(fw)
        if empty_retries:
            # Повтор — не бесплатная тишина: он попадает в её журнал, иначе «стало реже
            # падать» будет неотличимо от «мы это спрятали».
            _journal("%s: канал отдал пустой ответ, помог повтор №%d по тому же каналу"
                     % (_ROLE_RU[role], empty_retries))
        if net_retries:
            # Сетевой ретрай — в тот же журнал и по той же причине: помог или нет,
            # владелец должен видеть строкой, а не додумывать по «стало реже висеть».
            _journal("%s: сеть моргнула, помог транспортный повтор №%d тем же контекстом"
                     % (_ROLE_RU[role], net_retries))
        # Обрыв потолком — факт этой роли. Раньше он ставился внутри `_call_openai`, то
        # есть anthropic-путь обрыва не замечал вовсе, а `ping()` замечал лишний.
        _note_truncation(resp, role)
        if st["on_fallback"]:
            log.info("llm: %s вернулась на основной канал (%s/%s)", _ROLE_RU[role], fw, model)
        st["on_fallback"], st["last_error"] = False, ""
        # 9.1: расход копится; сбой записи вызова не роняет. PASS 22: по ФАКТИЧЕСКОМУ имени
        # (после ротации _resolve_model конфигное имя может врать в by-model разрезе).
        if not call_abandoned():
            st.update(service_tier_requested=getattr(resp, "service_tier_requested", None),
                      service_tier_actual=getattr(resp, "service_tier", None))
        resp.account_route = fw
        resp.vision = bool(vision_used)
        if pixels_omitted:
            # 05.10 (гном-ревью, блокер №1): слепая нога в prepass-режиме тоже маркируется —
            # маркер нужен ФИЛЬТРУ во _look_once (без него галлюцинация слепой ноги
            # закэшировалась бы как описание). Без raise: подъём исключения до _usage_add
            # потерял бы учёт потраченных токенов и размножал бы сторож пустых ответов
            # за пределы _guard_answer (инвариант OneGuardNotFourCopies).
            _mark_no_pixels_response(resp)
        _usage_add(role, resp.usage, model=(resp.model or model), vision=vision_used)
        _lat = (_time.time() - t0) * 1000
        _brain_note(role, fw, resp.model or model, ok=True, latency_ms=_lat)
        _u = resp.usage if isinstance(resp.usage, dict) else {}
        # 08.09 (издание): ступень и stop_reason — в след. Спор «max или low» неделю
        # решался на глаз, потому что журнал вызовов не хранил ни того, ни другого.
        _call_trace(role, resp.model or model, ok=True,
                    **_trace_measurement(resp), service_tier_requested=getattr(resp, "service_tier_requested", None),
                    service_tier_actual=getattr(resp, "service_tier", None),
                    cached=_u.get("cache_read", 0), prompt=_u.get("in", 0),
                    out_tokens=_u.get("out", 0), latency_ms=_lat,
                    retries=empty_retries + net_retries, gap_sec=_gap, tools_digest=_tools,
                    effort=_sent_effort(fw, model, thinking, role_effort),
                    stop=str(getattr(resp, "stop_reason", "") or ""),
                    vision=vision_used, images=image_stats,
                    key=_key, sys_sha8=_sys_sha, sys_len=_sys_len,
                    cc=(int(_u["cache_creation"]) if "cache_creation" in _u else -1))
        return resp
    except Exception as e:
        try:
            e._attempt_model, e._attempt_framework = model, fw
        except (AttributeError, TypeError):
            pass
        if call_abandoned():
            # Ход, заказавший этот вызов, уже остановлен; вызов — призрак,
            # доделывающийся в фоне. Его сбой не событие канала: ни удержаний
            # эндпойнтов, ни здоровья «мозга», ни дневника — иначе призрак
            # запирал бы эндпойт живому следующему ходу (ревью 05.10).
            log.warning("llm: брошенный вызов %s упал (%s) — состояние канала не трогаю",
                        _ROLE_RU.get(role, role), type(e).__name__)
            raise
        if _IN_VISION_PREPASS.get():
            # 05.10 (гном-ревью, блокер №1): узкий взгляд — вспомогательный вызов, не
            # голос роли. Фолбэк-нога может быть слепой или другой моделью, её ответ
            # (включая «NO pixels…») не имеет права стать описанием картинки. Падение
            # уходит наверх: _look_once честно отступит, картинка поедет прежним путём.
            raise
        _synthetic = bool(getattr(e, "synthetic", False))
        if getattr(e, 'service_tier_attempted', False) and not _synthetic:
            st.update(service_tier_requested=getattr(e, 'service_tier_requested', None),
                      service_tier_actual=getattr(e, 'service_tier_actual', None))
        if isinstance(e, RelayTerminalError) and not _synthetic:
            # Реле назвало лимит/вход кодом: эндпойнт закрываем до часа восстановления и
            # говорим об этом словами — при смене состояния, не на каждый ход.
            _journal_hold_once(role, fw, _hold_endpoint(fw, e))
        if end_after_spoken and isinstance(e, (BrokenChannelError, RelayTerminalError, SpeedRequestRejected)):
            # Конец хода, а не смерть канала: сказанное уже доставлено, и любая смерть
            # продолжения закрывает ход сказанным — в том числе терминал реле и
            # синтетический отказ по удержанию (A1 F1: иначе запасная модель переисполняла
            # уже принятое решение — «луна слала ту же реплику заново»). В след — честная
            # строка с ok=True: продолжения не будет, но расход мог уже прийти.
            _call_trace(role, model, ok=True, cached=0, prompt=0, out_tokens=_partial_output_tokens(e),
                        **_trace_measurement(e), service_tier_requested=getattr(e, 'service_tier_requested', _TIER_UNSET),
                        service_tier_actual=getattr(e, 'service_tier_actual', _TIER_UNSET),
                        latency_ms=(_time.time() - t0) * 1000, error="end_after_spoken",
                        gap_sec=_gap, tools_digest=_tools, vision=vision_used, images=image_stats,
                        key=_key, sys_sha8=_sys_sha, sys_len=_sys_len)
            return LLMResponse(text="", blocks=[], stop_reason="end_turn",
                               usage={}, framework=fw, model=model, vision=vision_used,
                               service_tier_requested=getattr(e, 'service_tier_requested', None),
                               service_tier=getattr(e, 'service_tier_actual', None))
        err = f"{type(e).__name__}: {str(e)[:120]}"
        st["last_error"] = err
        if not _synthetic:
            # Счётчик `empty` в brain — это «канал вернул вырожденный ответ», и оборванный
            # стрим входит в него на равных; ЧТО именно случилось, различает имя класса.
            # Синтетический отказ по удержанию — не сбой канала: в реле мы не ходили.
            _brain_note(role, fw, model, ok=False, error=err,
                        empty=isinstance(e, BrokenChannelError))
        # Исход и доля кэша ложатся В ОДНУ строку: только так вопрос «связан ли промах
        # кэша с обрывом» закрывается цифрой, а не сдвигом медианы на восьми случаях.
        # У упавшего вызова usage чаще всего нет — тогда `cached`/`in` останутся нулями,
        # и это честный ноль «не знаем», а не «кэша не было».
        if not _synthetic:
            # Синтетический отказ по удержанию — ноль походов в сеть: строка следа с
            # ok=False считалась бы окном как ошибка модели (A1 F6). Не пишем ничего.
            _call_trace(role, model, ok=False, cached=0, prompt=0, out_tokens=_partial_output_tokens(e),
                        **_trace_measurement(e), service_tier_requested=getattr(e, 'service_tier_requested', _TIER_UNSET),
                        service_tier_actual=getattr(e, 'service_tier_actual', _TIER_UNSET),
                        latency_ms=(_time.time() - t0) * 1000, error=err, gap_sec=_gap,
                        tools_digest=_tools, vision=vision_used, images=image_stats,
                        key=_key, sys_sha8=_sys_sha, sys_len=_sys_len)
        if isinstance(e, TornStreamError):
            # Потеря названа вслух. Оборванный стрим — единственный случай, где мы выбрасываем
            # уже сказанное: снаружи это неотличимо от «модель ответила иначе», и без записи
            # разница между «её мысль оборвали» и «она передумала» пропала бы бесследно.
            _lost = len(getattr(getattr(e, "partial", None), "text", "") or "")
            _journal("%s: канал оборвал стрим ошибкой уже после %d знаков — начатый ответ "
                     "потерян; по тому же каналу не переспрашиваю, это была бы не транспортная "
                     "попытка, а повтор поверх сказанного" % (_ROLE_RU[role], _lost))
        if _SINGLE_PROVIDER_ATTEMPT.get() or not allow_fallback or not _fallbackable(e):
            raise
        # 17.08.2026: фреймворк фолбэка стал настраиваемым. По умолчанию — противоположный
        # (прежнее поведение байт-в-байт); `fallback_framework: "openai"` при framework=openai
        # даёт фолбэк ЧЕРЕЗ ТО ЖЕ РЕЛЕ другой моделью (terra → luna): обрывы апстрима
        # спорадические, и повтор другой моделью почти всегда проходит — вторая подписка
        # не нужна. Это не «повтор поверх сказанного»: модель другая, канал тот же.
        # fallback_model belongs to the configured role contract, not to the
        # per-call override.  When an override crosses frameworks, deriving the
        # fallback from `fw` would reinterpret (for example) an Anthropic slug as
        # an OpenAI model.  Keep the configured association; without an override
        # rc.framework == fw, so this is byte-for-byte the old default.
        configured_fw = str(rc.get("framework") or fw)
        other = ((rc.get("fallback_framework") or "").strip()
                 or ("openai" if _protocol(configured_fw) == "anthropic" else "anthropic"))
        fb_model = (rc.get("fallback_model") or "").strip()
        if not fb_model or _client_for(other) is None:
            raise
        if isinstance(e, RelayTerminalError) and _same_endpoint(fw, other):
            # Лимит — свойство эндпойнта (пула аккаунтов реле), не имени модели: вторая
            # модель того же реле упрётся в тот же счётчик. Честнее отдать ошибку наверх.
            log.warning("llm: %s — %s, а запасная нога %s упирается в тот же эндпойнт; "
                        "фолбэка нет", _ROLE_RU[role], err, other)
            raise
        resolved_fb_model = _resolve_fallback_model(fw, model, other, fb_model)
        if not resolved_fb_model:
            raise
        # Route each effective leg independently from the original image tape. A
        # fallback framework may use only its own explicit vision_models entry.
        # A natively sighted fallback leg reads the pixels themselves (the mirror, 28.11); every
        # other leg gets the tape the primary leg was given: descriptions, or no pixels.
        fallback_sighted = accepts_images(model=resolved_fb_model)
        fallback_image_stats = {} if fallback_sighted else (dict(image_stats) if prepass_omitted else {})
        resolved_fb_model, fallback_messages, fallback_vision_used, fallback_omitted = (
            _route_image_leg(role, other, resolved_fb_model,
                             original_messages if fallback_sighted else image_messages,
                             fallback_image_stats)
        )
        fallback_omitted = fallback_omitted or (prepass_omitted and not fallback_sighted)
        # Vision substitution can collapse two same-account legs even when their
        # configured text models differed. Never retry the failed effective channel.
        if _same_channel(fw, model, other, resolved_fb_model):
            log.error("llm: fallback collapsed to failed effective route %s/%s", fw, model)
            raise
        log.warning("llm: %s упал (%s) — фолбэк на %s/%s", _ROLE_RU[role], err,
                    other, resolved_fb_model)
        t1 = _time.time()
        try:
            fallback_tier = _fallback_tier(selected_tier, cfg, fw, other, fb_model,
                                           resolved_fb_model, fallback_vision_used)
            resp = _call(other, resolved_fb_model, _resolved=True,
                         system=system, messages=fallback_messages, tools=tools,
                         max_tokens=mt, thinking=None, reasoning_effort=role_effort, service_tier=fallback_tier)
        except Exception as e2:
            # An explicit alternate is allowed after a torn stream. Its failure
            # must not make road_wait replay the original, already started leg.
            # These exceptions have already crossed the adapter process boundary.
            if isinstance(e, TornStreamError) and e.generation_started:
                e2._primary_generation_started = True
            try:
                e2._attempt_model, e2._attempt_framework = resolved_fb_model, other
                e2._attempt_fallback = True
            except (AttributeError, TypeError):
                pass
            if getattr(e2, 'service_tier_attempted', False) and not call_abandoned():
                st.update(service_tier_requested=getattr(e2, 'service_tier_requested', None),
                          service_tier_actual=getattr(e2, 'service_tier_actual', None))
            _brain_note(role, other, resolved_fb_model, ok=False,
                        error=f"{type(e2).__name__}: {str(e2)[:80]}",
                        empty=isinstance(e2, BrokenChannelError))
            _call_trace(role, resolved_fb_model, ok=False, cached=0, prompt=0,
                        **_trace_measurement(e2), service_tier_requested=getattr(e2, 'service_tier_requested', _TIER_UNSET),
                        service_tier_actual=getattr(e2, 'service_tier_actual', _TIER_UNSET),
                        out_tokens=_partial_output_tokens(e2), latency_ms=(_time.time() - t1) * 1000,
                        error=f"{type(e2).__name__}: {str(e2)[:120]}",
                        fallback=True, tools_digest=_tools, vision=fallback_vision_used, images=fallback_image_stats,
                        key=(_tool_cache_address(resolved_fb_model, _sys_text, tools) if _protocol(other) == "openai" else ""),
                        sys_sha8=_sys_sha, sys_len=_sys_len)
            raise
        _note_truncation(resp, role)   # фолбэк-модель обрывается ровно так же
        if not st["on_fallback"]:  # событие — один раз на уход, не на каждый вызов
            _journal(f"{_ROLE_RU[role]} упал ({type(e).__name__}), уход на фолбэк "
                     f"{other}/{resolved_fb_model}")
        st["on_fallback"] = True
        if not call_abandoned():
            st.update(service_tier_requested=getattr(resp, "service_tier_requested", None),
                      service_tier_actual=getattr(resp, "service_tier", None))
        resp.account_route = other
        resp.vision = bool(fallback_vision_used)
        if fallback_omitted:
            _mark_no_pixels_response(resp)
        _usage_add(role, resp.usage, fallback=True,
                   model=(resp.model or resolved_fb_model), vision=fallback_vision_used)
        _brain_note(role, other, resp.model or resolved_fb_model, ok=True,
                    latency_ms=(_time.time() - t1) * 1000, fallback=True)
        # Keep the successful fallback visible in per-call spend, under its actual
        # model rather than only the failed primary.  Usage is already normalized.
        # Издание: строка та же, что у основной модели, плюс ступень и stop_reason;
        # сбой записи следа не роняет удачный фолбэк.
        try:
            _fu = resp.usage if isinstance(resp.usage, dict) else {}
            _call_trace(role, resp.model or resolved_fb_model, ok=True,
                        **_trace_measurement(resp), service_tier_requested=getattr(resp, "service_tier_requested", None),
                        service_tier_actual=getattr(resp, "service_tier", None),
                        cached=int(_fu.get("cache_read", 0) or 0),
                        prompt=int(_fu.get("in", 0) or 0),
                        out_tokens=int(_fu.get("out", 0) or 0),
                        latency_ms=(_time.time() - t1) * 1000,
                        effort=str(role_effort or ""),
                        stop=str(getattr(resp, "stop_reason", "") or ""),
                        fallback=True, tools_digest=_tools, vision=fallback_vision_used, images=fallback_image_stats,
                        key=(_tool_cache_address(resolved_fb_model, _sys_text, tools) if _protocol(other) == "openai" else ""),
                        sys_sha8=_sys_sha, sys_len=_sys_len,
                        cc=(int(_fu["cache_creation"]) if "cache_creation" in _fu else -1))
        except Exception:
            log.debug("след фолбэка не записался", exc_info=True)
        return resp


# ⚑ ПОВЫЗОВНЫЙ СЛЕД КЭША. Заведён 16.08, и вот зачем именно повызовный.
# Суточная сводка расхода уже считает `cache_read` — по ней видно, что у голоса холодным
# едет треть-половина префикса (67/66/44/59% попаданий за четыре дня), а у оценщика кэша
# практически нет (4-27%). Но суточная цифра не отвечает на главный вопрос: СВЯЗАН ЛИ
# промах кэша с обрывом. Чтобы ответить, доля кэша должна лежать рядом с ИСХОДОМ вызова.
#
# Замер по кольцу ходов дал сдвиг в нужную сторону — медиана паузы перед упавшим ходом
# 789с против 180с у обычного, — но упавших там всего восемь, и одна из восьми заведомо
# чужая (13.08, убитый рефрешем auth.json). Восемь наблюдений это направление, а не
# доказательство. Здесь копится то, чем это закрывается цифрой.
#
# JSONL, а не счётчики в brain: brain пишется read-modify-write без замка (оговорка на
# `_usage_add` рядом), и на частой записи инкременты теряются. Дозапись строки не теряет.
_CALL_TRACE = USAGE_PATH.parent / "llm_calls.jsonl"
# Потолок журнала вызовов. Прежний `_CALL_TRACE_MAX = 20000` был МЁРТВОЙ константой:
# её никто не читал, файл рос без потолка (21 368 строк / 4,8 МБ на 28.08 при диске
# 86%). Ротация — по размеру и атомарным rename в `.1`: дописывающий параллельно
# процесс уезжает вместе со старым файлом (open("a") на каждый вызов — новый файл
# подхватится следующей строкой), ни одна строка не теряется.
_CALL_TRACE_ROTATE_BYTES = 8_000_000  # ~35 тыс. строк по ~230 байт
_TIER_UNSET = object()


def _sent_effort(fw: str, model: str, thinking, role_effort) -> str:
    """Какая ступень РЕАЛЬНО уехала в запрос (для следа), в словаре провайдера.

    Пусто — ступень не передавалась, глубину выбрал провайдер (у z.ai это max)."""
    if _protocol(fw) == "anthropic":
        cli = _client_for(fw)
        controls = _anthropic_controls(cli, model, thinking, role_effort) or {}
        return str((controls.get("output_config") or {}).get("effort") or "")
    return _effective_effort(thinking, role_effort) or ""


def _trace_measurement(subject):
    frame = subject if not isinstance(subject, BaseException) else (
        getattr(subject, 'partial', None) or getattr(subject, '_empty_frame', None))
    observed = getattr(frame, 'provider_observation', None) or {}
    probe = observed.get('request_cache') or getattr(subject, 'request_cache', None)
    usage = getattr(frame, 'usage', None) or {}
    fields = {key: usage[key] for key in ('in', 'out', 'cache_read', 'cache_creation')
              if type(usage.get(key)) is int and usage[key] >= 0}
    if isinstance(probe, dict) and not usage:
        if probe.get('prompt_tokens') is not None:
            fields['in'] = probe['prompt_tokens'] - (probe['cached_tokens'] or 0)
        if probe.get('cached_tokens') is not None:
            fields['cache_read'] = probe['cached_tokens']
        if probe.get('output_tokens') is not None:
            fields['out'] = probe['output_tokens']
    return dict(measured=fields, request_cache=probe)


def _call_trace(role: str, model: str, *, ok: bool, cached: int, prompt: int,
                out_tokens: int, latency_ms: float, error: str = "",
                retries: int = 0, gap_sec: float = -1.0,
                tools_digest: str = "", effort: str = "", stop: str = "",
                vision: bool = False, fallback: bool = False, key: str = "",
                sys_sha8: str = "", sys_len: int = 0, cc: int = -1,
                images: dict | None = None, service_tier_requested=_TIER_UNSET, service_tier_actual=_TIER_UNSET,
                measured: dict | None = None, request_cache: dict | None = None) -> None:
    """Одна строка на вызов: доля кэша рядом с исходом. Никогда не роняет вызов.

    `service_tier_requested` / `service_tier_actual` — скоростная линия этой ноги
    (auto/default/priority — «Быстрый» на подписочном маршруте): что ушло на провод
    и что подтвердила модель. Нога, которая тиров не касалась, полей не несёт.

    `tools` рядом с `cached` — отпечаток набора рук этого вызова. Схемы едут ВЫШЕ
    system и в `prompt_cache_key` не входят (`cache_address` ниже): без отпечатка
    «префикс умер от простоя» и «префикс умер от смены набора рук» пишутся в журнал
    одной и той же строкой, и промах нечем атрибутировать.
    """
    try:
        row = {"ts": round(_time.time(), 3), "role": role, "model": str(model or ""),
               "ok": bool(ok), "cached": int(cached or 0), "in": int(prompt or 0),
               "out": int(out_tokens or 0), "ms": int(latency_ms),
               "retries": int(retries or 0), "iter": int(_CALL_ITER.get() or 0)}
        if measured is not None:
            # Compatibility columns retain numeric values. Only the explicit
            # observation attests a zero (including on failures and fallback).
            row['measured'] = measured
            for field, key_name in [('cache_read', 'cached'), ('in', 'in'), ('out', 'out'), ('cache_creation', 'cc')]:
                if field in measured:
                    row[key_name] = measured[field]
        if request_cache is not None:
            row['request_cache'] = request_cache
        if service_tier_requested is not _TIER_UNSET:
            row["service_tier_requested"] = service_tier_requested
        if service_tier_actual is not _TIER_UNSET:
            row["service_tier_actual"] = service_tier_actual
        if tools_digest:
            row["tools"] = str(tools_digest)[:16]
        if effort:
            row["effort"] = str(effort)[:12]
        if stop:
            row["stop"] = str(stop)[:24]
        if fallback:
            row["fallback"] = True
        # 13.09 (K1). Адрес кэша и отпечаток system РЯДОМ с cached: без них промах первого
        # вызова нечем атрибутировать — байты головы (`sys`/`slen`), ключ маршрутизации
        # (`key`) или простой (`gap`). Замер 13.09: 35 из 89 ходов группы падали на 3,8k при
        # одном ключе — провал байтовый, и доказать это по леджеру было нечем. `cc` —
        # cache_creation провайдера (anthropic-путь), -1 = провайдер не сообщил.
        if key:
            row["key"] = str(key)[:96]
        if sys_sha8:
            row["sys"] = str(sys_sha8)[:8]
            row["slen"] = int(sys_len or 0)
        if cc is not None and int(cc) >= 0:
            row["cc"] = int(cc)
        if images:
            row["images"] = dict(images)
        if vision:
            # 09.09: вызов ушёл зрячей замене из-за картинки в кадре — разрез расхода
            # «сколько стоит зрение» и честный ответ на «почему модель не та, что в конфиге».
            row["vision"] = 1
        try:
            import run_context
            _run = run_context.current_run()
            if _run is not None:
                # Без id прогона вызовы одного хода не собрать в цепочку, а вся суть
                # замера — увидеть профиль кэша ВДОЛЬ одного цикла.
                row["run"] = str(getattr(_run, "run_id", "") or "")[:64]
                # 08.09 (издание): род прогона — ось разреза статистики (чат/группа/
                # автономный/Forge), без него журнал вызовов не режется по группам действий.
                if getattr(_run, "kind", ""):
                    row["kind"] = str(_run.kind)[:24]
                # Persist attribution before run manifests rotate away.  Only
                # opaque identifiers belong here, never names or message text.
                chat = (getattr(_run, "origin_chat_id", None)
                        or getattr(_run, "delivery_chat_id", None))
                if chat:
                    row["chat"] = str(chat)[:48]
                for field, attr in (("who", "principal_id"), ("task", "forge_task_id")):
                    value = getattr(_run, attr, "")
                    if value:
                        row[field] = str(value)[:32]
        except Exception:
            pass
        try:
            # Издание: отпечаток кадра этого вызова — тот же frame_id, что в model_input
            # прогона: даёт join «вызов ↔ кадр ↔ тень» без второго прибора.
            import frame_trace
            _trace = frame_trace.current()
            if _trace is not None and getattr(_trace, "frame_id", ""):
                row["frame"] = str(_trace.frame_id)[:16]
        except Exception:
            pass
        if gap_sec >= 0:
            row["gap"] = round(gap_sec, 1)
        if error:
            row["err"] = str(error)[:120]
        _CALL_TRACE.parent.mkdir(parents=True, exist_ok=True)
        try:
            if _CALL_TRACE.stat().st_size >= _CALL_TRACE_ROTATE_BYTES:
                _CALL_TRACE.replace(_CALL_TRACE.with_name(_CALL_TRACE.name + ".1"))
        except OSError:
            pass  # файла ещё нет / гонка ротаций — обе безвредны
        with _CALL_TRACE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        log.debug("след вызова не записался", exc_info=True)


# ⚑ НОМЕР ИТЕРАЦИИ ТУЛ-ЦИКЛА. Гипотеза владельца 16.08 точнее, чем «кэш остывает простоем»:
# редкое событие ВНУТРИ цикла ломает префикс — и дальше всё. Проверить это можно только
# одним способом: видеть долю кэша ПО ИТЕРАЦИЯМ одного хода. В нормальном цикле префикс
# растёт монотонно (система + лента + результаты рук), поэтому каждая следующая итерация
# обязана попадать в кэш СИЛЬНЕЕ предыдущей. Падение с 90% до нуля на k-й итерации — это
# и есть искомое событие, и оно видно только с этим номером рядом.
_CALL_ITER: _cv.ContextVar = _cv.ContextVar("praxis_llm_iter", default=0)


def note_iteration(index: int) -> None:
    """Вызывающий цикл сообщает, какой это поворот. Ноль — вызов вне цикла."""
    try:
        _CALL_ITER.set(int(index))
    except Exception:
        pass


def _call_gap(role: str) -> float:
    """Сколько секунд молчала эта роль до текущего вызова. -1 — первый вызов процесса.

    Пауза здесь несущая: гипотеза, ради которой всё писано, — что префикс остывает
    временем, и обрыв липнет к простою. Меряем ровно то, что проверяем.
    """
    now = _time.time()
    prev = _LAST_CALL_AT.get(role)
    _LAST_CALL_AT[role] = now
    return (now - prev) if prev else -1.0


_LAST_CALL_AT: dict = {}

def _brain_note(role: str, framework: str, model: str, **kw) -> None:
    """PASS 22: наблюдение вызова в per-model статистику (brain.py). Никогда не роняет вызов."""
    try:
        import brain
        brain.note_call(role, framework, model, **kw)
    except Exception:
        log.debug("brain note не записался", exc_info=True)


def ping(role: str) -> tuple[bool, str]:
    """Проверка ОСНОВНОГО канала роли (без фолбэка): минимальный вызов. -> (ok, err).

    GLM-5.3 на Anthropic-compatible API отклоняет запросы с выключенным thinking,
    поэтому только её рукопожатие получает минимальный разрешённый бюджет. Остальные
    модели сохраняют прежний одностокенный ping; общий guard ответа не обходится.
    Kimi k3.1-pro может ответить пустотой на такой ping, хотя обычный короткий запрос
    проходит: только для неё делаем один повтор с нормальным prompt и запасом токенов.
    """
    try:
        rc = _config()["roles"][role]
    except KeyError:
        return (False, f"нет роли {role}")
    try:
        framework = str(rc["framework"])
        model = str(rc["model"])
        thinking = 1024 if _protocol(framework) == "anthropic" and model.strip().lower() == "glm-5.3" else None
        try:
            resp = _call(framework, model, system="", messages=[{"role": "user", "content": "ping"}],
                         tools=None, max_tokens=1, thinking=thinking)
        except EmptyResponseError:
            if _protocol(framework) != "anthropic" or model.strip().lower() != "k3.1-pro":
                raise
            resp = _call(framework, model, system="",
                         messages=[{"role": "user", "content": "Ответь ровно: OK"}],
                         tools=None, max_tokens=16, thinking=None)
        _usage_add(role, resp.usage, model=getattr(resp, "model", None) or model)  # 18.5: пинг — тоже расход, не мимо счётчика
        return (True, "")
    except Exception as e:
        return (False, f"{type(e).__name__}: {str(e)[:200]}")


def snapshot() -> dict:
    """Для STATE/панели: роль -> {framework, model, fallback_model, fallback_armed, on_fallback, last_error}."""
    cfg = _config()
    out = {}
    for role in ROLES:
        rc = cfg["roles"][role]
        other = ((rc.get("fallback_framework") or "").strip()
                 or ("openai" if _protocol(rc["framework"]) == "anthropic" else "anthropic"))
        armed = bool((rc.get("fallback_model") or "").strip()
                     and (cfg["frameworks"].get(other) or {}).get("api_key"))
        st = _STATE[role]
        hold = _endpoint_hold(str(rc["framework"]))
        out[role] = {"framework": rc["framework"], "model": rc["model"],
                     "protocol": _protocol(rc["framework"]),
                     "max_tokens": rc.get("max_tokens"),
                     "reasoning_effort": rc.get("reasoning_effort") or "",
                     "service_tier": rc.get("service_tier"),
                     "service_tier_requested": st.get("service_tier_requested"),
                     "service_tier_actual": st.get("service_tier_actual"),
                     "fallback_model": rc.get("fallback_model") or "",
                     "fallback_framework": other,
                     "fallback_armed": armed,
                     "on_fallback": bool(st["on_fallback"]),
                     "last_error": st["last_error"],
                     # 25.09: эндпойнт основной ноги закрыт лимитом подписки — словами
                     # и с часом, чтобы окно сказало «подписка исчерпана до ЧЧ:ММ».
                     "held_until": (hold or {}).get("until"),
                     "held_words": (hold or {}).get("words") or ""}
    return out


# --------------------------------------------------------------------------- #
#  Тестовые хелперы (сети в тестах нет; фейк эмулирует anthropic-SDK .messages.create)
# --------------------------------------------------------------------------- #

def use_test_client(fake, framework: str = "anthropic") -> None:
    """Подставить фейковый SDK-клиент для тестов (None = «канал не настроен»)."""
    _TEST_CLIENTS[framework] = fake


def clear_test_clients() -> None:
    _TEST_CLIENTS.clear()


def observed_models(role: str) -> tuple[dict, dict]:
    """(последний реально ответивший, счёт по моделям за сегодня) для одной роли.

    Оба берутся из того же журнала расхода, куда `_usage_add` пишет ФАКТИЧЕСКУЮ модель
    каждого успешного вызова. Пусто — значит сегодня по этой роли ответов ещё не было,
    и так и надо сказать: «не наблюдалось» честнее, чем повторить настроенное.
    """
    try:
        today = _usage_load().get(praxis_time.day_key()) or {}
        row = today.get(role) if isinstance(today, dict) else None
        if not isinstance(row, dict):
            return {}, {}
        last = row.get("last") if isinstance(row.get("last"), dict) else {}
        models = row.get("models") if isinstance(row.get("models"), dict) else {}
        counts = {name: int((data or {}).get("calls") or 0)
                  for name, data in models.items() if isinstance(data, dict)}
        return dict(last), {k: v for k, v in counts.items() if v}
    except Exception:
        return {}, {}


@frame_language.pinned
def state_line() -> str:
    """Одна строка для кадра: НАСТРОЕННЫЙ канал и то, что РЕАЛЬНО отвечало.

    ⚠ Раньше здесь стояло только настроенное, и этого хватало, чтобы кадр врал ей о ней:
    конфиг говорил `gpt-5.6-sol`, а восемнадцать ходов из ста пятидесяти шли на
    `gpt-5.6-terra`. Её решение 08.08 — показывать обе вещи, причём накопительная
    статистика «не должна подменять факт последнего реально ответившего backend».
    Поэтому порядок именно такой: настроено → последний ответ → счёт за сутки.
    """
    try:
        snap = snapshot()
    except Exception:
        return ""
    parts = []
    for role in ROLES:
        s = snap[role]
        mark = frame_language.text('owned.llm.69d1ddbb8fd6') if s["on_fallback"] else ""
        chunk = frame_language.text('owned.llm.f014f299240b', v0=frame_language.text('state.role.'+role), v1=s['model'], v2=s['framework'], v3=mark)
        last, counts = observed_models(role)
        name = str(last.get("model") or "")
        if name:
            when = str(last.get("at") or "")
            same = frame_language.text('owned.llm.3bc601f09812') if name == s["model"] else frame_language.text('owned.llm.a472992c1b7f')
            chunk += frame_language.text('owned.llm.6a904edbbae2', v0=name, v1=same) + (f" ({when})" if when else "")
        else:
            chunk += frame_language.text('owned.llm.41756b5edf71')
        if len(counts) > 1 or (counts and name and name not in counts):
            spread = " / ".join(f"{n} {c}" for n, c in
                                sorted(counts.items(), key=lambda kv: -kv[1]))
            chunk += frame_language.text('owned.llm.eae5dab10e48', v0=spread)
        parts.append(chunk)
    return " · ".join(parts)


def _same_channel(framework_a: str, model_a: str, framework_b: str, model_b: str) -> bool:
    if model_a != model_b or _protocol(framework_a) != _protocol(framework_b):
        return False
    if framework_a == framework_b:
        return True
    specs = _config().get("frameworks") or {}
    first, second = specs.get(framework_a) or {}, specs.get(framework_b) or {}
    return (str(first.get("base_url") or "").rstrip("/"), first.get("api_key"), first.get("api_mode")) == (
        str(second.get("base_url") or "").rstrip("/"), second.get("api_key"), second.get("api_mode"))


def _protocol(framework: str) -> str:
    spec = (_config().get("frameworks") or {}).get(framework) or {}
    return str(spec.get("protocol") or (framework if framework in FRAMEWORKS else ""))


def _wire_value(value):
    if isinstance(value, dict):
        return {key: _wire_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_wire_value(item) for item in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(mode="json", exclude_unset=True, exclude_none=True)
    if hasattr(value, "__dict__"):
        return _wire_value(vars(value))
    return value


def _continuation_scope(cli, protocol: str, model: str) -> str:
    identity = [protocol, model, str(getattr(cli, "base_url", "") or "").rstrip("/"),
                str(getattr(cli, "api_key", "") or ""), str(getattr(cli, "organization", "") or ""),
                str(getattr(cli, "project", "") or "")]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()


def _replay(message: dict, scope: str | None, format: str):
    continuation = message.get("provider_continuation")
    if (scope and isinstance(continuation, dict) and continuation.get("scope") == scope
            and continuation.get("format") == format):
        return continuation.get("payload")
    return None


def assistant_message(response: LLMResponse, blocks: list | None = None) -> dict:
    """Checkpoint-safe protocol state, separate from text shown to the agent and user."""
    message = {"role": "assistant", "content": list((getattr(response, "blocks", None) or []) if blocks is None else blocks)}
    continuation = getattr(response, "continuation", None)
    if continuation:
        message["provider_continuation"] = _wire_value(continuation)
    return message


def _provider_family(cli) -> str:
    host = (urlparse(str(getattr(cli, "base_url", "") or "")).hostname or "").lower()
    for family, domains in (
        ("anthropic", ("anthropic.com",)), ("zai", ("z.ai", "bigmodel.cn")),
        ("minimax", ("minimax.io", "minimaxi.com")),
        ("kimi", ("kimi.com", "kimi.ai", "moonshot.ai", "moonshot.cn")),
        ("deepseek", ("deepseek.com",)), ("qwen", ("aliyuncs.com",)),
        ("openai", ("openai.com",)),
    ):
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return family
    return ""


def _anthropic_controls(cli, model: str, thinking, role_effort) -> dict | None:
    """Vendor contracts checked 2026-10-23; unknown compatible endpoints keep legacy budgets."""
    family = _provider_family(cli)
    effort = _effective_effort(thinking, role_effort)
    name = model.lower()
    controls = {}
    if family == "anthropic":
        version = re.search(r"claude-(?:opus|sonnet|haiku)-(\d+)(?:[.-](\d+))?", name)
        generation = tuple(int(part or 0) for part in version.groups()) if version else (0, 0)
        adaptive = generation >= (4, 6) or name.startswith(("claude-mythos", "claude-fable"))
        if adaptive:
            if thinking or effort:
                controls["thinking"] = {"type": "adaptive"}
            if effort:
                selected = "low" if effort in ("none", "minimal") else effort
                if generation == (4, 6) and selected == "xhigh":
                    selected = "max"
                controls["output_config"] = {"effort": selected}
            return controls
        if name.startswith("claude-opus-4-5") and effort:
            controls["output_config"] = {"effort": "low" if effort in ("none", "minimal") else
                                         "high" if effort in ("xhigh", "max") else effort}
            if thinking:
                controls["thinking"] = {"type": "enabled", "budget_tokens": int(thinking)}
            return controls
        return None
    if family == "minimax":
        if name.startswith("minimax-m3"):
            if thinking or effort:
                controls["thinking"] = {"type": "adaptive"}
            if name.startswith("minimax-m3.1") and effort:
                controls["output_config"] = {"effort": "low" if effort in ("none", "minimal") else effort}
        return controls
    if family == "kimi":
        return {"output_config": {"effort": _GLM_EFFORT[effort]}} if effort else {}
    if family == "deepseek":
        if thinking or effort:
            controls["thinking"] = {"type": "enabled"}
        if effort:
            controls["output_config"] = {"effort": _GLM_EFFORT[effort]}
        return controls
    if family == "qwen":
        if name.startswith("qwen3.8"):
            if thinking or effort:
                controls["thinking"] = {"type": "enabled"}
            if effort:
                controls["output_config"] = {"effort": {"none": "low", "minimal": "low", "low": "low",
                                                       "medium": "medium"}.get(effort, "xhigh")}
            return controls
        if not _is_glm(model):
            return None
    if family in ("zai", "qwen", "") and _is_glm(model):
        if thinking:
            controls["thinking"] = {"type": "enabled", "budget_tokens": int(thinking)}
        elif effort:
            controls["thinking"] = {"type": "enabled"}
        if effort:
            controls["output_config"] = {"effort": _GLM_EFFORT[effort]}
        return controls
    return None


def _call_responses(cli, model: str, *, system, messages, tools, max_tokens, thinking,
                    reasoning_effort: str | None = None, service_tier: str | None = None) -> LLMResponse:
    scope = _continuation_scope(cli, "responses", model)
    inputs = []
    for message in messages or []:
        replay = _replay(message, scope, "responses")
        if replay is not None:
            inputs.extend(_wire_value(replay))
            continue
        for converted in messages_to_openai([message]):
            role = converted.get("role", "user")
            if role == "tool":
                inputs.append({"type": "function_call_output", "call_id": converted["tool_call_id"],
                               "output": converted.get("content", "")})
                continue
            content = converted.get("content")
            if isinstance(content, list):
                content = [{"type": "input_image", "image_url": block["image_url"]["url"],
                            **({"detail": block["image_url"]["detail"]} if "detail" in block["image_url"] else {})}
                           if block.get("type") == "image_url" else
                           {"type": "input_text", "text": block.get("text", "")} for block in content]
            if content:
                inputs.append({"role": role, "content": content})
            for call in converted.get("tool_calls") or []:
                inputs.append({"type": "function_call", "call_id": call["id"],
                               "name": call["function"]["name"],
                               "arguments": call["function"]["arguments"]})
    kw = {"model": model, "input": inputs, "max_output_tokens": max_tokens,
          "stream": True, "store": False, "include": ["reasoning.encrypted_content"]}
    tier = _request_service_tier(cli, service_tier)
    if tier is not None:
        kw["service_tier"] = tier
    if system:
        kw["instructions"] = system_text(system)
    effort = _effective_effort(thinking, reasoning_effort)
    if effort:
        if ((model.startswith("gpt-6.1-sol") and effort in ("none", "minimal"))
                or (model.startswith("gpt-6-astra") and effort == "none")):
            raise ValueError(f"{model} does not support reasoning effort {effort}")
        kw["reasoning"] = {"effort": effort}
    converted_tools = []
    for tool in tools_to_openai(tools) or []:
        if tool["type"] == "function":
            converted_tools.append(dict(type="function", **tool["function"], strict=True))
        elif tool["type"] == "web_search":
            converted_tools.append({key: value for key, value in tool.items() if key != "max_uses"})
    if converted_tools:
        kw["tools"] = converted_tools
    address = cache_address(model, system_text(system))
    if address:
        kw["prompt_cache_key"] = address
    prefix = [{"role": "system", "content": kw["instructions"]}] if kw.get("instructions") else []
    with _cache_observation(kw, prefix, system, cli, "responses") as observe:
        return observe(_read_responses(cli, model, scope, kw))


def _read_responses(cli, model, scope, kw):
    stream = cli.responses.create(**kw)
    if getattr(stream, "output", None) is not None:
        result = _responses_result(stream, model, scope)
        return _guard_answer(result, terminal=_terminal_error(_relay_terminal_of(stream) or {}))
    items = {}
    measured = {}
    final = None
    actual_tier = None
    output = _OutputEvidence()
    typed = None
    import model_preview
    model_preview.restart()
    try:
        for event in stream:
            if _service_tier_present(event):
                actual_tier = _observed_service_tier(event)
            event_response = getattr(event, 'response', None)
            if _service_tier_present(event_response):
                actual_tier = _observed_service_tier(event_response)
            sample = _usage_field(event_response, 'usage')
            measured.update(_openai_usage_values(sample, responses=True))
            output.observe(_usage_field(sample, 'output_tokens'))
            # Some servers only send output in the final snapshot. Keep that
            # evidence even if this very event carries a Relay refusal, or a
            # later empty/error trailer contradicts the snapshot.
            for index, item in enumerate(_usage_field(event_response, 'output') or []):
                items[index] = _wire_value(item)
            term = _relay_terminal_of(event) or _relay_terminal_of(event_response)
            if term is not None:
                typed = _terminal_error(term)
            kind = str(getattr(event, "type", "") or "")
            index = int(getattr(event, "output_index", 0) or 0)
            if kind in ("response.completed", "response.incomplete", "response.failed"):
                final = getattr(event, "response", None)
            elif kind in ("response.output_item.added", "response.output_item.done"):
                items[index] = _wire_value(event.item)
            elif kind == "response.function_call_arguments.delta":
                item = items.setdefault(index, {"type": "function_call", "arguments": ""})
                item["arguments"] = item.get("arguments", "") + event.delta
                if typed is None and item.get("name") == "reply":
                    model_preview.feed("reply_args", event.delta)
            elif typed is None and kind == "response.output_text.delta":
                item = items.setdefault(index, {"type": "message", "role": "assistant", "content": []})
                content_index = int(getattr(event, "content_index", 0) or 0)
                while len(item["content"]) <= content_index:
                    item["content"].append({"type": "output_text", "text": ""})
                item["content"][content_index]["text"] += event.delta
                model_preview.feed("text", event.delta)
            elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                if getattr(event, 'delta', None):
                    output.hidden = True
                if typed is None:
                    model_preview.feed("thinking", getattr(event, "delta", None))
            if typed is not None:
                final = event_response or final
                break
            if kind == "error":
                partial = _responses_result({"status": "failed", "output": [items[i] for i in sorted(items)]},
                                            model, scope, output, measured=measured)
                partial.service_tier = actual_tier
                return _guard_answer(partial, provider_error=str(getattr(event, "message", "Responses stream failed")))
    except Exception as exc:
        if not _stream_transport_error(exc) and not (
                _is_network_error(exc) and (items or output.count or output.hidden)):
            raise
        partial = _responses_result({"status": "failed", "output": [items[index] for index in sorted(items)]},
                                    model, scope, output, measured=measured)
        partial.service_tier = actual_tier
        # The shared guard permits the established empty-response retry only
        # before any output; opaque reasoning/tool items still fence replay.
        return _guard_answer(partial)
    if final is None:
        final = {"status": "failed"}
    result = _responses_result(final, model, scope, output, items, measured=measured)
    if not _service_tier_present(final):
        result.service_tier = actual_tier
    return _guard_answer(result, terminal=typed)


def _responses_result(response, model: str, scope: str, evidence=None, items=None, *, measured=None) -> LLMResponse:
    # Only the output tape needs SDK serialization. Dumping the entire
    # response can coerce or log a malformed counter before we classify it.
    status = _usage_field(response, 'status')
    output = _wire_value(_usage_field(response, 'output') or [])
    if not output and items:
        # Recovered fragments are evidence only. A completed but empty
        # envelope must not promote a prior function delta into a tool call.
        if status == 'completed':
            status = 'failed'
        output = [items[i] for i in sorted(items)]
    blocks = []
    for item in output:
        if item.get("type") == "message":
            for content in item.get("content") or []:
                if content.get("type") in ("output_text", "refusal"):
                    blocks.append({"type": "text", "text": str(content.get("text") or content.get("refusal") or "")})
        elif item.get("type") == "function_call":
            arguments = str(item.get("arguments") or "")
            try:
                parsed = json.loads(arguments) if arguments.strip() else {}
            except ValueError:
                parsed = None
            blocks.append({"type": "tool_use", "id": str(item.get("call_id") or ""),
                           "name": str(item.get("name") or ""),
                           "input": parsed if isinstance(parsed, dict) else {MALFORMED_JSON_KEY: arguments[:MALFORMED_JSON_KEEP]}})
    stop = ("max_tokens" if status == "incomplete" and
            _usage_field(_usage_field(response, 'incomplete_details'), 'reason') == 'max_output_tokens' else
            "error" if status != "completed" else
            "tool_use" if any(block["type"] == "tool_use" for block in blocks) else "end_turn")
    usage = _usage_field(response, 'usage')
    if evidence is None:
        evidence = _OutputEvidence()
        evidence.observe(_usage_field(usage, 'output_tokens'))
    if measured is None:
        measured = _openai_usage_values(usage, responses=True)
    return evidence.apply(LLMResponse(
        text="\n".join(block["text"] for block in blocks if block["type"] == "text").strip(),
        blocks=blocks, stop_reason=stop, model=str(_usage_field(response, 'model') or model), framework='openai',
        usage=_openai_usage(measured),
        continuation={'scope': scope, 'format': 'responses', 'payload': output},
        service_tier=_observed_service_tier(response)))


def _openai_replay_message(message) -> dict:
    raw = _wire_value(message)
    fields = ("content", "tool_calls", "reasoning_content", "reasoning", "reasoning_details", "refusal")
    return {"role": "assistant", **{key: raw[key] for key in fields if key in raw}}

LLM_ENDPOINTS_API = 1
