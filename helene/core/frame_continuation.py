"""Private, source-proved FIRST-input continuation, never a history store.

The complete successful first request is kept before tool iterations mutate it.
Only new accepted canonical conversation/evidence is appended next turn. Growth
has no overhead reset: an authored fold or explicit incompatible source/route/
audience boundary starts a new seed and records why. KEAT retains its own path.

Groups may opt into the canonical policy in memory/policies/context-continuity.json.
An authored group projection always uses it: the proposal and marked boundaries
move as messages arrive. Rebuild from the admitted source every time and compare
only digests of the unchanged prefix. This is not a provider cache-hit metric.
"""
from __future__ import annotations
import copy
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
import uuid
import context_policy
import dialogue_projection
import frame_layout
import frame_language

_SOURCE = ContextVar('helene_dialogue_source', default=None)
_PLAN = ContextVar('helene_first_input', default=None)
_REASON = ContextVar('helene_first_input_unavailable', default='')
_LOCK = threading.RLock()
SCHEMA = 'helene.first-input.v2'
CANONICAL_SCHEMA = 'helene.canonical-input.v1'
_LOG = logging.getLogger(__name__)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _sha(value):
    return hashlib.sha256(_json(value).encode('utf-8')).hexdigest()


def dialogue(records, *, exact=False):
    """Group by role; the marked Desk tape keeps the authors' outside whitespace."""
    rows = [(row.get('direction') == 'out', str(row.get('line') or ''))
            for row in records if str(row.get('line') or '').strip()]
    if not any(outgoing for outgoing, _ in rows):
        # The local FIRST path admits a first-ever input before an answer exists.
        return [], '\n'.join(text for _, text in rows)
    return dialogue_projection.turns_to_dialogue(rows, exact=exact)


@contextmanager
def bind_source(source, refresh, *, reason=''):
    token = _SOURCE.set((copy.deepcopy(source), refresh) if source else None)
    reason_token = _REASON.set(str(reason))
    try:
        yield
    finally:
        _SOURCE.reset(token)
        _REASON.reset(reason_token)


def source_bound():
    bound = _SOURCE.get()
    if bound is None or os.getenv('PRAXIS_FRAME_CONTINUATION', 'on') != 'on':
        return False
    if os.getenv('PRAXIS_KEAT') != 'serve' and os.getenv('PRAXIS_KEAT_CAPTURE') != 'on':
        return True
    # Desk stages its owner's DM process-wide. This does not enroll an
    # unrelated group. Preserve the KEAT path for other/unknown configurations.
    source = bound[0]
    if source.get('desk_group') is not True:
        return False
    import keat_runtime
    pairs = keat_runtime.enrollment_pairs(os.environ)
    return bool(pairs and all(mode == 'owner' and stream != str(source['chat'])
                              for mode, stream in pairs))


def source_selection():
    bound = _SOURCE.get()
    return copy.deepcopy(bound[0]) if bound else None


def audience_key(ctx):
    """Frozen admission identity, not authority granted by remembered material."""
    return {key: getattr(ctx, key, None) for key in
            ('chat_id', 'room_chat_id', 'is_dm', 'scope', 'owner', 'known', 'family',
             'principal_id', 'praxis_self', 'hide_identity_load', 'owner_audience')}


def _source_audience(ctx, source):
    return {'chat': str(ctx.chat_id), 'is_dm': bool(ctx.is_dm),
            'owner': bool(ctx.owner_audience), 'installation': _sha(source.get('admission'))}


def admit_bound(ctx, history, user_msg):
    """Re-admit raw source occurrences before compiling any prompt material.

    This records selection admission, not a new claim about the message author.
    Exact source IDs survive edits/restart. A later public scope cannot re-import
    previously owner-admitted raw words just by rebuilding a fresh packet.
    """
    bound = _SOURCE.get()
    if not source_bound() or bound is None or not isinstance(user_msg, str):
        return history, user_msg
    source, refresh = bound
    if dialogue(source['rows'], exact=source.get('exact_dialogue', False)) != (history, user_msg):
        return history, user_msg
    audience = _source_audience(ctx, source)
    if source.get('admission_projection') == _sha(audience):
        return history, user_msg
    path = Path(source['cache_root']) / (_sha(source['chat']) + '.admissions.json')
    with _LOCK:
        try:
            admissions = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            admissions = {'schema': 'helene.source-admissions.v1', 'rows': {}}
        for row in source['rows']:
            identity = str(row.get('source_id') or row.get('id') or '')
            if identity:
                tag = (row.get('meta') or {}).get('source_audience') or row.get('source_audience')
                captured = dict(audience)
                if isinstance(tag, dict):
                    captured.update(chat=str(tag.get('chat') or source['chat']),
                                    is_dm=bool(tag.get('is_dm', True)), owner=bool(tag.get('owner', True)))
                    if tag.get('owner_id') and tag['owner_id'] != str((source.get('admission') or {}).get('owner') or ''):
                        captured['installation'] = 'previous-owner'
                admissions['rows'].setdefault(identity, captured)
        _write(path, {k:v for k,v in admissions.items() if k != 'checksum'})

    def project(fresh):
        current = _source_audience(ctx, fresh)
        def visible(row):
            identity = str(row.get('source_id') or row.get('id') or '')
            admitted = admissions['rows'].get(identity, current)
            return (admitted['chat'] == current['chat']
                    and admitted['installation'] == current['installation']
                    and (current['owner'] or (not admitted['owner']
                         and admitted['is_dm'] == current['is_dm'])))
        return dict(fresh, rows=[copy.deepcopy(r) for r in fresh['rows'] if visible(r)],
                    admission_projection=_sha(current))
    admitted = project(source)
    _SOURCE.set((admitted, lambda: project(refresh())))
    admitted_history, admitted_current = dialogue(admitted['rows'], exact=admitted.get('exact_dialogue', False))
    if not admitted_current.strip():
        raise ValueError('source audience changed; a newly admitted input is required')
    return admitted_history, admitted_current


def _hashes(source):
    rows = source['rows']
    if not rows or any(not (row.get('source_id') or row.get('id')) for row in rows):
        raise ValueError('source identities unavailable')
    return [_sha(row) for row in rows]


def _load(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if (value['schema'] in (SCHEMA, CANONICAL_SCHEMA)
                and value['checksum'] == _sha({k:v for k,v in value.items() if k != 'checksum'})):
            return value
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _write(path, value):
    value = {k: copy.deepcopy(v) for k, v in value.items() if k != 'checksum'}
    value['checksum'] = _sha(value)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as sink:
            sink.write(_json(value)); sink.flush(); os.fsync(sink.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass
class Plan:
    path: Path
    generation: str
    binding: dict
    rows: list
    messages: list
    request_sha: str
    refresh: object
    reused: int = 0
    observed: bool = False
    reason: str = 'first'
    dispatched: object = None
    source_ids: object = None
    embedded: object = None
    expected_provider: object = None
    prepared_length: int = 0
    admission_sha: str = ''
    schema: str = SCHEMA

    def __post_init__(self):
        self.prepared_length = len(self.messages)


def prepare(*, ctx, history, user_msg, messages, system, tools, model_key,
            prefix_messages, hands, render, capture_state=None, expected_provider=None,
            render_current=None, authored_group=False):
    """Check raw admitted history/current; messages are the final (possibly marked) view."""
    bound = _SOURCE.get()
    try:
        if (not source_bound() or capture_state is not None or not isinstance(user_msg, str)):
            return None
        source, refresh = bound
        if source.get('desk_group') and ctx.is_dm:
            return None
        exact = source.get('exact_dialogue', False)
        if str(ctx.chat_id) != source['chat'] or dialogue(source['rows'], exact=exact) != (history, user_msg):
            return None
        import forks_runtime
        # SQL can retire a proof without a conversation edit. Never append a
        # prior request containing its stale dossier or old activity instead.
        canonical = (forks_runtime.active() is not None or not ctx.is_dm and (
            authored_group or source.get('desk_group') or context_policy.read()['continuation_mode'] == 'canonical'))
        schema = CANONICAL_SCHEMA if canonical else SCHEMA
        hashes = _hashes(source)
        binding = {key: _sha(value) for key, value in dict(
            system=system, tools=tools, model=model_key, epoch=prefix_messages,
            audience=audience_key(ctx), admission=source.get('admission'), hands=hands,
            frame_language=frame_language.fingerprint(),
            dossier_revocations=frame_layout.snapshot().get('dossier_revocations') or [],
            render={k:v for k,v in os.environ.items()
                    if k.startswith('PRAXIS_FRAME_') or k in
                    ('PRAXIS_DIALOGUE_ROLES', 'PRAXIS_DOSSIER_PRIVATE_IN_ROOMS')}).items()}
        path = Path(source['cache_root']) / (_sha(source['chat']) + '.json')
        generation = _sha([source['source'], source['generation']])
        projected, reused, reason = copy.deepcopy(messages), 0, 'first'
        with _LOCK:
            saved = _load(path)
        if saved:
            if saved['schema'] != schema:
                reason = 'continuation_policy_changed'
            elif saved['generation'] != generation:
                reason = 'source_generation_changed'
            elif (expected_provider is not None and saved.get('actual_provider') is not None
                  and saved['actual_provider'] != expected_provider):
                reason = 'provider_route_changed'
            elif saved['binding'] != binding:
                changed = sorted(k for k in binding if saved['binding'].get(k) != binding[k])
                reason = 'binding_changed:' + ','.join(changed)
            elif hashes[:len(saved['rows'])] != saved['rows']:
                reason = 'source_edited_deleted_or_reordered'
            elif len(saved['rows']) >= len(hashes):
                reason = 'no_new_canonical_reply'
            elif canonical:
                # Never splice a prior packet or reconstruct a suffix. The current
                # renderer owns role regrouping, fresh evidence and all annotations.
                for digest, message in zip(saved['prefix_hashes'], projected[:-1]):
                    if digest != _sha(message):
                        break
                    reused += 1
                reason = 'common_prefix' if reused else 'prefix_changed'
            else:
                suffix = source['rows'][len(saved['rows']):]
                embedded = saved.get('embedded') or {}
                changed = any(str(r.get('source_id') or r.get('id')) in embedded
                              and _sha(r) != embedded[str(r.get('source_id') or r.get('id'))]
                              for r in suffix)
                if changed:
                    return Plan(path, generation, binding, hashes, projected,
                                _sha([system, projected, tools]), refresh,
                                reason='embedded_source_edited', source_ids=[str(r.get('source_id') or r.get('id')) for r in source['rows']])
                suffix = [r for r in suffix if str(r.get('source_id') or r.get('id')) not in embedded]
                suffix_history, suffix_current = dialogue(suffix, exact=exact)
                if ((suffix_history and suffix_current == user_msg)
                        or (not suffix_history and suffix_current and callable(render_current))):
                    import frame_dossiers
                    current_message = (render_current(suffix_current) if callable(render_current)
                                       else copy.deepcopy(messages[-1]))
                    projected = (copy.deepcopy(saved['messages'])
                                 + render(suffix_history, hands=hands)
                                 + frame_dossiers.newly_admitted_messages(saved['messages'], messages)
                                 + [current_message])
                    reused, reason = len(saved['messages']), 'continued'
                else:
                    reason = 'accepted_reply_not_in_suffix'
        # No 2x/size heuristic may discard a successful FIRST input. Capacity is
        # handled by an authored fold or an explicit provider limit, not guessed.
        return Plan(path, generation, binding, hashes, projected,
                    _sha([system, projected, tools]), refresh, reused, reason=reason,
                    source_ids=[str(r.get('source_id') or r.get('id')) for r in source['rows']],
                    expected_provider=expected_provider, admission_sha=_sha(source.get('admission')),
                    schema=schema)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        _LOG.warning('FIRST input preparation unavailable; current canonical assembly retained')
        return None


@contextmanager
def bind(plan):
    token = _PLAN.set(plan)
    try:
        yield
    finally:
        _PLAN.reset(token)


def receipt():
    plan = _PLAN.get()
    if plan is None and _REASON.get():
        return {'schema': SCHEMA, 'status': 'not_applied:' + _REASON.get(),
                'reused_messages': 0, 'source_rows': 0}
    return ({'schema': plan.schema, 'status': plan.reason, 'reused_messages': plan.reused,
             'reuse_basis': ('exact_common_canonical_prefix' if plan.schema == CANONICAL_SCHEMA
                             else 'saved_first_input'),
             'source_rows': len(plan.rows), 'input_utf8_bytes': len(_json(plan.messages).encode('utf-8'))}
            if plan else None)


def dispatch(*, system, messages, tools, critical=False):
    """Freeze the real first transport input, including admitted boundary FIFO.

    Called immediately before the provider. Subsequent tool requests cannot
    replace this snapshot. No synthetic tool trace can be imported next turn.
    """
    plan = _PLAN.get()
    if plan is None or plan.observed or plan.dispatched is not None:
        return
    if (critical or messages is not plan.messages
            or _sha([system, messages[:plan.prepared_length], tools]) != plan.request_sha):
        plan.observed = True
        return
    # A boundary callback may append admitted user inputs before the first call.
    # Original messages may not be edited/replaced by another projection.
    plan.dispatched = (_sha([system, messages, tools]), copy.deepcopy(messages))
    if plan.schema == CANONICAL_SCHEMA:
        # Only the prefix *before* the original current input can be checkpointed.
        # Even an admitted FIFO append cannot make that packet into history.
        return
    import addressed_replies
    extra_ids = addressed_replies.staged_ids() - set(plan.source_ids or [])
    if extra_ids:
        try:
            fresh = plan.refresh()
            plan.embedded = {str(r.get('source_id') or r.get('id')): _sha(r)
                             for r in fresh['rows'] if str(r.get('source_id') or r.get('id')) in extra_ids}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            plan.observed = True
            _LOG.warning('FIRST boundary source proof unavailable; checkpoint not replaced')


def observe(*, system, messages, tools, critical=False, provider_route=None):
    plan = _PLAN.get()
    if plan is None or plan.observed:
        return
    plan.observed = True
    try:
        digest = _sha([system, messages, tools])
        if (critical or messages is not plan.messages
                or digest != (plan.dispatched[0] if plan.dispatched else plan.request_sha)):
            return
        with _LOCK:
            fresh = plan.refresh()
            if (_sha([fresh['source'], fresh['generation']]) != plan.generation
                    or (plan.admission_sha and _sha(fresh.get('admission')) != plan.admission_sha)
                    or _hashes(fresh)[:len(plan.rows)] != plan.rows):
                return
            previous = _load(plan.path)
            if (previous and previous['generation'] == plan.generation
                    and previous['rows'] == _hashes(fresh)[:len(previous['rows'])]
                    and (len(previous['rows']) > len(plan.rows)
                         or (len(previous['rows']) == len(plan.rows)
                             and previous['binding'] == plan.binding
                             and previous['schema'] == plan.schema))):
                return
            kept = plan.dispatched[1] if plan.dispatched else messages
            value = dict(schema=plan.schema, generation=plan.generation, binding=plan.binding,
                         rows=plan.rows, reason=plan.reason, actual_provider=provider_route)
            if plan.schema == CANONICAL_SCHEMA:
                value['prefix_hashes'] = [_sha(m) for m in kept[:plan.prepared_length - 1]]
            else:
                value.update(messages=kept, embedded=plan.embedded or {})
            _write(plan.path, value)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        _LOG.warning('FIRST input checkpoint unavailable; canonical source retained')


def write_checkpoint(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(_json(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
