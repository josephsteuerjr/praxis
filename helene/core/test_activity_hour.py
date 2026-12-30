"""A whole private hour may read the entire desk; a focused return cannot."""
import json
from dataclasses import replace
from unittest.mock import patch

import activity_service
import agent
import run_context
from test_activity_ram import wait_for
from test_desk_privacy_wave5 import hour


def test_analytics_in_free_hour_not_conversation_or_focused_return(hour):
    root = hour.manager.base
    channel = agent._TURN_CHANNEL.get()
    run = hour.current
    with activity_service.running(root) as client, agent._bind_tool_catalog(channel):
        wait_for(client)
        assert 'activity_sql' in agent._catalog_for_turn()
        page = hour._execute_tool(call_id='activity', name='activity_sql', call_input=dict(
            action='sql', query="SELECT run_id,'desk-observation' FROM run WHERE run_id='"+run.run_id+"'"))
        assert 'desk-observation' in page['content'], page
        ref = page['result_ref']['result_id']
        assert hour.manager.read_result(run.run_id, ref, include_projection=True)['projection'] == 'desk'
        assert agent._desk_in_trace(hour.tool_trace) and 'desk-observation' not in str(hour.tool_trace)
        for fields in (dict(origin_chat_id='window'), dict(hourly_pulse_id='', work_id='case-desk-' + 'b'*32)):
            with run_context.bind_run(replace(run, **fields)):
                assert not json.loads(agent.tool_activity_sql('sql', 'SELECT 1'))['ok']
                assert 'activity_sql' not in agent._memory_lookup_tools(channel)


def test_background_state_observes_without_signalling():
    from core import processes
    with patch.object(processes, '_load', return_value=[dict(name='fixture', pid=103)]), \
            patch('process_liveness.is_process_alive', return_value=True) as check, \
            patch('os.kill', side_effect=AssertionError('status must not signal')):
        assert 'fixture' in processes.state_line()
        check.assert_called_once_with(103)
