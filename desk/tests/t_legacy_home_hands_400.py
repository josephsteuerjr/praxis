"""A pre-4.0 POSIX main shares a directory, not access, with new profiles."""
import json
import os
from pathlib import Path
import subprocess
import sys


def test_legacy_home_hands(tmp_path):
    tree = (tmp_path / 'Helene').resolve()
    tree.mkdir()
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        'PATH', 'WINDIR', 'SYSTEMROOT', 'LANG', 'COMSPEC', 'SYSTEMDRIVE', 'PATHEXT'}}
    env.update({k: str(tmp_path) for k in ('TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA')})
    env.update(PRAXIS_BASE=str(tree), PRAXIS_TEST_BASE=str(tree), HELENE_CONFIG=str(tree / 'desktop/helene.json'),
               PRAXIS_TEST='1', PYTHON_DOTENV_DISABLED='1')
    subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(Path(__file__).resolve())],
                   cwd=tmp_path, env=env, check=True, timeout=60)


def _exercise():
    repo = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(repo / 'helene/core'), str(repo / 'praxis')]
    import hands
    import hands_search
    import workshop
    home = workshop.BASE
    assert home == Path.cwd() / 'Helene'
    for name in ('desktop', 'agents'):
        for prefix, marker in (('', 'PRIVATE'), ('workspace/app', 'PUBLIC')):
            folder = home / prefix / name
            folder.mkdir(parents=True)
            (folder / 'sample.py').write_text(f'def needle_{marker}(): pass\n')
    (home / 'desktop/helene.json').write_text('{"fixture":"needle_PRIVATE"}')
    (home / '.desktop-download.json').write_text('"needle_PRIVATE"')
    (home / 'data').mkdir()
    (home / 'data/owner-stop.json').write_text('"needle_PRIVATE"')
    hidden = ['desktop/helene.json', 'agents/sample.py', '.desktop-download.json', 'data/owner-stop.json']
    try:
        (home / 'workspace/alias.py').symlink_to(home / 'agents/sample.py')
        (home / 'alias').symlink_to(home / 'desktop', target_is_directory=True)
    except OSError:
        if os.name != 'nt':
            raise
    else:
        hidden.extend(['workspace/alias.py', 'alias/helene.json'])
        assert 'alias' not in workshop.fs_ls('.') + workshop.fs_ls('workspace')
    for path in hidden:
        assert workshop.fs_read_result(path)['status'] == 'refused'
        assert workshop._resolve_read(str(home / path)) is None
        assert not hands.outline(path)['ok']
    root = workshop.fs_ls()
    assert 'workspace/' in root and 'desktop' not in root and 'agents' not in root
    assert workshop._resolve_read('.git') == home / '.git'
    assert 'sample.py' not in workshop.fs_ls('agents')
    assert 'PUBLIC' in workshop.fs_read('workspace/app/agents/sample.py')
    outline = workshop.code_outline('.')
    assert 'needle_PUBLIC' in outline and 'needle_PRIVATE' not in outline
    for pattern in ('needle', 'need.e'):
        for base in ('', '.'):
            for glob in ('**/*', '**/agents/*.py', '**/desktop/*.py', 'workspace/**/*.py'):
                hits = workshop.fs_search(pattern, glob=glob, root=base)
                assert 'needle_PUBLIC' in hits and 'needle_PRIVATE' not in hits, (glob, base, hits)
        assert workshop._fs_search(pattern, '**/*', 'desktop')[1] == 'refused'
        assert 'needle_PRIVATE' not in workshop.fs_search(pattern, 'agents/*.py', '.')
    assert not hands.search('needle', root='agents')['ok']
    import agent
    assert home == agent.BASE
    source = json.loads(agent.tool_code_query('symbols'))
    assert 'needle_PUBLIC' in str(source['rows']) and 'needle_PRIVATE' not in str(source)
    assert json.loads(agent.tool_code_query('overview', path='agents'))['error'] == 'path_outside_root'
    marked = home / 'agents/notes.md'
    original = agent._OWNER_MARK_PREFIX + 'needle_PRIVATE\n'
    marked.write_text(original, encoding='utf8')
    assert 'needle_PRIVATE' not in agent.tool_clear_owner_marks(path='agents/notes.md')
    agent.tool_clear_owner_marks('clear', 'agents/notes.md')
    assert marked.read_text(encoding='utf8') == original
    assert hands.resolve_read('owner-stop.json', base=home / 'data') is None
    assert hands.resolve_read('desktop/sample.py', base=home / 'data') == home / 'data/desktop/sample.py'
    # The contained Python helper has a policy instead of the config path.
    private = list(map(str, hands_search.private_roots(home)))
    del os.environ['HELENE_CONFIG']
    os.environ['PRAXIS_HAND_FILE_POLICY'] = json.dumps({'private': private})
    assert workshop._resolve_read('agents/sample.py') is None
    assert 'PRIVATE' not in workshop.fs_search('needle', root='.')
    del os.environ['PRAXIS_HAND_FILE_POLICY']
    # No wholesale name ban for non-legacy roots, including other agents.
    for config in ('', str(home / 'helene.json'), str(home / 'desktop/agents/p/helene.json')):
        os.environ['HELENE_CONFIG'] = config
        assert 'needle_PRIVATE' in workshop.fs_read('agents/sample.py')
        assert 'needle_PRIVATE' in workshop.fs_search('need.e', root='.')


if __name__ == '__main__':
    _exercise()
