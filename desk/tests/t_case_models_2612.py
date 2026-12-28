"""Window -> agent -> real protocol adapters -> scripted SDK -> durable hands, offline."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace as Record
import unittest
from unittest.mock import patch


GOAL = 'Сверить №42 · 中文 {item} $&'
TOOLS = {'work': 'local_work', 'my_agenda': 'local_agenda'}


def verify_schema(name, tool, language, *, strict):
    import frame_language, work_hand
    source = work_hand.TOOL if name == 'work' else work_hand.AGENDA
    prefix = 'native.schema.' + TOOLS[name] + '.'
    text = frame_language.catalog(language)
    # Linked Forge may append guidance to the agenda description.
    assert tool['description'].startswith(text[prefix + 'description']), tool
    schema = tool['parameters' if strict else 'input_schema']
    original = source['input_schema']
    fields = {k: dict(v, description=text[prefix + k]) for k, v in original['properties'].items()}
    if name == 'work':
        fields['wait_for']['enum'] = ['ready', 'time', 'message', 'document', 'manual', 'forge', 'all']
        pair = {'forge_task': {'type': 'string'}, 'forge_agent': {'type': 'string'}}
        fields.update(pair, workers={'type': 'array', 'minItems': 2, 'description': text['work.linked.workers'],
                                     'items': {'type': 'object', 'additionalProperties': False,
                                               'required': ['forge_task', 'forge_agent'], 'properties': pair}})
    else:
        fields['view'].update(enum=['work', 'runs', 'unified', 'reconciliation'],
                              description=text['work.linked.agenda'])
        fields['root']['description'] = 'case-… / case:case-… / code-… / forge:code-…'
        fields['group'] = dict(type='string', enum=list(work_hand.AGENDA_GROUPS), description=text['work.agenda.group'])
    assert schema['additionalProperties'] is False
    assert set(schema['properties']) == set(fields)
    assert set(schema['required']) == set(fields if strict else original['required'])
    for key, expected in fields.items():
        if strict and key not in original['required']:
            expected = {'anyOf': [expected, {'type': 'null'}]}
        assert schema['properties'][key] == expected, (name, key, schema['properties'][key])


def feedback(protocol, wire, key):
    if protocol == 'responses':
        return next(r['output'] for r in wire['input'] if r.get('type') == 'function_call_output'
                    and r['call_id'] == key)
    if protocol == 'chat_completions':
        return next(r['content'] for r in wire['messages'] if r['role'] == 'tool' and r['tool_call_id'] == key)
    from t_two_errands_2612 import feedback as messages_result
    return messages_result(wire['messages'], key)


class ScriptedSDK:
    """Requests arrive after protocol conversion. Responses are consumed by llm.chat."""
    def __init__(self, protocol, mode, language):
        self.protocol, self.mode, self.language = protocol, mode, language
        self.calls, self.errors = [], []
        self.chat = Record(completions=self)
        self.responses = self.messages = self
        self.todo = ([('describe', dict(name='work,my_agenda'))] if mode == 'deferred' else []) + [
            ('work', dict(action='accept', goal=GOAL, next_move='Évaluer', wait_for='manual',
                          reason='Await an explicit decision', report_required=False)),
            ('my_agenda', dict(view='unified', group='paused', limit=1)),
            ('end_turn', dict(outcome='done'))]

    def create(self, **request):
        try:
            return self._answer(json.loads(json.dumps(request, allow_nan=False)))
        except Exception:
            # A runner can turn an SDK failure into a notice instead of raising.
            import traceback
            self.errors.append(traceback.format_exc())
            raise

    def _answer(self, wire):
        import agent, frame_language, llm
        self.calls.append(agent.run_context.current_run(required=True).run_id)
        assert wire['model'] == 'offline-model'
        funcs = [t.get('function', t) for t in wire['tools']]
        offered = {t['name']: t for t in funcs if 'name' in t}
        assert len(offered) == len([t for t in funcs if 'name' in t])
        system = (wire['instructions'] if self.protocol == 'responses' else
                  wire['messages'][0]['content'] if self.protocol == 'chat_completions' else
                  llm.system_text(wire['system']))
        text = frame_language.catalog(self.language)
        assert text['work.local.hint'] in system
        hosted = [t for t in wire['tools'] if t.get('type') == 'web_search']
        assert len(hosted) == int(self.mode in ('profile', 'deferred'))
        assert all('name' not in t and 'function' not in t for t in hosted)
        assert ('tool_profile' in offered) == (self.mode in ('profile', 'deferred'))
        assert ('call' in offered) == (self.mode != 'default')
        strict = self.protocol != 'anthropic'
        if self.mode == 'deferred':
            assert not set(TOOLS).intersection(offered) and 'describe' in offered
            assert 'work(action,' in system and 'my_agenda(view?' in system
            for variant in TOOLS.values():
                assert text['native.schema.' + variant + '.purpose'] in system
        else:
            for name in TOOLS:
                if self.protocol == 'responses':
                    assert offered[name]['strict'] is True
                verify_schema(name, offered[name], self.language, strict=strict)
        hand, args = self.todo.pop(0)
        if hand == 'work' and self.mode == 'deferred':
            result = feedback(self.protocol, wire, 'describe')
            for name in TOOLS:
                schema, end = json.JSONDecoder().raw_decode(result.lstrip())
                assert schema['name'] == name
                verify_schema(name, schema, self.language, strict=False)
                if name == 'my_agenda':
                    custom = dict(schema, description='Authored. ' + text['work.agenda'])
                    assert agent._hand_purpose(custom) == 'Authored.'
                result = result.lstrip()[end:]
        elif hand == 'my_agenda':
            row, _ = json.JSONDecoder().raw_decode(feedback(self.protocol, wire, 'work'))
            assert row['ok'] and row['goal'] == GOAL and row['continuity']['report_required'] is False, row
            self.wid = row['id']
        elif hand == 'end_turn':
            page, _ = json.JSONDecoder().raw_decode(feedback(self.protocol, wire, 'my_agenda'))
            assert page['ok'] and page['view'] == 'unified' and page['total'] == 1, page
            item, = page['items']
            assert item['id'] == self.wid and item['group'] == 'paused' and item['goal'] == GOAL
        name = hand
        if hand in TOOLS and self.mode == 'deferred':
            name, args = 'call', dict(name=hand, args_json=json.dumps(args))
        if strict:
            # A strict model supplies an explicit null for every omitted field.
            fields = offered[name]['parameters']['properties']
            assert args.keys() <= fields.keys()
            args = {key: args.get(key) for key in fields}
        if self.protocol == 'responses':
            call = dict(type='function_call', call_id=hand, name=name, arguments=json.dumps(args))
            return Record(status='completed', output=[call])
        if self.protocol == 'chat_completions':
            call = Record(type='function', id=hand, function=Record(name=name, arguments=json.dumps(args)))
            msg = Record(role='assistant', content=None, tool_calls=[call])
            return Record(choices=[Record(message=msg, finish_reason='tool_calls')])
        return Record(content=[Record(type='tool_use', id=hand, name=name, input=args)], stop_reason='tool_use')


def exercise(base, protocol, mode, language):
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # embedded runtime omits the script directory
    from t_two_errands_2612 import ROOT, STAMP, start
    # Keep the actual model loop; only substitute the SDK, not llm.chat.
    sys.path[:0] = [str(ROOT / p) for p in ('helene/core', 'praxis')]
    import llm
    runner = start(base, llm.chat)
    import agent, tool_profile, tool_offerings, work_store
    assert llm.BASE == base
    framework = 'anthropic' if protocol == 'anthropic' else 'openai'
    llm.save_config(dict(frameworks={framework: dict(api_mode=protocol, base_url='https://offline.invalid')},
                         roles={'voice': dict(framework=framework, model='offline-model')}))
    sdk = ScriptedSDK(protocol, mode, language)
    llm.use_test_client(sdk, framework)
    if mode in ('profile', 'deferred'):
        # Offer, but never invoke, native search alongside the local functions.
        os.environ.update(PRAXIS_WEB_SEARCH='1', PRAXIS_OPENAI_NATIVE_WEB_SEARCH='1')
    ctx = agent.ChannelContext(chat_id='window', owner=True, is_dm=True)
    catalog = agent.catalog_tools_for(ctx)
    # An owner flag alone, without a bound input, must not grant either case schema.
    assert not any(t.get('name') == 'work' for t in catalog)
    agenda, = (t for t in catalog if t.get('name') == 'my_agenda')
    assert not agenda['input_schema']['properties']
    if mode != 'default':
        os.environ['PRAXIS_TOOLS_POINTERS'] = 'on'
    if mode in ('profile', 'deferred'):
        tool_profile.initialize(base, deploy_sha='a' * 40, catalog=catalog)
        if mode == 'deferred':
            names = tool_offerings.local_function_names(agent.catalog_tools_for(ctx))
            tool_profile.change(base, action='set', scope='global', room_id='', expected_revision=1,
                                mode='pointers', native=[], known=names, pinned=names & tool_offerings.PROFILE_CORE,
                                reason='offline pointer fixture', run_id='fixture')
    processed = base / 'memory/.control/desk_inbox/processed'
    processed.mkdir(parents=True, exist_ok=True)
    note = processed / (STAMP.format(1) + '.md')
    note.write_text('# Alex\n' + GOAL, encoding='utf-8')
    with agent.frame_language.use(language):
        runner._handle_note(note, runner._read_message(note), processed)
    assert not sdk.errors, sdk.errors
    assert not sdk.todo and len(set(sdk.calls)) == 1, (sdk.todo, runner._desk.rows())
    assert agent._runs().manifest(sdk.calls[0])['status'] == 'done'
    card = work_store.card(sdk.wid)
    assert card['continuity']['source']['call_id'] == 'work' and card['continuity']['report_required'] is False


class CaseModelInputs(unittest.TestCase):
    def test_agent_wire_and_result(self):
        for protocol, mode, language in [('responses', 'default', 'fr'), ('anthropic', 'legacy', 'zh'),
                                         ('chat_completions', 'profile', 'ru'), ('responses', 'deferred', 'en')]:
            with self.subTest(protocol=protocol, mode=mode), tempfile.TemporaryDirectory(prefix='case-wire-') as home:
                env = {k: v for k, v in os.environ.items() if k.upper() in (
                    'PATH', 'WINDIR', 'SYSTEMROOT', 'SYSTEMDRIVE', 'PATHEXT', 'COMSPEC')}
                env.update({k: home for k in ('TEMP', 'TMP', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
                                               'PRAXIS_TEST_BASE', 'PRAXIS_BASE')})
                env.update(PYTHON_DOTENV_DISABLED='1', PRAXIS_TEST='1', PRAXIS_TEST_PERSIST_RUNS='1')
                done = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                                       '--offline', protocol, mode, language], env=env, cwd=home,
                                      capture_output=True, timeout=90)
                self.assertEqual(done.returncode, 0, (done.stdout + done.stderr).decode('utf-8', 'replace'))


if __name__ == '__main__':
    if sys.argv[1:2] == ['--offline']:
        assert Path.cwd().name.startswith('case-wire-') and os.environ['PRAXIS_TEST'] == '1'
        with patch('socket.socket.connect', side_effect=AssertionError('offline')) as connect:
            exercise(Path.cwd().resolve(), *sys.argv[2:])
            connect.assert_not_called()
    else:
        unittest.main()
