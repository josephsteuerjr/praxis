"""Current display of frozen Telegram evidence after a return to files.

No dependence on the retired database. Read the small set of affected native
ids across all topics, not merely the hot rows of the currently selected one.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

import forks_archive as archive
import forks_dated
import group_context as gc
import memory_life as life
import memory_provenance as proof


@dataclass(frozen=True)
class State:
    winner: dict | None
    sources: frozenset[str]
    deleted: bool
    disputed: bool

    def view(self, row):
        return view(row, self.winner, self.disputed)


def view(row, winner, disputed):
    """Label only the selected row. Never quote a winner from another scope."""
    if not row or row['kind'] != 'message':
        return row
    if winner and proof.telegram_revision_kind(winner) == 'delete':
        return dict(peer_id=row['peer_id'], message_id=row['message_id'], kind='deletion',
                    topic_id=row.get('topic_id'), timestamp=winner['ts'],
                    deleted_at=winner['ts'], text='', media='')
    matches = winner is not None and gc.epoch_life_signature(row) == archive._signature(winner)
    if disputed or not matches:
        return dict(row, disputed=True, life_relation='same' if matches else 'other' if winner else 'missing')
    return row


LIFE_NOTICE = ('[Запись подтверждена в Life. Есть неподтверждённая архивная правка. '
               'Не считать действующей договорённостью.] ')


def for_peer(peer) -> dict[int, State]:
    peer = str(peer)
    pinned = defaultdict(list)
    for row in forks_dated.legacy_edits(peer):
        pinned[row['message_id']].append(row)
    if not pinned:
        return {}
    current = life.pinned_revisions(peer, pinned)
    result = {}
    for mid, edits in pinned.items():
        winner = current.get(mid)
        result[mid] = State(winner, frozenset(gc.epoch_life_signature(r)[0] for r in edits),
                            bool(winner and proof.telegram_revision_kind(winner) == 'delete'),
                            archive.unresolved(winner, edits))
    return result


def recall_state(root):
    """One view for both halves of a file recall, including warm cache keys."""
    import hashlib
    import json
    groups, held = {}, set()
    if root == life.MEM_DIR:
        peers = {row[0] for row in forks_dated.file_receipt(root).get('unconfirmed', ())}
        for peer in peers:
            pins = for_peer(peer)
            key = [(mid, (p.winner or {}).get('id'), p.disputed, p.deleted, sorted(p.sources))
                   for mid, p in sorted(pins.items())]
            groups[gc.archive_path(peer)] = hashlib.sha256(json.dumps(key).encode()).hexdigest()
            held.update(p.winner['id'] for p in pins.values() if p.disputed and p.winner)
    return groups, frozenset(held)
