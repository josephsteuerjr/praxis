"""Ordinary commitments belong to one verified window input, not just an owner flag."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import re

import run_context
import run_manager

_projection = ContextVar('case_origins', default=None)


@contextmanager
def read_scope():
    """Reuse verified creation facts only within a single read-only projection."""
    token = _projection.set({})
    try:
        yield
    finally:
        _projection.reset(token)


def _read(rid, current=None):
    import agent
    adapter = getattr(agent, '_helene_continuity', None)
    if adapter is None:
        raise ValueError('case_no_window')
    # A view must not acquire a lease or project an unpublished WAL tail.
    # Only use immutable creation facts, checked against the original snapshot.
    manager = agent._runs()
    cache = _projection.get()
    if cache is not None and rid in cache:
        ctx, result = cache[rid]
        if current is not None and ctx.with_status(current.status) != current:
            raise ValueError('case_source_changed')
        if adapter.owner_stamp() != result['owner_stamp']:
            raise ValueError('case_owner_changed')
        return dict(result)
    manifest = run_manager._read_json(manager.path(rid) / 'manifest.json')
    ctx = run_context.RunContext.from_dict(manifest['context'])
    if (ctx.run_id != rid or ctx.kind != 'chat_turn' or ctx.scope != 'owner'
            or ctx.work_id or ctx.forge_task_id or ctx.origin_message_ids
            or (current is not None and current.to_dict() != ctx.with_status(current.status).to_dict())):
        raise ValueError('case_not_owner_chat')
    binding = adapter.verify_local_owner(rid, ctx, published=manifest)
    room, ingress = ctx.origin_chat_id, binding.get('ingress_id')
    if (not isinstance(ingress, str) or not re.fullmatch(
            r'note:[0-9]{8}T[0-9]{12}Z' + ('' if room == 'window' else '__to__' + re.escape(room)), ingress)):
        raise ValueError('case_missing_input')
    # The snapshot read can outlast a portable profile switch. This check is
    # needed for source() as well as verify(), including linked promises.
    if getattr(agent, '_helene_continuity', None) is not adapter or adapter.owner_stamp() != binding['owner_stamp']:
        raise ValueError('case_owner_changed')
    result = dict(run_id=rid, kind=ctx.kind, scope=ctx.scope, principal_id=ctx.principal_id,
                  chat_id=room, message_ids=[], owner_stamp=binding['owner_stamp'], ingress_id=ingress)
    if cache is not None:
        cache[rid] = (ctx, result)
    return dict(result)


def source(ctx):
    if not isinstance(ctx, run_context.RunContext) or ctx.kind != 'chat_turn' or ctx.scope != 'owner':
        raise ValueError('case_not_owner_chat')
    try:
        return _read(ctx.run_id, ctx)
    except (OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError('case_source_unavailable') from exc


def verify(source):
    if not isinstance(source, dict) or not isinstance(source.get('run_id'), str):
        return False
    try:
        observed = _read(source['run_id'])
        if observed != {k: v for k, v in source.items() if k != 'call_id'}:
            return False
        # Snapshot verification may have waited on I/O. A move or owner edit
        # cannot transfer an old commitment while its origin was being read.
        import agent
        adapter = getattr(agent, '_helene_continuity', None)
        return adapter is not None and adapter.owner_stamp() == observed['owner_stamp']
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        return False
