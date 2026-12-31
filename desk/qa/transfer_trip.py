"""Offline Windows → Linux → server upgrade/rollback → Windows Life acceptance trip.

From a trusted checkout, using the Windows runtime with Paramiko and psutil:
    python -I -B -X utf8 desk/qa/transfer_trip.py [--wal] [--distro Ubuntu]
Or append --linux-command followed by an already provisioned private stdio
launcher (use absolute paths, no TTY) ending in
    python3 -I -B -X utf8 /path/to/transfer_trip.py --peer.
Copy just this file to the isolated Linux machine. Use Python >=3.11, GNU
coreutils, find, cmp, awk, sed, grep, gzip, tar, flock, sh and executable temporary storage
with >1 GiB free. No daemon or credentials. The peer runs TRUSTED test inputs
(including the transferred installer and Python sources); never expose it as a
service or accept input from another user. All data is temporary and synthetic.

Not a binary release, Docker build, GUI or online check. The program and test
releases use the checkout's Python sources, with distinct synthetic passports.
Docker/Compose, release downloads, SSH/SFTP and the Telegram/HTTPS edge are
substituted; install, import, update, snapshot, download/retry, local activation
and SQL writes use product code on real filesystems. No model or sound.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest import mock
import zipfile

HERE = Path(__file__).resolve()
PY = [sys.executable, '-I', '-B', '-X', 'utf8']
OLD, NEW, BAD = '9.0.0', '9.0.1', '9.0.2'
REMOTE = '/srv/trip'
RAW = {'host': 'fixture.invalid', 'deployment': {'directory': REMOTE}}
DB = 'memory/.state/forks2.sqlite3'
LINES = ['before SQL', 'desktop SQL', 'Linux after upgrade', 'before rollback', 'Linux after rollback', 'home again']


def load(path):
    return json.loads(path.read_bytes())


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value if isinstance(value, bytes) else (json.dumps(value, indent=2) + '\n').encode())


def setup(home, data):
    for key in list(os.environ):
        if key.startswith(('HELENE_', 'PRAXIS_', 'XDG_')):
            del os.environ[key]
    os.environ.update(PRAXIS_BASE=str(data), HOME=str(home), USERPROFILE=str(home),
                      APPDATA=str(home), LOCALAPPDATA=str(home), XDG_DATA_HOME=str(home / 'xdg'),
                      PYTHON_DOTENV_DISABLED='1', PRAXIS_ACTIVITY_RAM='0', GIT_CONFIG_NOSYSTEM='1',
                      GIT_CONFIG_GLOBAL=os.devnull, TMPDIR=str(home), TEMP=str(home), TMP=str(home))
    tempfile.tempdir = str(home)
    os.chdir(home)


def offline(event, args):
    if event == 'socket.connect':
        raise AssertionError('Network is not part of this test')
    if event == 'subprocess.Popen':
        name = args[0] or shlex.split(args[1], posix=False)[0].strip('"')
        if Path(name).stem.lower() in ('git', 'curl', 'wget'):
            raise AssertionError('Unexpected external command: ' + str(name))


def app(program):
    sys.path[:0] = [str(program / n) for n in ('app', 'app/localharness', 'tree', 'server')]


def edition(program, version):
    save(program / 'helene-build.json', {'product': 'Hélène', 'version': version, 'desk': {'flavor': 'windows'}})
    save(program / 'app/desk.json', {'version': version})
    save(program / 'tree/trip-version.txt', version.encode())


def check_life(program, data, epoch, count, *, append=False, crash=False, wal=False):
    import forks_service as fs
    import memory_life as life
    from localharness import life_storage
    assert life.MEM_DIR.resolve() == data / 'memory'
    assert life_storage.check_portable(data, program / 'tree') == 'active'
    assert (data / 'memory/.state/forks.epoch').read_text('ascii').strip() == epoch
    assert (data / 'memory/.state/epoch' / ('sql-' + epoch)).is_dir()
    fs.bind_account(life_storage.account_id(load(program / 'helene.json')))
    # The normal fast reader must admit the moved profile before any offline
    # verification opens the store or has a chance to reconcile it.
    with fs.runner() as store:
        assert store.check()['incarnation'] == epoch
        integrity = [r[0] for r in store.db.execute('pragma integrity_check')]
        assert integrity == ['ok'], integrity
        assert [r['line'] for r in life.hot_records('321')] == LINES[:count]
        if wal:
            assert store.db.execute('pragma journal_mode=wal').fetchone()[0] == 'wal'
        if append:
            life.record_message('321', LINES[count])
            assert [r['line'] for r in life.hot_records('321')] == LINES[:count + 1]
        if crash:
            os._exit(0)  # Deliberately leave committed pages for the cold snapshot.
    fs.maintain('verify')


def writer(install, epoch, count, wal):
    data = install / 'data'
    setup(install.parent, data)
    app(install)
    os.environ.update(HELENE_SUPERVISOR='serverboot', HELENE_TREE=str(data))
    import owner_stop
    assert owner_stop.stopped() and load(owner_stop.seed_file())['via'] == 'transfer'
    # Offline fixture writes; never resume the agent or start the model.
    check_life(install, data, epoch, count, append=True, crash=count == 4, wal=wal)


# Linux. The CLI visible to install.sh and to the return helpers is our own
# temporary executable. No system docker is on PATH. The updater uses its normal
# subprocess adapter too, including the actual health-check/rollback decision.
def image_id(version):
    return 'sha256:' + hashlib.sha256(version.encode()).hexdigest()


def inspect_row(install, name):
    updater = name.endswith('-updater')
    directory = install / ('server/updater' if updater else 'server')
    mounts = {str(install): str(install)} if updater else {
        '/opt/helene/' + n: str(install / n) for n in ('data', 'helene.json', 'tree', 'app')}
    labels = {'com.docker.compose.project': name, 'com.docker.compose.service': 'helene',
              'com.docker.compose.project.working_dir': str(directory),
              'com.docker.compose.project.config_files': str(directory / 'docker-compose.yml')}
    running = (install.parent / name).read_text() == 'up'
    failing = running and not updater and load(install / 'app/desk.json')['version'] == BAD
    image = image_id('updater') if updater else load(install.parent / 'running-image')
    return {'Id': ('a' if updater else 'b') * 64, 'Name': '/' + name, 'Image': image,
            'RestartCount': 3 if failing else 0,
            'Config': {'Labels': labels, 'Image': 'helene-helene'},
            'Mounts': [{'Source': v, 'Destination': k} for k, v in mounts.items()],
            'State': {'Running': running, 'Status': 'running' if running else 'exited', 'Restarting': failing,
                      'StartedAt': '2026-01-01T00:00:00Z'}}


def api(install):
    stopped = (install / 'data/.owner-stop/stop.json').is_file()
    return {'state': {'agent': load(install / 'helene.json')['agent'], 'desk': load(install / 'app/desk.json'),
                      'runner': {'alive': False}}, 'panic': {'stopped': stopped},
            'supervisor': {'kind': 'serverboot', 'alive': True, 'beat_epoch': time.time(),
                           'started_utc': '2026-01-01T00:00:00Z',
                           'children': [{'id': 'channel', 'alive': True}, {'id': 'runner', 'alive': False}]}}


class Releases:
    def __init__(self, root, arch):
        self.root, self.arch = root, arch

    def json(self, url):
        version = url.split('/tags/v')[1]
        path = self.root / (version + '.zip')
        return {'tag_name': 'v' + version, 'assets': [{
            'name': f'Helene-{version}-server-linux-{self.arch}.zip', 'browser_download_url': version,
            'size': path.stat().st_size, 'digest': 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()}]}

    def download(self, version, dest, limit):
        shutil.copyfile(self.root / (version + '.zip'), dest)
        return hashlib.sha256(dest.read_bytes()).hexdigest()


def updater_cli(install, args):
    sys.path.insert(0, str(install / 'server/updater'))
    import updater as up
    root = install.parent
    instance = up.Updater(up.Config.from_env(), net=Releases(root, up.server_arch()))
    if args[0] == 'status':
        assert instance.check_self()['ok'], instance.health
        instance.beat()
    elif args[0] == 'watch':
        # The real daemon sees this plan only after install.sh drops its lock.
        def unexpected_wait(seconds):
            raise AssertionError('unexpected health-check wait')
        instance.sleep = unexpected_wait
        instance.tick()
        assert instance.state['id'] == args[1] and instance.state['state'] in up.FINAL, instance.state.get('note')
    return up.cli(args)


def docker(root, args):
    install = root / 'trip'
    if args[0] in ('info', 'ps') or args[:2] == ['compose', 'version']:
        return 0
    if args[:2] == ['container', 'ls']:
        key = args[args.index('--filter') + 1]
        if key.startswith('name=^/'):
            name = key[7:-1]
            if (root / name).exists():
                print(inspect_row(install, name)['Id'][:12])
        else:
            name = key.split('=')[-1]
            if (root / name).exists():
                print(name)
    elif args[0] == 'inspect':
        name = {'a' * 64: 'helene-updater', 'b' * 64: 'helene'}.get(args[-1], args[-1])
        if not (root / name).exists():
            return 1
        row = inspect_row(install, name)
        if '{{.State.Running}}' in args:
            for name in args[3:]:
                print(str(inspect_row(install, name)['State']['Running']).lower())
        elif '-f' in args:
            fmt = args[args.index('-f') + 1]
            print(row['State']['Status'] if 'Status' in fmt else row['Config']['Labels'][fmt.split('"')[1]])
        else:
            print(json.dumps([row]))
    elif args[0] == 'stop':
        name = {'a' * 64: 'helene-updater', 'b' * 64: 'helene'}[args[-1]]
        assert (install / '.window-transfer-stopped').exists()
        save(root / name, b'down')
    elif args[0] == 'compose':
        if 'config' in args and '--format' in args:
            volumes = [{'type': 'bind', 'source': str(install / n), 'target': '/opt/helene/' + n}
                       for n in ('data', 'helene.json', 'tree', 'app')]
            print(json.dumps({'services': {'helene': {'volumes': volumes}}}))
        elif 'config' in args:
            print('helene')
        elif 'stop' in args:
            save(root / 'helene', b'down')
        elif 'up' in args:
            if 'updater/' in args[args.index('-f') + 1]:
                save(root / 'helene-updater', b'up')
            else:
                assert load(install / 'data/.owner-stop/stop.json')['via'] == 'transfer'
                assert not (install / '.window-transfer-stopped').exists()
                save(root / 'running-image', image_id(OLD) if '--build' in args else load(root / 'tag'))
                save(root / 'helene', b'up')
                save(install / 'data/.serverboot/desk-token', b'fixture')
        else:
            assert 'build' in args
            manifest = Path(args[args.index('-f') + 1]).resolve().parents[1] / 'helene-build.json'
            save(root / 'tag', image_id(load(manifest)['version']))
    elif args[0] == 'run' and 'server/life_admission.py' in args:
        assert args[args.index('--network') + 1] == 'none'
        built = image_id(load(root / 'release/helene-build.json')['version'])
        assert args[-6:] == [built, 'python', '-I', '-B', 'server/life_admission.py', '/candidate']
        assert {args[i+1] for i, arg in enumerate(args) if arg == '-v'} == {
            f'{install}/data:/opt/helene/data', f'{install}/helene.json:/opt/helene/helene.json:ro',
            f'{install}/app:/candidate/app:ro', f'{install}/tree:/candidate/tree:ro'}
        import importlib.util
        spec = importlib.util.spec_from_file_location('life_admission', root / 'release/server/updater/life_admission.py')
        admission = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admission)
        # Represent the separate, unmodified image root. Data corresponds to
        # the rw bind mount, and candidate is the *actually switched* code.
        image = root / 'image'
        if not image.exists():
            image.mkdir()
            shutil.copytree(root / 'release/app', image / 'app', copy_function=os.link)
            (image / 'tree').mkdir()
            (image / 'data').mkdir()
            (image / 'data/memory').symlink_to(install / 'data/memory', target_is_directory=True)
        ready = admission.check(image, install, install / 'helene.json')
        assert ready == 'ready'
        with (root / 'admissions').open('a') as log:
            print(load(install / 'app/desk.json')['version'], file=log)
        print(ready)
    elif args[0] == 'run':
        assert '--rm' in args and args[args.index('--name') + 1] == 'helene-transfer'
        mounts = {s.split(':')[1]: Path(s.split(':')[0]) for i, s in enumerate(args) if args[i - 1] == '-v'}
        assert mounts['/opt/helene'] == install
        if 'server/import_agent.py' in args:
            assert args[args.index('--network') + 1] == 'none'
            assert args[args.index('-w') + 1] == '/bootstrap'
            sha = next(a.split('=', 1)[1] for a in args if a.startswith('HELENE_ARCHIVE_SHA='))
            result = subprocess.check_output(PY + [str(mounts['/bootstrap'] / 'server/import_agent.py'),
                '--root', str(install), '--archive', str(mounts['/carry.zip'])], env=dict(os.environ, HELENE_ARCHIVE_SHA=sha))
            receipt = json.loads(result)
            if not (root / 'first-import').exists():
                assert receipt['imported'] and receipt['stopped']
                save(root / 'first-import', b'once')
                save(install / 'data/workspace/retry.txt', b'no second import')
                return 88  # lose the acknowledgement after the durable import
            assert receipt['recovered'] and not receipt['imported']
            assert (install / 'data/workspace/retry.txt').is_file()
            save(root / 'recovered', b'yes')
        else:
            assert 'app/localharness/server_prepare.py' in args and '--connect' in args
            app(install)
            os.environ.update(HELENE_SUPERVISOR='serverboot', HELENE_COMPONENT_PROGRAM=str(install))
            sys.argv = ['server_prepare.py', '--config', str(install / 'helene.json'), '--connect']
            runpy.run_path(str(install / 'app/localharness/server_prepare.py'), run_name='__main__')
    elif args[:2] == ['exec', 'helene-updater']:
        assert Path(args[3]) == install / 'server/updater/updater.py'
        return updater_cli(install, args[4:])
    elif args[:2] == ['exec', 'helene']:
        response = api(install)
        version = response['state']['desk']['version']
        if version == BAD:
            # Write *after* full backup, before rejecting the new build. Failure
            # must roll the code back, not replace these records with the backup.
            subprocess.run(PY + [str(HERE), '--writer', str(install), (root / 'epoch').read_text(), '3'], check=True)
            return 1  # unhealthy new image
        print(json.dumps({'owner_stopped': response['panic']['stopped'], 'now': time.time(),
                          'health': {'code': 200}, 'state': {'body': response['state']},
                          'supervisor': response['supervisor']}))
    elif args[:2] == ['image', 'inspect']:
        print(load(root / 'tag'))
    elif args[0] == 'tag':
        if args[1].startswith('sha256:'):
            save(root / 'rollback-tag', args[1])
        else:
            save(root / 'tag', load(root / 'rollback-tag'))
    else:
        assert args[0] == 'rmi', args[:4]
    return 0


def upgrade(root, epoch, wal):
    install = root / 'trip'
    claim = load(install / '.window-transfer.json')
    assert (root / 'recovered').is_file()
    assert (install / '.transfer-import.sha256').read_text().strip() == claim['archive_sha']
    assert load(install / 'helene.json')['phone']['mode'] == 'automatic'
    save(root / 'epoch', epoch.encode())
    release = root / 'release'
    shutil.copytree(root / ('trip.transfer-' + claim['id']) / 'program', release)
    save(install / 'tree/owner-note.txt', b'preserve my changes')
    for version in (OLD, NEW, BAD):
        edition(release, version)
        with zipfile.ZipFile(root / (version + '.zip'), 'w', compression=zipfile.ZIP_DEFLATED) as z:
            for path in release.rglob('*'):
                if path.is_file():
                    z.write(path, 'Helene/' + path.relative_to(release).as_posix())
        if version == OLD:
            continue
        result = subprocess.run(['sh', 'server/install.sh'], cwd=release, timeout=180, capture_output=True,
                                env=dict(os.environ, HELENE_DIR=str(install)), text=True)
        assert (install / '.updater/state.json').is_file(), result
        state = load(install / '.updater/state.json')
        assert state['state'] == ('done' if version == NEW else 'rolled_back'), (result, state.get('note'))
        assert state['to_version'] == version and result.returncode == int(version == BAD)
        assert (Path(state['data_backup']) / DB).is_file() and not state.get('data_restored')
        good = state['checks'] if version == NEW else state['rollback_checks']
        assert good and all(c['ok'] for c in good) and 'runner' in {c['name'] for c in good}
        if version == BAD:
            assert state['rollback']['ok'] and any(not c['ok'] for c in state['checks'])
        assert load(install / 'helene-build.json')['version'] == NEW
        assert (install / 'tree/trip-version.txt').read_text() == NEW
        assert (install / 'tree/owner-note.txt').read_bytes() == b'preserve my changes'
        assert load(install / '.window-transfer.json') == claim
        assert (install / '.transfer-import.sha256').read_text().strip() == claim['archive_sha']
        subprocess.run(PY + [str(HERE), '--writer', str(install), epoch, '2' if version == NEW else '4']
                       + (['--wal'] if wal and version == BAD else []), check=True)
    assert (root / 'admissions').read_text().splitlines() == [NEW, BAD, NEW]
    wal_path = install / 'data' / (DB + '-wal')
    size = wal_path.stat().st_size if wal_path.exists() else 0
    assert not wal or size > 0
    return {'version': NEW, 'rollback': state['state'], 'wal_bytes': size, 'sqlite': sqlite3.sqlite_version}


def shell(root, command, stdin):
    # Translate the synthetic deployment namespace only at the SSH boundary.
    # No probing the machine's actual ports, Docker or administrator status.
    if command == 'cat /etc/os-release':
        return 0, 'ID=debian\n', ''
    if command == 'id -u':
        return 0, '0\n', ''
    if command.startswith('if command -v ss '):
        return 0, '', ''
    result = subprocess.run(['sh', '-ec', command.replace('/srv', str(root))], timeout=120,
                            input=(stdin or '').replace('/srv', str(root)), capture_output=True, text=True)
    if result.returncode and 'server/install.sh' in command:
        assert (root / 'first-import').exists() and not (root / 'recovered').exists(), result
    return result.returncode, result.stdout.replace(str(root), '/srv'), result.stderr


def peer_op(root, op, *args):
    if op == 'script':
        return hashlib.sha256(HERE.read_bytes()).hexdigest()
    if op == 'shell':
        return shell(root, *args)
    if op == 'upgrade':
        return upgrade(root, *args)
    if op == 'api':
        assert not (root / 'trip/.window-transfer-stopped').exists()
        assert all((root / n).read_text() == 'up' for n in ('helene', 'helene-updater'))
        return api(root / 'trip')
    if op == 'fenced':
        assert all((root / n).read_text() == 'down' for n in ('helene', 'helene-updater'))
        target = root / 'trip'
        assert load(target / '.window-transfer-stopped')['id'] == args[0]
        again = subprocess.run(['sh', 'server/install.sh'], cwd=root / 'release', timeout=30,
                               env=dict(os.environ, HELENE_DIR=str(target)), capture_output=True)
        assert again.returncode and 'перенос остановлен владельцем для возврата' in again.stderr.decode()
        assert all((root / n).read_text() == 'down' for n in ('helene', 'helene-updater'))
        return True
    assert op in ('put', 'get', 'size') and args[0].startswith(REMOTE + '.')
    path = (root / args[0].removeprefix('/srv/')).resolve()
    assert root in path.parents
    if op == 'put':
        path.write_bytes(base64.b64decode(args[1], validate=True))
    elif op == 'size':
        return path.stat().st_size
    else:
        return base64.b64encode(path.read_bytes()).decode()


def peer(root):
    assert sys.platform == 'linux' and not sys.flags.optimize
    if shlex.quote(str(root)) != str(root):
        raise ValueError('Use a plain absolute Linux TMPDIR without spaces or shell characters')
    os.umask(0o077)
    setup(root, root / 'trip/data')
    tools = root / 'bin'
    tools.mkdir()
    for name in ('sh awk cat chmod cmp cp dirname grep gzip head ls mkdir mktemp mv printenv realpath rm sed '
                 'sha256sum sleep sync tail tar touch uname flock basename find').split():
        (tools / name).symlink_to(shutil.which(name, path='/usr/bin:/bin'))
    (tools / 'python3').symlink_to(sys.executable)
    fake = tools / 'docker'
    save(fake, ('#!/bin/sh\nexec ' + shlex.join(PY + [str(HERE), '--docker', str(root)]) + ' "$@"\n').encode())
    fake.chmod(0o700)
    os.environ.update(PATH=str(tools), PYTHONDONTWRITEBYTECODE='1', LC_ALL='C.UTF-8')
    for line in sys.stdin.buffer:
        with contextlib.redirect_stdout(sys.stderr):
            value = peer_op(root, *json.loads(line))
        print(json.dumps({'reply': value}), flush=True)


class Transport:
    """One trusted, private stdio session, including simulated network cuts."""
    def __init__(self, process, transfer):
        self.process, self.st = process, transfer
        self.installs, self.offsets, self.snapshots = 0, [], []

    def call(self, *args):
        self.process.stdin.write((json.dumps(args) + '\n').encode())
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError('Linux peer exited during ' + args[0])
        return json.loads(line)['reply']

    def execute(self, client, command, timeout=30, check=True, input_data=None):
        code, out, err = self.call('shell', command, input_data)
        if 'server/install.sh' in command:
            self.installs += 1
            if self.installs == 2 and code == 0:
                raise self.st.TransferError('test: lost install reply')
        if code and check:
            raise self.st.TransferError('test: server command failed: ' + err[-2000:])
        if input_data and json.loads(input_data).get('action') == 'snapshot':
            result = json.loads(out)
            if result.get('ok'):
                self.snapshots.append(result['reused'])
                assert len(result['stopped']) == 2
        return code, out, err

    def close(self):
        pass

    def open_sftp(self):
        return contextlib.nullcontext(self)

    def put(self, source, path):
        self.call('put', path, base64.b64encode(Path(source).read_bytes()).decode())

    def stat(self, path):
        return os.stat_result((0,) * 6 + (self.call('size', path), 0, 0, 0))

    def open(self, path, mode):
        assert mode == 'rb'
        offsets = self.offsets

        class Partial(io.BytesIO):
            def prefetch(self, size, max_concurrent_requests):
                offsets.append(self.tell())

            def read(self, size):
                if len(offsets) == 1:
                    return b'' if self.tell() else super().read(4096)
                return super().read(size)

        return Partial(base64.b64decode(self.call('get', path), validate=True))


def compose(source, program):
    sys.path.insert(0, str(source / 'desk/installer'))
    from portable_sources import compose_core, application_sources
    for prefix, entries in ((program / 'tree', compose_core(source)[0]), (program, application_sources(source)[0])):
        for path, entry in entries.items():
            if ((path.endswith('.py') and not Path(path).name.startswith('test_')) or
                    path.startswith(('app/lang/', 'server/', 'frame_text/')) or path == 'app/localharness/relay-release.json'):
                save(prefix / path, entry.data)
    save(program / 'requirements.txt', b'')
    edition(program, OLD)


def returned_tree(program, cfg):
    data = Path(cfg['tree']).resolve(strict=True)
    assert data.is_relative_to(program.parent / 'profiles') and not data.is_relative_to(program)
    assert data != program.parent / 'profiles/agent'
    for key, rel in [('code', 'tree'), ('app', 'app/deskapp.py'), ('runner', 'app/localharness/runner.py')]:
        assert (program / cfg[key]).resolve(strict=True) == program / rel
    return data


def desktop(root, launch, wal):
    program, data = root / 'program', root / 'profiles/agent'
    data.mkdir(parents=True)
    setup(root, data)
    compose(HERE.parents[2], program)
    app(program)
    from localharness import portable_profile, server_transfer as st, server_return as back
    import forks_service as fs
    import memory_life as life
    config = program / 'helene.json'
    birth = program / 'kit-birth.json'
    cfg = {'agent': {'name': 'Atlas'}, 'telegram': {'bot_token': '555:fixture', 'owner_id': 321},
           'voice': {'enabled': False, 'speak': False}, 'mode': 'local', 'app': 'app/deskapp.py', 'code': 'tree',
           'tree': str(data), 'runner': 'app/localharness/runner.py', 'port': 8094}
    save(config, cfg)
    save(birth, {'schema': 1, 'state': 'complete', 'tree': str(data)})
    identity = portable_profile.bind_program(program)['profiles']['helene.json']['id']
    life.record_message('321', LINES[0])
    fs.maintain('enable')
    epoch = (data / 'memory/.state/forks.epoch').read_text('ascii').strip()
    check_life(program, data, epoch, 1, append=True)
    cc = st.carry._codecarry()
    cc.write_pristine(program, OLD, cc.pristine_path(program, OLD))
    stop = root / 'owner-stop.json'
    save(stop, {'via': 'fixture'})
    with subprocess.Popen(launch, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc, contextlib.ExitStack() as stack:
        def patch(obj, key, value):
            stack.enter_context(mock.patch.object(obj, key, value))

        peer = Transport(proc, st)
        assert peer.call('script') == hashlib.sha256(HERE.read_bytes()).hexdigest(), 'Peer script differs'
        patch(st, 'connect', lambda raw: peer)
        patch(st, 'execute', peer.execute)
        key = mock.Mock()
        key.asbytes.return_value = b'synthetic transport'
        ssh = mock.Mock()
        ssh.get_remote_server_key.return_value = key
        patch(st.paramiko, 'Transport', lambda dest: ssh)
        patch(st.owner_stop, 'seed_file', lambda: stop)
        patch(st.owner_stop, 'client_file', lambda: root / 'client-stop.json')
        patch(st.remote_locator, 'locate', lambda cfg: 'https://fixture.invalid')
        patch(st.remote_locator, 'read', lambda req: peer.call('api')[req.full_url.split('/')[-1]])
        raw = dict(RAW, fingerprint=st.fingerprint(key), confirmed_host=True)
        for expected in ('server command failed', 'lost install reply'):
            try:
                st.run(raw, config, program)
            except st.TransferError as exc:
                assert expected in str(exc), exc
            else:
                raise AssertionError('missing simulated install interruption')
            row = st.saved_transfer(config)
            assert row['phase'] == 'installing' and st.owner_stop.stopped()
        result = st.run(raw, config, program)
        assert result['ok'] and result['stopped'] and st.saved_transfer(config)['phase'] == 'ready'
        with zipfile.ZipFile(result['archive']) as z:
            assert json.loads(z.read(st.carry.PASSPORT))['schema'] == st.carry.LIFE_SCHEMA
        assert peer.installs == 2 and st.saved_transfer(config)['id'] == row['id']
        save(config, dict(cfg, mode='remote', **{k: result[k] for k in ('base', 'key', 'server_locator')}))
        print('Install recovered; lost SSH reply reconnected without a third install; Stop preserved.', flush=True)
        print('Linux:', peer.call('upgrade', epoch, wal), flush=True)
        scope = back.scope(raw, config, program)
        assert scope['version'] == NEW and not scope['compatible']
        try:
            back.run(raw, config, program)
        except back.ReturnError as exc:
            assert exc.code == 'version_refused' and st.saved_transfer(config)['return']['fence_attempted'] is False
            assert back.status(config)['phase'] == 'started' and peer.call('api')['panic']['stopped']
        else:
            raise AssertionError('older desktop stopped the newer server')
        edition(program, NEW)
        try:
            back.run(raw, config, program)
        except back.ReturnError:
            assert back.status(config)['phase'] == 'snapshot' and peer.offsets == [0]
        else:
            raise AssertionError('missing simulated interrupted download')
        assert peer.call('fenced', row['id'])
        edition(program, OLD)  # Simulate a desktop rollback between retry attempts.
        try:
            back.run(raw, config, program)
        except back.ReturnError:
            assert back.status(config)['phase'] == 'staged' and load(config)['mode'] == 'remote'
        else:
            raise AssertionError('older desktop admitted a newer server')
        assert peer.offsets == [0, 4096] and peer.snapshots == [False, True]
        # Simulate the desktop catching up. Do not fetch a second snapshot.
        edition(program, NEW)
        patch(st, 'connect', mock.Mock(side_effect=AssertionError('unexpected reconnect')))
        result = back.run(raw, config, program)
        assert result['phase'] == 'done' and result['code']['base'] == 'pristine'
        assert (program / 'tree/owner-note.txt').read_bytes() == b'preserve my changes'
        returned = load(config)
        assert returned['mode'] == 'local' and not any(k in returned for k in ('key', 'base', 'server_locator'))
        assert str(returned_tree(program, returned)) == load(birth)['tree'] == result['data']
        assert st.saved_transfer(config)['phase'] == 'server-stopped' and st.owner_stop.stopped()
        assert load(stop) == {'via': 'fixture'}
        assert st.status(config)['next_deployment']['directory'] != REMOTE
        assert load(data / 'memory/.state/server-transfer.json')['phase'] == 'returned-retired'
        assert portable_profile.bind_program(program)['profiles']['helene.json'] == {'id': identity, 'path': result['data']}
        assert (Path(result['data']) / 'workspace/retry.txt').read_bytes() == b'no second import'
        with zipfile.ZipFile(st.saved_transfer(config)['returned']['archive']) as z:
            assert 'roots/data/' + DB + '-shm' not in z.namelist()
            if wal:
                assert z.getinfo('roots/data/' + DB + '-wal').file_size > 0
        proc.stdin.close()
        assert proc.wait(timeout=45) == 0
    subprocess.run(PY + [str(HERE), '--returned', str(program), epoch], check=True)
    print('PASS: return resumed at 4096, old copy retired, same profile and active epoch, six ordered records.')


def main():
    if not __debug__:
        raise RuntimeError('Run without -O; acceptance uses assertions')
    sys.addaudithook(offline)
    if sys.argv[1:2] == ['--docker']:
        return docker(Path(sys.argv[2]), sys.argv[3:])
    if sys.argv[1:2] == ['--writer']:
        return writer(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), '--wal' in sys.argv)
    if sys.argv[1:2] == ['--returned']:
        program = Path(sys.argv[2])
        data = returned_tree(program, load(program / 'helene.json'))
        setup(program.parent, data)
        app(program)
        check_life(program, data, sys.argv[3], 5, append=True)
        check_life(program, data, sys.argv[3], 6)
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--peer', action='store_true')
    parser.add_argument('--wal', action='store_true', help='leave a nonempty committed WAL at Linux exit')
    parser.add_argument('--distro', default='Ubuntu')
    parser.add_argument('--linux-command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory(prefix='trip-', dir=None if args.peer else HERE.parents[2]) as td:
        try:
            if args.peer:
                return peer(Path(td).resolve())
            if not args.linux_command:
                if sys.platform == 'win32':
                    path = '/mnt/' + HERE.drive[0].lower() + HERE.as_posix()[2:]
                    args.linux_command = ['wsl.exe', '-d', args.distro, '--exec', 'python3', '-I', '-B',
                                          '-X', 'utf8', path, '--peer']
                else:
                    args.linux_command = PY + [str(HERE), '--peer']
            desktop(Path(td).resolve(), args.linux_command, args.wal)
        finally:
            os.chdir(cwd)


if __name__ == '__main__':
    sys.exit(main())
