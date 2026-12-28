"""A self proposal's reviewable delta, projected from the same Git objects as submit.

Read only controlled Git objects, not either checkout. The right side is the
predicted integration; the draft tree remains a separate part of the witness.
"""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
import re

import selfdev
import forge_review as review


SCOPE = 'proposal diff'
PATCH = 'changes.patch'
_BOUND = ('target_ref', 'target_old', 'proposal_tree_sha', 'tree_sha')


def _binding(observed):
    bound = {key: observed[key] for key in _BOUND}
    # Old subjects froze the draft despite recording both IDs. They remain
    # equivalent exactly when the two trees coincide.
    if bound['tree_sha'] != bound['proposal_tree_sha']:
        bound['projection'] = 'integration'
    return bound


def current(proposal, root):
    pid = proposal['proposal_id']
    if not re.fullmatch('[0-9a-f]{8}', pid) or Path(root) != selfdev.worktree_path(pid).resolve():
        return False
    bound = _binding(selfdev._test_tree(pid))
    return all(proposal.get(key) == value for key, value in bound.items())


def _blobs(stage, entries, fmt):
    """One Git read per side, by validated object ID (never a path expression)."""
    data = b''.join(oid + b'\n' for _, oid in entries.values())
    stream = BytesIO(stage.bytes('cat-file', '--batch', data=data))
    for path, (mode, oid) in entries.items():
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [oid, b'blob'] or not header[2].isdigit():
            raise review._InvalidReviewInput('missing proposal review blob')
        raw = stream.read(int(header[2]))
        if stream.read(1) != b'\n' or selfdev._blob_id(raw, fmt) != oid:
            raise review._InvalidReviewInput('proposal review blob changed')
        if review._contains_secret(raw):
            raise review._InvalidReviewInput('possible credential in proposal review source')
        yield path.decode('utf-8'), (raw, 0o755 if mode == b'100755' else 0o644)
    if stream.read(1):
        raise review._InvalidReviewInput('unexpected proposal review blob')


def _opaque(raw):
    try:
        raw.decode('utf-8')
    except UnicodeDecodeError:
        return True
    return b'\0' in raw


def _patch(stage, base, tree, opaque):
    # --text also shows textual changes marked -diff in .gitattributes.
    # Disable renames so a move cannot hide a deleted path or its old bytes.
    raw = stage.bytes('-c', 'core.quotePath=false', 'diff', '--no-ext-diff', '--no-textconv',
                      '--no-color', '--no-renames', '--full-index', '--text', '--unified=3',
                      base, tree, '--')
    if not raw.startswith(b'diff --git '):
        raise review._InvalidReviewInput('empty proposal diff')
    if opaque:
        # Preserve readable hunks in a mixed review. Opaque originals are
        # mandatory, not covered by this notice or by a digest in the patch.
        chunks = re.split(rb'(?m)(?=^diff --git )', raw)
        raw = b''.join(chunk if not _opaque(chunk) else
                       chunk.partition(b'\n')[0] + b'\nOpaque source: cannot certify text coverage.\n'
                       for chunk in chunks)
    if _opaque(raw) or review._contains_secret(raw):
        raise review._InvalidReviewInput('unreadable or private proposal diff')
    return raw


def project(stage, pid, paths=None):
    """Derive both the review subject and its gate witness; no model-supplied scope."""
    if stage.link['worktree'].resolve() != selfdev.worktree_path(pid).resolve():
        raise review._InvalidReviewInput('proposal worktree mismatch')
    proposal = _binding(stage.observed)
    base, tree = proposal['target_old'], proposal['tree_sha']
    fmt = selfdev._live_repository().object_format
    before, after = (selfdev._tree_listing(stage.bytes('ls-tree', '-rz', '--full-tree', ref), fmt)
                     for ref in (base, tree))
    changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    if not changed:
        raise review._InvalidReviewInput('empty proposal diff')
    if any(not selfdev._reviewable_tree_path(p, review.EXCLUDED) for p in changed):
        raise review._InvalidReviewInput('proposal diff contains an excluded path')
    names = {path.decode('utf-8') for path in changed}
    if paths is not None and set(paths) != names:
        raise review._InvalidReviewInput('paths must equal the complete target_old → integration diff; omit to derive')
    sides = {'base': {p: row for p, row in before.items() if p in changed},
             'candidate': {p: row for p, row in after.items()
                           if selfdev._reviewable_tree_path(p, review.EXCLUDED)
                           and (p in changed or row[0] != b'160000')}}
    if any(mode not in (b'100644', b'100755') for side in sides.values() for mode, _ in side.values()):
        raise review._InvalidReviewInput('proposal review requires regular files, not links')
    files = {side: dict(_blobs(stage, rows, fmt)) for side, rows in sides.items()}
    opaque = sorted(f'{side}/{name}' for side, rows in files.items() for name, (raw, _) in rows.items()
                    if name in names and _opaque(raw))
    files['diff'] = {PATCH: (_patch(stage, base, tree, opaque), 0o644)}
    proposal.update(proposal_id=pid, changed_paths=sorted(names), opaque=opaque)
    manifests = {side: {name: dict(sha256=review.digest(data), size=len(data), mode=mode, exists=True)
                        for name, (data, mode) in rows.items()} for side, rows in files.items()}
    return proposal, manifests, files


def prepare(task, root, paths):
    pid = task.get('proposal_id')
    if (not isinstance(pid, str) or not re.fullmatch('[0-9a-f]{8}', pid)
            or root != selfdev.worktree_path(pid).resolve()):
        raise review._InvalidReviewInput('review task does not own this proposal worktree')
    try:
        with selfdev._proposal_stage(pid) as stage:
            return project(stage, pid, paths)
    except selfdev._ProposalMergeConflict as exc:
        # Admission decides whether a policy write already precludes preflight.
        raise review._InvalidReviewInput(str(exc)) from exc


def assert_matches(stage, subject):
    proposal = subject['proposal']
    pid = proposal['proposal_id']
    if not re.fullmatch('[0-9a-f]{8}', pid):
        raise RuntimeError('invalid proposal review id')
    actual, manifests, _ = project(stage, pid)
    saved = {k: v for k, v in subject['manifests'].items() if k != 'evidence'}
    if (actual['opaque'] or review.encoded(actual) != review.encoded(proposal)
            or review.encoded(manifests) != review.encoded(saved)):
        raise RuntimeError('frozen review differs from exact target_old → integration diff or has opaque changes')
