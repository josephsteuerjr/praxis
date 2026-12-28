"""Two linked tasks, one clock: a repeat belongs to the reading run only.
Clock: tasks._now only. Journal timestamps and monotonic time are real.
No provider, live data, worker launch or Telegram. Each result is published once.
"""
import asyncio
import pytest
from datetime import datetime, timedelta
from dataclasses import replace
from hashlib import sha256
import json

import agent, forge, run_context, run_manager, run_resume, tasks
import work_lifecycle as life
import mtproto_runner as runner
from test_decision27 import linked
from test_work_continuation_1912 import _tool
from test_work_lifecycle_1612 import execution
from test_work_pump_1612 import ROOT as B, OTHER as A, _tick, _publish, _write, _pending

T = datetime(2026, 12, 27, 12, 0)

def card(root):
    return life.read(agent.BASE, root)

def add_a(h):
    src = replace(h.source, origin_message_id=14027, address_message_id=14027)
    ctx = agent._create_durable_run(ctx=src, kind='chat', goal='Check A', conversation='Report A')
    ctx = replace(ctx, forge_task_id=A)
    choice = dict(action='accept', bounds='offline', next_move='review A', report_required=True)
    args = dict(action='start', goal=ctx.goal, success_criteria=['tests'], work=choice)
    row = dict(id=A, root='/offline', run_context=ctx.to_dict(), goal=ctx.goal, success_criteria=['tests'])
    life.stamp(row, life.accept(execution(ctx,'coding_session',args,'accept-a'), ctx, src,
                                goal=ctx.goal, criteria=['tests'], choice=choice))
    _write(forge.TASKS_DIR / A / 'task.json', row)
    life.materialize(agent.BASE, A)
    agent._runs().transition(ctx.run_id, 'done', expected='running')
    return _publish(A, 502, awaited=True)[1]

def read(root, fact, cid):
    return _tool('coding_agent', cid, action='poll', task_id=root, agent_id=fact['agent_id'])

def status(root, cid):
    return _tool('coding_session', cid, action='status', task_id=root)

def choose(root, action, **fields):
    opts = dict(action=action, revision=card(root)['revision'], reason='checked',
                next_move='Question '+root, results=[]) | fields
    return _tool('coding_session', action+'-'+root, action='work', task_id=root, work=opts)

def receipts(rid):
    mgr = agent._runs()
    return {e['call_id']: run_resume.read_full_result_bytes(mgr, rid, e['result']).decode()
            for e in mgr.iter_events(rid, strict=True) if e['kind']=='tool_result'}

def sealed(rid):
    mgr = agent._runs()
    assert mgr.manifest(rid)['status']=='done', (mgr.manifest(rid)['status'],list(receipts(rid)))
    assert not any(e['kind']=='work_exit_refused' for e in mgr.iter_events(rid,strict=True))
    assert not mgr.outstanding_tools(rid)

def full(rid, cid, fact, calls):
    s = receipts(rid)[cid]
    text = 'untrusted-body-'+fact['agent_id']
    assert text in s and 'linked-result:' in s and fact['result_sha'] in s and fact['key'] in s, s[-600:]
    assert any(cid in str(msg) and text in str(msg) for c in calls for msg in c if msg['role']=='user')
    return s.split('\nlinked-result:')[0]

def check_b(before):
    b=card(B)
    assert b['id']==before['id'] and b['start_seal']==before['start_seal']
    assert b['author_phase']==b['phase']=='deferred' and not b['claim'] and not b.get('reconciliation')
    assert life.last_decision(b)==life.last_decision(before) and life.last_decision(b)['condition']=='manual'
    assert life.view(b)['automatic_return'] is False and b['report']==before['report']
    assert b['report']['delivery']['state']=='owed' and b['report']['promise']['required']
    assert b['results'].keys()==before['results'].keys()
    for k,v in b['results'].items():
        assert v['fact']==before['results'][k]['fact'] and v['shown']==before['results'][k]['shown'] and not v['decision']
    return b

@pytest.mark.parametrize('mode',['together','separate','status'])
def test_one_clock(linked,mode):
    print('mode',mode,flush=True)
    h=linked
    now=[T]
    h.patch.setattr(tasks,'_now',lambda: now[0])
    h.patch.setattr(runner,'_self_id',None)
    h.patch.setattr(runner,'_EXPECT_DISCONNECT',asyncio.Event())
    h.patch.setattr(agent,'_mailbox_evidence',lambda:'')
    h.patch.setattr(agent,'_mailbox_frame_block',lambda:'')
    log=[]
    def model(*args,**kwargs):
        ctx=run_context.current_run(required=True)
        log.append((now[0],ctx.run_id,ctx.goal))
        return h.model(*args,**kwargs)
    h.patch.setattr(agent.llm,'chat',model)
    fb=h.fact
    h.run_steps(lambda: read(B,fb,'b1'),lambda: status(B,'b0'),
                lambda: choose(B,'defer',automatic_return=False),h.end)
    sealed(h.rid)
    first_b=full(h.rid,'b1',fb,h.calls)
    paused=check_b(card(B))
    assert not tasks.list_open() and not h.wire and not _pending()
    print('B paused in its own Forge turn:',paused['revision'],life.last_decision(paused),flush=True)
    fa=add_a(h)
    alarm=[]
    def advance():
        alarm[:]=tasks.list_open()
        assert len(alarm)==1 and alarm[0]['target']==A and alarm[0]['kind']=='linked_window'
        assert datetime.fromisoformat(alarm[0]['when'])==T+timedelta(hours=1)
        now[0]=T+timedelta(minutes=10)
        return read(A,fa,'a2')
    h.calls=[]
    h.run_steps(lambda:read(A,fa,'a1'),lambda:status(A,'a0'),lambda:choose(A,'continue'),
                lambda:_tool('remind_self','clock',kind='linked_window',when='in 1h',target=A,goal='Question A'),
                advance, *((lambda:read(B,fb,'b2'),) if mode=='together' else
                            (lambda:status(B,'status-b2'),) if mode=='status' else ()), h.end)
    print('T+10',len(h.calls),agent._runs().manifest(h.rid)['status'],list(receipts(h.rid)),flush=True)
    original=h.rid
    if agent._runs().manifest(original)['status']!='done':
        b2=receipts(original).get('b2','')
        assert mode=='together' and 'end' not in receipts(original)
        assert full(original,'a1',fa,h.calls)==full(original,'a2',fa,h.calls)
        print('tool B returned original full result:', fb['result_sha'] in b2 and first_b==b2.split('\nlinked-result:')[0],
              'shown in next input:',any('b2' in str(m) and first_b in str(m) for c in h.calls for m in c),
              'A phase',card(A)['phase'],'B phase',card(B)['phase'],'B debt',card(B)['report']['delivery']['state'],flush=True)
    else:
        sealed(original)
        assert len(h.calls)==(6 if mode=='separate' else 7) and not _pending() and not h.wire
        assert full(h.rid,'a1',fa,h.calls)==full(h.rid,'a2',fa,h.calls)
        if mode=='separate':
            h.steps=(lambda:read(B,fb,'b2'), h.end)
            h.calls=[]
            asyncio.run(runner._task_window('Read B again',keep_transport=True))
            sealed(h.rid)
            assert len(h.calls)==2
        if mode!='status':
            assert first_b==full(h.rid,'b2',fb,h.calls)
        else:
            assert 'deferred' in receipts(h.rid)['status-b2']
    assert tasks.list_open()==alarm and not tasks.due()
    assert [e['action'] for e in card(A)['history'] if e['action'] in life.CHOICES]==['continue']
    before=check_b(paused)
    assert before==paused
    assert len(before['results'][fb['key']]['polls'])==1
    assert len(card(A)['results'][fa['key']]['polls'])==2
    print('T+10: A full, B',mode,'B revision' ,before['revision'],'alarm',alarm[0]['id'],alarm[0]['when'],flush=True)
    h.patch.setattr(agent,'_RUN_MANAGER',run_manager.RunManager(agent.BASE))
    start=len(log)
    seen=[]
    def open_b():
        seen.append(check_b(paused))
        return status(B,'peek-b')
    def after_b():
        seen.append(check_b(paused))
        return status(A,'peek-a')
    h.steps=(open_b,after_b,lambda:choose(A,'defer',automatic_return=False),h.end)
    h.calls=[]
    for secs in (600, 1800, 3599, 3600, 3600, 3601, 4200):
        now[0]=T+timedelta(seconds=secs)
        due=tasks.due()
        assert [t['id'] for t in due]==([alarm[0]['id']] if secs==3600 and not seen else [])
        asyncio.run(runner._fire_due_tasks())
        _tick()
        wakes={r for _,r,_ in log[start:]}
        print('tick',secs,'due',[t['target'] for t in due],'runs',len(wakes),'B',card(B)['revision'],card(B)['phase'],flush=True)
        assert len(wakes)==int(secs>=3600) and not _pending()
        assert check_b(paused)==before
        if secs<3600: assert tasks.list_open()==alarm
        else: assert not tasks.list_open()
    assert len(h.calls)==4 and seen==[before,before] and not h.wire
    assert all(t==T+timedelta(hours=1) and g==alarm[0]['goal'] for t,_,g in log[start:])
    sealed(h.rid)
    peek=receipts(h.rid)['peek-b']
    assert B in peek and 'deferred' in peek and fb['key'] in peek and 'owed' in peek,peek[-1600:]
    assert 'peek-b' in str(h.calls[1]) and 'deferred' in str(h.calls[1])
    assert life.last_decision(card(A))['condition']=='manual'
    def finish_b():
        assert not h.wire
        b=card(B)
        assert b['phase']=='ready' and b['author_phase']=='active' and b['id']==before['id']
        assert b['start_seal']==before['start_seal'] and b['results']==before['results']
        assert b['report']==before['report'] and life.last_decision(b)['action']=='resume'
        path=forge.TASKS_DIR/B/'agents'/fb['agent_id']/'result.json'
        assert sha256(path.read_bytes()).hexdigest()==fb['result_sha']
        return h.choose('finish',body='Report B from original result')
    def send_b():
        assert not h.wire and life.last_decision(card(B))['action']=='finish'
        return h.report()
    h.calls=[]
    h.steps=(lambda:h.choose('resume'),finish_b,send_b,h.end)
    asyncio.run(runner._task_window('Resume B and send final report',keep_transport=True))
    sealed(h.rid)
    assert len(h.calls)==4
    out=receipts(h.rid)
    assert json.loads(out['report-3'])['state']=='accepted'
    assert card(B)['phase']=='done' and card(B)['id']==before['id']
    assert [w[:3] for w in h.wire]==[(42,14026,'Report B from original result')]
    assert len(card(B)['results'][fb['key']]['polls'])==1
    print('T+70 explicit resume, unchanged B identity, result, presentation and debt; finish with old key; simulated sends:',len(h.wire),flush=True)
    sealed(original)  # a later successful wake cannot excuse a failed original turn
