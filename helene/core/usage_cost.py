"""Estimate observed usage against a local model tariff, never a provider invoice.

Pure stdlib boundary shared by the agent and Desk. This module cannot load a
profile, call a provider or enforce a promise. Do not pass credentials here.
"""
from __future__ import annotations

import math


_CATEGORIES = ('in', 'out', 'cache_read', 'cache_creation')


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**63-1 else None


def estimate(day, pricing, role_models=None):
    """Count a role or its model breakdown, never both. Missing prices aren't zero."""
    rates = pricing if isinstance(pricing, dict) else {}
    subtotal = 0.0
    observed = partial = assumed = False
    covered = entries = 0
    for role, row in (day or {}).items():
        if not isinstance(row, dict):
            partial = True
            continue
        models = row.get('models')
        if not isinstance(models, dict) or not models:
            model = (role_models or {}).get(role)
            assumed = True
            models = {model: row}
        else:
            # A day can include old calls recorded before per-model accounting.
            for key in _CATEGORIES:
                amounts = [_count(m.get(key, 0)) if isinstance(m, dict) else None for m in models.values()]
                if None in amounts or sum(amounts) != _count(row.get(key, 0)):
                    partial = True
        for name, item in models.items():
            entries += 1
            price = rates.get(name)
            if not isinstance(price, dict) or not isinstance(item, dict) or not name:
                partial = True
                continue
            valid = True
            if 'measured_calls' in item:
                valid = item['measured_calls'] == item.get('calls')
            for key in _CATEGORIES:
                count = _count(item.get(key, 0 if key.startswith('cache_') else None))
                if count is None:
                    valid = False
                    continue
                if not count:
                    continue
                rate = price.get(key + '_per_1m')
                if type(rate) not in (int, float) or not 0 <= rate <= 1e300:
                    valid = False
                    continue
                added = count / 1e6 * rate
                if not math.isfinite(subtotal + added):
                    valid = False
                    continue
                subtotal += added
                observed = True
            covered += int(valid)
            partial |= not valid
    # An old or corrupt file with only zeroes cannot prove a zero-dollar bill.
    known = subtotal if observed else None
    return {'status': 'unknown' if known is None else 'partial' if partial else 'estimated',
            'estimate': None if partial else known, 'subtotal': known,
            'covered_entries': covered, 'entries': entries, 'assumed_model': assumed}
