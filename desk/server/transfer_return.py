"""Root-side fresh snapshot of a transferred agent for its return. Removes nothing.

Uploaded together with the carry modules and run by the host python3 (3.9+),
never by the installed programme, which may predate this protocol. Input is one
JSON object on stdin; output is one JSON object on stdout.

  scope    read-only: configured roots, external project candidates, version.
  snapshot after transfer_recover fenced and stopped THIS deployment: under the
           installer flock, confirm the fence and that every owned container is
           still stopped, then archive data/code/application, the pristine code
           bases and the projects the owner chose. Host-bound paths are explicit
           exclusions with reasons; an unchosen external link is excluded with
           the owner's decision as its reason. Nothing is skipped silently.

The archive lives in <installation>.return-<id>/, outside every archived root.
A repeated snapshot returns the existing receipt while the fence still holds.
"""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from localharness import carry_git, carry_payload, carry_scope  # noqa: E402
from localharness.private_files import write_private  # noqa: E402
import transfer_recover as ownership  # noqa: E402
from transfer_recover import version  # noqa: E402

FORMAT = 'helene.return.v1'

#: Paths of the server data folder that belong to that host, not to the agent.
HOST_DATA = (
    ('.serverboot', 'ключ окна и надзор принадлежат серверу'),
    ('.channel', 'канал окна этого сервера'),
    ('.owner-stop', 'остановка владельцем относится к серверной копии'),
    ('owner-stop.json', 'местный Stop остаётся на компьютере'),
    ('body', 'тело компьютера живёт на своей машине'),
    ('models', 'модели голоса — снаряжение машины, скачиваются заново'),
    ('.helene-component-pins.json', 'закрепления компонентов этой машины'),
    ('relay/logs', 'журналы серверного реле'),
    ('memory/.state/harness.lock', 'замок дерева серверного процесса'),
    ('memory/.state/forks.service.lock', 'замок процесса Life'),
    ('memory/.state/forks2.lease', 'замок процесса SQLite'),
    # A stopped server may still have committed pages in the WAL. Keep them
    # with the database; the target rebuilds the host-specific shared index.
    ('memory/.state/forks2.sqlite3-shm', 'временный индекс журнала SQLite этого сервера'),
    ('memory/.state/desk-token', 'ключ окна сервера'),
    ('memory/.secrets/helene-codex-voice-ipc', 'ключ местного голосового процесса'),
    ('memory/.control/desktop-session.json', 'сеанс окна принадлежит компьютеру'),
    ('memory/.control/desktop-session.lock', 'замок сеанса принадлежит компьютеру'),
    ('memory/.control/desktop-update-request.json', 'задание обновления принадлежит компьютеру'),
    ('memory/.state/body.json', 'привязка тела сервера'),
    ('memory/.state/phone-access', 'туннель и кнопка Mini App сервера'),
    ('memory/.state/server-transfer.json', 'квитанция переноса ведётся на компьютере'),
    ('memory/.state/server-transfer.lock', 'замок переноса'),
    ('memory/.state/server-transfer-history', 'история переносов ведётся на компьютере'),
    ('memory/.state/server-transfer-archives', 'архивы переносов ведутся на компьютере'),
)


def installation(row):
    root = ownership.canonical(row)
    if not (root / 'helene.json').is_file() or (root / 'helene.json').is_symlink():
        raise ValueError('installation is missing')
    if not ownership.claimed(row, root):
        raise ValueError('installation ownership mismatch')
    ownership.require_import(row, root)
    # Docker mounts *these* host paths. Do not copy a different profile if a
    # config points outside them, or resembles an absolute in-container path.
    config = root / 'helene.json'
    roots = carry_scope.configured_roots(config, carry_scope.read_config(config))
    if roots != {'data': root / 'data', 'code': root / 'tree', 'application': root / 'app'}:
        raise ValueError('Папки агента не совпадают с установкой на сервере.')
    if not (root / 'data/memory').is_dir():
        raise ValueError('На сервере нет памяти перенесённого агента.')
    return root


def scope(row):
    root = installation(row)
    ownership.owned(row, root, returning=True)
    if not version(root):
        raise ValueError('Версия серверной установки не подтверждена.')
    found = carry_scope.discover(root / 'helene.json')
    for item in found['roots']:
        # Counts and problems only: listing every file name is neither needed nor private.
        item['links'] = [{'path': link['path'], 'target': link['target'], 'error': link['error']}
                         for link in item['links']]
        item['empty_directories'] = len(item['empty_directories'])
    return {'ok': True, 'format': FORMAT, 'version': version(root), 'scope': found,
            'host_exclusions': [{'path': path, 'reason': reason} for path, reason in HOST_DATA]}


def kit_signature(path):
    """Same digest as server_transfer.kit_signature, recorded as program_sha."""
    rows = []
    with tarfile.open(path) as kit:
        for info in kit:
            if info.isfile():
                with kit.extractfile(info) as stream:
                    rows.append((info.name, info.mode, carry_payload.checks.file_sha256(stream)))
    return hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest()


def departure(root, row, stage):
    """The exact code that left the computer: the transfer kit, verified by its digest.

    It is the best merge base for the agent's server edits: reverts count, and
    the local edits made before the move are not mistaken for new ones.
    """
    kit = Path(str(root) + '.transfer-' + str(row.get('id') or '')) / 'program.tar.gz'
    expected = str(row.get('program_sha') or '')
    target = stage / 'departure'
    marker = target / '.kit-signature'
    if target.is_dir() and marker.is_file() and marker.read_text().strip() == expected:
        return target
    if not expected or not kit.is_file() or kit.is_symlink() or kit_signature(kit) != expected:
        return None
    temporary = stage / ('departure.part-' + os.urandom(4).hex())
    temporary.mkdir(mode=0o700)
    with tarfile.open(kit) as archive:
        for info in archive:
            parts = info.name.split('/')
            if not info.isfile() or parts[0] not in ('tree', 'app') or not carry_payload.checks.safe_name(info.name):
                continue
            path = temporary / info.name
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(info) as source, open(path, 'wb') as out:
                shutil.copyfileobj(source, out)
    write_private(temporary / '.kit-signature', expected.encode())
    if target.exists():
        shutil.rmtree(target)
    os.replace(temporary, target)
    return target


def _project_name(index):
    return 'project-' + str(index)


def _plan_roots(root, plan, found, row=None, stage=None):
    config = carry_scope.read_config(root / 'helene.json')
    standard = carry_scope.configured_roots(root / 'helene.json', config)
    roots = {'data': standard['data'], 'code': standard['code']}
    if standard['application'].is_dir():
        roots['app'] = standard['application']
    current = version(root)
    # Merge bases for code edits: the clean copy the server updater keeps.
    base = root / '.updater' / 'pristine' / current
    if current and base.is_dir() and not base.is_symlink():
        roots['base'] = base
    pristine = root / 'pristine'
    if pristine.is_dir() and not pristine.is_symlink():
        roots['pristine'] = pristine
    # Once the updater has replaced the release the old desktop kit is no
    # longer a merge base. A platform change is not a user edit.
    left = departure(root, row, stage) if row and row.get('version') == current and stage is not None else None
    if left is not None:
        roots['departure'] = left
    known = {os.path.normcase(str(Path(item['path']).resolve())): item for item in found['projects']}
    chosen = {}
    decisions = plan.get('projects') or []
    if not isinstance(decisions, list):
        raise ValueError('invalid project plan')
    for decision in decisions:
        if not isinstance(decision, dict) or not isinstance(decision.get('path'), str):
            raise ValueError('invalid project decision')
        key = os.path.normcase(str(Path(decision['path']).resolve()))
        if key not in known:
            raise ValueError('project is not part of the reviewed scope: ' + decision['path'])
        if decision.get('bring') is True:
            chosen[key] = Path(known[key]['path'])
    missing = [item['path'] for key, item in known.items() if not any(
        os.path.normcase(str(Path(d.get('path', '')).resolve())) == key for d in decisions if isinstance(d, dict))]
    if missing:
        raise ValueError('every external project needs the owner decision: ' + ', '.join(missing))
    for index, path in enumerate(sorted(chosen.values(), key=str), 1):
        roots[_project_name(index)] = path
    return config, roots, current


def _exclusions(roots):
    rows = [{'root': 'data', 'path': path, 'reason': reason} for path, reason in HOST_DATA]
    selected = {name: path.resolve() for name, path in roots.items()}

    def excluded(name, rel):
        return any(row['root'] == name and (rel == row['path'] or rel.startswith(row['path'] + '/')) for row in rows)

    def placement(target):
        # The deepest selected root wins, exactly as carry_payload resolves links.
        for name, path in sorted(selected.items(), key=lambda item: len(item[1].parts), reverse=True):
            if target.is_relative_to(path):
                return name, target.relative_to(path).as_posix()
        return None
    links = []
    for name, path in roots.items():
        links.extend((name, link) for link in carry_scope.inventory(path)['links'])
    for name, link in links:
        if name == 'data' and (link['path'] in ('memory', 'memory/.state', 'memory/.control')
                               or link['path'].startswith(('memory/.state/forks', 'memory/.state/epoch',
                                                          'memory/.control/profile-identity.json'))):
            raise ValueError('Ссылка вместо памяти Life или идентификатора агента. Проверь данные на сервере.')
        if excluded(name, link['path']):
            continue
        if not link['target']:
            rows.append({'root': name, 'path': link['path'], 'reason': 'ссылка на сервере никуда не ведёт'})
            continue
        target = Path(link['target'])
        where = placement(target)
        if where is None:
            rows.append({'root': name, 'path': link['path'],
                         'reason': 'ссылка ведёт за пределы выбранного: проект оставлен на сервере владельцем'
                         if target.is_dir() else 'ссылка на файл вне выбранных папок'})
        elif excluded(*where):
            rows.append({'root': name, 'path': link['path'], 'reason': 'ссылка ведёт в служебную папку сервера'})
    return rows


def _stage(root, plan):
    identity = str(plan.get('return_id') or '')
    if not re.fullmatch(r'[0-9a-f]{16}', identity):
        raise ValueError('invalid return id')
    stage = Path(str(root) + '.return-' + identity)
    if stage.is_symlink() or (stage.exists() and stage.resolve() != stage):
        raise ValueError('linked return folder refused')
    stage.mkdir(mode=0o700, exist_ok=True)
    os.chmod(stage, 0o700)
    return stage


@contextmanager
def _cold(root):
    """Also exclude offline maintenance. Never create an enrollment marker."""
    state = root / 'data/memory/.state'
    if state.resolve() != state:
        raise ValueError('linked Life state')
    with ExitStack() as stack:
        for name in ('forks.service', 'forks2.lease'):
            try:
                fd = os.open(state / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                continue
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def snapshot(row, plan):
    root = ownership.canonical(row)
    with ownership.exclusive(row, root) as installed:
        if not installed or installation(row) != root:
            raise ValueError('installation ownership mismatch')
        if not ownership.fenced(row, root):
            raise ValueError('the server copy is not fenced for return')
        identities = ownership.owned(row, root, returning=True)
        if not ownership.stopped(identities):
            raise ValueError('the server copy is running')
        with _cold(root):
            return _snapshot(root, row, plan, identities)


def _snapshot(root, row, plan, identities):
    stage = _stage(root, plan)
    receipt_path = stage / 'snapshot.json'
    archive = stage / 'payload.zip'
    current = version(root)
    if not current:
        raise ValueError('Версия серверной установки не подтверждена.')
    binding = {'format': FORMAT, 'transfer_id': row['id'], 'return_id': plan['return_id'],
               'archive_sha': row['archive_sha'], 'version': current, 'projects': plan.get('projects') or []}
    if receipt_path.exists() and not receipt_path.is_symlink():
        receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
        if (all(receipt.get(k) == v for k, v in binding.items()) and receipt.get('archive') == str(archive)
                and archive.is_file() and not archive.is_symlink() and archive.stat().st_size == receipt.get('bytes')):
            with archive.open('rb') as stream:
                if carry_payload.checks.file_sha256(stream) == receipt['sha256']:
                    return {**receipt, 'ok': True, 'reused': True}
    found = carry_scope.discover(root / 'helene.json')
    config, roots, current = _plan_roots(root, plan, found, row, stage)
    exclusions = _exclusions(roots)
    git = carry_git.plan(roots)
    metadata = {**binding, 'config': config, 'git': git['worktrees'],
                'roots': {name: str(path) for name, path in git['roots'].items()},
                'unavailable': found['unavailable']}
    result = carry_payload.create(archive, git['roots'], exclusions=exclusions, metadata=metadata)
    receipt = {**binding, **result, 'bytes': archive.stat().st_size, 'exclusions': exclusions, 'stopped': identities}
    write_private(receipt_path, (json.dumps(receipt, ensure_ascii=False) + '\n').encode())
    return {**receipt, 'ok': True, 'reused': False}


def main():
    request = json.loads(sys.stdin.read(1024 * 1024) or '{}')
    action = request.get('action')
    try:
        if sys.version_info < (3, 9):
            raise ValueError('python3 3.9+ is required on the server')
        if action == 'scope':
            result = scope(request['row'])
        elif action == 'snapshot':
            result = snapshot(request['row'], request.get('plan') or {})
        else:
            raise ValueError('unknown action')
    except Exception as error:  # the GUI shows the reason; nothing was changed by a failure
        result = {'ok': False, 'message': str(error) or type(error).__name__}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
