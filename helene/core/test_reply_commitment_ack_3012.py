"""A normal Telegram reply remains recoverable without the former language context."""
import pytest

import agent
import run_manager
import telegram_outbox
import test_agent_resume_runtime as runtime


@pytest.mark.parametrize('draft', ['Ответ по делу: 包括 ту запись за 25.09 ', 'микс: 训练 отдельно и рантайм训练ный хвост'])
def test_ack_after_language_context_is_gone(monkeypatch, draft):
    monkeypatch.setenv('PRAXIS_CJK_VKLADKI_LLM', '0')
    convo = '训练 数据 质量 模型 训练 数据 实验 训练 corpus'
    expected = agent._strip_generation_artifacts(draft, convo)[0]
    assert expected != draft and expected != agent._strip_generation_artifacts(draft)[0]
    bench = runtime.AgentResumeRuntimeTests()
    try:
        bench.setUp()
        ctx = bench._create('late-ack')
        rid, cid = ctx.run_id, 'say'
        args = dict(text=draft)
        block = dict(type='tool_use', name='reply', input=args, id=cid)
        bench._model(ctx, blocks=[block], stop_reason='tool_use', text='')
        key = f'telegram-outbox:{rid}:tool:{cid}'
        bench.manager.start_tool(rid, cid, 'reply', args, side_effect=True, idempotency_key=key)
        box = telegram_outbox.TelegramOutbox(bench.base / 'outbox')
        intent = box.prepare_text(key, peer_id=100, text=expected, run_id=rid, call_id=cid, purpose='tool:reply')
        token = agent._TURN_CONVO.set(convo)
        try:
            agent.run_direct_outbox_prepared(intent)
        finally:
            agent._TURN_CONVO.reset(token)
        bench._pause(ctx, reason='durable reply intent awaits Telegram acceptance')
        agent._RUN_MANAGER = run_manager.RunManager(bench.base)
        box = telegram_outbox.TelegramOutbox(bench.base / 'outbox')
        box.mark_accepted(key, message_id=93)
        entry = box.get(key)
        sent = []
        monkeypatch.setitem(agent._TELETHON, 'project_direct_outbox_acceptance',
                            lambda proof, record: sent.append(record['payload']['text']))
        for invalid in (dict(payload={'text': 'wrong receipt'}), dict(peer_id=33), dict(reply_to=9)):
            with pytest.raises(agent.DurableExecutionError):
                agent.run_direct_outbox_accepted(dict(entry, **invalid))
        assert agent.run_direct_outbox_accepted(entry) and agent.run_direct_outbox_accepted(entry)
        assert sent == [expected] and not agent._runs().outstanding_tools(rid)
    finally:
        bench.doCleanups()
