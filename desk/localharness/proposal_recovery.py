"""Profile-local source recovery. No automatic rollback or edit of a live profile.

A different worker, code path or home never inherits the previous record.
The desktop owner only records an exit. Git inspection runs in the runner or
in the explicit offline recovery command, never in the supervisor's Stop loop.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from .package_notice import read, write
from .runner_startup import UPDATE_RESTART

_COMMIT = re.compile('[a-f0-9]{40}(?:[a-f0-9]{24})?')
_CORE_IMPORTS = ('logsink', 'agent', 'memory_life')


def _git(code, *args):
    command = ['git', '--no-optional-locks', '--no-replace-objects', '-C', str(code),
               '-c', 'core.hooksPath=' + os.devnull, '-c', 'core.fsmonitor=false', *args]
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    env.update(GIT_ALLOW_PROTOCOL='file', GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
    completed = subprocess.run(command, capture_output=True, timeout=15, check=True,
                               env=env, stdin=subprocess.DEVNULL)
    return completed.stdout.decode('utf8').strip()


def _roots(tree, config):
    config = Path(config).resolve(strict=True)
    from .agents import read_config
    cfg = read_config(config)
    if not cfg:
        raise ValueError('profile_unavailable')
    code = (config.parent / (cfg.get('code') or '../../live')).resolve()
    home = (config.parent / (cfg.get('tree') or 'data')).resolve()
    if home != Path(tree).resolve() or cfg.get('mode', 'local') != 'local' or cfg.get('return_pending'):
        raise ValueError('profile_changed')
    return {'config': str(config), 'code': str(code), 'home': str(home)}


def _clean_head(code, *, fresh_copy=False):
    code = Path(code)
    if not (code / '.git').exists() or not (code / 'agent.py').is_file():
        return ''
    sha = _git(code, 'rev-parse', '--verify', 'HEAD')
    # A normal working core can host proposals and caches. A fresh recovery
    # copy has neither: even an ignored file created on import is unexpected.
    paths = ('--ignored', '--', '.') if fresh_copy else ('--', '.', ':(exclude,top).proposals')
    if (not _COMMIT.fullmatch(sha)
            or _git(code, 'status', '--porcelain', '-uall', *paths)
            or _git(code, 'rev-parse', '--verify', 'HEAD') != sha):
        return ''
    return sha


def observe_code(tree, name, config, *, selected_code=None):
    """Remember only a clean revision seen on both sides of startup."""
    folder = Path(tree) / 'memory/.state'
    entry = folder / 'proposal-code-start.json'
    if name == 'code':
        # Do not let a failed new observation resurrect a stale entry on PID reuse.
        entry.unlink(missing_ok=True)
    roots = _roots(tree, config)
    if selected_code is not None and Path(selected_code).resolve() != Path(roots['code']):
        raise ValueError('profile_changed')
    if name == 'code':
        # Publish the binding even when there is no usable revision.
        write(entry, {**roots, 'pid': os.getpid(), 'at': time.time(), 'head': _clean_head(roots['code'])})
    elif name == 'ready':
        before = read(entry)
        confirmed = (before.get('pid') == os.getpid() and before.get('head')
                     and all(before.get(k) == v for k, v in roots.items())
                     and before['head'] == _clean_head(roots['code']))
        if confirmed and selected_code is not None:
            for module in _CORE_IMPORTS:
                origin = getattr(sys.modules.get(module), '__file__', None)
                if not origin or Path(origin).resolve() != Path(roots['code']) / (module + '.py'):
                    raise ValueError('unexpected_core_origin')
        if confirmed:
            write(folder / 'proposal-code-ready.json', {**before, 'ready': time.time()})
        # A fresh ready worker supersedes a previous failure even on a non-Git installation.
        (folder / 'proposal-recovery.json').unlink(missing_ok=True)


def _exit_event(tree, config, pid, code):
    if type(pid) is not int or pid <= 0 or type(code) is not int or code in (0, 3, 4, 42, UPDATE_RESTART):
        return None
    folder = Path(tree) / 'memory/.state'
    startup = read(folder / 'runner-startup.json')
    if startup.get('pid') != pid or startup.get('phase') != 'code':
        return None
    entry = read(folder / 'proposal-code-start.json')
    ready = read(folder / 'proposal-code-ready.json')
    if (entry.get('pid') != pid or entry.get('config') != str(Path(config).resolve())
            or entry.get('home') != str(Path(tree).resolve()) or entry.get('at', 0) < startup['at']):
        return None
    same_source = all(entry.get(k) == ready.get(k) for k in ('config', 'home', 'code'))
    previous = ready.get('head') if (same_source and
                                     0 < ready.get('at', 0) <= ready.get('ready', 0) < entry['at']) else None
    if not isinstance(previous, str) or not _COMMIT.fullmatch(previous) or previous == entry.get('head'):
        previous = None
    return {**entry, 'exit': code, 'phase': 'code', 'previous_ready': previous,
            'state': 'available' if previous else 'no_previous_revision'}


def record_exit(tree, config, pid, code):
    event = _exit_event(tree, config, pid, code)
    if event:
        write(Path(tree) / 'memory/.state/proposal-recovery.json', event)
    return event


def inspect_event(tree, config):
    """A superseded launch or a changed ready record invalidates the offer."""
    event = read(Path(tree) / 'memory/.state/proposal-recovery.json')
    try:
        if (event and all(event.get(k) == v for k, v in _roots(tree, config).items())
                and event == _exit_event(tree, config, event.get('pid'), event.get('exit'))):
            return event
    except (OSError, ValueError, TypeError, KeyError):
        # A damaged launch record cannot supply evidence for recovery.
        return {'state': 'unavailable', 'reason': 'invalid_recovery_record'}
    return {'state': 'unavailable'}


# Run with the calling interpreter and its installed dependencies, never the
# profile's interpreter, path overrides, dotenv, user site or saved settings.
_PROBE = '''
import importlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
receipt = Path.cwd() / 'imports.json'
sys.path.insert(0, str(root))
for name in sys.argv[2:]:
    try:
        source = root / (name + '.py')
        if not source.is_file() or source.resolve() != source:
            raise ImportError(name)
        module = importlib.import_module(name)
        if Path(module.__file__).resolve() != source:
            raise ImportError(name)
    except Exception as exc:
        receipt.write_text(json.dumps({'state': 'import_failed', 'module': name,
                                       'error': type(exc).__name__}), encoding='utf8')
        raise SystemExit(1)
receipt.write_text(json.dumps({'state': 'imports_passed', 'modules': sys.argv[2:]}), encoding='utf8')
'''


def _check_imports(dest):
    # A disposable home is not a security sandbox. The explicit consent to
    # execute this revision is separate from the request to prepare it.
    with tempfile.TemporaryDirectory(prefix='helene-import-', dir=dest.parent) as tmp:
        home = Path(tmp)
        for name in ('memory', 'soul', 'workspace'):
            (home / name).mkdir()
        env = {k: v for k, v in os.environ.items() if k.upper() in
               ('SYSTEMROOT', 'WINDIR', 'PATH', 'PATHEXT', 'LANG', 'LC_ALL')}
        env.update(dict.fromkeys(('HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'TMP', 'TEMP', 'TMPDIR',
                                  'PRAXIS_BASE', 'PRAXIS_TEST_BASE'), tmp))
        env.update(PRAXIS_TEST='1', PRAXIS_WORKDIR=str(home / 'workspace'),
                   PRAXIS_CONTINUITY='0', PYTHON_DOTENV_DISABLED='1')
        try:
            proc = subprocess.run([sys.executable, '-I', '-B', '-c', _PROBE, str(dest), *_CORE_IMPORTS],
                                  env=env, cwd=home, timeout=120, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return {'state': 'imports_unconfirmed', 'reason': 'timeout'}
        receipt = read(home / 'imports.json')
        if proc.returncode == 0 and receipt == {'state': 'imports_passed', 'modules': list(_CORE_IMPORTS)}:
            return receipt
        if proc.returncode == 1 and receipt.get('state') == 'import_failed' and receipt.get('module') in _CORE_IMPORTS:
            return {'state': 'import_failed', 'module': receipt['module'], 'error': receipt.get('error')}
        return {'state': 'imports_unconfirmed', 'exit': proc.returncode}


def prepare(tree, config, expected, destination, *, check_imports=False):
    """Create a separate local checkout without moving any existing ref or file."""
    event = inspect_event(tree, config)
    if event['state'] != 'available' or expected != event['previous_ready']:
        raise ValueError('no_matching_ready_revision')
    code = Path(event['code'])
    dest = Path(destination).resolve()
    if (Path(destination).is_symlink() or dest.exists() or dest.is_relative_to(code) or dest.is_relative_to(Path(tree).resolve())
            or not (code / '.git').exists()):
        raise ValueError('invalid_recovery_destination')
    dest.mkdir(mode=0o700)
    _git(code, 'clone', '--template=', '--local', '--no-hardlinks', '--no-checkout', '--', str(code), str(dest))
    _git(dest, 'checkout', '--detach', expected)
    if _clean_head(dest, fresh_copy=True) != expected or inspect_event(tree, config) != event:
        raise ValueError('recovery_checkout_unconfirmed')
    result = {'state': 'prepared', 'code': str(dest), 'head': expected, 'profile_changed': False}
    if check_imports:
        result.update(_check_imports(dest))
        if _clean_head(dest, fresh_copy=True) != expected or inspect_event(tree, config) != event:
            result.update(state='imports_unconfirmed', reason='recovery_changed')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--tree', type=Path, required=True)
    parser.add_argument('--prepare', metavar='READY_COMMIT')
    parser.add_argument('--destination', type=Path)
    parser.add_argument('--check-imports', action='store_true')
    args = parser.parse_args()
    if (args.prepare is None) != (args.destination is None) or (args.check_imports and not args.prepare):
        parser.error('--prepare READY_COMMIT --destination DIRECTORY [--check-imports]')
    try:
        result = (inspect_event(args.tree, args.config) if args.prepare is None else
                  prepare(args.tree, args.config, args.prepare, args.destination, check_imports=args.check_imports))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result = {'state': 'recovery_unconfirmed', 'reason': str(exc) if type(exc) is ValueError else type(exc).__name__}
    print(json.dumps(result, ensure_ascii=True))
    if args.prepare is not None and result['state'] != ('imports_passed' if args.check_imports else 'prepared'):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
