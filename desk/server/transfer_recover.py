"""Root-side, namespace-bound transfer retirement. No data is removed.

Executed over the newly pinned SSH session, with no credentials in argv. The
same flock as install.sh and the updater fences a move after a network loss.
The durable stop fence prevents a delayed retry from starting after recovery.
Also used standalone via python3 -c: only standard library imports here.
"""
from contextlib import contextmanager
from pathlib import Path
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile


def command(args):
    return subprocess.check_output(['docker', *args], text=True, timeout=90)


def canonical(row):
    root = Path(row['deployment']['directory'])
    if root.resolve() != root or root.is_symlink():
        raise ValueError('noncanonical target')
    return root


def _matches(row, path):
    if path.is_symlink():
        raise ValueError('linked transfer receipt')
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return False
    return isinstance(value, dict) and value.get('id') == row['id'] and value.get('archive_sha') == row['archive_sha']


def claimed(row, root):
    return _matches(row, root / '.window-transfer.json')


def fenced(row, root):
    return _matches(row, root / '.window-transfer-stopped')


def _present(name):
    return command(['container', 'ls', '-a', '--filter', 'name=^/' + name.replace('.', r'\.') + '$',
                    '--format', '{{.ID}}']).strip()


class UnsupportedMounts(ValueError):
    def __init__(self):
        super().__init__('Пути данных или кода в контейнере отличаются от установки на сервере. '
                         'Сверь монтирования data/, helene.json, app/ и tree/ перед возвратом.')


def _return_mounts(info, root):
    # A claim and a matching data bind establish ownership, not that the host
    # sees all the files. A nested bind can hide live memory behind a stale copy.
    base = '/opt/helene'
    expected = {base + '/' + name: str(root / name) for name in ('data', 'helene.json', 'app', 'tree')}
    actual = {}
    mounts = list(info.get('Mounts') or [])
    mounts.extend({'Destination': path} for path in (info.get('HostConfig') or {}).get('Tmpfs') or {})
    for mount in mounts:
        target = mount.get('Destination')
        if not isinstance(target, str) or not target.startswith('/'):
            raise UnsupportedMounts()
        target = os.path.normpath('/' + target.lstrip('/'))
        if not any(target == path or target.startswith(path + '/') or path.startswith(target.rstrip('/') + '/')
                   for path in expected):
            continue
        if target in actual or mount.get('Type', 'bind') != 'bind':
            raise UnsupportedMounts()
        actual[target] = mount.get('Source')
    # Older kits mounted the entire installation. Only explicit, matching
    # sub-binds are harmless in that layout; no arbitrary descendants.
    if base in actual:
        if actual.pop(base) != str(root):
            raise UnsupportedMounts()
        expected = {path: source for path, source in expected.items() if path in actual}
    if actual != expected:
        raise UnsupportedMounts()


def owned(row, root, *, returning=True):
    """Immutable IDs of this deployment's containers, after label/mount checks."""
    target = row['deployment']
    result = []
    for suffix in ('-updater', ''):
        name = target['container'] + suffix
        present = _present(name)
        if not present:
            continue
        info = json.loads(command(['inspect', name]))[0]
        identity = info.get('Id', '')
        if (not re.fullmatch('[a-f0-9]{64}', identity) or not identity.startswith(present)
                or info.get('Name', '/' + name) != '/' + name):
            raise ValueError('container changed during inspection')
        labels = info.get('Config', {}).get('Labels') or {}
        if labels.get('com.docker.compose.project') != target['project'] + suffix:
            raise ValueError('foreign compose project')
        if returning and not suffix:
            _return_mounts(info, root)
        else:
            # Stop-only recovery still works for owned custom layouts.
            mounts = {str(root): str(root)} if suffix else {
                str(root / 'data'): '/opt/helene/data', str(root): '/opt/helene'}
            if not any(m.get('Source') in mounts and m.get('Destination', mounts[m['Source']]) == mounts[m['Source']]
                       for m in info.get('Mounts', [])):
                raise ValueError('foreign data mount')
        result.append(identity)
    return result


def stopped(identities):
    for identity in identities:
        info = json.loads(command(['inspect', identity]))[0]
        state = info['State']
        if info.get('Id') != identity or state['Running'] is not False or state.get('Restarting'):
            return False
    return True


def require_import(row, root):
    """A claim reserves the name *before* import. It is not a data commit."""
    marker = root / '.transfer-import.sha256'
    if marker.is_symlink():
        raise ValueError('linked import receipt')
    try:
        digest = marker.read_text(encoding='ascii').strip()
    except FileNotFoundError:
        # A legacy, already connected transfer can predate the import journal.
        # Never apply this exception to a pending/failed installation.
        legacy = re.fullmatch(r'(\d+)\.(\d+)\.\d+', str(row.get('version') or ''))
        if (legacy and tuple(map(int, legacy.groups())) < (3, 9)
                and row.get('phase') in ('ready', 'connecting') and not (root / '.transfer-import').exists()):
            return
        raise ValueError('Импорт на сервере не завершён. Продолжи перенос или останови серверную копию для возврата к местным данным.') from None
    if digest != row['archive_sha']:
        raise ValueError('import belongs to another archive')


def version(root):
    try:
        value = str(json.loads((root / 'helene-build.json').read_text(encoding='utf-8-sig')).get('version') or '')
        return value if re.fullmatch(r'\d+\.\d+\.\d+', value) else ''
    except (OSError, ValueError):
        return ''


@contextmanager
def exclusive(row, root):
    fd = os.open(root / '.install.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not claimed(row, root):
            if row['phase'] == 'archive' and not (root / 'helene.json').exists():
                yield False  # No install command precedes the durable installing phase.
                return
            raise ValueError('installation ownership mismatch')
        # A dead installer may have left an import container running; an
        # interrupted updater may still have its data/code between two renames.
        try:
            state = json.loads((root / '.updater/state.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            state = {}
        if state.get('state') in ('checking', 'confirmed', 'running', 'trial'):
            raise ValueError('Дождись завершения обновления на сервере и повтори возврат.')
        if _present(row['deployment']['container'] + '-transfer'):
            raise ValueError('Дождись завершения переноса на сервере и повтори возврат.')
        yield True
    finally:
        os.close(fd)


def _publish_fence(row, root):
    path = root / '.window-transfer-stopped'
    if not fenced(row, root):
        if path.exists():
            raise ValueError('stop fence belongs to another transfer')
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=root, delete=False) as out:
            json.dump({'id': row['id'], 'archive_sha': row['archive_sha']}, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, path)
    parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def recover(row, *, returning=False):
    root = canonical(row)
    if not root.exists():
        if row['phase'] != 'archive' or returning:
            raise ValueError('missing installation ownership')
        return {'ok': True, 'never_installed': True}
    # The local receipt precedes even sending the install command. A torn
    # legacy upload or a different reservation is not ours to lock or repair.
    if not returning and row['phase'] == 'archive' and not os.path.lexists(root / 'helene.json'):
        try:
            reserved = claimed(row, root)
        except (json.JSONDecodeError, UnicodeDecodeError):
            reserved = False
        if not reserved:
            return {'ok': True, 'never_installed': True}
    with exclusive(row, root) as installed:
        if not installed:
            if returning:
                raise ValueError('missing installation ownership')
            return {'ok': True, 'never_installed': True}
        if returning:
            require_import(row, root)  # Do not strand an incomplete import behind a fence.
            installed_version = version(root)
            desktop = row.get('local_version', '')
            if (not installed_version or not re.fullmatch(r'\d+\.\d+\.\d+', desktop)
                    or tuple(map(int, installed_version.split('.'))) > tuple(map(int, desktop.split('.')))):
                return {'ok': False, 'version_refused': True, 'message': 'Сверь версии и сначала обнови программу на компьютере. '
                                               'Версия на сервере: ' + (installed_version or 'не подтверждена') + '.'}
        owned_ids = owned(row, root, returning=returning)
        _publish_fence(row, root)
        for identity in owned_ids:
            command(['stop', '--time', '30', identity])
        if owned(row, root, returning=returning) != owned_ids or not stopped(owned_ids):
            raise ValueError('stop not confirmed')
        return {'ok': True, 'stopped': owned_ids, 'data_kept': True}


if __name__ == '__main__':
    try:
        result = recover(json.loads(sys.argv[1]), returning=sys.argv[2:] == ['--return'])
    except UnsupportedMounts as exc:
        result = {'ok': False, 'message': str(exc)}
    except Exception:
        result = {'ok': False, 'message': 'Установка, импорт или обновление ещё выполняется либо принадлежность/остановка не подтверждена. Местный Stop сохранён; повтори после завершения установки.'}
    print(json.dumps(result))
