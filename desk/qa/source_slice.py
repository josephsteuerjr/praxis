"""Export a private, Git-free Hélène source tree. See SOURCE-SLICE.md.

Payloads come only from the named commit, never the worktree or index. A
separate clean Git repository and the ordinary release gates are still required.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import unicodedata

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'release'), str(ROOT / 'desk/installer')]
import portable_sources
import privacy
from source_archive import blob_id, path_name

# Product and verification trees, not a negative filter on the whole monorepo.
TREES = ('desk', 'helene/core', 'praxis', 'release/embedded-relay', '.github/workflows')
FILES = ('.gitattributes', '.gitignore', 'LICENSE', 'NOTICE', 'README.md', 'START-HERE.md',
         'CORE-SOURCE.json', 'HELENE-SOURCE.json', 'RELAY-SOURCE.json', 'SOURCE-SNAPSHOTS.md',
         'helene/EDITION.md', 'helene/PLATFORM-SOURCE.json', 'helene/AGENTS.md',
         'release/README.md', 'release/inputs.json', 'release/build.py', 'release/ci.py',
         'release/ci_worker.py', 'release/embedded.py', 'release/kit.py', 'release/privacy.py',
         'release/source_archive.py', 'release/portable_folder.py')
REQUIRED = {*FILES, 'praxis/agent.py', 'praxis/praxis_test.py', 'helene/core/agent.py',
            'helene/core/requirements.txt', 'release/embedded-relay/Cargo.lock',
            '.github/workflows/helene-release-kit.yml', '.github/workflows/server-arm-native.yml',
            '.github/workflows/macos.yml', 'desk/installer/portable_refresh.py',
            'desk/installer/build_server_bundle.py', 'desk/python-launcher/Cargo.lock',
            'desk/server/helene.server.json', 'desk/qa/port_matrix_2612.py',
            *(f'desk/{front}/{file}' for front in ('app', 'mobile', 'miniapp', 'remote', 'setup/ui')
              for file in ('package.json', 'package-lock.json'))}
GIT = ['git', '--no-replace-objects', '--literal-pathspecs', '-C', str(ROOT)]
ENV = dict(os.environ, GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1')


def select(listing):
    """Resolve all names and modes before requesting even the first blob."""
    files, names = {}, {}
    for row in listing.split(b'\0'):
        if not row:
            continue
        header, raw = row.split(b'\t', 1)
        name = raw.decode('utf8')
        if name not in FILES and not any(name.startswith(tree + '/') for tree in TREES):
            raise ValueError('Unexpected path outside the product selection')
        path_name(name)
        # Mirror-owned identity and instructions are not edition inputs.
        if name.startswith(('praxis/soul/', 'desk/praxis-window/')) or name == 'praxis/AGENTS.md':
            continue
        privacy.check(name, b'')
        # Apply the desktop selector inside the stock templates too. Only this
        # one factory directory and the exact public support files are special.
        parts = PurePosixPath(name.lower()).parts
        public = portable_sources.public(name.removeprefix('desk/resources/soul/'))
        support = {'desk/AGENTS.md', 'helene/AGENTS.md', 'praxis/.env.example', 'helene/core/.env.example'}
        if (not public and name not in support) or {'private', 'profiles', 'dist', 'runtime'} & set(parts):
            raise ValueError('Review private or generated product path: ' + name)
        if any(c in name for c in '<>"|?*'):
            raise ValueError('Not a portable filename: ' + name)
        mode, kind, oid = header.decode('ascii').split()
        if kind != 'blob' or mode not in ('100644', '100755') or not re.fullmatch('[0-9a-f]{40}', oid):
            raise ValueError('Expected a regular SHA-1 Git blob: ' + name)
        # Detect case/NFD aliases of directories as well as leaf names before
        # writing on a case-insensitive filesystem.
        path = PurePosixPath(name)
        for p in (*path.parents, path):
            key = unicodedata.normalize('NFD', str(p)).casefold()
            item = (str(p), p == path)
            if names.setdefault(key, item) != item or name in files:
                raise ValueError('Ambiguous product path: ' + name)
        files[name] = [mode, oid]
    missing = REQUIRED.difference(files)
    if missing:
        raise ValueError('Missing release inputs: ' + ', '.join(sorted(missing)))
    return files


def inventory(commit):
    if not re.fullmatch('[0-9a-f]{40}', commit):
        raise ValueError('Specify the full, immutable input commit ID')
    if subprocess.check_output([*GIT, 'cat-file', '-t', commit], env=ENV) != b'commit\n':
        raise ValueError('Not a commit')
    return select(subprocess.check_output([*GIT, 'ls-tree', '-rz', commit, '--', *TREES, *FILES], env=ENV))


def copy_blobs(files, batch, target):
    for name, (mode, oid) in files.items():
        batch.stdin.write((oid + '\n').encode('ascii'))
        batch.stdin.flush()
        header = batch.stdout.readline().split()
        if len(header) != 3 or header[:2] != [oid.encode(), b'blob'] or not header[2].isdigit():
            raise ValueError('Missing Git blob: ' + name)
        size = int(header[2])
        if size > 16 * 1024 * 1024:
            raise ValueError('Oversized source: ' + name)
        data = batch.stdout.read(size)
        if len(data) != size or batch.stdout.read(1) != b'\n' or blob_id(data) != oid:
            raise ValueError('Git blob mismatch: ' + name)
        privacy.check(name, data)
        file = target / name
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open('xb') as stream:
            stream.write(data)
        file.chmod(int(mode, 8) & 0o777)


def export(commit, destination):
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink() or destination.resolve().is_relative_to(ROOT):
        raise ValueError('Choose a new directory outside the repository')
    files = inventory(commit)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp) / 'slice'
        stage.mkdir(mode=0o700)
        with subprocess.Popen([*GIT, 'cat-file', '--batch'], env=ENV,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as batch:
            copy_blobs(files, batch, stage / 'source')
            batch.stdin.close()
            if batch.wait():
                raise RuntimeError('git cat-file failed')
        record = dict(format='helene-local-slice.v1', input_commit=commit, files=files)
        (stage / 'slice.json').write_bytes(json.dumps(record, sort_keys=True, indent=1).encode() + b'\n')
        stage.rename(destination)
    return len(files)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--to', type=Path, required=True)
    args = parser.parse_args()
    count = export(args.commit, args.to)
    print(f'{count} files from {args.commit}; local slice only: {args.to}')
