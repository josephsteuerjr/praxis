"""One trusted Debian x64 build on a dedicated, disposable Ubuntu Actions VM.

sudo env GITHUB_ACTIONS=true python3 -I -B release/server_smoke.py ZIP --sha256 DIGEST

Requires rootful local Docker with Compose and BuildKit. Never run on a shared
host: the shipped updater deliberately mounts the Docker socket. Use a trusted
build receipt for the digest. Builds need Docker Hub, apt, apk and pip. Runtime
has only container loopback. The test removes port publishing and extra_hosts,
forces network none (including prepare), and supplies an offline release feed.
The patch is a synthetic next version of the same server payload. No SSH, real
accounts, model, running agent, real version delta or return to desktop here.
"""
import argparse
import hashlib
import inspect
import json
import os
from pathlib import Path
import platform
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import zipfile


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def unpack(archive, expected, kit):
    # Same server roots as localharness.server_transfer.make_program. Do not
    # unpack a desktop runtime, profile, or unrelated verification bundles.
    assert digest(archive) == expected
    with zipfile.ZipFile(archive) as z:
        composition = json.loads(z.read('Helene/source-composition.json'))
        version = composition['version']
        assert composition['platform'] == 'debian' and re.fullmatch(r'\d+\.\d+\.\d+', version)
        assert json.loads(z.read('Helene/python-app.json'))['target'] == 'linux-x86_64'
        for entry in z.infolist():
            name = entry.filename.removeprefix('Helene/')
            if entry.is_dir() or not (name.startswith(('app/', 'tree/', 'server/')) or
                                      name in ('helene-build.json', 'requirements.txt')):
                continue
            path = Path(name)
            assert entry.filename == 'Helene/' + path.as_posix() and '..' not in path.parts
            assert not path.is_absolute() and '\\' not in name and '.env' not in path.parts
            mode = entry.external_attr >> 16
            assert stat.S_IFMT(mode) in (0, stat.S_IFREG)
            output = kit / path
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open('xb') as f:
                f.write(z.read(entry))
            output.chmod(0o755 if mode & 0o111 else 0o644)
    for carrier in ('helene-build.json', 'app/desk.json'):
        assert json.loads((kit / carrier).read_bytes())['version'] == version
    return version


def replace_once(file, before, after):
    text = file.read_text('utf8')
    assert text.count(before) == 1
    file.write_text(text.replace(before, after), 'utf8', newline='\n')


def isolate(kit):
    agent = kit / 'server/docker-compose.yml'
    replace_once(agent, '    ports:\n      - "127.0.0.1:${HELENE_PORT:-8094}:8094"\n', '')
    for path in (agent, kit / 'server/updater/docker-compose.yml'):
        replace_once(path, '    extra_hosts:\n      - "host.docker.internal:host-gateway"',
                     '    network_mode: none')
    script = kit / 'server/install.sh'
    replace_once(script, 'docker run --rm --name "$CONTAINER-transfer" --init ',
                 'docker run --network none --rm --name "$CONTAINER-transfer" --init ')
    assert script.read_text('utf8').count('docker run ') == 2
    assert script.read_text('utf8').count('--network none') == 2


def release_pair(kit, feed, version):
    major, minor, patch = version.split('.')
    following = f'{major}.{minor}.{int(patch) + 1}'
    feed.mkdir(parents=True)
    for current in (version, following):
        with zipfile.ZipFile(feed / (current + '.zip'), 'w', compression=zipfile.ZIP_DEFLATED) as z:
            for path in sorted(kit.rglob('*')):
                if path.is_file():
                    rel = path.relative_to(kit).as_posix()
                    if current == following and rel in ('helene-build.json', 'app/desk.json'):
                        meta = json.loads(path.read_bytes())
                        meta['version'] = following
                        z.writestr('Helene/' + rel, json.dumps(meta, indent=2) + '\n')
                    else:
                        z.write(path, 'Helene/' + rel)
    return following


# These functions run via stdin INSIDE the respective images. No account or
# setup data from the CI runner is used, including when generating the export.
def profile(action, epoch=''):
    import json, os, shutil, sys
    from pathlib import Path
    if action == 'export':
        root = Path('/tmp/desktop')
        shutil.copytree('/seed', root)
        data = Path('/tmp/profile')
        data.mkdir()
        cfg = {'agent': {'name': 'Smoke'}, 'mode': 'local', 'tree': str(data),
               'code': 'tree', 'app': 'app/deskapp.py', 'runner': 'app/localharness/runner.py',
               'telegram': {}, 'relay': {'enabled': False}, 'voice': {'enabled': False, 'speak': False}}
        (root / 'helene.json').write_text(json.dumps(cfg))
    else:
        root = Path('/opt/helene')
        data = root / 'data'
        assert os.geteuid() == 10001 and (data / '.owner-stop/stop.json').is_file()
        assert json.loads((root / 'helene.json').read_bytes())['agent']['name'] == 'Smoke'
    os.environ.update(PRAXIS_BASE=str(data), PRAXIS_ACTIVITY_RAM='0', PYTHON_DOTENV_DISABLED='1')
    sys.path[:0] = [str(root / name) for name in ('app', 'app/localharness', 'tree')]
    from localharness import carry, life_storage, runtime_identity
    identity = runtime_identity.capture(root, root / 'tree')
    assert identity['pid'] == os.getpid() and identity['birth'] > 0
    import forks_service as fs
    import memory_life as life
    assert life.MEM_DIR.resolve() == data / 'memory'
    lines = ['before SQL', 'after SQL', 'after transfer']
    if action == 'export':
        life.record_message('321', lines[0])
        fs.maintain('enable')
        epoch = (data / 'memory/.state/forks.epoch').read_text().strip()
    assert life_storage.check_portable(data, root / 'tree') == 'active'
    fs.maintain('verify')
    with fs.service() as store:
        assert store.check()['incarnation'] == epoch
        assert [r[0] for r in store.db.execute('pragma integrity_check')] == ['ok']
        count = {'export': 1, 'append': 2, 'verify': 3}[action]
        assert [r['line'] for r in life.hot_records('321')] == lines[:count]
        if count < len(lines):
            life.record_message('321', lines[count])
            assert [r['line'] for r in life.hot_records('321')] == lines[:count + 1]
    if action == 'export':
        cc = carry._codecarry()
        version = json.loads((root / 'helene-build.json').read_bytes())['version']
        cc.write_pristine(root, version, cc.pristine_path(root, version))
        result = carry.export(root / 'helene.json', Path('/output/profile.zip'))
        assert result['schema'] == 'helene.carry.v2' and result['life'] == 'active'
        Path('/output/epoch').write_text(epoch)


def channel(version):
    import json, time, urllib.request
    from pathlib import Path
    tree = Path('/opt/helene/data')
    key = (tree / '.serverboot/desk-token').read_text().strip()
    assert key and json.loads((tree / '.owner-stop/stop.json').read_bytes())['via'] == 'transfer'
    for route in ('health', 'state'):
        url = 'http://127.0.0.1:8094/api/' + route + '?key=' + key
        with urllib.request.urlopen(url, timeout=5) as r:
            assert r.status == 200
            body = json.load(r)
    assert body['desk']['version'] == version
    beat = json.loads((tree / 'memory/.state/supervisor.json').read_bytes())
    assert beat['kind'] == 'serverboot' and 0 <= time.time() - beat['beat_epoch'] < 15
    children = {c['id']: c['alive'] for c in beat['children']}
    assert children.get('runner') is False and [k for k, v in children.items() if v] == ['channel']


def patch(version):
    import hashlib, os, shutil, sys
    from pathlib import Path
    root = Path(os.environ['HELENE_DIR'])
    sys.path.insert(0, str(root / 'server/updater'))
    import updater

    class Files:
        def json(self, url):
            v = url.split('/tags/v')[1]
            src = root / '.updater/fixture' / (v + '.zip')
            return {'tag_name': 'v' + v, 'assets': [{
                'name': f'Helene-{v}-server-linux-x86_64.zip', 'browser_download_url': str(src),
                'size': src.stat().st_size, 'digest': 'sha256:' + hashlib.sha256(src.read_bytes()).hexdigest()}]}

        def download(self, source, target, limit):
            assert Path(source).stat().st_size <= limit
            shutil.copyfile(source, target)
            return hashlib.sha256(target.read_bytes()).hexdigest()

    worker = updater.Updater(updater.Config.from_env(), net=Files())
    assert worker.check_self()['ok'] and updater.cli(['plan', version]) == 0
    worker.tick()
    assert worker.state['state'] == 'done' and worker.state['to_version'] == version
    assert worker.state['life'] and worker.state['base_ready']
    checks = worker.state['checks']
    assert all(c['ok'] for c in checks) and set(updater.protocol.UPDATE_MANDATORY) <= {c['name'] for c in checks}
    assert (Path(worker.state['data_backup']) / 'memory/.state/forks2.sqlite3').is_file()


def source(func, *args):
    return (inspect.getsource(func) + '\n' + func.__name__ + '(*' + repr(args) + ')\n').encode()


def smoke(work, archive, expected):
    kit, target, output = work / 'kit', work / 'installed', work / 'output'
    name = 'helene-check-' + secrets.token_hex(10)
    updater = name + '-updater'
    env = dict(PATH='/usr/local/bin:/usr/bin:/bin', HOME=str(work), LANG='C.UTF-8', TMPDIR=str(work),
               HELENE_DIR=str(target), HELENE_CONTAINER=name, HELENE_PROJECT=name, DOCKER_BUILDKIT='1',
               HELENE_UPDATE_RELEASES='https://127.0.0.1:1/offline')

    def run(*cmd, script=b'', timeout=120):
        return subprocess.run(cmd, input=script, cwd=kit, env=env, capture_output=True,
                              timeout=timeout, check=True).stdout

    def docker(*cmd, **kwargs):
        return run('docker', *cmd, **kwargs)

    def info(container):
        row, = json.loads(docker('container', 'inspect', container))
        assert row['HostConfig']['NetworkMode'] == 'none' and not row['HostConfig']['PortBindings']
        assert row['State']['Running'] and not row['State']['Restarting'] and not row['RestartCount']
        return row

    def check(version, action='verify'):
        agent = info(name)
        info(updater)
        until = time.monotonic() + 90
        while True:
            try:
                docker('exec', '-i', name, 'python', '-I', '-B', '-', script=source(channel, version))
                docker('exec', updater, 'python3', target / 'server/updater/updater.py', 'status')
                beat = json.loads((target / 'data/memory/.control/updater.json').read_bytes())
                if beat['current_version'] == version and beat['container'] == name and beat['ok']:
                    break
            except subprocess.CalledProcessError:
                pass  # The container has started; the authenticated channel may still be starting.
            if time.monotonic() >= until:
                raise TimeoutError('channel or updater not ready')
            time.sleep(2)
        assert info(name)['Id'] == agent['Id']
        assert (target / '.transfer-import.sha256').read_text().strip() == env['HELENE_ARCHIVE_SHA']
        assert (target / '.transfer-import/prepared.sha256').read_text().strip() == env['HELENE_ARCHIVE_SHA']
        docker('exec', '-i', '--user', 'helene', name, 'python', '-I', '-B', '-', script=source(profile, action, epoch))
        return agent

    print('Verify Debian ZIP and isolate server kit', flush=True)
    version = unpack(archive, expected, kit)
    isolate(kit)
    output.mkdir()
    target.mkdir()
    for path in ('server/docker-compose.yml', 'server/updater/docker-compose.yml'):
        config = json.loads(docker('compose', '-f', path, 'config', '--format', 'json'))
        service, = config['services'].values()
        assert service['network_mode'] == 'none' and not service.get('ports')
    names = {name, updater, name + '-transfer', name + '-fixture', name + '-tick'}
    assert not names.intersection(docker('ps', '-a', '--format', '{{.Names}}').decode().splitlines())
    try:
        print('Build agent image; generate cold Life export', flush=True)
        docker('compose', '-p', name, '-f', 'server/docker-compose.yml', 'build', timeout=2700)
        docker('run', '--rm', '-i', '--name', name + '-fixture', '--network', 'none',
               '-v', f'{kit}:/seed:ro', '-v', f'{output}:/output', name + '-helene',
               'python', '-I', '-B', '-', script=source(profile, 'export'))
        epoch = (output / 'epoch').read_text()
        payload = output / 'profile.zip'
        env.update(HELENE_TRANSFER_ID=secrets.token_hex(12), HELENE_ARCHIVE_SHA=digest(payload))
        (target / '.window-transfer.json').write_text(json.dumps({
            'id': env['HELENE_TRANSFER_ID'], 'archive_sha': env['HELENE_ARCHIVE_SHA']}))
        print('Install from archive; check channel, Stop, updater and SQL; append as helene', flush=True)
        run('sh', 'server/install.sh', payload, timeout=3600)
        first = check(version, 'append')
        token = target / 'data/.serverboot/desk-token'
        original = digest(token)
        note = target / 'tree/smoke-owner-note.txt'
        note.write_text('keep my local edit')
        print('Stop and rerun installer with same archive', flush=True)
        docker('stop', name)
        run('sh', 'server/install.sh', payload, timeout=900)
        second = check(version)
        assert second['Id'] == first['Id'] and second['State']['StartedAt'] != first['State']['StartedAt']
        assert digest(token) == original and note.read_text() == 'keep my local edit'
        print('Offline patch: updater CLI plan, real tick, backup, image replacement and Life admission', flush=True)
        image = info(updater)['Image']
        docker('stop', updater)
        following = release_pair(kit, target / '.updater/fixture', version)
        docker('run', '--rm', '-i', '--name', name + '-tick', '--network', 'none',
               '-v', '/var/run/docker.sock:/var/run/docker.sock', '-v', f'{target}:{target}',
               '-e', 'HELENE_DIR', '-e', 'HELENE_CONTAINER', '--entrypoint', 'python3', image,
               '-I', '-B', '-', script=source(patch, following), timeout=3600)
        docker('start', updater)
        final = check(following)
        assert final['Id'] != second['Id'] and final['Image'] != second['Image']
        assert digest(token) == original and note.read_text() == 'keep my local edit'
    finally:
        # Random, prechecked fixture names only; leave image/cache cleanup to VM disposal.
        for box in (name + '-tick', updater, name + '-fixture', name + '-transfer', name):
            if box in docker('ps', '-a', '--format', '{{.Names}}').decode().splitlines():
                docker('rm', '-f', box)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--sha256', required=True)
    args = parser.parse_args()
    if not (__debug__ and sys.platform == 'linux' and platform.machine() == 'x86_64' and
            os.geteuid() == 0 and os.getenv('GITHUB_ACTIONS') == 'true' and sys.version_info >= (3, 11)):
        raise SystemExit('Requires a dedicated Ubuntu x64 Actions VM, root, Python 3.11+ without -O')
    os.umask(0o022)  # Normal release file modes inside the private temporary root.
    try:
        with tempfile.TemporaryDirectory(prefix='helene-smoke-', dir='/tmp') as tmp:
            smoke(Path(tmp), args.archive, args.sha256)
    except Exception as exc:
        # Never echo command output, API responses, logs, file contents or keys.
        line, trace = exc.__traceback__, []
        while line and line.tb_frame.f_code.co_filename == __file__:
            trace.append(str(line.tb_lineno))
            line = line.tb_next
        status = getattr(exc, 'returncode', None)
        print(f'FAIL: {type(exc).__name__} ({status}) at server_smoke.py:{"/".join(trace)}', flush=True)
        return 1
    print('PASS: offline SQL transfer, stopped startup, repeat installation, synthetic Docker update')
    return 0


if __name__ == '__main__':
    sys.exit(main())
