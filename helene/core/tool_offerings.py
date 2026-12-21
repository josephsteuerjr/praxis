"""Provider-neutral validation for persisted mixed tool offerings.

Praxis stores the exact model tool list in durable checkpoints.  That list can
contain both locally dispatched function tools and a provider-executed hosted
web-search descriptor.  Recovery must validate the same shape as the live loop
without ever treating the hosted tool as a locally replayable function.
"""

from __future__ import annotations

import hashlib
import difflib
import json
from collections.abc import Iterable
from dataclasses import dataclass


class ToolOfferingError(ValueError):
    """One offered descriptor is malformed or aliases another tool identity."""


PROFILE_CORE = frozenset({
    "describe", "call", "tool_profile", "end_turn", "reply", "stay_silent", "remember",
    "recall", "task_control",
})


def canonical_json(value, *, sort_keys=True) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=sort_keys, separators=(",", ":"),
                      allow_nan=False)


def content_fingerprint(tools: Iterable[object] | None) -> str:
    return hashlib.sha256(canonical_json(list(tools or ())).encode("utf-8")).hexdigest()


def _function_roster(tools: list[dict]) -> tuple[str, ...]:
    local = local_function_names(tools)
    return tuple(tool["name"] for tool in tools if tool.get("name") in local)


def _project(catalog: list[dict], mode: str, selected: Iterable[str]) -> list[dict]:
    native = frozenset(selected)
    offered = [
        tool for tool in catalog
        if mode == "full" or "type" in tool or tool["name"] in native
    ]
    return ([tool for tool in offered if tool.get("name") != "end_turn"]
            + [tool for tool in offered if tool.get("name") == "end_turn"])


@dataclass(frozen=True, slots=True)
class OfferingPlan:
    """A provider-facing plan bound to one run, stored as immutable JSON values."""

    _catalog: str
    _tools: str
    _profile: str

    @property
    def catalog(self) -> list:
        return json.loads(self._catalog)

    @property
    def tools(self) -> list:
        return json.loads(self._tools)

    @property
    def profile(self) -> dict:
        return json.loads(self._profile)

    def evidence(self) -> dict:
        return {"catalog": self.catalog, "tool_profile": self.profile}

    @classmethod
    def build(cls, catalog: list[dict], *, selection: dict,
              pinned: Iterable[str], render_pointer) -> "OfferingPlan":
        mode = selection["mode"]
        roster = _function_roster(catalog)
        pinned = PROFILE_CORE.union(pinned).intersection(roster)
        tools = _project(catalog, mode, pinned.union(selection["authored_native"]))
        native = _function_roster(tools)
        deferred = [name for name in roster if name not in native]
        pointer = render_pointer(catalog, frozenset(native)) if mode == "pointers" else ""
        profile = dict(
            selection, native_names=list(native), pinned_names=sorted(pinned),
            on_demand_names=deferred, pointer_text=pointer,
            tools_names_sha256=fingerprint(tools), tools_content_sha256=content_fingerprint(tools),
            catalog_sha256=content_fingerprint(catalog),
            pointer_sha256=hashlib.sha256(pointer.encode("utf-8")).hexdigest(),
        )
        return cls.from_evidence({"tools": tools, "catalog": catalog, "tool_profile": profile})

    @classmethod
    def from_evidence(cls, value: dict) -> "OfferingPlan":
        catalog, tools, profile = (value.get(key) for key in ("catalog", "tools", "tool_profile"))
        if not isinstance(catalog, list) or not isinstance(tools, list) or not isinstance(profile, dict):
            raise ToolOfferingError("tool profile snapshot lacks catalog/tools/policy")
        roster, native = _function_roster(catalog), _function_roster(tools)
        mode, pointer = profile.get("mode"), profile.get("pointer_text")
        revision, source_event = profile.get("revision"), profile.get("source_event_id")
        authored, pinned = profile.get("authored_native"), profile.get("pinned_names")
        if (mode not in ("full", "pointers") or not isinstance(pointer, str)
                or bool(pointer) != (mode == "pointers") or type(revision) is not int or revision < 0
                or profile.get("scope") not in ("global", "room", "run_override", "migration_fallback")
                or any(not isinstance(profile.get(key), str) for key in (
                    "selected_by", "source_event_id", "env_override", "diagnostic",
                )) or bool(source_event) != bool(revision)
                or not profile["selected_by"]
                or any(not isinstance(names, list)
                       or any(not isinstance(name, str) or not name for name in names)
                       or names != sorted(set(names)) for names in (authored, pinned))):
            raise ToolOfferingError("tool profile policy is malformed")
        if (not {"describe", "call", "tool_profile"}.issubset(roster)
                or not PROFILE_CORE.intersection(roster).issubset(pinned)
                or not set(pinned).issubset(roster)
                or profile.get("native_names") != list(native)
                or profile.get("on_demand_names") != [name for name in roster if name not in native]
                or tools != _project(catalog, mode, (*authored, *pinned))):
            raise ToolOfferingError("tool profile does not match the catalog projection")
        try:
            fingerprints = {
                "catalog_sha256": content_fingerprint(catalog),
                "tools_content_sha256": content_fingerprint(tools),
                "tools_names_sha256": fingerprint(tools),
                "pointer_sha256": hashlib.sha256(pointer.encode("utf-8")).hexdigest(),
            }
            encoded = tuple(canonical_json(item, sort_keys=False) for item in (catalog, tools, profile))
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise ToolOfferingError("tool profile snapshot is not strict JSON") from exc
        if any(profile.get(key) != digest for key, digest in fingerprints.items()):
            raise ToolOfferingError("tool profile content fingerprint differs from the saved evidence")
        return cls(*encoded)


def parse_call_args(args_json: object) -> dict:
    """Parse the pointer wrapper's argument object as the live dispatcher does."""
    if args_json in (None, ""):
        return {}
    if isinstance(args_json, dict):
        return dict(args_json)
    parsed = json.loads(str(args_json))
    if not isinstance(parsed, dict):
        raise ValueError("args_json должен быть JSON-объектом {…}")
    return parsed


def pointer_target(raw_input: dict) -> str:
    return str(raw_input.get("name") or "").strip()


def resolve_pointer_call(raw_input: dict, catalog) -> tuple[str, dict, str]:
    """Decode a pointer against this turn's catalog, before any hand is entered."""
    inner = pointer_target(raw_input)
    if not inner:
        return "", {}, "call: не названа рука — call(name, args_json); имена в указателе"
    if inner == "call" or inner not in catalog:
        close = difflib.get_close_matches(inner, list(catalog), n=4, cutoff=0.5)
        return "", {}, (f"call: руки «{inner}» в этом ходе нет"
                        + (f"; похожие: {', '.join(close)}" if close else ""))
    try:
        return inner, parse_call_args(raw_input.get("args_json")), ""
    except (ValueError, RecursionError) as exc:
        return "", {}, (f"call({inner}): аргументы не разобрались как JSON-объект — "
                        f"{type(exc).__name__}: {str(exc)[:120]}. Схема: describe({inner})")


def dispatch_input(name: str, args: dict) -> dict:
    # Review validates every public keyword, including null-valued ones.
    return dict(args) if name == "coding_review" else without_nulls(args)


def without_nulls(args: dict) -> dict:
    return {key: value for key, value in args.items() if value is not None}


def saved_pointer_catalog(model_state: dict) -> list | None:
    """Validate the optional catalog attached to pointer-era v1 evidence."""
    if "tool_profile" in model_state:
        if "tool_catalog" in model_state:
            raise ToolOfferingError("tool profile evidence mixes v1 and v2 catalogs")
        return [row for row in OfferingPlan.from_evidence(model_state).catalog if "type" not in row]
    if "tool_catalog" not in model_state:
        return None
    catalog = model_state["tool_catalog"]
    if not isinstance(catalog, list) or not all(isinstance(row, dict) and "type" not in row
                                                for row in catalog):
        raise ToolOfferingError("saved pointer catalog is malformed")
    names = local_function_names(catalog)
    offered = local_function_names(model_state["tools"])
    if "call" not in offered or offered.difference({"call", "describe"}, names):
        raise ToolOfferingError("saved pointer catalog differs from the offered tools")
    return catalog


def local_function_names(tools: Iterable[object]) -> frozenset[str]:
    """Return locally dispatchable names after strict mixed-list validation."""

    names: set[str] = set()
    identities: set[str] = set()
    for index, schema in enumerate(tools):
        if not isinstance(schema, dict):
            raise ToolOfferingError(f"offered tool[{index}] is malformed or duplicated")
        server_type = str(schema.get("type") or "")
        if server_type in {"web_search", "web_search_20250305"}:
            allowed_keys = ({"type", "search_context_size", "external_web_access", "max_uses"}
                            if server_type == "web_search"
                            else {"type", "name", "max_uses"})
            malformed = bool(set(schema) - allowed_keys)
            if server_type == "web_search":
                malformed = malformed or "name" in schema or "input_schema" in schema
                context_size = schema.get("search_context_size")
                malformed = malformed or (
                    context_size is not None
                    and (not isinstance(context_size, str)
                         or context_size not in {"low", "medium", "high"})
                )
                external = schema.get("external_web_access")
                malformed = malformed or (
                    external is not None and not isinstance(external, bool)
                )
            else:
                malformed = (malformed or schema.get("name") != "web_search"
                             or "input_schema" in schema)
            max_uses = schema.get("max_uses")
            malformed = malformed or (
                max_uses is not None
                and (isinstance(max_uses, bool) or not isinstance(max_uses, int)
                     or not 1 <= max_uses <= 10)
            )
            if malformed:
                raise ToolOfferingError(
                    f"offered tool[{index}] is malformed or duplicated")
            identity = "web_search"
            if identity in identities:
                raise ToolOfferingError(
                    f"offered tool[{index}] is malformed or duplicated")
            identities.add(identity)
            continue
        if "type" in schema:
            raise ToolOfferingError(f"offered tool[{index}] is malformed or duplicated")
        name = schema.get("name")
        if (not isinstance(name, str) or not name or name != name.strip()
                or name in identities):
            raise ToolOfferingError(f"offered tool[{index}] is malformed or duplicated")
        identities.add(name)
        names.add(name)
    return frozenset(names)


def offered_names(tools: Iterable[object] | None) -> tuple[str, ...]:
    """Имена предложенных рук В ПОРЯДКЕ ВЫДАЧИ — ровно то, что видит провайдер.

    Порядок сохраняется, потому что он стоит денег: у Anthropic ``cache_control``
    breakpoint висит на ПОСЛЕДНЕМ описании (её слово 18.08 — ``end_turn`` последний),
    у OpenAI-совместимых схемы едут ВЫШЕ system. Реордер обходится ровно как смена
    состава, и обе беды обязаны быть видны одним и тем же прибором.

    Hosted-поиск в OpenAI-форме приезжает без ``name`` (только ``type``) — он
    называется типом в квадратных скобках. Слить две формы одной способности в одно
    имя значило бы соврать: у них разные байты. Ни один элемент не исчезает молча —
    невнятный описатель называется ``[?]``.
    """

    names: list[str] = []
    for schema in tools or ():
        if not isinstance(schema, dict):
            names.append("[?]")
            continue
        name = str(schema.get("name") or "").strip()
        if not name:
            name = f"[{str(schema.get('type') or '?').strip() or '?'}]"
        names.append(name)
    return tuple(names)


def fingerprint(tools: Iterable[object] | None) -> str:
    """sha256 набора рук в порядке выдачи — отпечаток, по которому эпоха видит смену.

    Схемы рук едут выше system и в ``prompt_cache_key`` не входят: без отпечатка
    смена набора убивает байтовый префикс молча.
    """

    joined = "\n".join(offered_names(tools))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


__all__ = ["ToolOfferingError", "local_function_names", "offered_names",
           "fingerprint"]
