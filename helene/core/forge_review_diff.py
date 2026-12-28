"""Freeze the Git delta and the same desktop checkout that verification will use.

The editable draft can differ from the predicted integration. Keep both tree IDs;
never review an arbitrary path selection as if it were the effect of this proposal.
"""
from __future__ import annotations

import os
from pathlib import Path
import re

import forge
import forge_review as review
import frame_language
import selfdev
import selfdev_gate as gate

SCOPE = 'proposal diff'
PATCH = 'changes.patch'
_BOUND = ('proposal_id', 'target_ref', 'target_old', 'proposal_tree_sha', 'tree_sha')


def _binding(candidate):
    bound = {key: candidate[key] for key in _BOUND}
    if bound['tree_sha'] != bound['proposal_tree_sha']:
        bound['projection'] = 'integration'
    return bound


def _owner(task, root, pid):
    return (isinstance(pid, str) and re.fullmatch('[0-9a-f]{8}', pid)
            and task.get('proposal_id') == pid and task.get('isolation') == 'proposal-worktree'
            and forge._owns_proposal(task) and Path(root) == selfdev.worktree_path(pid).resolve())


def current(proposal, root):
    pid = proposal['proposal_id']
    if not re.fullmatch('[0-9a-f]{8}', pid) or Path(root) != selfdev.worktree_path(pid).resolve():
        return False
    candidate = gate.preview(selfdev.REPO, Path(root), pid)
    if not all(proposal.get(k) == v for k, v in _binding(candidate).items()):
        return False
    # A Git-clean desktop can still have different checkout bytes (e.g. LF vs
    # CRLF). Do not advertise a prior verification as current for that checkout.
    with gate.snapshot(selfdev.REPO, candidate['tree_sha'], candidate['target_old']) as (_, _, digest):
        return proposal['inputs_sha256'] == digest


def _reviewable(name):
    parts = name.casefold().split('/')
    return not (set(parts) & review.EXCLUDED or parts[-1].startswith('.env')
                or parts[-1].endswith(('.key', '.pem', '.session')))


def _opaque(raw):
    try:
        raw.decode('utf-8')
    except UnicodeDecodeError:
        return True
    return b'\0' in raw


def _patch(base, tree, opaque):
    # --text includes textual changes even when marked -diff. Renames are
    # delete/add so the removed path and contents are visible to the reader.
    raw = gate.git_bytes(selfdev.REPO, 'diff', '--no-ext-diff', '--no-textconv', '--no-color',
                         '--no-renames', '--full-index', '--text', '--unified=3', base, tree, '--')
    if not raw.startswith(b'diff --git '):
        raise review._InvalidReviewInput('invalid_proposal_diff')
    if opaque:
        chunks = re.split(rb'(?m)(?=^diff --git )', raw)
        raw = b''.join(chunk if not _opaque(chunk) else chunk.partition(b'\n')[0] + b'\n[opaque]\n'
                       for chunk in chunks)
    if _opaque(raw):
        raise review._InvalidReviewInput('unreadable_proposal_diff')
    if review._contains_secret(raw):
        raise review._InvalidReviewInput(frame_language.text('forge.review.v5.private'))
    return raw


def _project(candidate, paths=None):
    proposal = _binding(candidate)
    base, tree = proposal['target_old'], proposal['tree_sha']
    changed = set(filter(None, gate.git(selfdev.REPO, 'diff', '--no-ext-diff', '--no-textconv',
                                        '--no-renames', '--name-only', '-z', base, tree, '--').split('\0')))
    if not changed:
        raise review._InvalidReviewInput(frame_language.text('forge.review.v5.empty'))
    if not all(map(_reviewable, changed)):
        raise review._InvalidReviewInput(frame_language.text('forge.review.v5.excluded'))
    if paths is not None and set(paths) != changed:
        raise review._InvalidReviewInput(frame_language.text('forge.review.v5.paths'))

    files = {'base': {}, 'candidate': {}}
    for side, ref in (('base', base), ('candidate', tree)):
        # gate.snapshot checks regular files, aliases, and unchanged live line
        # endings. Use real host modes, not 0644 on a writable Windows checkout.
        with gate.snapshot(selfdev.REPO, ref, base) as (root, names, digest):
            if side == 'candidate':
                proposal['inputs_sha256'] = digest
            for name in names:
                if not _reviewable(name) or side == 'base' and name not in changed:
                    continue
                raw, mode = review._read_member(root, None, name)
                if review._contains_secret(raw):
                    raise review._InvalidReviewInput(frame_language.text('forge.review.v5.private'))
                files[side][name] = (raw, mode)
    opaque = sorted(f'{side}/{name}' for side, rows in files.items() for name, (raw, _) in rows.items()
                    if name in changed and _opaque(raw))
    files['diff'] = {PATCH: (_patch(base, tree, opaque), 0o666 if os.name == 'nt' else 0o644)}
    proposal.update(changed_paths=sorted(changed), opaque=opaque)
    manifests = {side: {name: dict(sha256=review.digest(data), size=len(data), mode=mode, exists=True)
                        for name, (data, mode) in rows.items()} for side, rows in files.items()}
    return proposal, manifests, files


def prepare(task, root, paths):
    pid = task.get('proposal_id')
    if not _owner(task, root, pid):
        raise review._InvalidReviewInput(frame_language.text('forge.review.v5.owner'))
    return _project(gate.preview(selfdev.REPO, root, pid), paths)


def assert_matches(candidate, subject, record):
    """Evidence for selfdev._critic only; optional review never grants merge authority."""
    task = forge.get(record['task_id']) or {}
    if (subject['task_id'] != record['task_id'] or subject['id'] != record['id']
            or subject['scope'] != SCOPE or record.get('selected_paths') is not None
            or not _owner(task, record['sources']['candidate'], candidate['proposal_id'])):
        raise ValueError('proposal_review_owner_changed')
    actual, manifests, _ = _project(candidate)
    saved = {k: v for k, v in subject['manifests'].items() if k != 'evidence'}
    if (actual['opaque'] or actual['inputs_sha256'] != candidate['inputs_sha256']
            or review.encoded(actual) != review.encoded(subject['proposal'])
            or review.encoded(manifests) != review.encoded(saved)):
        raise ValueError('proposal_review_mismatch')
