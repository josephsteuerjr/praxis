"""Local operator only; never a model tool. Output is private JSON Lines, no bodies.

    python -m forks_run_review --base DIR --owner-id 42 watch on
    python -m forks_run_review --base DIR --owner-id 42 inventory --all
    python -m forks_run_review --base DIR --owner-id 42 inventory --consume
    python -m forks_run_review --base DIR --owner-id 42 inventory --run ID
    python -m forks_run_review --base DIR --owner-id 42 approve ADDRESS VERSION --reviewed-sha256 SHA
    python -m forks_run_review --base DIR --owner-id 42 selected
    python -m forks_run_review --base DIR --owner-id 42 revoke ADDRESS

Review the entire local original at candidate.path (relative to DIR) for private
reuse, including unmarked copies and credentials; supply the SHA-256 of the
bytes you actually reviewed. No bulk grants. A changed version needs new review.

Turn on discovery BEFORE the initial inventory. Run inventory for notifications,
--consume to dismiss those hints after output (not approval), or watch off to
stop new hints. Hints can be duplicate or missing, e.g. a crash after manifest
publication or an older writer. Repeat --all for reconciliation, --run for one
known addition. Neither runtime search nor close ever scans all runs.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import uuid
from dataclasses import asdict
from pathlib import Path

from core.secrets import credential_floor
import forks_runs as runs
from run_retention import EvidenceNotFound, read_evidence_bytes
from forks_io import acquire, discovery_directory as _discovery_directory

_WATCH = 'forks-run-watch'
_PINS = 'forks-runs.json'


def _unlink(directory, name):
    if os.name == 'nt':
        (directory / name).unlink()
    else:
        os.unlink(name, dir_fd=directory)


@contextlib.contextmanager
def _edit_lock(directory):
    if os.name == 'nt':
        with (directory / 'forks-runs.lock').open('ab') as lock:
            acquire(lock, exclusive=True, wait=True)
            yield
    else:
        acquire(directory, exclusive=True, wait=True)
        yield


def _publish(directory, name, payload):
    """Replace in the pinned directory, never follow an existing leaf."""
    temp = '.' + uuid.uuid4().hex
    flags = os.O_CREAT | os.O_WRONLY | os.O_EXCL
    fd = (os.open(directory / temp, flags | os.O_BINARY, 0o600) if os.name == 'nt'
          else os.open(temp, flags, 0o600, dir_fd=directory))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == 'nt':
            os.replace(directory / temp, directory / name)
        else:
            os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
    except BaseException:
        try:
            _unlink(directory, temp)
        except FileNotFoundError:
            pass
        raise


def _mkdir(parent, name):
    try:
        if os.name == 'nt':
            (parent / name).mkdir(mode=0o700)
        else:
            os.mkdir(name, mode=0o700, dir_fd=parent)
            os.fsync(parent)
    except FileExistsError:
        pass  # _discovery_directory checks the actual directory before use


def _watcher(state):
    try:
        value = read_evidence_bytes(state / _WATCH, max_bytes=32).decode('ascii')
    except EvidenceNotFound:
        return None
    runs._require(re.fullmatch(r'[1-9][0-9]{0,31}', value))
    return value


def _inbox(owner):
    return 'forks-run-inbox-' + owner


def note_closed(path, manifest):
    """RunManager notification, not an eligibility decision. No journal/body reads."""
    state = path.parents[3] / '.state'
    owner = _watcher(state)
    ctx = manifest['context']
    run_id = path.parent.name
    if (not owner or not runs._private_source(ctx, owner) or ctx['run_id'] != run_id
            or credential_floor(run_id) or runs._DESK.search(run_id) or runs._DESK.search(ctx.get('work_id', ''))):
        return
    with _discovery_directory(state / _inbox(owner)) as directory:
        # A consumer removing the old hint cannot swallow a later publication.
        _publish(directory, uuid.uuid4().hex, run_id.encode('ascii'))


def _emit(**fields):
    print(json.dumps(fields, sort_keys=True), flush=True)


def _existing(root):
    ids = set()
    with _discovery_directory(root) as fd:
        with os.scandir(fd) as entries:
            buckets = [e.name for e in entries if e.is_dir(follow_symlinks=False)]
    for bucket in buckets:
        with _discovery_directory(root / bucket) as fd:
            with os.scandir(fd) as entries:
                ids.update(e.name for e in entries if e.is_dir(follow_symlinks=False))
    return sorted(ids)


def _candidates(base, owner, run_id):
    try:
        snapshot = runs._snapshot(base, run_id, owner)
    except runs._UNAVAILABLE:
        return
    for source, ref in snapshot.refs.items():
        try:
            choice = runs.RunSelection(run_id, ref['sha256'], source)
            verified = runs._checked(snapshot, choice)
            relative = (snapshot.path.parent / ref['path']).relative_to(base)
            # Only RunManager's own bucket/file grammar may go to operator output.
            if (not re.fullmatch(r'[0-9]{4}-[0-9]{2}', snapshot.path.parents[1].name)
                    or credential_floor(relative.as_posix())):
                continue
            yield dict(address=choice.address, version=verified['version'], sha256=choice.sha256,
                       size=ref['size'], path=relative.as_posix(), status_at_close=snapshot.status)
        except runs._UNAVAILABLE:
            continue


def _report(base, owner, ids):
    checked = found = skipped = 0
    for run_id in ids:
        checked += 1
        before = found
        for candidate in _candidates(base, owner, run_id):
            _emit(candidate=candidate)
            found += 1
        skipped += found == before
    _emit(summary=dict(runs_checked=checked, candidates=found, runs_without_candidates=skipped))


def _inventory(args, root):
    if args.all:
        return _report(args.base, args.owner_id, _existing(root / 'runs'))
    if args.run:
        return _report(args.base, args.owner_id, dict.fromkeys(args.run))
    inbox = root / '.state' / _inbox(args.owner_id)
    with _discovery_directory(inbox) as directory:
        names = [n for n in os.listdir(directory) if re.fullmatch('[a-f0-9]{32}', n)]
        ids = {read_evidence_bytes(inbox / name, max_bytes=255).decode('ascii') for name in names}
        _report(args.base, args.owner_id, sorted(ids))
        if args.consume:
            for name in names:
                try:
                    _unlink(directory, name)
                except FileNotFoundError:
                    pass  # another explicit consumer already acknowledged it
            if os.name == 'posix':
                os.fsync(directory)


def _edit(args, root):
    state = root / '.state'
    with _discovery_directory(root) as directory:
        _mkdir(directory, '.state')
    with _discovery_directory(state) as directory, _edit_lock(directory):
        # Serialize operator read/modify/replace across processes. No lock is
        # needed on RunManager's notification path; it never modifies pins.
        owner = args.owner_id
        if args.command == 'watch':
            current = _watcher(state)
            runs._require(current in (None, owner))
            if args.setting == 'on':
                _mkdir(directory, _inbox(owner))
                with _discovery_directory(state / _inbox(owner)):
                    _publish(directory, _WATCH, owner.encode('ascii'))
            elif current:
                _unlink(directory, _WATCH)
                if os.name == 'posix':
                    os.fsync(directory)
            return dict(watch=args.setting)
        choices = {c.address: c for c in runs._selection(root, owner)}
        if args.command == 'revoke':
            choices.pop(args.address)  # even if the source is gone
        else:
            prefix, run_id, source = args.address.split(':')
            runs._require(prefix == 'run' and args.version)
            choice = runs.RunSelection(run_id, args.reviewed_sha256, source, args.version, uuid.uuid4().hex)
            runs._read(args.base, choice, owner)  # complete recheck, not inventory cache
            choices[choice.address] = choice
        if len(choices) > runs._SELECTION_LIMIT:
            return dict(error='selection_full_revoke_first')
        payload = json.dumps(dict(schema='praxis.forks.runs.v2', owner_id=owner,
                                  sources=[asdict(c) for c in choices.values()])).encode('ascii') + b'\n'
        runs._require(len(payload) <= runs._SELECTION_BYTES)
        _publish(directory, _PINS, payload)
        return dict(action=args.command, selected=len(choices))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--base', type=Path, required=True, help='trusted Praxis base containing memory/')
    parser.add_argument('--owner-id', required=True, help='configured numeric Telegram owner ID')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('watch').add_argument('setting', choices=('on', 'off'))
    inventory = commands.add_parser('inventory', help='pending hints by default').add_mutually_exclusive_group()
    inventory.add_argument('--all', action='store_true', help='explicit full archive reconciliation')
    inventory.add_argument('--run', action='append', metavar='ID', help='only this run (repeatable)')
    inventory.add_argument('--consume', action='store_true', help='dismiss pending hints after output')
    approve = commands.add_parser('approve', help='pin one exact, privately reviewed original')
    approve.add_argument('address')
    approve.add_argument('version')
    approve.add_argument('--reviewed-sha256', required=True, help='SHA-256 of the exact original bytes reviewed')
    commands.add_parser('revoke').add_argument('address')
    commands.add_parser('selected')
    args = parser.parse_args(argv)
    args.base = args.base.absolute()
    root = args.base / 'memory'
    try:
        runs._require(re.fullmatch(r'[1-9][0-9]{0,31}', args.owner_id) and os.name in ('posix', 'nt'))
        if args.command == 'inventory':
            _inventory(args, root)
        elif args.command == 'selected':
            choices = runs._selection(root, args.owner_id)
            _emit(selected=[dict(address=c.address, sha256=c.sha256, version=c.version or None)
                            for c in choices if not credential_floor(c.address) and not runs._DESK.search(c.address)],
                  total=len(choices))
        else:
            result = _edit(args, root)
            _emit(**result)
            return int('error' in result)
    except runs._UNAVAILABLE:
        # Never echo rejected run IDs, exceptions, body content or paths.
        _emit(error='unavailable_check_base_owner_watch_selection_and_source_version')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
