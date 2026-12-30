"""Read-only projection of RunManager's durable files, not a replay or a delivery ledger.

A run is identified by (bucket, run_id), a call within it by call_id. Keep each
WAL row even without a manifest, start, body or terminal event. `run.status` and
`run.event_seq` are the manifest's own observations; an unpublished tail can be
newer. `step.tool` is the recorded tool, `step.name` a result label (not always
the tool). Neither a successful hand nor a transport ResultRef proves delivery.
Use original(record_id) for args including redaction markers, metadata and inline
previews. With oversized_fields=1, unusually long strings (>4096 characters)
are NULL in the compact columns and only present in the original. Bodies are
separate run_file records, joined by bucket,run_id,body_path.
An archive_locator describes a cold address only; read_run_result owns resolution
and verification against the published journal and the configured archive.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import stat


SCHEMA = """
CREATE TABLE run(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    run_id TEXT, bucket TEXT, kind TEXT, status TEXT, chat_id TEXT, delivery_chat_id TEXT,
    principal_id TEXT, scope TEXT, goal TEXT, model_profile TEXT, work_id TEXT, work_alarm_id TEXT,
    forge_task_id TEXT, hourly_pulse_id TEXT, created_at TEXT, updated_at TEXT, started_at TEXT,
    terminal_at TEXT, reason TEXT, revision INTEGER, event_seq INTEGER, result_seq INTEGER,
    artifact_seq INTEGER, context_sha256 TEXT, recap_status TEXT, recap_sha256 TEXT, promotion_event_id TEXT,
    oversized_fields INTEGER
);
CREATE INDEX run_identity ON run(run_id,bucket);
CREATE INDEX run_time ON run(created_at);
CREATE TABLE run_origin(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    run_id TEXT, bucket TEXT, chat_id TEXT, message_id INTEGER, position INTEGER,
    PRIMARY KEY(record_id,position)
) WITHOUT ROWID;
CREATE INDEX run_message ON run_origin(chat_id,message_id);
CREATE TABLE step(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    run_id TEXT, bucket TEXT, seq INTEGER, at TEXT, kind TEXT, event_id TEXT,
    tool TEXT, name TEXT, call_id TEXT, parent_call_id TEXT, side_effect INTEGER, idempotent INTEGER,
    result_id TEXT, artifact_id TEXT, body_path TEXT, body_sha256 TEXT, body_size INTEGER,
    outcome TEXT, error TEXT, reason TEXT, from_status TEXT, to_status TEXT, projection TEXT,
    model TEXT, framework TEXT, duration_ms INTEGER, stop_reason TEXT,
    input_tokens INTEGER, output_tokens INTEGER, not_dispatched INTEGER, oversized_fields INTEGER
);
CREATE INDEX step_run ON step(run_id,bucket,seq);
CREATE INDEX step_tool ON step(tool) WHERE tool IS NOT NULL;
CREATE TABLE run_link(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    field TEXT, target TEXT, PRIMARY KEY(record_id,field)
) WITHOUT ROWID;
CREATE INDEX run_target ON run_link(target);
CREATE TABLE run_file(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    run_id TEXT, bucket TEXT, kind TEXT, body_path TEXT, result_id TEXT, artifact_id TEXT,
    archived_at TEXT, body_sha256 TEXT, body_size INTEGER
);
CREATE INDEX run_body ON run_file(run_id,bucket,body_path);
CREATE INDEX step_call ON step(run_id,bucket,call_id,seq) WHERE call_id IS NOT NULL;
CREATE VIEW attempt AS
  SELECT a.record_id, a.bucket, a.run_id, a.call_id, a.tool, a.seq AS start_seq,
         r.record_id AS result_record_id, r.seq AS result_seq, r.kind AS result_kind,
         r.outcome, r.result_id, r.body_path, r.body_sha256
  FROM step a LEFT JOIN step r ON r.record_id=(
    SELECT x.record_id FROM step x WHERE x.bucket=a.bucket AND x.run_id=a.run_id
      AND x.call_id=a.call_id AND x.seq>a.seq
      AND x.kind IN ('tool_result','tool_failed','tool_completed','tool_reconciled',
                     'telegram_media_permanently_refused','tool_uncertain_error')
      AND NOT EXISTS (SELECT 1 FROM step b WHERE b.run_id=a.run_id AND b.bucket=a.bucket
         AND b.call_id=a.call_id AND b.seq>a.seq AND b.seq<x.seq AND b.kind='tool_started')
    ORDER BY x.kind='tool_uncertain_error', x.seq DESC, x.record_id DESC LIMIT 1)
  WHERE a.kind='tool_started';
CREATE VIEW missing_body AS
  SELECT s.record_id, s.run_id, s.bucket, s.seq, s.result_id, s.body_path, s.artifact_id, s.kind
  FROM step s WHERE (s.result_id IS NOT NULL OR s.artifact_id IS NOT NULL OR s.body_path IS NOT NULL)
  AND NOT EXISTS (
    SELECT 1 FROM run_file f WHERE f.run_id=s.run_id AND f.bucket=s.bucket
    AND f.body_path=s.body_path AND CASE
      WHEN s.result_id IS NOT NULL THEN f.kind IN ('result','archive_locator') AND f.result_id=s.result_id
      WHEN s.artifact_id IS NOT NULL THEN f.kind='artifact' AND f.artifact_id=s.artifact_id
      ELSE f.kind IN ('context','recap') END);
CREATE VIEW run_gap AS
  SELECT r.record_id, r.run_id, r.bucket, r.event_seq,
    count(s.seq) AS events, min(s.seq) AS first_seq, max(s.seq) AS last_seq
  FROM run r LEFT JOIN step s USING (run_id,bucket) GROUP BY r.record_id
  HAVING r.event_seq IS NULL OR events<>r.event_seq OR count(s.record_id)<>events OR count(DISTINCT s.seq)<>events
    OR first_seq<>1 OR last_seq<>events;
CREATE VIEW orphan_journal AS
  SELECT s.bucket,s.run_id,count(*) AS events FROM step s
  WHERE NOT EXISTS (SELECT 1 FROM run r WHERE r.run_id=s.run_id AND r.bucket=s.bucket)
  GROUP BY s.run_id,s.bucket;
"""


# Exactly the durable layout; do not inventory lock tokens or in-flight stages.
_ROOT_FILES = {'manifest.json': 'json', 'events.jsonl': 'jsonl', 'context.md': 'blob',
               'RECAP.md': 'blob', 'events.jsonl.gz': 'blob'}
_SUBDIRS = ('results', 'artifacts', 'archive-locators')


def _entries(directory):
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.is_symlink() or (hasattr(entry, 'is_junction') and entry.is_junction()):
                continue
            yield entry


def files(base: Path):
    root = Path(base).absolute()
    for component in ('memory', 'runs'):
        root /= component
        try:
            info = root.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_reparse_tag', 0):
            return
    for bucket in _entries(root):
        if not bucket.is_dir(follow_symlinks=False):
            continue
        for run in _entries(bucket.path):
            if not run.is_dir(follow_symlinks=False):
                continue
            for child in _entries(run.path):
                if child.name in _SUBDIRS and child.is_dir(follow_symlinks=False):
                    for body in _entries(child.path):
                        if body.name.startswith('.') or not body.is_file(follow_symlinks=False):
                            continue
                        if child.name == 'archive-locators':
                            if body.name.endswith('.json'):
                                yield Path(body.path), 'json'
                        else:
                            yield Path(body.path), 'blob'
                elif child.is_file(follow_symlinks=False):
                    if child.name in _ROOT_FILES:
                        yield Path(child.path), _ROOT_FILES[child.name]
                    elif child.name.startswith('events.corrupt-tail-') and child.name.endswith('.bin'):
                        yield Path(child.path), 'blob'


def _number(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError('invalid run counter')
    return value


def _object(value):
    return value if isinstance(value, dict) else {}


def _put(db, table, *values):
    # Unbounded payloads (including errors echoing a request) stay at the source.
    # Never substitute a prefix for the full field or coerce a compound value.
    oversized = False
    for pos, value in enumerate(values):
        if value is None:
            continue
        if type(value) is str and len(value) > 4096:
            oversized = True
            values = values[:pos] + (None,) + values[pos+1:]
        elif type(value) in (dict, list) or (type(value) is int and not -2**63 <= value < 2**63):
            raise ValueError('invalid run field')
    if table in ('step', 'run'):
        values += (oversized,)
    db.execute(f"INSERT INTO {table} VALUES ({','.join('?' * len(values))})", values)


def _manifest(db, key, row):
    rid = key[1]
    ctx = _object(row.get('context'))
    if (ctx.get('run_id') != rid or not isinstance(row.get('status'), str) or not row['status']
            or not isinstance(ctx.get('kind'), str) or not ctx['kind']):
        raise ValueError('invalid run manifest identity, kind or status')
    origins = ctx.get('origin_message_ids', [])
    if not isinstance(origins, list) or not all(type(mid) is int and -2**63 <= mid < 2**63 for mid in origins):
        raise ValueError('invalid run origins')
    chat = ctx.get('origin_chat_id')
    recap = _object(row.get('recap'))
    _put(db, 'run', *key, ctx['kind'], row['status'], chat, ctx.get('delivery_chat_id'),
         ctx.get('principal_id'), ctx.get('scope'), ctx.get('goal'), ctx.get('model_profile'),
         ctx.get('work_id'), ctx.get('work_alarm_id'), ctx.get('forge_task_id'), ctx.get('hourly_pulse_id'),
         row.get('created_at') or ctx.get('created_at'), row.get('updated_at'), row.get('started_at'),
         row.get('terminal_at'), _object(row.get('terminal')).get('reason'), row.get('revision'),
         _number(row['event_seq']) if 'event_seq' in row else None, row.get('result_seq'), row.get('artifact_seq'),
         _object(row.get('context_snapshot_ref')).get('sha256'), recap.get('status'), recap.get('sha256'),
         _object(recap.get('promotion')).get('event_id'))
    for position, mid in enumerate(origins, 1):
        _put(db, 'run_origin', *key, chat, mid, position)


_OUTCOMES = {'tool_failed': 'failed', 'model_failed': 'failed', 'tool_completed': 'completed',
             'tool_uncertain_error': 'in_doubt', 'telegram_media_permanently_refused': 'refused',
             'tool_result': 'unknown'}
_LINKS = {'task_id', 'linked_task_id', 'work_id', 'work_alarm_id', 'forge_task_id', 'agent_id',
          'review_id', 'verification_id', 'alarm_id', 'message_id', 'chat_id', 'event_id', 'queue_id',
          'source_call_id', 'source_run_id', 'parent_run_id', 'generation_id'}
_EVENT_LINKS = _LINKS | {'subject'}
_ARG_LINKS = _LINKS | {'run_id', 'call_id', 'id', 'result_id'}


def _step(db, key, row):
    kind = row.get('kind')
    seq = _number(row.get('seq'))
    if not seq or not isinstance(kind, str) or not kind or row.get('run_id', key[1]) != key[1]:
        raise ValueError('invalid run event identity or kind')
    meta = _object(row.get('metadata'))
    result, artifact = _object(row.get('result')), _object(row.get('artifact'))
    body = result or artifact or _object(row.get('context_snapshot'))
    if kind in ('recap_written', 'recap_recovered'):
        body = row
    if (body.get('run_id', key[1]) != key[1]
            or result.get('call_id', row.get('call_id')) != row.get('call_id')):
        raise ValueError('wrong run body identity')
    usage = _object(row.get('usage'))
    withheld = row.get('linked_not_dispatched') is True or row.get('group_not_dispatched') is True
    _put(db, 'step', *key, seq, row.get('at'), kind, row.get('id'), row.get('tool'), row.get('name'),
         row.get('call_id'), row.get('parent_call_id'), row.get('side_effect'), row.get('idempotent'),
         result.get('result_id'), artifact.get('artifact_id'), body.get('path'), body.get('sha256'), body.get('size'),
         row.get('outcome') or meta.get('outcome') or _OUTCOMES.get(kind), row.get('error') or row.get('error_type'),
         row.get('reason'), row.get('from_status'), row.get('to_status'),
         row.get('projection') or meta.get('projection') or result.get('projection'),
         row.get('model'), row.get('framework'), row.get('duration_ms'), row.get('stop_reason'),
         usage.get('input_tokens', usage.get('prompt_tokens', usage.get('in'))),
         usage.get('output_tokens', usage.get('completion_tokens', usage.get('out'))), True if withheld else None)
    # Explicit coordinates only: a tool argument denotes an intent, not an accepted task.
    for prefix, obj, names in (
        ('', row, _EVENT_LINKS),
        ('args.', _object(row.get('args')), _ARG_LINKS | {'result'} if row.get('tool') == 'read_run_result' else _ARG_LINKS),
        ('metadata.linked_poll.', _object(meta.get('linked_poll')), {'root', 'key'}),
    ):
        for name in names.intersection(obj):
            value = obj[name]
            if type(value) in (str, int) and value != '' and len(str(value)) <= 4096:
                _put(db, 'run_link', key[0], prefix + name, str(value))


def _file(db, key, path, value):
    result = artifact = None
    if '/' in path:
        parent, name = path.split('/', 1)
        if parent == 'archive-locators':
            row = _object(value)
            result = row.get('evidence_id')
            if (row.get('run_id') != key[1] or row.get('evidence_kind') != 'result'
                    or not isinstance(result, str) or name != result + '.json' or not row.get('source_path')):
                raise ValueError('invalid archive locator identity')
            _put(db, 'run_file', *key, 'archive_locator', row['source_path'], result, None,
                 row.get('archived_at'), row.get('body_sha256'), row.get('body_size'))
            return
        kind = 'result' if parent == 'results' else 'artifact'
        if match := re.match(r'^([0-9]+)-', name):
            if kind == 'result':
                result = 'result-' + match[1]
            else:
                artifact = 'artifact-' + match[1]
    else:
        kind = {'context.md': 'context', 'RECAP.md': 'recap',
                'events.jsonl.gz': 'compressed_events'}.get(path, 'corrupt_tail')
    _put(db, 'run_file', *key, kind, path, result, artifact, None, None, None)


def index(db: sqlite3.Connection, record_id: int, relative: str, line: int, value) -> None:
    memory, runs, bucket, rid, path = relative.split('/', 4)
    if (memory, runs) != ('memory', 'runs'):
        raise ValueError('not a run path')
    key = (record_id, rid, bucket)
    if path == 'manifest.json':
        _manifest(db, key, _object(value))
    elif path == 'events.jsonl':
        _step(db, key, _object(value))
    else:
        _file(db, key, path, value)
