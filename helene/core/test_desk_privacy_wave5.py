"""The exact evidence survives; its secondary projections stay out of recall."""
import json
from dataclasses import replace
from unittest.mock import patch

import pytest

import agent
import memory_fts
import memory_index
import memory_provenance
import run_context
import run_manager
import turns
import work_store


@pytest.fixture
def hour(tmp_path, monkeypatch):
    monkeypatch.setenv('GIT_CEILING_DIRECTORIES', str(tmp_path.parent))
    for name, value in dict(PRAXIS_BASE=str(tmp_path), PRAXIS_TEST='1', PRAXIS_CONTINUITY='1',
                            PRAXIS_INDEX_RUNS='1', PRAXIS_MEMORY_DROP_RUN_EVENTS='0').items():
        monkeypatch.setenv(name, value)
    manager = run_manager.RunManager(tmp_path)
    monkeypatch.setattr(agent, 'BASE', tmp_path)
    monkeypatch.setattr(agent, '_RUN_MANAGER', manager)
    monkeypatch.setattr(work_store, 'BASE', tmp_path)
    monkeypatch.setattr(agent.selfgit, 'safety_point', lambda *_: None)
    monkeypatch.setattr(agent, '_pre_shell_dirt', lambda: {})
    monkeypatch.setattr(agent, '_autocommit_self_edit', lambda *_: None)
    current = run_context.RunContext.create(kind='task_window', goal='Hour', scope='owner',
        principal_id='praxis:self', hourly_pulse_id='pulse_123456789abc')
    manager.create(current, 'fixture')
    manager.transition(current.run_id, 'running')
    channel = agent.ChannelContext(principal_id='praxis:self', is_dm=True, owner=False,
                                   _scope_override='owner')
    with run_context.bind_run(manager.context(current.run_id)):
        catalog = {t['name']: t for t in agent.catalog_tools_for(channel, include_profile=False)}
        variables = [(key, key.set(value)) for key, value in (
            (agent._TURN_CHANNEL, channel), (agent._TOOL_CATALOG, catalog),
            (agent._TURN_SILENCE, {}), (agent._TURN_OUTBOUND, []), (agent._TURN_MEDIA_GUARD, {}))]
        try:
            yield agent._AgentHandRuntime({'call_id': 'outer'})
        finally:
            agent.work_loop.release(current.run_id)
            for key, token in reversed(variables):
                key.reset(token)


def test_ipc_and_repeated_cursor_survive_only_in_bound_evidence(hour):
    rid = hour.current.run_id
    root = hour.manager.base
    code = '''import json
item = h.hand('work', action='leave', label='velvetfixture', places=[dict(source='paper',text='mauvefixture')])
wid = json.loads(item['content'].partition('\\n')[0])['id']
page = h.hand('my_agenda', view='day')
assert 'velvetfixture' in page['content']
print('printedfixture', h.hand('work', action='show', work_id=wid)['content'])'''
    with patch.object(agent.log, 'info') as logged:
        script = hour._execute_tool(call_id='python1', name='python',
            call_input=dict(code=code, cwd=str(root), timeout=15))
        logged.assert_any_call('SHELL -> [desk] %s', 'ok')
    assert 'printedfixture' in script['content'] and 'mauvefixture' in script['content']
    assert 'mauvefixture' not in str(logged.call_args_list)
    assert 'printedfixture' not in str(logged.call_args_list)
    result = script['result_ref']['path']
    for index in range(2):
        cursor = hour._execute_tool(call_id=f'cursor{index}', name='read_run_result',
                                    call_input=dict(result=result, line_start=1))
        assert 'mauvefixture' in cursor['content']
        result = cursor['result_ref']['result_id']
    events = hour.manager.events(rid)
    outputs = [r for r in events if r['kind'] == 'tool_result']
    assert [r['name'] for r in outputs] == ['work', 'my_agenda', 'work', 'python', 'read_run_result', 'read_run_result']
    assert all(r['metadata']['projection'] == 'desk' for r in outputs)
    assert all('.desk' not in str(r['metadata']) for r in outputs[:3])
    responses = [r for r in events if r['kind'] == 'tool_model_response']
    assert len(responses) == 6 and all(r['projection'] == 'desk' for r in responses)
    assert any('mauvefixture' in str(r.get('args')) for r in events if r['kind'] == 'tool_started')
    assert agent._desk_in_trace(hour.tool_trace)
    assert turns._clip(dict(tools=hour.tool_trace))['tools'] == [
        'python [desk]', 'read_run_result [desk]', 'read_run_result [desk]']
    assert 'projection' not in hour.manager.read_result(rid, result)
    for attrs in (dict(origin_chat_id='other'), dict(hourly_pulse_id=''),
                  dict(hourly_pulse_id='', work_id='case-desk-' + 'a'*32)):
        with run_context.bind_run(replace(hour.current, run_id=run_context.new_run_id(), **attrs)):
            assert json.loads(agent.tool_read_run_result(result, run_id=rid))['error'] == 'private_desk'
    hour.manager.append_event(rid, 'tool_model_response', tool='fixture', call_id='regular', text='visiblemarimba')
    hour.manager.append_event(rid, 'tool_model_response', tool='task_control', call_id='closing', text='closingfixture')
    assert agent._finish_durable_run(rid, 'done', final_text='finalfixture', reason='reasonfixture',
                                    details={'task_control': {'summary': 'summaryfixture'}}, strict=True)
    recap = (hour.manager.path(rid) / 'RECAP.md').read_text(encoding='utf8')
    assert 'projection=desk' in recap and 'finalfixture' not in recap and 'reasonfixture' not in recap
    args = dict(base=root, memory_dir=root/'memory')
    memory_fts.rebuild(**args)
    assert any(r['path'].endswith('events.jsonl') for r in memory_fts.search('visiblemarimba', **args))
    for token in ('mauvefixture', 'velvetfixture', 'printedfixture', 'closingfixture',
                  'finalfixture', 'reasonfixture', 'summaryfixture'):
        for purpose in ('explicit', 'automatic'):
            assert not memory_fts.search(token, purpose=purpose, **args)


def test_live_receipt_survives_display_loss_and_synthetic_replay(hour):
    rid = hour.current.run_id
    request = dict(action='leave', label='privatefixture')
    response = agent.llm.LLMResponse(stop_reason='tool_use', blocks=[dict(
        type='tool_use', name='work', id='first', input=request)])
    trace = []
    with patch.object(agent, '_model_call', side_effect=[response, agent.llm.LLMResponse(
            text='done', blocks=[], stop_reason='end_turn')]), \
            patch.object(agent, '_notices_block', return_value=''), patch.object(agent, '_tool_trace_event'):
        agent._terminal_tool_loop(system='test', messages=[], max_iters=1, tool_trace=trace,
            tools=[hour.catalog['work']])
    assert 'privatefixture' in str(trace)
    trace.append(agent._tool_trace_line('task_control', dict(summary='privatefixture'), 'ok'))
    assert 'privatefixture' not in str(turns._clip(dict(tools=trace)))
    rows = hour.manager.events(rid)
    result, = [e for e in rows if e['kind'] == 'tool_result']
    assert json.loads(result['result']['inline']['head'])['ok']
    assert result['metadata']['projection'] == 'desk'
    checkpoint = next(e for e in reversed(rows) if e['kind'] == 'run_checkpoint')
    for row in (result, checkpoint):
        page = hour.manager.read_result(rid, row['result']['path'], include_projection=True)
        assert 'privatefixture' in page['text'] and page['projection'] == 'desk'
    # An ordinary tool result in the same run keeps its original audience.
    ref = hour.manager.store_result(rid, 'ordinary', name='fixture')
    assert 'projection' not in hour.manager.read_result(rid, ref['result_id'], include_projection=True)


@pytest.mark.parametrize('action', ['blocked', 'wait'])
def test_desk_closure_does_not_project_to_board_but_plain_hour_still_can(hour, action):
    rid = hour.current.run_id
    args = dict(action=action, summary='commonfixture', blocker='commonfixture', wake_on='commonfixture')
    hour._execute_tool(call_id='ordinary', name='task_control', call_input=args)
    card = work_store.for_run(rid)
    assert card and card['status'] == ('waiting' if action == 'wait' else 'blocked')
    assert not agent._desk_history(rid)
    before = {f: f.read_bytes() for f in (hour.manager.base/'memory/work').rglob('*') if f.is_file()}
    assert any(b'commonfixture' in data for data in before.values())
    agent.work_loop.reset()
    # Only reading the desk is sufficient, without creating a new desk card.
    hour._execute_tool(call_id='day', name='my_agenda', call_input=dict(view='day'))
    assert agent._desk_history(rid)
    args.update(summary='wordfixture', blocker='wordfixture', wake_on='wordfixture')
    hour._execute_tool(call_id='private', name='task_control', call_input=args)
    assert agent.work_loop.taken()['summary'] == 'wordfixture'
    assert {f: f.read_bytes() for f in (hour.manager.base/'memory/work').rglob('*') if f.is_file()} == before
    result = next(r for r in hour.manager.events(rid) if r['kind'] == 'tool_result' and r['call_id'] == 'private')
    assert result['metadata']['projection'] == 'desk'


def test_new_process_inherits_earlier_desk_read_even_with_unicode_closure(hour, monkeypatch):
    monkeypatch.setenv('PYTHONUTF8', '0')
    monkeypatch.delenv('PYTHONIOENCODING', raising=False)
    rid = hour.current.run_id
    hour.catalog['task_control'] = {'name': 'task_control'}
    agent._TOOL_CATALOG.get()['task_control'] = hour.catalog['task_control']
    hour._execute_tool(call_id='day', name='my_agenda', call_input=dict(view='shelf'))
    output = hour._execute_tool(call_id='second', name='python', call_input=dict(
        code="print(h.hand('task_control', action='blocked', blocker='黄鹂 closingecho')['content'])",
        cwd=str(hour.manager.base), timeout=15))
    assert '黄鹂 closingecho' in output['content'] and not work_store.for_run(rid)
    result = output['result_ref']['result_id']
    assert hour.manager.read_result(rid, result, include_projection=True)['projection'] == 'desk'
    with run_context.bind_run(replace(hour.current, hourly_pulse_id='', kind='chat_turn')):
        assert json.loads(agent.tool_read_run_result(result))['error'] == 'private_desk'
    source = memory_fts.Source(hour.manager.path(rid)/'events.jsonl', '', 'run_event', 'owner')
    assert 'closingecho' not in str(memory_fts._source_chunks(source)[0])


def test_private_directory_and_stale_embedding_not_in_recall(tmp_path):
    args = dict(base=tmp_path, memory_dir=tmp_path/'memory')
    path = tmp_path/'memory/.desk/item/note.md'
    path.parent.mkdir(parents=True)
    path.write_text('indigo', encoding='utf8')
    plain = tmp_path/'memory/plain.md'
    plain.write_text('indigo', encoding='utf8')
    assert {s.path for s in memory_fts.iter_sources(**args)} == {plain}
    rel = path.relative_to(tmp_path).as_posix()
    assert memory_fts._explicit_source(rel, skills_dir=None, **args) is None
    assert not memory_provenance.automatic_recall_allowed(path=rel, source_type='markdown', text='indigo')
    records = [dict(path=p, vector=[1.0], text='indigo') for p in ('memory/plain.md', rel.replace('/', '\\'))]
    with patch.object(memory_index, '_embeddings_on', return_value=True), \
            patch.object(memory_index, 'embed', return_value=[1.0]), \
            patch.object(memory_index, '_ensure_index', return_value=dict(records=records)):
        assert [r['path'] for r in memory_index._vector_candidates('indigo', 5, 'owner', 'audit')] == ['memory/plain.md']


@pytest.mark.skipif(not run_manager._SAFE_ARCHIVE_OPENAT_SUPPORTED, reason='POSIX archive only')
def test_cold_receipt_inherits_display_marker(hour):
    from run_retention import ArchiveLocator
    manager, rid = hour.manager, hour.current.run_id
    manager.start_tool(rid, 'old', 'work', {'action': 'show'}, side_effect=False)
    ref = manager.store_result(rid, 'violet', call_id='old', name='work')
    manager.append_event(rid, 'tool_model_response', tool='work', call_id='old', projection='desk', text='violet')
    manager.transition(rid, 'done')
    directory = manager.path(rid)
    archive = manager.base/'archive'
    key = 'objects/' + ref['sha256']
    (archive/'objects').mkdir(parents=True)
    (directory/ref['path']).rename(archive/key)
    locator = ArchiveLocator(run_id=rid, evidence_kind='result', evidence_id=ref['result_id'],
        source_path=ref['path'], object_key=key, body_sha256=ref['sha256'], body_size=ref['size'],
        object_sha256=ref['sha256'], object_size=ref['size'], archived_at='2026-12-12T00:00:00Z')
    sidecar = directory/'archive-locators'/(ref['result_id']+'.json')
    sidecar.parent.mkdir(exist_ok=True)
    sidecar.write_text(json.dumps(locator.to_dict()), encoding='utf8')
    reader = run_manager.RunManager(manager.base, archive_root=archive)
    for address in (ref['result_id'], ref['path']):
        page = reader.read_result(rid, address, line_start=1, include_projection=True)
        assert page['text'] == 'violet' and page['projection'] == 'desk'
