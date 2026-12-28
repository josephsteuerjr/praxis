"""Decision ownership, clock and wire boundaries with scripted peers only."""
import pytest
import agent, step_control
import mtproto_runner as runner
from test_r4 import linked, window, receipts, _status, later, clock, _tool, sealed, A, B, choose, read_a, status, add_a
import test_work_reporting_2112 as rep
import test_work_exit as ex

@pytest.mark.parametrize('kind', ['continue', 'defer'])
def test_read_then_decide_same_batch(linked, kind):
    h = linked
    h.run_steps(_status, lambda: later(h), clock, h.end)
    sealed(h.rid)

    def mixed():
        call = _tool('coding_agent', 'page', action='payload', kind='result', task_id=B, agent_id=h.fact['agent_id'], payload_sha256=h.fact['result_sha'], offset=0, limit=1200)
        choice = later(h, 'blind') if kind == 'continue' else choose(B, 'defer', automatic_return=False)
        call.blocks.extend(choice.blocks)
        return call
    rows = window(h, mixed, h.end, lambda: later(h, 'informed'), lambda: _tool('end_turn', 'last', outcome='done'))
    r = receipts(h.rid)
    assert 'untrusted-body' in str(h.calls[1])
    assert len(h.calls) == 4 and 'informed' in r and any((e['kind'] == 'work_exit_refused' for e in rows)), (len(h.calls), r)
    assert agent._runs().manifest(h.rid)['status'] == 'done'

def test_foreign_manual_resume():
    h = rep.Reporting()
    try:
        h.setup_case(promise=False, current_contract=True)
        ex.configure(h.patch)
        h.run_steps(lambda: read_a('b1'), _status, lambda: choose(B, 'defer', automatic_return=False), h.end)
        sealed(h.rid)
        before = h.card()
        add_a(h)
        h.calls = []
        h.run_steps(lambda: read_a('b2'), lambda: choose(B, 'resume'), lambda: status(A, 'a'), lambda: choose(A, 'defer', automatic_return=False), h.end)
        assert 'untrusted-body' in receipts(h.rid)['b2']
        assert len(h.calls) == 5 and h.card() == before, (len(h.calls), h.card()['phase'], receipts(h.rid).keys())
        sealed(h.rid)
    finally:
        h.doCleanups()

def test_pre_rpc_linked_cancel_marker():
    h = rep.Reporting()
    try:
        h.setup_case()
        h.patch.delenv('PRAXIS_WORK_EXIT', raising=False)
        resolve = runner._resolve_entity
        sent = []

        async def cancel(peer):
            target = await resolve(peer)
            sent.append(step_control.publish_cancel(h.rid, 'cancel', base=agent.BASE)[0])
            return target
        h.patch.setattr(runner, '_resolve_entity', cancel)
        h.run_steps()
        assert sent and (not h.wire), (len(sent), len(h.wire))
        assert h.card()['report']['delivery']['state'] != 'accepted'
    finally:
        h.doCleanups()
from test_bound_work_return import bench
from test_work_pump_1612 import _publish, pump
import asyncio, tasks, work_store, work_exit, work_lifecycle, run_resume, work_cases

@pytest.mark.parametrize('action', ['continue', 'defer', 'barrier'])
def test_quiet_route(linked, action):
    h = linked
    h.run_steps(_status, lambda: choose(B, 'defer', automatic_return=False), h.end)
    sealed(h.rid)
    _publish(B, 502, status='stopped')
    if action == 'barrier':
        _publish(B, 503)

    def wait():
        if action == 'barrier':
            pair = [dict(task_id=B, agent_id=f'agent-{i:08x}') for i in (502, 503)]
            return _tool('remind_self', 'wait', kind='wake', after_forge_members=pair, goal='Check')
        return _tool('remind_self', 'wait', kind='wake', after_forge_task=B, after_forge_agent='agent-000001f6', goal='Check')

    def decision():
        if action == 'continue':
            return later(h)
        if action == 'barrier':
            return choose(B, 'defer', resume_barrier=h.card()['return_barrier']['id'])
        return choose(B, 'defer', resume_on=next(iter(h.card()['waits'])))
    rows = window(h, lambda: h.choose('resume'), wait, _status, decision, h.end, lambda: later(h, 'again'), clock, lambda: _tool('end_turn', 'last', outcome='done'))
    assert 'agent-000001f6' in str(h.card()['waits'])
    if action == 'barrier':
        assert h.card()['return_barrier'] and 'defer-' + B in receipts(h.rid)
    assert len(h.calls) == 8 and any((e['kind'] == 'work_exit_refused' for e in rows)), (len(h.calls), receipts(h.rid).keys())
    assert agent._runs().manifest(h.rid)['status'] == 'done'

@pytest.mark.parametrize('cancel', [False, True])
def test_last_read_cancel(cancel):
    h = rep.Reporting()
    try:
        h.setup_case()
        h.patch.delenv('PRAXIS_WORK_EXIT', raising=False)
        get = runner._journal_row
        at = []

        async def late(key):
            value = await get(key)
            if value and value['state'] == 'in_flight':
                at.append(1)
                if cancel and len(at) == 4:
                    step_control.publish_cancel(h.rid, 'cancel', base=agent.BASE)
            return value
        h.patch.setattr(runner, '_journal_row', late)
        h.run_steps()
        assert len(at) == 4 and len(h.wire) == int(not cancel), (len(at), len(h.wire))
    finally:
        h.doCleanups()

def test_legacy_and_other_seal(bench, monkeypatch):
    ex.configure(monkeypatch)
    row = work_store.open_card(goal='A', origin='praxis:self')
    ctx = agent.run_context.RunContext.create(kind='task_window', scope='owner', principal_id='praxis:self', goal='A', work_id=row['id'], work_alarm_id='a')
    bench.create(ctx, 'A')
    bench.transition(ctx.run_id, 'running')
    with pytest.raises(work_lifecycle.Conflict):
        work_exit.before_seal(bench.base, ctx, bench, B)

@pytest.mark.parametrize('which', ['pointer', 'empty'])
def test_bad_exits_count(bench, monkeypatch, which):
    ex.configure(monkeypatch)
    monkeypatch.setenv('PRAXIS_WORK_CONTINUATIONS', '1')
    if which == 'pointer':
        monkeypatch.setenv('PRAXIS_TOOLS_POINTERS', 'on')
    row = work_store.open_card(goal='A', origin='praxis:self')
    alarm = tasks.add('wake', 'Check', work_id=row['id'])
    calls = []

    def model(*a, **kw):
        if which == 'pointer':
            assert any((t.get('name') == 'call' for t in kw['tools']))
        calls.append(True)
        if len(calls) > 2:
            return _tool('task_control', 'fallback', action='done', evidence='fallback')
        if which == 'pointer':
            answer = _tool('call', 'x' + str(len(calls)), args_json='{}')
            answer.blocks[0]['input']['name'] = 'end_turn'
            return answer
        return _tool('task_control', 'x' + str(len(calls)), action='done')
    monkeypatch.setattr(agent.llm, 'chat', model)
    asyncio.run(runner._fire_task(alarm))
    rid = work_store.card(row['id'])['run_ids'][-1]
    assert len(calls) == 2 and len([e for e in bench.iter_events(rid) if e['kind'] == 'work_exit_refused']) == 2

def test_legacy_second_resume(bench, monkeypatch):
    ex.configure(monkeypatch)
    monkeypatch.setenv('PRAXIS_WORK_LOOP', 'on')
    monkeypatch.setenv('PRAXIS_WORK_WAIT_FLOOR_SEC', '0')
    row = work_store.open_card(goal='A', origin='praxis:self')
    alarm = tasks.add('wake', 'Check', work_id=row['id'])
    calls = []

    class Halt(BaseException):
        pass

    def model(*a, **kw):
        calls.append(True)
        if len(calls) == 1:
            return _tool('task_control', 'pause', action='wait', wake_on='Again')
        if len(calls) == 2:
            raise Halt
        if len(calls) == 3:
            return _tool('end_turn', 'bypass', outcome='done')
        return _tool('task_control', 'correct', action='done', evidence='Yes')
    monkeypatch.setattr(agent.llm, 'chat', model)
    assert asyncio.run(runner._fire_task(alarm))
    rid = work_store.card(row['id'])['run_ids'][-1]
    agent.work_loop.release(rid)
    with pytest.raises(Halt):
        agent.resume_durable_run(rid)
    agent.work_loop.release(rid)
    bench.recover(run_ids=[rid])
    plan = run_resume.plan_resume(bench, rid)
    assert plan.auto_resume, plan.reason
    report = agent.resume_durable_run(rid)
    assert len(calls) == 4 and work_store.card(row['id'])['status'] == 'done', (len(calls), report)


@pytest.mark.parametrize('prefix,scope', [('hcode-', 'host'), ('wcode-', 'windows')])
def test_plain_nested_poll(pump, monkeypatch, prefix, scope):
    import forge, work_bridge, work_receipts
    from test_work_pump_1612 import _root, _write
    ex.configure(monkeypatch)
    tid, uid = prefix + 'cedacafe', 'agent-00000222'
    ctx = _root(tid)
    folder = forge.TASKS_DIR / tid
    _write(folder / 'task.json', dict(id=tid, root='/offline', scope=scope, status='active'))
    unit = folder / 'agents' / uid
    _write(unit / 'request.json', dict(id=uid, task_id=tid, parent_unit_id='agent-00000111', role='scout'))
    _write(unit / 'result.json', dict(status='done', result='nested-result'))
    args = dict(task_id=tid, action='poll', agent_id=uid)
    req = dict(tool='coding_agent', args=args)
    execution = dict(req, model_request=req, run_id=ctx.run_id, call_id='plain')
    out = forge.agent(**args)
    assert 'nested-result' in out and work_receipts.worker_result_rendered(out)
    assert work_receipts.prepare_poll(agent.BASE, tid, uid, 'coding_agent')[0]['reason'] == 'nested_unit'
    assert work_bridge.poll(agent.BASE, execution, ctx, tid, uid, lambda: out) == out
    assert '_linked_poll' not in execution


def test_active_group_return(linked):
    from test_work_barrier_2112 import request
    h = linked
    pair = [request(n) for n in (502, 503)]
    h.run_steps(_status, lambda: later(h), lambda: _tool('remind_self', 'pair', kind='wake',
                after_forge_members=pair, goal='Compare'), h.end)
    assert h.card()['return_barrier'] and not tasks.list_open()
    sealed(h.rid)
    _publish(B, 502)
    assert work_exit._route(agent.BASE, h.card())
    import work_return
    work_return.repair(agent.BASE, B)
    assert len(h.card()['waits']) == 1 and work_exit._route(agent.BASE, h.card())
    _publish(B, 503)
    work_return.repair(agent.BASE, B)
    assert h.card()['return_barrier']['ready_revision'] and work_exit._route(agent.BASE, h.card())


def test_incomplete_stand_cannot_wake():
    from test_work_receipts_1612 import ReceiptTest, STAND, VID, save
    import work_receipts
    h = ReceiptTest()
    try:
        h.setUp()
        h.verification()
        target = work_receipts.lookup(h.base, STAND, VID)
        assert target['verified'] and work_exit.viable_wait(h.base, target)
        path = h.tasks / STAND / 'verifications' / VID / 'result.json'
        path.unlink()
        assert work_exit.viable_wait(h.base, target)
        stop = path.with_name('stop.json')
        save(stop, dict(state='unresolved', note='tree exit unknown'))
        save(path.with_name('state.json'), dict(status='unknown'))
        assert not work_exit.viable_wait(h.base, target, pause=False)
        assert not work_exit.viable_wait(h.base, target)
        stop.unlink()
        assert not work_exit.viable_wait(h.base, target)
        save(path, dict(status='error', error='spawn failed'))
        assert not work_exit.viable_wait(h.base, target)
    finally:
        h.doCleanups()


@pytest.mark.parametrize('flag', ['decision-v1', 'off'])
def test_previous_sender_reset(linked, flag):
    h = linked
    h.patch.setenv('PRAXIS_WORK_CONTINUATIONS', '0')
    h.run_steps(_status, lambda: h.choose('finish', body='Final'), h.end, h.end)
    assert h.card()['report']['delivery']['state'] == 'ready' and not h.wire
    step_control.publish_cancel(h.rid, 'reset', base=agent.BASE)
    h.patch.setenv('PRAXIS_WORK_EXIT', flag)
    window(h, h.report, h.end)
    assert not h.wire and h.card()['report']['delivery']['state'] != 'accepted'


@pytest.mark.parametrize('long_log', [False, True])
def test_answer_in_preview_after_decision(linked, long_log):
    import forge_runtime
    h = linked
    if long_log:
        import context_policy, forge
        h.patch.setattr(context_policy, 'inline_chars', lambda: 4000)
        h.patch.setattr(forge, '_tail', lambda *a, **kw: 'x' * 10000)
    h.patch.setattr(forge_runtime, 'read_progress', lambda *a, **kw: 'z' * 21000)
    h.run_steps(_status, lambda: later(h), clock, lambda: read_a('summary'), h.end,
                lambda: later(h, 'revised'), lambda: read_a('repeat'),
                lambda: _tool('end_turn', 'closed', outcome='done'))
    for call in ('summary', 'repeat'):
        value = receipts(h.rid)[call]
        assert 'untrusted-body-agent-000001f5' in value and 'linked-result:' not in value
        if long_log:
            inline = next(e['result']['inline'] for e in agent._runs().iter_events(h.rid)
                          if e['kind'] == 'tool_result' and e['call_id'] == call)
            assert inline['truncated'] and '\n--- worker log ---\n' in inline['head']
    assert len(h.calls) == 8 and agent._runs().manifest(h.rid)['status'] == 'done'
    assert sum(e['kind'] == 'work_exit_refused' for e in agent._runs().iter_events(h.rid)) == 1


@pytest.mark.parametrize('group', [False, True])
@pytest.mark.parametrize('missing', [None, 'reserved', 'unknown'])
def test_stopped_critic_before_publication(monkeypatch, group, missing):
    import json
    import test_work_lifecycle_1612 as lab
    from test_work_receipts_1612 import ReceiptTest, CHILD, RID, ROOT, CRITICS, WORKER, save
    h = lab.Work()
    try:
        h.setUp()
        h.start()
        ex.configure(monkeypatch)
        h.root, h.child = h.tasks / ROOT, h.tasks / CHILD
        h.review = h.root / 'reviews' / RID
        ReceiptTest.review_event(h)
        h.marker.unlink()
        for uid in CRITICS:
            (h.child / 'agents' / uid / 'result.json').unlink()
        stopped = h.child / 'agents' / CRITICS[0]
        if missing:
            path = h.review / 'record.json'
            record = json.loads(path.read_bytes())
            record['units'][0]['status'] = missing
            save(path, record)
            (stopped / 'request.json').unlink()
        h.manager.create(h.owner, 'personal')
        h.manager.transition(h.owner.run_id, 'running')
        args = dict(kind='wake', goal='Check')
        if group:
            h.worker()
            args['after_forge_members'] = [dict(task_id=CHILD, agent_id=CRITICS[1]),
                                            dict(task_id=ROOT, agent_id=WORKER)]
        else:
            args.update(after_forge_task=CHILD, after_forge_agent=CRITICS[1])
        with lab.bound(h.owner, 'remind_self', args, 'subscribe'):
            result = agent.tool_remind_self(**args)
        before = h.row()
        assert len(before['waits']) == 1 + group, result
        target, = [w for w in before['waits'].values() if w['kind'] == 'review']
        if missing:
            assert target['verified'] and target['assignments'][0] is None
            assert not work_exit.viable_wait(h.base, target, pause=False)
        else:
            assert work_exit.viable_wait(h.base, target)
            digest = save(stopped / 'result.json', dict(status='stopped', finished='T1', complete=False))
            save(stopped / 'stop.json', dict(state='settled', result_sha256=digest))
        fields = (dict(resume_barrier=before['return_barrier']['id']) if group else
                  dict(resume_on=target['target']))
        response = h.choice('defer', results=[], **fields)
        assert h.row() == before and not work_exit.viable_wait(h.base, target), response
        assert ('cannot release' if group else 'will not wake') in response
    finally:
        h.doCleanups()


@pytest.mark.parametrize('action', ['status', ''])
def test_review_before_marker(monkeypatch, action):
    import json
    import test_work_lifecycle_1612 as lab
    from test_work_receipts_1612 import ReceiptTest, CHILD, RID, ROOT
    h = lab.Work()
    try:
        h.setUp()
        h.start()
        ex.configure(monkeypatch)
        h.root, h.child = h.tasks / ROOT, h.tasks / CHILD
        h.review = h.root / 'reviews' / RID
        ReceiptTest.review_event(h)
        h.manager.create(h.owner, 'personal')
        h.manager.transition(h.owner.run_id, 'running')
        args = dict(action=action, task_id=ROOT, review_id=RID)
        marker = h.marker.read_bytes()
        h.marker.unlink()
        from test_work_receipts_1612 import CRITICS, save
        units = [h.child / 'agents' / u / 'result.json' for u in CRITICS]
        originals = [p.read_bytes() for p in units]
        sha = json.loads(marker)['outcome']['subject_sha256']
        save(units[0], dict(status='error', partial_review=dict(subject_sha256=sha, memo='PARTIAL')))
        units[1].unlink()
        with lab.bound(h.owner, 'coding_review', args, 'partial'):
            partial = agent.tool_coding_review(**args)
        assert 'PARTIAL' not in partial and json.loads(partial).get('result_pending')
        with lab.bound(h.owner, 'coding_review', args, 'wrapped'):
            agent._TOOL_EXECUTION.get()['model_request'] = dict(
                tool='call', args=dict(name='coding_review', args_json=json.dumps(args)))
            wrapped = agent.tool_coding_review(**args)
        assert 'PARTIAL' not in wrapped and json.loads(wrapped)['read_via']['review_id'] == RID
        for path, data in zip(units, originals):
            path.write_bytes(data)
        with lab.bound(h.owner, 'coding_review', args, 'unpublished'):
            pending = json.loads(agent.tool_coding_review(**args))
        assert pending.get('result_pending') and 'Отчёт' not in str(pending) and not h.row()['results']
        h.marker.write_bytes(marker)
        with lab.bound(h.owner, 'coding_review', args, 'published'):
            shown = agent.tool_coding_review(**args)
        assert 'linked-result:' in shown and 'Отчёт' in shown and h.row()['results']
        assert ROOT in work_exit.pending(h.base, h.owner, h.manager)
    finally:
        h.doCleanups()


def test_prior_window_before_manual_pause(linked):
    h = linked
    h.patch.setattr(runner, '_self_id', None)
    h.patch.setattr(runner, '_EXPECT_DISCONNECT', asyncio.Event())
    h.patch.setattr(agent, '_mailbox_evidence', lambda: '')
    h.patch.setattr(agent, '_mailbox_frame_block', lambda: '')
    h.run_steps(_status, lambda: later(h), lambda: clock('in 0m'), h.end)
    sealed(h.rid)
    h.calls = []
    h.steps = (lambda: read_a('first'), _status, lambda: later(h), lambda: clock('in 0m'), h.end)
    asyncio.run(runner._fire_due_tasks())
    sealed(h.rid)
    assert 'untrusted-body-agent-000001f5' in str(h.calls[1])
    h.calls = []
    h.steps = (_status, lambda: choose(B, 'defer', automatic_return=False), h.end)
    asyncio.run(runner._fire_due_tasks())
    sealed(h.rid)
    paused = h.card()
    assert paused['phase'] == 'deferred'
    add_a(h)
    h.calls = []
    h.run_steps(lambda: read_a('again'), lambda: status(A, 'peek'),
                lambda: choose(A, 'defer', automatic_return=False), h.end)
    sealed(h.rid)
    assert paused == h.card() and not h.wire
    assert 'untrusted-body-agent-000001f5' in str(h.calls[1])


@pytest.mark.parametrize('published', [False, True])
def test_direct_critic_reads_use_coordinator(monkeypatch, published):
    import hashlib, json
    import test_work_lifecycle_1612 as lab
    from test_work_receipts_1612 import ReceiptTest, CHILD, RID, ROOT, CRITICS
    h = lab.Work()
    try:
        h.setUp()
        h.start()
        ex.configure(monkeypatch)
        h.root, h.child = h.tasks / ROOT, h.tasks / CHILD
        h.review = h.root / 'reviews' / RID
        ReceiptTest.review_event(h)
        if not published:
            h.marker.unlink()
        h.manager.create(h.owner, 'personal')
        h.manager.transition(h.owner.run_id, 'running')
        uid = CRITICS[0]
        d = h.child / 'agents' / uid
        result = hashlib.sha256((d / 'result.json').read_bytes()).hexdigest()
        start = dict(task_id=ROOT, review_id=RID, action='start')
        poll = dict(task_id=CHILD, action='poll', agent_id=uid)
        page = dict(poll, action='payload', kind='result', payload_sha256=result)
        answers = []
        for args in (start, poll, page):
            name = 'coding_review' if args is start else 'coding_agent'
            with lab.bound(h.owner, name, args, args['action']):
                answers.append(getattr(agent, 'tool_' + name)(**args))
        for answer in answers:
            assert 'linked-result:' not in answer and 'report' not in answer and 'nested-result' not in answer
            assert json.loads(answer)['read_via'] == dict(tool='coding_review', action='status', task_id=ROOT, review_id=RID)
        for args in (dict(poll, task_id=' ' + CHILD), dict(page, task_id=CHILD + ' '),
                     dict(poll, task_id='./' + CHILD), dict(poll, action='POLL')):
            with lab.bound(h.owner, 'coding_agent', args, 'noncanonical'):
                assert 'exact task_id' in agent.tool_coding_agent(**args)
        assert not h.row()['results']
    finally:
        h.doCleanups()


def test_nested_poll_keeps_personal_window(linked):
    import forge
    from test_work_pump_1612 import _write
    h = linked
    h.run_steps(_status, lambda: later(h), clock, h.end)
    sealed(h.rid)
    before = h.card()
    uid = 'agent-00000222'
    d = forge.TASKS_DIR / B / 'agents' / uid
    _write(d / 'request.json', dict(id=uid, task_id=B, parent_unit_id='agent-000001f5', role='scout'))
    _write(d / 'result.json', dict(status='done', result='nested-result'))
    window(h, lambda: _tool('coding_agent', 'nested', task_id=B, action='poll', agent_id=uid), h.end)
    assert agent._runs().manifest(h.rid)['status'] == 'done'
    assert 'nested-result' in str(h.calls[1]) and 'linked-result:' not in receipts(h.rid)['nested']
    assert h.card() == before and not h.wire
