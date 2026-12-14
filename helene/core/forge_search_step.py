"""Local Forge search effect, shared by direct and owned process routes.

The parent retains task/root authority and output projection.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time


def _bounded_rg(command: list[str]) -> tuple[int, str, bool]:
    buffer = bytearray()
    limit = 64 * 1024
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
        def drain() -> None:
            while chunk := child.stdout.read(min(8192, limit + 1 - len(buffer))):
                buffer.extend(chunk)
                if len(buffer) > limit:
                    child.kill()
                    break

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            code = child.wait(timeout=40)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            raise
        finally:
            reader.join()
    output = bytes(buffer[:limit]).decode('utf-8', 'replace').replace('\r\n', '\n')
    return code, output, len(buffer) > limit


def execute(request, *, runner=None):
    root, p = Path(request['root']), Path(request['path'])
    query, glob = request['query'], request['glob']
    labels = request.get('labels', {})
    def label(key):
        return labels.get(key, key)
    if not p.resolve().is_relative_to(root.resolve()) or '..' in Path(glob).parts or Path(glob).anchor:
        return {'content': label('missing'), 'outcome': 'refused'}
    directory = p.is_dir()
    if not directory and not p.is_file():
        return {'content': label('missing') + ' ' + str(p.relative_to(root)), 'outcome': 'refused'}
    rg = request.get('rg')
    if rg:
        scope = ['-g', glob or '**/*'] if directory else ['--with-filename']
        cmd = [rg, '--line-number', '--no-heading', '--color', 'never', *scope, '--', query, str(p)]
        try:
            if runner:
                r = runner(cmd, timeout=40)
                code, out, clipped = r.returncode, (r.stdout or '') + (r.stderr or ''), False
            else:
                code, out, clipped = _bounded_rg(cmd)
            if clipped or len(out) > 20000:
                return {'content': label('partial') + ' · ' + label('limit') + '\n' + out.strip(),
                        'cap': 20000, 'outcome': 'partial'}
            return {'content':out.strip() or label('none'), 'cap':20000,
                    'outcome':'ok' if code in (0, 1) else 'failed'}
        except Exception as exc:
            return {'content':label('failure') + f' · {type(exc).__name__}: {exc}', 'outcome':'failed'}
    try:rx = re.compile(query)
    except re.error as exc:return {'content':label('regex') + f' · {exc}', 'outcome':'refused'}
    hits = []
    limitations = set()
    deadline = time.monotonic() + 12
    bytes_left = 32 * 1024 * 1024
    longest_line = 64 * 1024
    masked_walk = directory and glob not in ('', '**/*')
    if masked_walk:
        files = p.glob(glob)
    elif directory:
        def skipped_directory(_error):
            limitations.add(label('io'))
        files = (Path(parent) / name for parent, directories, names in os.walk(p, onerror=skipped_directory)
                 for name in names)
    else:
        files = (p,)
    for checked, file in enumerate(files):
        if checked >= 10_000 or time.monotonic() >= deadline or bytes_left <= 0:
            limitations.add(label('limit'))
            break
        if not file.is_file() or any(x in request['skip_dirs'] for x in file.relative_to(root).parts):
            continue
        try:
            if directory and not file.resolve().is_relative_to(p):
                continue
            with file.open('rb') as stream:
                no = 0
                while bytes_left > 0 and time.monotonic() < deadline:
                    raw = stream.readline(min(longest_line + 1, bytes_left))
                    if not raw:
                        break
                    no += 1
                    bytes_left -= len(raw)
                    if len(raw) > longest_line or (not bytes_left and not raw.endswith(b'\n')):
                        limitations.add(label('limit'))
                        break
                    line = raw.decode('utf-8', errors='replace').rstrip('\r\n')
                    if rx.search(line):
                        hits.append(f'{file.relative_to(root)}:{no}: {line[:220]}')
                        if len(hits) >= 200:
                            limitations.add(label('matches'))
                            break
                else:
                    limitations.add(label('limit'))
        except OSError as exc:
            if not directory:
                return {'content': label('io') + f' · {exc}', 'outcome': 'failed'}
            limitations.add(label('io'))
        if len(hits) >= 200:
            break
    if masked_walk and not hits:
        limitations.add(label('mask'))
    if sum(len(line) + 1 for line in hits) > 20000:
        limitations.add(label('limit'))
    if limitations:
        note = label('partial') + ' · ' + ', '.join(sorted(limitations)) + '.'
        return {'content': '\n'.join([note, *hits]), 'outcome': 'partial', 'cap': 20000}
    return {'content': '\n'.join(hits) or label('none'), 'outcome': 'ok', 'cap': 20000}


if __name__ == '__main__':
    request = json.loads(sys.stdin.buffer.read().decode('utf-8'))
    sys.stdout.buffer.write(json.dumps(execute(request), ensure_ascii=False).encode('utf-8'))
