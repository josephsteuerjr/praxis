"""Remember model keys at the protocol and address where they were entered."""


_PREFIXES = ("", "fallback_")


def _key(block, prefix):
    value = block.get(prefix + "key", block.get("api_key", "") if not prefix else "")
    return value.strip() if isinstance(value, str) else ""


def _scope(block, prefix):
    address = str(block.get(prefix + "base_url") or "").strip().rstrip("/")
    if not (address or _key(block, prefix) or block.get(prefix + "key_scope")):
        return ""
    protocol = str(block.get(prefix + "framework") or block.get("framework") or "openai").strip().lower()
    protocol = "anthropic" if protocol == "anthropic" else "openai"
    family = "relay_" if not prefix and block.get("provider") == "chatgpt" else prefix
    return f"{family}endpoint:{protocol}|{address}"


def key_for_runtime(block, prefix=""):
    scope = _scope(block, prefix)
    recorded = block.get(prefix + "key_scope")
    if recorded and scope and recorded != scope:
        store = block.get("keys")
        value = store.get(scope, "") if isinstance(store, dict) else ""
        return value if isinstance(value, str) else ""
    return _key(block, prefix)


def bind(previous, proposed, *, edited=()):
    """Apply a complete settings block against its previous on-disk revision."""
    if not isinstance(proposed, dict):
        return proposed
    previous = previous if isinstance(previous, dict) else {}
    credential_fields = ("key", "api_key", "key_scope", "fallback_key", "fallback_key_scope", "keys")
    if (not edited and all(_scope(previous, prefix) == _scope(proposed, prefix) for prefix in _PREFIXES)
            and all(previous.get(field) == proposed.get(field) for field in credential_fields)):
        return proposed
    result = dict(proposed)
    store = dict(previous.get("keys")) if isinstance(previous.get("keys"), dict) else {}
    for prefix in _PREFIXES:
        scope = _scope(previous, prefix)
        if scope:
            store[scope] = key_for_runtime(previous, prefix)
    incoming = proposed.get("keys")
    if isinstance(incoming, dict):
        store.update({name: value for name, value in incoming.items() if isinstance(value, str)})

    for prefix in _PREFIXES:
        field, stamp = prefix + "key", prefix + "key_scope"
        scope = _scope(proposed, prefix)
        if not scope or (prefix and not any(proposed.get(prefix + name) for name in ("base_url", "key"))):
            result.pop(stamp, None)
            continue
        old_scope = _scope(previous, prefix)
        if old_scope and old_scope != scope:
            for name in (prefix + "provider_id", prefix + "api_mode"):
                if proposed.get(name) == previous.get(name):
                    result.pop(name, None)
        value = _key(proposed, prefix)
        has_key = field in proposed or (not prefix and "api_key" in proposed)
        on_scope = proposed.get(stamp) in (None, "", scope)
        if field in edited or (has_key and (value != _key(previous, prefix) or (old_scope == scope and on_scope))):
            store[scope] = value
        elif scope not in store:
            store[scope] = ""
        result[field] = store[scope]
        result[stamp] = scope
        if not prefix and "api_key" in result:
            result["api_key"] = store[scope]
    if store or "keys" in proposed:
        result["keys"] = store
    return result
