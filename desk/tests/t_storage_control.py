"""Exercise desktop admission, retirement acknowledgement and restart proof."""
from contextlib import nullcontext
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from localharness import session_host, storage_control, life_switch, desktop_update_request


@pytest.fixture
def live(tmp_path, monkeypatch):
    agent = SimpleNamespace(id='main', tree=tmp_path / 'data', config=tmp_path / 'config')
    storage = storage_control.StorageControl()
    owner = SimpleNamespace(current=lambda: agent, storage=storage, root=tmp_path, stop=threading.Event(),
        exiting=False, selection=lambda agent: nullcontext(), transfer_lock=threading.Lock(),
        lock=threading.RLock(), helpers=[],
        resume_lock=threading.Lock(), update_watch_lock=threading.Lock(), refresh=Mock(),
        readiness=Mock(return_value={'runner_pid': 72}))
    host = object.__new__(session_host.Host)
    host.root, host.owner, host.stop = tmp_path, owner, threading.Event()
    host.migration_request = None
    host.observers = {'window': {'agent': 'main'}, 'other': {'agent': 'peer'}}
    owner.status = lambda: {'agents': {} if storage.offline else {'main': {'raised': True, 'startup': {'state':'ready'}}}}
    owner.mode = 'sqlite'
    monkeypatch.setattr(life_switch, 'status', lambda tree: owner.mode)
    monkeypatch.setattr(storage, '_refusal', lambda *_: '')
    monkeypatch.setattr(storage_control.owner_stop, 'stopped', lambda: False)
    monkeypatch.setattr(storage_control.agents, 'find', lambda *_: agent)
    monkeypatch.setattr(storage_control.agents, 'roster', lambda root: [agent])
    monkeypatch.setattr(desktop_update_request, 'status', lambda tree: {})
    def call(command='memory_storage_switch', **options):
        args = {'agent':'main', 'observer':'window', 'command':command, 'arguments':{
            'agent_id':'main', 'profile':storage.profile(agent), 'from':'sqlite', 'target':'files', 'confirmed': True}}
        return host.dispatch('invoke', {**args, **options})
    owner.call = call
    owner.read = lambda: call('memory_storage_status')
    def wait():
        assert owner.transfer_lock.acquire(timeout=5)
        owner.transfer_lock.release()
        return owner.read()
    owner.wait = wait
    return owner


def test_scope_and_confirmation(live):
    for kw in ({'observer':'other'}, {'observer':'unknown'}, {'presentation':'miniapp'},
               {'arguments':{'agent_id':'main','from':'sqlite','target':'files'}},
               {'arguments':{'agent_id':'main','from':'files','target':'sqlite','confirmed':True}}):
        assert not live.call(**kw)['ok']
    with live.update_watch_lock:
        assert live.call()['error'] == 'busy'
    with live.storage.restart_lock:
        assert live.call()['error'] == 'busy'
    stale = live.read()['profile']
    live.current().tree = live.root/'replacement'
    assert live.call(arguments={'agent_id':'main','profile':stale,'from':'sqlite',
                                'target':'files','confirmed':True})['error'] == 'profile'
    live.refresh.assert_not_called()


def test_busy_after_dialog_refuses_before_retirement(live):
    assert live.read()['available']
    reader = live.current().tree / 'memory/.control/desk_inbox/.reader.json'
    reader.parent.mkdir(parents=True)
    reader.write_bytes(b'{"busy":true}')
    assert live.call()['error'] == 'busy'
    live.refresh.assert_not_called()


def test_job_with_remaining_download_does_not_consume_exit(live):
    child = SimpleNamespace(helper_tree=live.current().tree, handle=object(), job=Mock(), poll=Mock())
    live.helpers.append(child)
    child.job.active.side_effect = [1, OSError(), 0]
    assert live.call()['error'] == 'busy'
    assert live.call()['error'] == 'busy'
    live.refresh.assert_not_called()
    assert not live.storage._active(child, live.current().tree)
    child.poll.assert_not_called()


def test_guardian_of_download_keeps_agent_online(live):
    child = SimpleNamespace(helper_tree=live.current().tree, handle=object(), process=Mock())
    child.process.poll.return_value = None
    live.helpers.append(child)
    assert live.call()['error'] == 'busy'
    live.refresh.assert_not_called()
    child.process.poll.return_value = 0
    live.refresh.side_effect = live.stop.set
    assert live.call()['state'] == 'running'
    assert live.wait()['error'] == 'interrupted'
    assert live.maintenance_tree is None


def test_second_click_is_observation_and_readiness_required(live):
    entered, finish = threading.Event(), threading.Event()
    def switch(*a, **k):
        assert live.storage.offline == 'main'
        assert k['helper_tree'] == live.current().tree and 'HELENE_TREE' not in k['env']
        entered.set()
        assert finish.wait(3)
        live.mode = 'files'
        return {'ok':True, 'mode':'files', 'backup':'private.zip'}
    live.helper = Mock(side_effect=switch)
    assert live.call()['state'] == 'running' and entered.wait(3)
    assert live.call()['stage'] == live.read()['stage'] == 'switching'
    finish.set()
    result = live.wait()
    assert result['state'] == 'done' and result['mode'] == 'files'
    with live.update_watch_lock:
        assert live.call(arguments={'agent_id':'main', 'profile':result['profile'], 'from':'files',
                                    'target':'sqlite', 'confirmed':True})['error'] == 'busy'
    assert live.read()['state'] == 'idle' and not live.read().get('backup')
    assert not live.call()['ok'] and live.helper.call_count == 1
    live.readiness.assert_called_once()
    assert live.storage.offline is None and live.refresh.call_count == 2


def test_missing_reader_after_cutover_is_not_success(live):
    def switched(*a, **kw):
        live.mode = 'files'
        return {'ok':True, 'mode':'files', 'backup':'private.zip'}
    live.helper = switched
    live.readiness.side_effect = TimeoutError
    live.call()
    result = live.wait()
    assert not result['ok'] and result['mode'] == 'files' and result['error'] == 'restart'
    assert result['backup'] == 'private.zip'


def test_owner_stop_no_relaunch(live):
    live.refresh.side_effect = live.stop.set
    live.helper = Mock()
    live.call()
    assert live.wait()['error'] == 'interrupted'
    live.helper.assert_not_called()
    live.readiness.assert_not_called()
    assert live.storage.offline is None
