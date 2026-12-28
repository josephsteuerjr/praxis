"""Mail is a deliberate read, not a side effect of spelling; rights match the turn."""
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import agent
import mailroom
import tool_text_en


class PresentMail(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            'PRAXIS_AUTO_RECALL_K': '0', 'PRAXIS_DOSSIER_ALL': 'off',
            'PRAXIS_FRAME_EPOCH': 'off', 'PRAXIS_TOOLS_POINTERS': 'off',
            'PRAXIS_CONTEXT_BUDGET': '0', 'PRAXIS_FRAME_HEAD_STABLE': 'off',
        }))
        self.enterContext(patch.object(mailroom, 'MAILBOX', root / 'mailbox.json'))
        self.enterContext(patch.object(agent.mailer, 'configured', return_value=True))
        for name in ('_persona_text', 'build_state_block', 'build_state_evidence_block',
                     '_active_desires_block', '_participant_memory_block', 'read_summary',
                     '_memory_navigation_hint', '_recall_block'):
            self.enterContext(patch.object(agent, name, return_value=''))
        box = {'xxx' + ch: {'hash': 'xxx' + ch, 'status': 'new', 'subject': f'TOPIC_PROBE_{i:02}',
                            'body': f'BODY_PROBE_{i:02}', 'from': 'SENDER_PROBE'}
               for i, ch in enumerate('abcdefghijklm')}
        mailroom.MAILBOX.write_text(json.dumps(box), encoding='utf-8')
        self.dm = agent.ChannelContext(chat_id='101', principal_id='101', owner=True)
        self.mail = agent.ChannelContext(principal_id=agent.PRAXIS_SELF_PRINCIPAL,
                                         _scope_override='owner', unattended_mail=True)

    def turn(self, ctx):
        with patch.object(agent, '_terminal_tool_loop', return_value='ok') as loop:
            agent._voice_impl(ctx.origin_text or 'probe', [], None, ctx=ctx)
        sent = loop.call_args.kwargs
        return (json.dumps(sent['system'], ensure_ascii=False),
                json.dumps(sent['messages'], ensure_ascii=False),
                {t['name']: t for t in sent['tools'] if t.get('name')})

    def test_words_in_chat_never_select_letters(self):
        for ctx in (self.dm, replace(self.dm, is_dm=False, owner=False, chat_id='-100123')):
            for text in ('Как устроен IMAP в mailroom?', 'почти готово', 'ящик стола',
                         'что там в почте?', 'mail_read(hash="#index")'):
                with self.subTest(dm=ctx.is_dm, text=text):
                    system, messages, tools = self.turn(replace(ctx, origin_text=text))
                    for marker in ('SENDER_PROBE', 'TOPIC_PROBE_', 'BODY_PROBE_', 'manage_mail',
                                   'Приедет сам', 'писем в ящике: 12'):
                        self.assertNotIn(marker, system + messages)
                    self.assertIn('ЛОКАТОР', messages)
                    self.assertIn('#index', messages)
                    self.assertIn('#index', tools['mail_read']['description'])
                    self.assertIn('send_email', tools)

    def test_explicit_read_is_the_local_bounded_index_then_one_letter(self):
        for mode in ('on', 'off'):
            with patch.dict(os.environ, {'PRAXIS_TOOLS_EN': mode}):
                tools = {t['name']: t for t in agent.catalog_tools_for(self.dm) if t.get('name')}
                self.assertIn('#index', tools['mail_read']['description'])
                self.assertNotIn('outbound advisor', tools['search_private_messages']['description'])
                self.assertNotIn('outbound-советник', tools['search_private_messages']['description'])
        self.assertEqual(tool_text_en.coverage([agent.SEARCH_PRIVATE_MESSAGES_TOOL,
                                               agent.MAIL_READ_TOOL])['stale_translations'], [])
        read = agent.TOOL_IMPL['mail_read']
        with patch.object(agent.mailer, 'fetch', side_effect=AssertionError('no IMAP')):
            with patch.object(mailroom, 'get', side_effect=AssertionError('not a letter')):
                listing = read(hash='#index')
            self.assertIn(mailroom.index_block(), listing)
            self.assertEqual(listing.count('TOPIC_PROBE_'), 12)
            self.assertNotIn('BODY_PROBE_', listing)
            self.assertIn('BODY_PROBE_00', read(hash='xxxa'))
            self.assertIn('Нет письма', read(hash='xxxx'))
            mailroom.MAILBOX.write_text('{}', encoding='utf-8')
            self.assertIn('нет', read(hash='#index').lower())

    def test_mail_event_still_gets_lower_role_index_and_only_its_two_tools(self):
        self.assertNotIn('every tool', agent._mail_event_frame('connected'))
        with patch.dict(os.environ, {'PRAXIS_TOOLS_POINTERS': 'on'}):
            system, messages, tools = self.turn(self.mail)
        self.assertIn('TOPIC_PROBE_00', messages)
        self.assertNotIn('TOPIC_PROBE_', system)
        self.assertNotIn('BODY_PROBE_', system + messages)
        self.assertEqual(set(tools), {'mail_read', 'mail_draft_reply'})
        for misleading in ('You have the tools `shell`', 'send_email', 'только ею', 'h.hand(',
                           'Мои руки — указатель'):
            self.assertNotIn(misleading, system)
        token = agent._TURN_CHANNEL.set(self.mail)
        try:
            self.assertNotIn('TOPIC_PROBE_', agent.tool_mail_read('#index'))
            self.assertIn('BODY_PROBE_00', agent.tool_mail_read('xxxa'))
        finally:
            agent._TURN_CHANNEL.reset(token)

    def test_pulse_selection_does_not_mean_exposure(self):
        pulse = replace(self.mail, unattended_mail=False, mailbox_index_override='- PULSE_PROBE')
        with patch.object(agent, '_mailbox_index', side_effect=AssertionError('no second selection')):
            system, messages, _ = self.turn(pulse)
            self.assertIn('ЛОКАТОР', messages)
            self.assertNotIn('PULSE_PROBE', messages + system)
            _, messages, _ = self.turn(replace(pulse, mailbox_index_override=''))
            self.assertNotIn('ПОЧТОВЫЙ ЯЩИК', messages)

    def test_explicit_legacy_full_frame_keeps_index_out_of_system(self):
        with patch.dict(os.environ, {'PRAXIS_DOSSIER_ALL': '1'}):
            system, messages, _ = self.turn(self.dm)
        self.assertIn('TOPIC_PROBE_00', messages)
        self.assertNotIn('TOPIC_PROBE_', system)

    def test_no_personal_grant_is_promised_or_required_for_praxis(self):
        guest = replace(self.dm, owner=False, known=False)
        _, _, tools = self.turn(guest)
        description = tools['computer']['description']
        self.assertNotIn('has an owner-issued grant', description)
        self.assertIn('sovereign-only', description)
        token = agent._TURN_CHANNEL.set(guest)
        try:
            self.assertEqual(agent._computer_actor(), agent.PRAXIS_SELF_PRINCIPAL)
            self.assertTrue(agent._computer_allowed('computer.apps'))
        finally:
            agent._TURN_CHANNEL.reset(token)

    def test_disclosure_is_not_delegated_to_a_nonexistent_advisor(self):
        for ctx in (self.dm, replace(self.dm, owner=False, family=True),
                    replace(self.dm, owner=False, known=False)):
            system, _, _ = self.turn(ctx)
            self.assertIn('credentials', system)
            self.assertIn('You decide what to share', system)
            for claim in ('приватки проверяется', 'human-owner-only tools',
                          'Only Yegor can admit', 'private material, credentials or raw'):
                self.assertNotIn(claim, system)
