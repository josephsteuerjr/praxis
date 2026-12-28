"""Local proposal evidence. No Linux accounts or shell; share desktop command custody.

A snapshot is a disposable normal Git checkout of the composed *result*, not
an execution of the editable worktree. The runner owns the process; losing it
before settlement leaves an unknown receipt, never permission for a retry.
This is process and data separation, not a sandbox against hostile local code.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import importlib.metadata
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

import forge_finish as finish
import forge_runtime as runtime
from command_process import CommandProcess

_HARNESS = ('praxis_test_parallel.py', '_praxis_battery.py', 'praxis_test.py',
            '_sandbox.py', '_standenv.py', '_netwatch.py')
_FAILURES = (OSError, ValueError, KeyError, RuntimeError, TypeError, subprocess.SubprocessError)


def git_bytes(repo, *args, index=None, date=None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    if index is not None:
        env['GIT_INDEX_FILE'] = str(index)
    if date is not None:
        env['GIT_AUTHOR_DATE'] = env['GIT_COMMITTER_DATE'] = date
    result = subprocess.run(['git', '--no-replace-objects', '--no-optional-locks', '-C', str(repo),
                             '-c', 'core.quotePath=false', '-c', 'core.hooksPath=' + os.devnull,
                             '-c', 'commit.gpgsign=false', '-c', 'core.fsmonitor=false',
                             '-c', 'user.name=Praxis', '-c', 'user.email=praxis@local', *args],
                            capture_output=True, timeout=60, env=env)
    if result.returncode:
        raise ValueError(f'git {args[0]}: ' + (result.stderr or result.stdout)[:400].decode('utf-8', 'replace'))
    return result.stdout


def git(repo, *args, **options):
    return git_bytes(repo, *args, **options).decode('utf-8')


def clean(repo, *, live=False):
    extra = ('--', '.', ':(exclude,top).proposals') if live else ()
    if git(repo, 'status', '--porcelain=v1', '-z', '--ignore-submodules=none', '-uall', *extra):
        raise ValueError('target_dirty' if live else 'proposal_dirty')
    if any(not row.startswith('H ') for row in git(repo, 'ls-files', '-v', '-z').split('\0') if row):
        raise ValueError('unverified_index_flags')


def target(repo):
    if Path(git(repo, 'rev-parse', '--show-toplevel').strip()).resolve() != repo.resolve():
        raise ValueError('target_root_changed')
    ref = git(repo, 'symbolic-ref', '--no-recurse', 'HEAD').strip()
    if not ref.startswith('refs/heads/') or ref.startswith('refs/heads/proposal/'):
        raise ValueError('target_branch')
    gitdir = Path(git(repo, 'rev-parse', '--absolute-git-dir').strip())
    if any((gitdir / name).exists() for name in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD',
                                                   'rebase-apply', 'rebase-merge', 'sequencer')):
        raise ValueError('target_operation_in_progress')
    clean(repo, live=True)
    return ref, git(repo, 'rev-parse', '--verify', 'HEAD').strip()


def proposal(repo, wt, pid):
    if not re.fullmatch('[a-f0-9]{8}', pid) or wt.resolve() != repo.resolve() / '.proposals' / pid:
        raise ValueError('proposal_path')
    if (Path(git(wt, 'rev-parse', '--show-toplevel').strip()).resolve() != wt.resolve()
            or git(wt, 'symbolic-ref', '--no-recurse', 'HEAD').strip() != 'refs/heads/proposal/' + pid
            or (wt / git(wt, 'rev-parse', '--git-common-dir').strip()).resolve() !=
               (repo / git(repo, 'rev-parse', '--git-common-dir').strip()).resolve()):
        raise ValueError('proposal_binding')


def _integrated(repo, old, commit, draft):
    # Fast path works even on older Git. A divergent history needs merge-tree.
    mb = git(repo, 'merge-base', old, commit).strip()
    tree = draft if mb == old else git(repo, 'merge-tree', '--write-tree', old, commit).strip()
    if not re.fullmatch(r'[a-f0-9]{40}(?:[a-f0-9]{24})?', tree):
        raise ValueError('ambiguous_tree')
    return tree


def preview(repo, wt, pid):
    """Compose a reproducible draft without moving the branch or staging its edits.

    An edited draft's synthetic commit inherits the parent timestamp; its
    identity survives polling, a restart and an intervening different edit.
    Submit alone may install this exact commit on the proposal branch.
    """
    proposal(repo, wt, pid)
    ref, old = target(repo)
    parent = git(wt, 'rev-parse', '--verify', 'HEAD').strip()
    admin = Path(git(wt, 'rev-parse', '--absolute-git-dir').strip())
    if any((admin / name).exists() for name in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD',
                                                'rebase-apply', 'rebase-merge', 'sequencer', 'index.lock')):
        raise ValueError('proposal_operation_in_progress')
    with tempfile.TemporaryDirectory(prefix='helene-preview-') as raw:
        index = Path(raw).resolve() / 'index'
        shutil.copyfile(admin / 'index', index)
        if any(not row.startswith('H ') for row in git(wt, 'ls-files', '-v', '-z', index=index).split('\0') if row):
            raise ValueError('unverified_index_flags')
        # A copied index has a fresh timestamp. Its stat cache can incorrectly
        # hide a same-size edit made in the checkout's first clock tick.
        # Retain staged/ignored paths but discard every cached file stat.
        staged = git(wt, 'write-tree', index=index).strip()
        index.unlink()
        git(wt, 'read-tree', staged, index=index)
        git(wt, 'add', '-A', index=index)
        draft = git(wt, 'write-tree', index=index).strip()
    commit = parent
    if draft != git(repo, 'rev-parse', parent + '^{tree}').strip():
        stamp = git(repo, 'show', '-s', '--format=%ct', parent).strip()
        commit = git(repo, 'commit-tree', draft, '-p', parent, '-m', f'proposal {pid}: verification snapshot',
                     date=f'@{stamp} +0000').strip()
    tree = _integrated(repo, old, commit, draft)
    if (git(repo, 'rev-parse', '--verify', 'refs/heads/proposal/' + pid).strip() != parent
            or target(repo) != (ref, old)):
        raise ValueError('proposal_or_target_moved')
    return dict(proposal_id=pid, repository=str(repo.resolve()), target_ref=ref, target_old=old,
                parent=parent, commit=commit, proposal_tree_sha=draft, tree_sha=tree)


def _harness(destination=None):
    # Pin the installed test door, not a harness supplied by the draft.
    hashes = {}
    for name in _HARNESS:
        data = Path(__file__).with_name(name).read_bytes()
        hashes[name] = hashlib.sha256(data).hexdigest()
        if destination is not None:
            (destination / name).write_bytes(data)
    return finish.digest(hashes)


def subject(repo, wt, pid, timeout, *, checkpoint=None, draft=False):
    if draft or checkpoint is not None:
        candidate = preview(repo, wt, pid)
        parent = candidate.pop('parent')
    else:
        # Application only ever consumes a clean, published proposal tip.
        # No index re-staging or synthetic commits after submission.
        proposal(repo, wt, pid)
        ref, old = target(repo)
        commit = git(wt, 'rev-parse', '--verify', 'HEAD').strip()
        tree = git(repo, 'rev-parse', commit + '^{tree}').strip()
        candidate = dict(proposal_id=pid, repository=str(repo.resolve()), target_ref=ref, target_old=old,
                         commit=commit, proposal_tree_sha=tree, tree_sha=_integrated(repo, old, commit, tree))
    if checkpoint is not None and candidate['commit'] != parent:
        proposal(repo, wt, pid)
        git(wt, 'add', '-A')
        if git(wt, 'write-tree').strip() != candidate['proposal_tree_sha']:
            raise ValueError('draft_changed')
        git(repo, 'update-ref', '-m', checkpoint, 'refs/heads/proposal/' + pid, candidate['commit'], parent)
    if not draft:
        clean(wt)
        if git(wt, 'rev-parse', '--verify', 'HEAD').strip() != candidate['commit']:
            raise ValueError('proposal_tip')
    with snapshot(repo, candidate['tree_sha'], candidate['target_old']) as (_, _, digest):
        candidate['inputs_sha256'] = digest
    try:
        pytest = importlib.metadata.version('pytest')
    except importlib.metadata.PackageNotFoundError:
        pytest = None
    return dict(candidate, schema=2, timeout=timeout, python=sys.executable, platform=sys.platform,
                version=sys.version, pytest=pytest, driver=_harness())


def _names(repo, tree):
    names = []
    for row in git(repo, 'ls-tree', '-r', '-z', tree).split('\0'):
        if row:
            meta, name = row.split('\t', 1)
            if meta.split()[0] not in ('100644', '100755') or name.split('/')[0] in ('.env', '.proposals'):
                raise ValueError('unsupported_tree_member: ' + name)
            names.append(name)
    return names


def manifest(root, names):
    rows = []
    for name in names:
        path = root / name
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or path.resolve() != root.resolve() / name:
            raise ValueError('unverified_member: ' + name)
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        rows.append((name, bool(st.st_mode & 0o111), digest))
    return finish.digest(rows)


@contextmanager
def snapshot(repo, tree, old=None):
    names = _names(repo, tree)
    with tempfile.TemporaryDirectory(prefix='helene-test-') as raw:
        base = Path(raw).resolve()
        root = base / 'tree'
        root.mkdir()
        index = base / 'index'
        git(repo, 'read-tree', tree, index=index)
        git(repo, 'checkout-index', '--all', '--prefix=' + root.as_posix() + '/', index=index)
        if len({os.path.normcase(str((root/name).resolve())) for name in names}) != len(names):
            raise ValueError('checkout_alias')
        if old:
            # A clean checkout can contain a mix of LF and CRLF. Fast-forward
            # leaves unchanged files alone. Test those disk bytes, not a fresh
            # checkout's alternative newline spelling.
            changed = set(git(repo, 'diff', '--no-renames', '--name-only', '-z', old, tree).split('\0'))
            for name in names:
                if name in changed:
                    continue
                dest = root / name
                live = repo / name
                if live.resolve() != repo.resolve() / name or not stat.S_ISREG(live.lstat().st_mode):
                    raise ValueError('destination_redirected')
                before, materialized = live.read_bytes(), dest.read_bytes()
                if before != materialized:
                    if b'\0' in before or before.replace(b'\r\n', b'\n') != materialized.replace(b'\r\n', b'\n'):
                        raise ValueError('destination_bytes_changed')
                    dest.write_bytes(before)
        yield root, names, manifest(root, names)


def current_inputs(repo, candidate, tests):
    # Includes CRLF conversion and executable mode, which a tree ID alone
    # cannot witness. Also project unchanged inputs from the real destination.
    tree = candidate['tree_sha']
    with snapshot(repo, tree, candidate['target_old']) as (root, names, digest):
        if digest != tests['inputs_sha256']:
            raise ValueError('checkout_changed')
        changed = set(git(repo, 'diff', '--no-renames', '--name-only', '-z',
                          candidate['target_old'], tree).split('\0'))
        retained = [name for name in names if name not in changed]
        if manifest(repo, retained) != manifest(root, retained):
            raise ValueError('destination_bytes_changed')


def _environment(home):
    env = {key: value for key, value in os.environ.items() if key.upper() in {
        'PATH', 'SYSTEMROOT', 'WINDIR', 'LANG', 'LC_ALL', 'COMSPEC', 'PATHEXT', 'SYSTEMDRIVE'}}
    env.update({key: str(home) for key in ('HOME', 'TMPDIR', 'TEMP', 'TMP', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA')})
    env.update(PRAXIS_TEST='1', PYTHONUTF8='1', PYTHON_DOTENV_DISABLED='1', GIT_CEILING_DIRECTORIES=str(home.parent))
    app = Path(__file__).resolve().parent.parent / 'app'
    if (app / 'localharness').is_dir():
        env['HELENE_TEST_APP'] = str(app)
    return env


def verdict(report, code):
    keys = ('expected', 'ran', 'skipped', 'failures', 'errors', 'unexpected_successes', 'discovery_errors')
    if (not isinstance(report, dict) or any(type(report.get(k)) is not int or report[k] < 0 for k in keys)
            or report.get('stopped') is not False or report['discovery_errors']
            or report['expected'] != report['ran'] or report['ran'] <= report['skipped']):
        return 'incomplete'
    red = bool(report['failures'] or report['errors'] or report['unexpected_successes'])
    if type(code) is not int or code != int(red):
        return 'incomplete'
    return 'failed' if red else 'passed'


def _log_sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _battery(report, code):
    import _praxis_battery
    status = _praxis_battery.verdict(report, code)
    if status not in ('passed', 'failed'):
        return 'incomplete', {}
    data = report['summary']
    return status, dict(data, ran=data['count'], skipped=data['skips'])


def _execute(folder, candidate, owner):
    log = folder / 'tests.log'
    result = {'status': 'error', 'subject': candidate, 'owner': owner, 'exit': None}
    proc = None
    try:
        with snapshot(Path(candidate['repository']), candidate['tree_sha'], candidate['target_old']) as (root, names, digest):
            result['inputs_sha256'] = digest
            harness = root.parent / 'runner'
            harness.mkdir()
            if digest != candidate['inputs_sha256'] or _harness(harness) != candidate['driver']:
                raise ValueError('verification_inputs_changed')
            home = root.parent / 'home'
            home.mkdir()
            report = root.parent / 'report.json'
            with log.open('xb') as output:
                proc = CommandProcess([sys.executable, '-I', '-B', '-X', 'utf8',
                                       str(harness / 'praxis_test_parallel.py'), '--battery', '--result-json', str(report)],
                                      env=_environment(home), cwd=root, stdin=subprocess.DEVNULL,
                                      stdout=output, stderr=subprocess.STDOUT, defer_start=True,
                                      parent_lifeline=True, custody_directory=folder/'custody')
                try:
                    runtime.atomic_json(folder/'process.json', dict(owner=owner, process=proc.custody_identity()))
                    proc.admit()
                    code = proc.wait(candidate['timeout'])
                except subprocess.TimeoutExpired:
                    settled, detail = proc.stop_tree()
                    result.update(status='timed_out' if settled else 'unknown', detail=detail)
                except BaseException:
                    proc.stop_tree()
                    raise
                else:
                    battery = runtime._read(report, {})
                    status, counts = _battery(battery, code)
                    runtime.atomic_json(folder / 'battery.json', battery)
                    result.update(exit=code, counts=counts, status=status, battery_sha256=finish.digest(battery))
                output.flush()
                os.fsync(output.fileno())
            result['log_sha256'] = _log_sha(log)
            if manifest(root, names) != digest:
                result.update(status='incomplete', detail='test_inputs_changed')
    except _FAILURES as exc:
        result.update(status='unknown' if proc and proc.returncode is None else 'error', detail=str(exc)[:500])
    result['finished'] = time.time()
    runtime.atomic_json(folder/'result.json', {**result, 'sha256': finish.digest(result)})


def admitted(store, key):
    """Read a previously requested subject by ledger identity, without starting it."""
    if not isinstance(key, str) or not re.fullmatch('[a-f0-9]{64}', key):
        raise ValueError('verification_identity')
    claim = runtime._read(store / key / 'request.json')
    candidate = claim.get('subject') if isinstance(claim, dict) else None
    if not isinstance(candidate, dict) or finish.digest(candidate) != key:
        raise ValueError('verification_identity')
    return candidate


def _read(folder, candidate):
    claim = runtime._read(folder / 'request.json')
    if not isinstance(claim, dict) or claim.get('subject') != candidate:
        raise ValueError('verification_identity')
    result = runtime._read(folder / 'result.json')
    if result is None:
        import psutil
        try:
            live = psutil.Process(claim['owner']['pid']).create_time() == claim['owner']['birth']
        except (psutil.Error, OSError):
            live = False
        return {'status': 'running' if live and time.time() <= claim['deadline'] else 'unknown'}
    if (not isinstance(result, dict) or result.get('subject') != candidate or result.get('owner') != claim['owner']
            or result.pop('sha256', '') != finish.digest(result)):
        raise ValueError('verification_damaged')
    # A worker cannot grant a skip or claim that a recorded launch never happened.
    if result.get('status') not in ('passed', 'failed', 'error', 'unknown', 'incomplete', 'timed_out'):
        raise ValueError('verification_status')
    if result['status'] in ('passed', 'failed'):
        if candidate['schema'] == 2:
            battery = runtime._read(folder / 'battery.json')
            if (result.get('battery_sha256') != finish.digest(battery)
                    or result.get('inputs_sha256') != candidate['inputs_sha256']
                    or _battery(battery, result['exit']) != (result['status'], result['counts'])):
                raise ValueError('verification_battery_changed')
        elif candidate['schema'] != 1 or verdict(result['counts'], result['exit']) != result['status']:
            raise ValueError('verification_incomplete')
        if (result['log_sha256'] != _log_sha(folder/'tests.log') or not result.get('inputs_sha256')):
            raise ValueError('verification_incomplete')
    return result


def verify(store, candidate, *, start=False, background=True):
    import psutil
    key = finish.digest(candidate)
    folder = store / key
    if not start:
        try:
            folder.lstat()
        except FileNotFoundError:
            return dict(status='not_run', verification_id=key, subject=candidate, tree_sha=candidate['tree_sha'],
                        commit=candidate['commit'], inputs_sha256=candidate['inputs_sha256'], ok=False, blocking=True)
    if start:
        try:
            folder.mkdir(parents=True, mode=0o700)
        except FileExistsError:
            pass  # Even an interrupted admission cannot launch a second copy.
        else:
            owner = {'pid': os.getpid(), 'birth': psutil.Process().create_time()}
            runtime.atomic_json(folder/'request.json', dict(subject=candidate, owner=owner,
                                deadline=time.time() + candidate['timeout'] + 300))
            if background:
                threading.Thread(target=_execute, args=(folder, candidate, owner),
                                 daemon=True, name='proposal-' + key[:12]).start()
            else:
                _execute(folder, candidate, owner)
    record = _read(folder, candidate)
    status = record['status']
    return {**record, 'verification_id': key, 'subject': candidate, 'tree_sha': candidate['tree_sha'],
            'commit': candidate['commit'], 'log': str(folder/'tests.log'),
            'ok': status == 'passed', 'blocking': status != 'passed'}
