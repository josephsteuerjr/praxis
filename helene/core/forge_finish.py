"""Operation identities and receipts for Forge finish and proposal submit.

The enclosing task/ledger owns both the transaction lock and atomic replacement.
Only a terminal receipt bound to the exact durable tool start can resolve a run.
A call without a run is a new, explicit local attempt, never run evidence.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
import os
from pathlib import Path
import stat
import subprocess
import tempfile

def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def identity(tool, execution):
    if not execution or execution.get('run_id') == '':
        return {'operation_id': uuid.uuid4().hex, 'source_call_sha256': ''}
    run, call, args = (execution.get(k) for k in ('run_id', 'call_id', 'args'))
    if (execution.get('tool') != tool or not isinstance(args, dict)
            or not all(isinstance(s, str) and s.strip() for s in (run, call))):
        raise ValueError('incomplete Forge tool identity')
    key = digest(['praxis.forge.call.v1', run, call])
    return {'operation_id': key, 'source_call_sha256': digest([key, tool, args])}


def seal(operation, state, **facts):
    row = {'schema': 1, **operation, 'state': state, **facts}
    return {**row, 'receipt_sha256': digest(row)}


def check(row, operation):
    if (not isinstance(row, dict) or row.get('schema') != 1 or not isinstance(operation, dict)
            or set(operation) != {'operation_id', 'source_call_sha256'}):
        return False
    data = dict(row)
    checksum = data.pop('receipt_sha256', '')
    return (checksum == digest(data) and bool(operation.get('operation_id'))
            and all(row.get(k) == v for k, v in operation.items()))


def lookup(owner, field, operation):
    """Missing is different from conflicting or damaged. Never overwrite the latter."""
    table = owner.get(field, {})
    if not isinstance(table, dict):
        raise ValueError('invalid Forge operation journal')
    key = operation['operation_id']
    if key not in table:
        return None
    if not check(table[key], operation):
        raise ValueError('Forge operation identity conflict or damaged receipt')
    return table[key]


def proof(row):
    """The call finishing does not imply the proposal merged or its gate passed."""
    state = row['state']
    if state not in {'closed', 'merged', 'already_merged', 'running', 'blocked', 'rejected', 'refused'}:
        return None
    if state in {'merged', 'already_merged'} and not re.fullmatch(
            r'[0-9a-f]{40}(?:[0-9a-f]{24})?', row.get('merge_sha') or ''):
        return None
    if state == 'running' and not row.get('verification_id'):
        return None
    evidence = {k: v for k, v in row.items() if k not in {'message', 'schema'}}
    return ('failed' if state in {'blocked', 'rejected', 'refused'} else 'completed', evidence)


class Reply(str):
    """Preserve existing text/JSON clients without deriving a state from their prose."""
    def __new__(cls, message, receipt):
        instance = super().__new__(cls, message)
        instance.receipt = receipt
        return instance


def git(run, root, *args, timeout=30):
    return run(['git', '--no-optional-locks', '--no-replace-objects', '-C', str(root), *args],
               timeout=timeout)


def value(run, root, *args):
    result = git(run, root, *args)
    if result.returncode:
        raise ValueError(f'git {args[0]} failed: {(result.stderr or result.stdout)[:500]}')
    return result.stdout.strip()


def oid(run, root, rev='HEAD'):
    sha = value(run, root, 'rev-parse', '--verify', rev + '^{commit}')
    if not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', sha):
        raise ValueError('invalid commit identity')
    return sha


def checkpoint(run, root, message):
    """Never interpret the display text of add/commit, including their failures."""
    import frame_language
    dirty = value(run, root, 'status', '--porcelain', '--untracked-files=all')
    if not dirty:
        return 'unchanged', oid(run, root), frame_language.text('forge.execution.38')
    r = git(run, root, 'add', '-A')
    if not r.returncode:
        r = git(run, root, '-c', 'user.name=Praxis', '-c', 'user.email=praxis@local',
                'commit', '-m', str(message or 'forge checkpoint'), timeout=60)
    if r.returncode:
        return 'failed', '', frame_language.text('forge.execution.40') + (r.stderr or r.stdout).strip()[:5000]
    sha = oid(run, root)
    short = value(run, root, 'rev-parse', '--short', sha)
    return 'created', sha, frame_language.text('forge.execution.41', v1=short, v3=message)


def destination(run, root, branch):
    import frame_language
    if not branch or value(run, root, 'symbolic-ref', '--no-recurse', 'HEAD') != 'refs/heads/' + branch:
        raise ValueError(frame_language.text('forge.integration.branch'))
    if value(run, root, 'status', '--porcelain', '--untracked-files=all', '--ignore-submodules=none'):
        raise ValueError(frame_language.text('forge.integration.dirty'))
    return oid(run, root)


def merge_tree(run, root, old, source):
    tree = value(run, root, 'merge-tree', '--write-tree', old, source)
    if not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', tree):
        raise ValueError('ambiguous merge-tree')
    return tree


def merged(run, root, intent, *, historical=False):
    """Observe an exact two-parent publication, never a generic ancestor match."""
    current = destination(run, root, intent['source_branch'])
    candidate = current
    parents = [intent['target_old'], intent['source']]
    if historical:
        # A later integration can advance the branch before the WAL is read.
        # Do not search other branches, side parents or unbounded history.
        history = value(run, root, 'log', '--first-parent', '-256', '--format=%H %P', current)
        candidate = next((line.split()[0] for line in history.splitlines()
                          if line.split()[1:] == parents), None)
        if not candidate:
            return None
    marker = 'Forge-Operation: ' + intent['operation_id']
    if (value(run, root, 'show', '-s', '--format=%P', candidate).split() == parents
            and value(run, root, 'show', '-s', '--format=%B', candidate).endswith('\n' + marker)
            and value(run, root, 'show', '-s', '--format=%T', candidate) == intent.get('tree_sha')
            and destination(run, root, intent['source_branch']) == current):
        return candidate, current
    return None


def windows_git(argv, timeout):
    """Bind Git before resuming it. If the publisher crashes its Job closes.

    Files, rather than PIPEs, allow waiting for all descendants without a
    buffering deadlock, retaining the same byte contract as subprocess.run.
    """
    from command_process import CommandProcess
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        proc = CommandProcess(argv, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            code = proc.wait(timeout)
        except BaseException:
            stopped, reason = proc.stop_tree()
            if not stopped:
                raise RuntimeError(reason)
            raise
        stdout.seek(0)
        stderr.seek(0)
        return subprocess.CompletedProcess(argv, code, stdout.read(), stderr.read())


def added_paths_clear(root: Path, paths: str) -> bool:
    # The Git adapter decodes UTF-8 and normalizes CRLF. Never use lossy
    # evidence to claim absence, or walk a Windows junction/symlink.
    if '\ufffd' in paths or '\n' in paths:
        return False
    for raw in paths.split('\0'):
        if not raw:
            continue
        parts = raw.split('/')
        if any(part in {'', '.', '..'} or (os.name == 'nt' and ('\\' in part or ':' in part))
               for part in parts):
            return False
        path = root
        for i, part in enumerate(parts):
            path /= part
            try:
                info = path.lstat()
            except FileNotFoundError:
                break
            except OSError:
                return False
            if (i == len(parts) - 1 or not stat.S_ISDIR(info.st_mode)
                    or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return False
    return True
