"""Private inventory on a frozen legacy copy, never a live tree.

python -B -m forks_survey --offline --copy /private/frozen --out /private/new.json

Each path is relative to --copy. [offset,end) includes the original line ending;
sha256 covers exactly those bytes. This checks for absence in the supplied Life
journals, not completeness of the snapshot, migration readiness or replay rights.
On Windows, choose a private output directory; its ACL applies to the inventory.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys

import forks_archive as archive
import forks_events as events
import forks_io
import forks_rehearse as probe
from forks_runtime import unique
import forks_service as service
import group_context as gc
import memory_provenance as proof


SCHEMA = 'praxis.forks.survey.v1'
_INPUTS = ('groups/*/archive.jsonl', 'life/events/*.jsonl', '.state/forks.mode', '.state/forks.service')


def _lines(path):
    with forks_io.offline_input(path.parent, path.name) as stream:
        offset = 0
        for raw in stream:
            row = json.loads(raw.decode('utf8'), object_pairs_hook=unique)
            if not raw.endswith(b'\n') or not isinstance(row, dict):
                raise probe.UnsafeInput
            yield offset, raw, row
            offset += len(raw)


def _survey(base):
    root = base / 'memory'
    before = probe._manifest(root, _INPUTS)
    if service._mode(root) not in ('off', 'legacy'):
        raise probe.UnsafeInput
    pending = defaultdict(list)
    for rel in before:
        if rel.parts[0] != 'groups':
            continue
        peer = None
        for offset, raw, row in _lines(root / rel):
            if peer is None:
                peer = gc._peer(row['peer_id'])
                if rel != gc.archive_path(peer).relative_to(gc.MEM_DIR):
                    raise probe.UnsafeInput
            if not gc._valid_record(row, peer):
                raise probe.UnsafeInput
            if row.get('origin') != 'live' or row['kind'] != 'message' or not archive.is_revision(row):
                continue
            mid, stamp = row['message_id'], row['edited_at']
            # Archive strings are not safe output merely because of their field name.
            if not re.fullmatch(r'-?[0-9]+', peer) or not re.fullmatch(r'[0-9T :.+Z-]+', stamp):
                raise probe.UnsafeInput
            datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            pending[peer, mid].append(dict(
                peer=peer, mid=mid, topic=row.get('topic_id'), chat=archive._chat(peer, row),
                edited_at=stamp, path=(root / rel).relative_to(base).as_posix(),
                offset=offset, end=offset + len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                reason='no_elected_life', cause='unknown'))

    # On an importable cut every Telegram key elects one winner, even when
    # covered, deleted or in another topic. With no such key _put always leaves
    # a live edit pending. We need neither winners' bodies nor fold membership.
    for rel in before:
        if rel.parts[0] != 'life':
            continue
        for _, _, row in _lines(root / rel):
            if row['ts'][:10] != rel.stem or not row['id']:
                raise probe.UnsafeInput
            if row['kind'] == 'conversation_message':
                events._unprovable(row)  # rejects malformed envelopes, allows oversized speech
                pending.pop(proof.telegram_message_key(row), None)
    if probe._manifest(root, _INPUTS) != before:
        raise probe.CopyChanged
    return sorted((r for rows in pending.values() for r in rows), key=lambda r: (r['peer'], r['offset']))


def _run(base, out):
    if os.name not in ('nt', 'posix') or not base.is_absolute() or not out.is_absolute() or base.is_symlink():
        raise probe.UnsafeInput
    base = base.resolve(strict=True)
    out = out.parent.resolve(strict=True) / out.name
    if base == Path(__file__).resolve().parent or base in out.parents:
        raise probe.UnsafeInput
    rows = _survey(base)
    data = json.dumps(dict(schema=SCHEMA, receipts=rows), sort_keys=True) + '\n'
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf8') as stream:
            if os.name == 'posix':
                os.fchmod(fd, 0o600)
            stream.write(data)
    except BaseException:
        out.unlink()
        raise
    return len(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--offline', required=True, action='store_true')
    parser.add_argument('--copy', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        count = _run(args.copy, args.out)
    except Exception as exc:
        # No paths, routes, raw decoder errors or payloads on the console.
        print('survey failed:', type(exc).__name__, file=sys.stderr)
        return 1
    print(count)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
