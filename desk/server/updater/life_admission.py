"""Cold Life check inside the agent image, as helene, never in the updater.

The release checker is loaded from the image. During update/rollback only the
candidate app and core are mounted under /candidate, as data, not imports.
The profile stays at its real container path, including for path-bound v11.
"""
from contextlib import ExitStack
from pathlib import Path
import fcntl
import json
import os
import sys


def check(image, candidate, config):
    cfg = json.loads(config.read_bytes())
    tree = (image / (cfg.get('tree') or 'data')).resolve(strict=True)
    code = (image / (cfg.get('code') or 'tree')).resolve()
    runner = (image / (cfg.get('runner') or 'app/localharness/runner.py')).resolve()
    sys.path.insert(0, str(image / 'app'))
    from localharness import life_storage
    if not life_storage.enrolled(tree):
        return 'off'
    if candidate != image:
        if tree != image / 'data' or code != image / 'tree' or runner != image / 'app/localharness/runner.py':
            raise RuntimeError('Life profile outside the managed mounts')
        code = candidate / 'tree'
        runner = candidate / 'app/localharness/runner.py'
    if not runner.is_file():
        raise RuntimeError('Missing Life runner')
    # The same exclusive lease as forks_service. SQLite may have to finish
    # recovery of a rollback journal, or re-create a missing shared WAL index.
    with ExitStack() as stack:
        for name in ('forks.service', 'forks2.lease'):
            try:
                fd = os.open(tree / 'memory/.state' / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                continue
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        life_storage.check_transition(tree, tree, candidate, code, recover=True)
    return 'ready'


if __name__ == '__main__':
    here = Path(__file__).resolve().parents[1]
    print(check(here, Path(sys.argv[1]), here / 'helene.json'))
