"""Independent witnesses outside the WAL. Never join these by clock alone."""
from __future__ import annotations

from functools import lru_cache
from pathlib import PurePosixPath

from activity_life import _paths


SCHEMA = '''
CREATE TABLE trace(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    stream TEXT, ts, kind TEXT, run_id TEXT, call_id TEXT, task_id TEXT,
    chat_id TEXT, event_id TEXT, desire_id TEXT, unit_id TEXT);
CREATE INDEX trace_run ON trace(run_id) WHERE run_id IS NOT NULL;
CREATE INDEX trace_stream ON trace(stream,ts);
CREATE TABLE model_call(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    ts REAL, run_id TEXT, chat_id TEXT, task_id TEXT, role TEXT, model TEXT,
    ok INTEGER, ms INTEGER, input_tokens INTEGER, output_tokens INTEGER,
    cached INTEGER, retries INTEGER, iteration INTEGER, fallback INTEGER);
CREATE INDEX model_call_run ON model_call(run_id,ts);
'''

STREAMS = {
    'model': ('.state/llm_calls.jsonl', '.state/llm_calls.jsonl.1'),
    'hand': ('.state/hands.jsonl',), 'tool_offering': ('tool_offerings/events.jsonl',),
    'desire': ('desires/events.jsonl',), 'self': ('self/observations.jsonl',),
    'computer': ('computer/events/*.jsonl',), 'access': ('access/events/*.jsonl',),
    'social': ('social/*.jsonl', 'social/*/*.jsonl', 'social/*/*/*.jsonl'),
    'lesson': ('.forge/lessons.jsonl', '.forge/patterns.jsonl', '.state/lessons/availability.jsonl'),
    'worker_usage': ('.forge/tasks/*/usage-ledger.jsonl',),
    'worker_message': ('.forge/tasks/*/mailbox.jsonl',),
    'worker_plan': ('.forge/tasks/*/swarm.json', '.forge/tasks/*/claims.json',
                    '.forge/tasks/*/coordinator-checkpoints/*.json'),
    'pulse': ('.state/social_pulse.json',),
    'owner_delivery': ('.state/owner_delivery/events.jsonl',),
    'addressed_reply': ('.state/addressed-replies/*.jsonl',),
    'perception': ('.state/perception_skips.jsonl',), 'denial': ('.state/denials.jsonl',),
    'night': ('.state/sleep_receipts.jsonl', '.state/gnome_verdicts.jsonl'),
    'selection': ('.state/forks-selection.jsonl',),
    'service': ('.state/services.jsonl', '.state/hostops.jsonl'),
    'telegram': ('.state/telegram_admin.jsonl', '.state/telegram_membership.jsonl',
                 '.state/telegram_moderation.jsonl'),
    'identity': ('.state/identity/load_events.jsonl', '.state/identity/deformations.jsonl'),
}


def files(base):
    for stream, patterns in STREAMS.items():
        for pattern in patterns:
            for path in _paths(base.absolute(), ['memory', *pattern.split('/')]):
                yield path, 'json' if pattern.endswith('.json') else 'jsonl'


@lru_cache(maxsize=256)
def _stream(relative):
    path = PurePosixPath(relative)
    return next(key for key, patterns in STREAMS.items()
                if any(path.match('memory/' + pattern) for pattern in patterns))


def index(db, record_id, relative, line, value):
    stream = _stream(relative)
    if not isinstance(value, dict):
        raise ValueError('expected trace object')

    def field(*keys):
        for key in keys:
            v = value.get(key)
            if isinstance(v, (int, float, str)):
                return v
        return None

    run, chat, task = field('run_id'), field('chat_id'), field('task_id')
    if stream.startswith('worker_'):
        task = relative.split('/')[3]
    if stream == 'model':
        # _call_trace uses its own short field names, sometimes truncated by
        # the writer. Retry counters are not separate confirmed model answers.
        run, chat, task = field('run'), field('chat'), field('task')
        db.execute('INSERT INTO model_call VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            record_id, field('ts'), run, chat, task, field('role'), field('model'), field('ok'),
            field('ms'), field('in'), field('out'), field('cached'), field('retries'),
            field('iter'), field('fallback')))
    db.execute('INSERT INTO trace VALUES(?,?,?,?,?,?,?,?,?,?,?)', (
        record_id, stream, field('ts', 'at', 'created_at'), field('kind', 'event_type', 'action'),
        run, field('call_id'), task, chat, field('event_id', 'id'), field('desire_id'),
        field('unit_id', 'agent_id')))
