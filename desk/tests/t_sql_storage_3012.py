"""Exercise the installed entry points on a disposable pre-cutover profile."""
from pathlib import Path
import json
import os
import subprocess
import sys

import memory_life
from localharness import life_storage
from deskd import control, telegram_revisions


def test_dormant_bot_token_does_not_claim_a_user_session():
    tg = dict(mode='account', api_id=7, api_hash='fixture', bot_token='42:fixture')
    assert life_storage.account_id({'telegram': tg}) == ''
    assert life_storage.account_id({'telegram': dict(tg, mode='bot')}) == '42'
    assert life_storage.account_id({'telegram': dict(tg, api_hash='')}) == '42'


def test_maintenance_and_actual_runner(tmp_path):
    core = Path(memory_life.__file__).resolve().parent
    # Other Desk tests may put the raw overlay first on sys.path during
    # collection. An isolated child cannot use that as an installed core.
    source = Path(__file__).resolve().parents[2]
    if core == source / 'helene/core':
        from unittest.mock import patch
        with patch.object(sys, 'path', [str(source / 'desk/installer'), *sys.path]):
            from portable_sources import compose_core
            files, _ = compose_core(source)
        core = tmp_path / 'composed'
        for name, entry in files.items():
            target = core / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(entry.data)
    script = Path(life_storage.__file__).resolve()
    app = script.parents[1]
    tree = tmp_path / 'local data'
    (tree / 'memory').mkdir(parents=True)
    config = tmp_path / 'offline.json'
    cfg = dict(code=str(core), tree=str(tree), owner={'name': 'Offline'})
    config.write_text(json.dumps(cfg), encoding='utf8')
    env = {k:v for k,v in os.environ.items() if k.upper() in {
        'PATH','WINDIR','SYSTEMROOT','LANG','COMSPEC','SYSTEMDRIVE','PATHEXT','PROCESSOR_ARCHITECTURE'}}
    env.update({k: str(tmp_path) for k in ('TEMP','TMP','TMPDIR','HOME','USERPROFILE','APPDATA','LOCALAPPDATA')})
    env.update(PRAXIS_BASE=str(tree), HELENE_CONFIG=str(config), PRAXIS_ACTIVITY_RAM='1',
               PYTHON_DOTENV_DISABLED='1', TELEGRAM_SESSION=str(tree/'offline'))
    def run(*args, expected=0):
        proc = subprocess.run([sys.executable,'-I','-B','-X','utf8',*args], cwd=tmp_path,
                              env=env, capture_output=True, timeout=100)
        if proc.returncode != expected:
            raise AssertionError(str(proc.returncode) + ': ' + proc.stderr.decode('utf8', 'replace')[-3500:])
        return proc
    def maintain(verb, expected=0):
        return run(str(script), verb, '--config',str(config),'--offline','--backup-confirmed',expected=expected)
    setup = f'''import sys,json,time
from pathlib import Path
code,app,tree=map(Path,{[str(core),str(app),str(tree)]!r})
sys.path[:0]=[str(app),str(app/'localharness'),str(code),str(code/'pyhands')]
def record(ml,value):
    ml.record_message('window',value,actor='Local',direction='in',source='window',source_id='note:'+value,
                      is_dm=True,dedupe_key='window:note:'+value+':in')
'''
    start = setup + f'''from localharness import runner
agent,ml=runner._load_tree(code,tree,{cfg!r})
import activity_service,forks_runtime
client = activity_service.current(tree)
deadline = time.monotonic() + 30
while not client.ask(action='status')['coverage']['passes']:
    assert time.monotonic() < deadline
    time.sleep(.025)
original = client.ask(action='sql',query='SELECT original(record_id) FROM life')
assert original['ok'] and 'before' in str(original['rows']), original
assert forks_runtime.active() is not None
'''
    run('-c',setup+"import memory_life as m;record(m,'before')")
    telegram_revisions.before(tree,'100','101',2,1)
    assert b'pending Telegram' in maintain('enable', 1).stderr
    telegram_revisions.complete(tree,'100','101',2,1)
    assert json.loads(maintain('enable').stdout)['check']['mode']=='active'
    run('-c',start+"assert [r['line'] for r in ml.hot_records('window')]==['before'];record(ml,'during')")
    assert control.fold_state(tree,'window')['hot']==2
    validate = "assert [r['line'] for r in ml.hot_records('window')]==['before','during']"
    run('-c',start+validate)
    env['PRAXIS_ACTIVITY_RAM'] = 'choice'
    run('-c', setup + f'''from localharness import runner
cfg = {cfg!r}
cfg['telegram'] = dict(mode='account', api_id=7, api_hash='fixture', bot_token='42:fixture')
agent,ml=runner._load_tree(code,tree,cfg)
import activity_service, forks_service
client=activity_service.current(tree)
assert client.ask(action='status')['coverage']['phase']=='dormant' and client.process is None
forks_service.bind_account('77')
assert client.ask(action='start')['periodic']
assert client.ask(action='stop')['stopped']
''')
    env['PRAXIS_ACTIVITY_RAM'] = '1'
    marker = tree/'memory/.state/forks.mode'
    program = tmp_path / 'incoming'
    entry = program / 'app/localharness/life_storage.py'
    entry.parent.mkdir(parents=True)
    entry.write_bytes(script.read_bytes())
    life_storage.check_transition(tree, tree, program, core)
    import pytest
    with pytest.raises(RuntimeError):
        life_storage.check_consolidation([tree], tmp_path/'different', program)
    with pytest.raises(RuntimeError):
        life_storage.check_consolidation([tmp_path/'different'], tree, program)
    for destination, candidate, candidate_core in [(tmp_path/'moved', program, core),
                                                   (tree, tmp_path/'old', core),
                                                   (tree, program, tmp_path/'obsolete')]:
        try:
            life_storage.check_transition(tree, destination, candidate, candidate_core)
        except RuntimeError:
            pass
        else:
            raise AssertionError('unsafe update admitted')
    saved = marker.read_bytes()
    marker.unlink()
    assert control.fold_state(tree,'window')['hot'] is None
    run('-c',start, expected=3)
    marker.write_bytes(saved)
    old = tmp_path / 'old'
    old.mkdir()
    try:
        life_storage.check_core(old,tree)
    except RuntimeError:
        pass
    else:
        raise AssertionError('pre-protocol reader admitted')
    assert json.loads(maintain('rollback').stdout)['check']['mode']=='legacy'
    run('-c',setup+'import memory_life as ml;'+validate+";record(ml,'after')")
    maintain('enable',1)
    assert json.loads(maintain('rebuild').stdout)['mode']=='active'
    run('-c',start+"assert [r['line'] for r in ml.hot_records('window')]==['before','during','after']")
    assert json.loads(maintain('verify').stdout)['verified']


def test_maintenance_custody_is_strict_about_a_live_owner(tmp_path):
    import platform
    import pytest
    from localharness import boot
    path = boot.tree_lock_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    holder = dict(pid=os.getpid(), token='fixture', host=platform.node(), at=1)
    path.write_text(json.dumps(holder), encoding='utf8')
    with pytest.raises(boot.NativeLayoutError), boot.birth_custody(tmp_path, maintenance=True):
        raise AssertionError('live owner displaced')
    assert json.loads(path.read_bytes()) == holder
    child = subprocess.Popen([sys.executable, '-I', '-B', '-c', 'pass'])
    assert child.wait(10) == 0
    path.write_text(json.dumps(dict(holder, pid=child.pid)), encoding='utf8')
    with pytest.raises(boot.NativeLayoutError), boot.birth_custody(tmp_path):
        raise AssertionError('first create displaced a previous owner')
    with boot.birth_custody(tmp_path, maintenance=True):
        assert json.loads(path.read_bytes())['pid'] == os.getpid()
    assert not path.exists()
