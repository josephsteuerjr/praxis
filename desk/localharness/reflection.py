"""The agent's own hour: reuse Praxis social_pulse state, context and intent."""
from __future__ import annotations

import copy
import json
import logging
from pathlib import Path

log = logging.getLogger("helene.reflection")
_BATCH_FIELDS = {'kind', 'goal', 'when', 'target', 'after_run'}


class Reflection:
    def __init__(self, tree):
        self.path = Path(tree)/'memory/.state/reflection.json'
        self._pulse_refused = None

    def state(self):
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(value, dict) or type(value.get('enabled')) is not bool:
                raise ValueError('Invalid reflection state')
            return {'enabled': value['enabled']}
        except FileNotFoundError:
            return {'enabled': False}
        except (OSError, ValueError):
            return {'enabled': False, 'error': 'Reflection state is unreadable. Inspect it; an explicit on/off replaces the switch.'}

    def set(self, enabled):
        from localharness.package_notice import write
        write(self.path, {'enabled': enabled})
        return self.state()

    def install(self, agent):
        if not hasattr(agent, '_helene_reflection_original'):
            agent._helene_reflection_original = (agent.TOOL_IMPL['remind_self'], agent.TOOL_IMPL['my_agenda'])
        original, agenda = agent._helene_reflection_original

        def remind_self(kind='', goal='', when='', target='', after_run='', *, alarms=None, reflection=None,
                        work_id=None, focus_note_id=None, after_forge_task=None, after_forge_agent=None,
                        after_forge_members=None):
            # Strict schemas use null for omitted options. In contrast, an empty
            # focus_note_id explicitly detaches a note; never normalize it away.
            focus = {key: value for key, value in dict(work_id=work_id, focus_note_id=focus_note_id,
                     after_forge_task=after_forge_task, after_forge_agent=after_forge_agent).items()
                     if value is not None}
            single = any((kind, goal, when, target, after_run, focus, after_forge_members is not None))
            if sum((single, alarms is not None, reflection is not None)) != 1:
                return json.dumps({'ok': False, 'error': 'Choose one: reflection, alarms, or a single kind/goal.'})
            if reflection is not None:
                if reflection not in ('on', 'off', 'status'):
                    return json.dumps({'ok': False, 'error': 'reflection: on, off or status'})
                result = self.state() if reflection == 'status' else self.set(reflection == 'on')
                return json.dumps({'ok': 'error' not in result, 'reflection': result,
                    'note': 'Your own hour, once per hour while the engine is running. No message or report is required. Stop/Pause still applies.'})
            if alarms is None:
                if after_forge_members is not None:
                    if focus or when or target or after_run or not goal or kind not in ('wake', 'window'):
                        return json.dumps({'ok': False, 'error': 'invalid_wait_fields', 'timer_created': False})
                    return original(kind=kind, goal=goal, after_forge_members=after_forge_members)
                if focus and (not goal or kind not in ('wake', 'window')
                              or any(not isinstance(v, str) or (k != 'focus_note_id' and not v.strip())
                                     for k, v in focus.items())):
                    return json.dumps({'ok': False, 'error': 'invalid_work_return'})
                return original(kind=kind, goal=goal, when=when, target=target, after_run=after_run, **focus)
            import tasks
            if (not isinstance(alarms, list) or not 1 <= len(alarms) <= 64
                    or any(not isinstance(row, dict) or set(row) - _BATCH_FIELDS
                           or any(not isinstance(v, str) and v is not None for v in row.values())
                           or row.get('kind') not in tasks.KINDS or not (row.get('goal') or '').strip() for row in alarms)):
                return json.dumps({'ok': False, 'error': 'alarms: 1..64 objects with kind and goal; optional when, target, after_run. No alarms created.'})
            if not callable(getattr(tasks, 'capture_additions', None)):
                return json.dumps({'ok': False, 'error': 'This preserved core supports single alarms only. No alarms created; use the single form or update the core.'})
            results = []
            for index, row in enumerate(alarms):
                uncertain = False
                with tasks.capture_additions() as created:
                    try:
                        note = original(**{k: v for k, v in row.items() if v is not None})
                    except Exception as exc:
                        note = 'Alarm creation raised ' + type(exc).__name__
                        uncertain = True
                outcome = 'created' if created else 'unknown' if uncertain else 'refused'
                results.append({'index': index, 'ok': bool(created), 'outcome': outcome, 'ids': created, 'note': note})
            return json.dumps({'ok': all(row['ok'] for row in results), 'results': results,
                'note': 'Keep created IDs; retry only refused items. For unknown outcomes inspect my_agenda before retrying.'}, ensure_ascii=False)

        def my_agenda(view=None, *, root=None, cursor=None, limit=None, group=None, run_prefix=None):
            # Strict schemas send nulls for omitted options. Keep structured pages
            # (including refusals) intact; only the old schedule is free text.
            args = {k: v for k, v in dict(view=view, root=root, cursor=cursor, limit=limit,
                                          group=group, run_prefix=run_prefix).items() if v is not None}
            if args:
                # Never drop an explicit filter on resume with an older core,
                # including one that supports views but predates these filters.
                import inspect
                params = inspect.signature(agenda).parameters
                if 'view' not in params or args.keys() - params.keys():
                    return json.dumps({'ok': False, 'error': 'case_protocol_unavailable'})
                return agenda(**args)
            return agenda() + '\nReflection: ' + json.dumps(self.state())

        agent.TOOL_IMPL['remind_self'] = remind_self
        agent.TOOL_IMPL['my_agenda'] = my_agenda
        if isinstance(getattr(agent, 'HAND_PURPOSE', None), dict):
            agent.HAND_PURPOSE.update(remind_self='мой час рефлексии on/off или план конкретных будильников одним пакетом',
                                      my_agenda='мои намеченные возвращения и состояние рефлексии')
        from edition_tools import TOOL_LISTS
        seen = set()
        for attr in (*TOOL_LISTS, 'REMIND_SELF_TOOL'):
            value = getattr(agent, attr, [])
            for tool in ([value] if isinstance(value, dict) else value):
                if not isinstance(tool, dict) or id(tool) in seen:
                    continue
                if tool.get('name') == 'my_agenda' and not tool.get('input_schema', {}).get('properties'):
                    tool['description'] = 'My planned returns and the durable reflection on/off state; check actual execution separately.'
                    english = getattr(agent, 'tool_text_en', None)
                    if english is not None:
                        english.EN['my_agenda'] = {'d': tool['description']}
                        english.POINTER_PURPOSE['my_agenda'] = 'my scheduled returns and reflection on/off state'
                if tool.get('name') != 'remind_self':
                    continue
                seen.add(id(tool))
                before = copy.deepcopy(tool)
                schema = tool['input_schema']
                item = copy.deepcopy(schema)
                item['properties'] = {name: value for name, value in item['properties'].items()
                                      if name in _BATCH_FIELDS}
                item['required'] = ['kind', 'goal']
                item['additionalProperties'] = False
                schema['required'] = []
                schema['properties']['alarms'] = {'type': 'array', 'minItems': 1, 'maxItems': 64, 'items': item}
                schema['properties']['reflection'] = {'type': 'string', 'enum': ['on','off','status']}
                tool['description'] = (
                    'Plan your own time. Choose ONE form: reflection="on"/"off"/"status" for your own hourly '
                    'reflection (no external cause or owner permission needed); alarms=[{kind,goal,when,...},...] '
                    'to plan several concrete returns in one call; or kind/goal/when for one alarm. '
                    'Reflection is your own hour to think, explore, work, review open intentions or stay silent; '
                    'no message or report is required. Use alarms for specific future steps, not a chain of '
                    'alarms to simulate reflection. Batch receipts identify each created alarm; retry refused items only; '
                    'for unknown outcomes inspect my_agenda before retrying. '
                    'kind=wake for a normal turn with communication available; window for focus; message/email '
                    'for a fresh decision at the deadline (never automatic sending); note for a reminder. '
                    'when: ISO datetime, in 30m, tomorrow 10:00, daily 09:00, every 4h. '
                    'target for a recipient; after_run waits for a durable run to finish. my_agenda lists plans; '
                    'unschedule removes an alarm by ID. Stop/Pause suspends autonomous wakes.')
                language = getattr(agent, 'tool_language', None)
                if (language and hasattr(language, 'accepts_variant') and language.accepts_variant(before)
                        and 'native.alarms.schedule' in language.frame_language.catalog('en')):
                    descriptions = [{'path': ['description'], 'key': 'native.alarms.schedule'}]
                    for key, suffix in (('work_id', 'work'), ('after_forge_task', 'child')):
                        if key in schema['properties']:
                            descriptions.append({'path': ['input_schema', 'properties', key, 'description'],
                                                 'key': 'native.alarms.' + suffix})
                    for key in item['properties']:
                        path = ['input_schema', 'properties', key, 'description']
                        template = language.description_template(before, path)
                        if template:
                            descriptions.append({'path': ['input_schema', 'properties', 'alarms', 'items',
                                                          'properties', key, 'description'], **template})
                    language.register_variant(before, tool, descriptions=descriptions)
                english = getattr(agent, 'tool_text_en', None)
                if english is not None:
                    english.EN['remind_self'] = {**english.EN.get('remind_self', {}), 'd': tool['description']}
                    english.POINTER_PURPOSE['remind_self'] = 'my own hourly reflection on/off or a batch of concrete alarms'

    def tick(self, invoke):
        if not self.state()['enabled']:
            return
        import appetite
        import heartbeat
        import social_pulse
        if appetite.background_hold():
            return
        sleep = heartbeat.parse_hours(__import__('os').getenv('PRAXIS_SLEEP_WINDOW', '4-6'))
        if heartbeat.hour_in(heartbeat.local_now().hour, sleep):
            return
        # Журнал импульса (memory/.state/social_pulse.json) ядро с испорченным файлом не
        # обнуляет, а отказывает: не доказаны времена, значит час не начинается. Отказ
        # повторялся бы каждые полминуты с целым трейсеком; называем его один раз.
        try:
            pulse_id = social_pulse.begin()
        except ValueError as exc:
            refusal = type(exc).__name__ + ': ' + str(exc)
            if self._pulse_refused != refusal:
                self._pulse_refused = refusal
                log.error("свой час не начинается: журнал импульса не прочитался (%s). Файл %s не "
                          "обнуляется — починить или убрать его, час продолжится сам",
                          refusal, getattr(social_pulse, 'STATE_PATH', ''))
            return
        self._pulse_refused = None
        if pulse_id is None:
            return
        try:
            import telegram_followups
            import mailroom
            context = heartbeat.window_context(include_pacing=False)
            context = '\n\n'.join(x for x in (social_pulse.observability(pulse_id), context,
                                              telegram_followups.LEDGER.context()) if x)
            seen = social_pulse.mailbox_seen()
            mailbox_hashes = [str(entry['hash']) for entry in mailroom.list_open()
                              if entry.get('hash') and entry['hash'] not in seen][:12]
            mailbox_index = mailroom.index_block(12, exclude_hashes=seen)
            with social_pulse.active(pulse_id):
                result = invoke(pulse_id, social_pulse.goal(context), mailbox_index=mailbox_index)
            if result == 'deferred':
                social_pulse.defer(pulse_id, detail='another authored turn is active')
            else:
                social_pulse.finish(pulse_id, ok=result in ('silent', 'done'), detail='own hour returned: ' + str(result),
                                    mailbox_hashes=mailbox_hashes)
        except Exception:
            social_pulse.finish(pulse_id, ok=False, detail='own hour failed; see runner log')
            raise
