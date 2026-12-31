"""Private run activity: structural WAL receipts, not source grants or proof of current effects."""
from __future__ import annotations

from datetime import datetime
import hashlib
import os
from pathlib import Path
import re

from core.secrets import credential_floor
import forks_runs as runs
from forks_runs import _require
from run_retention import EvidenceNotFound, _discovery_directory
from telegram_outbox import stable_random_id
from tool_report import OUTCOMES
from run_manager import TOOL_RESOLUTION_OUTCOMES, _linked_read_closed


_MODEL = ('model_started', 'model_completed', 'model_failed')
_RECAP = ('recap_written', 'recap_recovered')
TOOL_EVENTS = ('tool_result', 'tool_failed', 'tool_completed', 'tool_reconciled', 'tool_uncertain_error',
               'telegram_media_permanently_refused', 'resolve_linked_read')
_TRANSPORT = {'direct_outbox_intent': 'telegram-outbox-intent',
              'direct_outbox_projection': 'telegram-outbox-projection', 'tool_result': 'telegram-delivery'}
_USAGE = ('schema', 'in', 'out', 'cache_read', 'cache_creation', 'input_tokens', 'output_tokens',
          'prompt_tokens', 'completion_tokens', 'total_tokens', 'cached_tokens')


def _id(value):
    return (isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.:-]{0,191}', value)
            and not credential_floor(value))


def _time(value):
    _require(re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+(?:Z|[+-][0-9]{2}:[0-9]{2})', value))
    datetime.fromisoformat(value.replace('Z', '+00:00'))
    return value


def _number(value):
    return type(value) is int and 0 <= value < 2**63


def _receipt(directory, proof, kind):
    # Only the named transport proofs, never an inline preview, tool body or recap.
    ref, name = proof[kind], _TRANSPORT[kind]
    _require(ref['path'] == f"results/{ref['result_id'][7:]}-{name}.log" and ref['encoding'] == 'utf-8'
             and _number(ref['size']) and 0 < ref['size'] <= runs._BODY_LIMIT)
    raw = runs.read_evidence_bytes(directory / ref['path'], max_bytes=ref['size'])
    _require(len(raw) == ref['size'] and hashlib.sha256(raw).hexdigest() == ref['sha256'])
    return runs._object(raw)


def _sent(directory, ctx, call, proof):
    """One unique ordered intent/acceptance pair on the owner's immutable DM route."""
    rid = ctx['run_id']
    owner = ctx['delivery_chat_id']
    if proof['tool'] == 'telegram.deliver':
        _require(call == 'delivery:' + rid and proof['key'] == 'telegram-delivery:' + rid
                 and proof['chat'] == owner and _number(proof['chars']) and proof['chars'] > 0)
        receipt = _receipt(directory, proof, 'tool_result')
        ids = receipt['message_ids']
        _require(receipt.get('silent', False) is False and receipt.get('media_count') == 0
                 and proof['media'] == 0 and isinstance(receipt['text'], str)
                 and len(receipt['text']) == proof['chars'] and isinstance(ids, list)
                 and all(re.fullmatch(r'[1-9][0-9]{0,18}', mid) and _number(int(mid)) for mid in ids))
        return {int(mid): proof['receipt_seq'] for mid in ids}

    key = f'telegram-outbox:{rid}:tool:{call}'
    _require(proof['key'] == key)
    prepared = _receipt(directory, proof, 'direct_outbox_intent')
    accepted = _receipt(directory, proof, 'direct_outbox_projection')
    entry = prepared['entry']
    mid = accepted['message_id']
    _require(prepared['schema'] == 'praxis.direct-outbox-intent.v1'
             and accepted['schema'] == 'praxis.direct-outbox-projection.v1'
             and prepared['origin'] == {k: ctx[k] for k in ('principal_id', 'scope', 'origin_chat_id',
                                                           'origin_message_ids', 'delivery_chat_id')}
             and entry['run_id'] == rid and entry['call_id'] == call and entry['tool'] == 'reply'
             and entry['purpose'] == 'tool:reply' and entry['kind'] == 'text'
             and type(entry['peer_id']) is int and str(entry['peer_id']) == owner and entry['topic_id'] is None
             and entry['key'] == accepted['key'] == key and type(entry['random_id']) is int
             and entry['random_id'] == stable_random_id(key) and _number(mid) and mid > 0)
    text = entry['payload']['text']
    _require(isinstance(text, str) and text and entry['payload']['sha256'] == hashlib.sha256(text.encode()).hexdigest())
    return {mid: proof['receipt_seq']}


def _confirmed(directory, ctx, deliveries):
    sent, ambiguous = {}, set()
    for call, proof in deliveries.items():
        try:
            accepted = _sent(directory, ctx, call, proof)
        except runs._UNAVAILABLE as exc:
            if runs._io_failure(exc):
                raise
            if isinstance(exc.__cause__, FileNotFoundError) and not isinstance(exc, EvidenceNotFound):
                # An ancestor vanished. Only a still-absent results directory
                # inside a present run is a stable gap; do not infer which
                # ancestor failed from its basename (a run can be named results).
                with _discovery_directory(directory) as fd:
                    try:
                        os.stat('results', dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                raise
            continue
        ambiguous.update(sent.keys() & accepted.keys())
        sent.update(accepted)
    for mid in ambiguous:
        del sent[mid]
    return sent


def verify_transport(snapshot, mid=None):
    # The WAL pins bytes, not their continued availability. Recheck even
    # previously missing competitors: a restored proof can make a link ambiguous.
    if snapshot.transport is None:
        return
    deliveries, expected = snapshot.transport
    current = _confirmed(snapshot.path.parent, runs._object(snapshot.raw)['context'], deliveries)
    if mid is None:
        _require(current == expected)  # trace order, outcomes and pagination
    else:
        _require(current.get(mid) == expected[mid])


def load(base: Path, owner: str, rid: str, *, need_sent=True, references=None):
    """Return the checked snapshot and a JSON projection. Never persist the snapshot."""
    _require(re.fullmatch(r'[1-9][0-9]{0,31}', owner) and _id(rid))
    steps, starts, deliveries, models = [], {}, {}, {}
    list_reads = {}
    closed = False

    def observe(row):
        nonlocal closed
        kind, call = row['kind'], row.get('call_id')
        if kind == 'status_changed' and row['to_status'] in ('done', 'failed', 'cancelled'):
            closed = True
            if (row.get('control_action') == 'resolve_linked_read' and call in list_reads
                    and _linked_read_closed(row, list_reads[call])):
                steps.append(dict(kind='resolve_linked_read', seq=row['seq'], at=_time(row['at']),
                                  tool='coding_session', start_seq=starts[call][1], outcome='unknown'))
        if closed and kind not in _RECAP and kind != 'direct_outbox_projection':
            # The runner can record a definitive no-attempt failure after
            # terminal status. Dead-letter alone is NOT evidence of failure.
            if kind != 'tool_failed' or row.get('name') != 'telegram-outbox-dead-letter':
                return
        if need_sent and kind in _TRANSPORT and (kind != 'tool_result' or row.get('name') == 'telegram-delivery'):
            # Keep only reference coordinates until eligibility of the whole WAL is known.
            if proof := deliveries.get(call):
                ref = row['result']
                if (kind in proof or row.get('name') != _TRANSPORT[kind]
                        or (kind == 'tool_result') != (proof['tool'] == 'telegram.deliver')
                        or (kind == 'direct_outbox_projection' and 'direct_outbox_intent' not in proof)
                        or (kind == 'tool_result' and 'call_id' not in ref) or ref.get('call_id', call) != call):
                    del deliveries[call]
                else:
                    proof[kind] = {k: ref[k] for k in ('result_id', 'path', 'encoding', 'size', 'sha256')}
                    proof['receipt_seq'] = row['seq']
        if kind == 'resolve_linked_read' or kind not in (*_MODEL, *_RECAP, 'tool_started', *TOOL_EVENTS):
            return
        step = dict(seq=row['seq'], at=_time(row['at']), kind=kind)
        if kind not in _RECAP and _id(call):
            step['call_id'] = call
        if kind in _MODEL:
            if kind == 'model_started' and _id(call):
                models[call] = row['seq'] if call not in models else None
            elif kind != 'model_started':
                if _id(call) and models.get(call):
                    step['start_seq'] = models[call]
                    models[call] = None
                else:
                    step['start_missing'] = True
            if kind == 'model_failed' and (row.get('group_not_dispatched') is True
                                           or row.get('linked_not_dispatched') is True):
                step['not_dispatched'] = True
            if _id(row.get('model')):
                step['model'] = row['model']
            if _number(row.get('duration_ms')):
                step['duration_ms'] = row['duration_ms']
            usage = row.get('usage')
            if isinstance(usage, dict) and (counts := {k: usage[k] for k in _USAGE if _number(usage.get(k))}):
                step['usage'] = counts
        elif kind == 'tool_started':
            tool = row['tool']
            starts[call] = (tool, row['seq'])
            if tool == 'coding_session' and row.get('args') == {'action': 'list'}:
                list_reads[call] = row
            if references is not None and tool == 'reconcile_run':
                args = row.get('args')
                keys = ('run_id', 'call_id', 'outcome')
                if isinstance(args, dict) and not args.get('close') and all(isinstance(args.get(k), str) for k in keys):
                    target, target_call, outcome = (args[k].strip() for k in keys)
                    if _id(target) and _id(target_call) and outcome.lower() in TOOL_RESOLUTION_OUTCOMES:
                        references[row['seq']] = (target, target_call, outcome.lower())
            if _id(tool):
                step['tool'] = tool
            if (need_sent and tool in ('telegram.deliver', 'reply') and 'call_id' in step
                    and row.get('side_effect') is True and row.get('idempotent') is True):
                args = row['args']
                _require(isinstance(args, dict))
                deliveries[call] = dict(tool=tool, key=row.get('idempotency_key'),
                                        chat=args.get('chat_id'), chars=args.get('text_chars'), media=args.get('media_count'))
        elif kind in TOOL_EVENTS:
            if not call or call not in starts:
                return  # Unbound ResultRefs are not evidence of a particular tool call.
            tool, seq = starts[call]
            step['start_seq'] = seq
            if _id(tool):
                step['tool'] = tool
            if kind == 'tool_result':
                ref = row['result']
                _require(ref.get('call_id', call) == call and int(ref['result_id'][7:]) > 0
                         and ref['result_id'] == f"result-{int(ref['result_id'][7:]):04d}")
                if (tool, row['name']) in (('telegram.deliver', 'telegram-delivery'),
                                          ('telegram.send_media', 'telegram-media')):
                    # A composite receipt also exists for silence. Never infer
                    # acceptance from the WAL pointer alone.
                    steps.append(dict(step, kind='transport_recorded'))
                    return
                if row['name'] != tool and row['name'] != 'telegram-outbox-dead-letter':
                    # Intermediates (e.g. telegram-text) are not additional tool outcomes.
                    return
                if ref.get('call_id') and row['name'] == tool and ref.get('encoding') == 'utf-8':
                    step['result_id'] = ref['result_id']
                outcome = row.get('metadata', {}).get('outcome')
                step['outcome'] = outcome if outcome in OUTCOMES else 'unknown'
            elif kind == 'tool_reconciled':
                _require(row['outcome'] in TOOL_RESOLUTION_OUTCOMES)
                step['outcome'] = row['outcome']
            else:
                step['outcome'] = {'tool_failed': 'failed', 'tool_completed': 'completed',
                                   'telegram_media_permanently_refused': 'refused',
                                   'tool_uncertain_error': 'in_doubt'}[kind]
        steps.append(step)

    snapshot = runs._snapshot(base, rid, owner, observe=observe)
    manifest = runs._object(snapshot.raw)
    ctx = manifest['context']
    origins, sent = set(), {}
    if ctx['kind'] == 'chat_turn':
        _require(isinstance(ctx['origin_message_ids'], list))
        origins.update(n for n in ctx['origin_message_ids'] if _number(n) and n > 0)
        sent = _confirmed(snapshot.path.parent, ctx, deliveries)
        if deliveries:
            snapshot = snapshot._replace(transport=(deliveries, sent.copy()))
    accepted_steps = []
    confirmed = set(sent.values())
    for call, proof in deliveries.items():
        if proof.get('receipt_seq') in confirmed:
            accepted_steps.append(dict(kind='delivery_accepted', seq=proof['receipt_seq'],
                                       tool=proof['tool'], start_seq=starts[call][1]))
    runs._stable(snapshot)
    return snapshot, dict(version=snapshot.digest.hexdigest(), run_id=rid, status=snapshot.status,
                          kind=ctx['kind'], created_at=_time(manifest['created_at']),
                          origins=sorted(origins), sent=sorted(sent), receipt_seq=sent, steps=steps,
                          accepted=accepted_steps)
