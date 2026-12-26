"""Incoming MIME → local mailbox → agent and owner preview. No real mail or Telegram."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from email.message import EmailMessage
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import agent
import frame_language as frame
import mailer
import mailroom
import mailroom_bot as bot
import run_manager


class IncomingMail(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.config = self.root / 'config.json'
        stack.enter_context(patch.dict(os.environ, {
            'HELENE_CONFIG': str(self.config), 'PRAXIS_EMAIL_ADDR': 'owner@example.invalid',
            'PRAXIS_EMAIL_PASS': 'fake', 'PRAXIS_IMAP_HOST': 'imap.example.invalid',
        }))
        stack.enter_context(patch.object(mailroom, 'MAILBOX', self.root / 'mailbox.json'))
        stack.enter_context(patch.object(mailer.ssl, 'create_default_context', return_value=None))
        self.imap = stack.enter_context(patch.object(mailer, 'IMAP4_SSL')).return_value
        self.imap.search.return_value = ('OK', [b'1'])
        self.smtp = stack.enter_context(patch.object(mailer, 'SMTP_SSL'))
        self.addCleanup(self.smtp.assert_not_called)
        self.languages('zh', 'fr')

    def languages(self, ui, language):
        self.config.write_text(json.dumps({'lang': ui, 'agent': {'frame_language': language}}),
                               encoding='utf-8')

    def inbox(self, raw):
        self.imap.fetch.return_value = ('OK', [(b'1 (RFC822)', raw)])

    def test_html_body_survives_mixed_related_and_nested_attachments(self):
        self.inbox(
            b'From: Sender <person@example.invalid>\r\nSubject: literal {body} $&\r\n'
            b'Message-ID: <mail-1@example.invalid>\r\nContent-Type: multipart/mixed; boundary=m\r\n\r\n'
            b'--m\r\nContent-Type: text/plain; name=notes.txt\r\n\r\nHIDDEN-filename\r\n'
            b'--m\r\nContent-Type: text/plain\r\nContent-Disposition: attachment\r\n\r\nHIDDEN-plain\r\n'
            b'--m\r\nContent-Type: multipart/mixed; boundary=n\r\n'
            b'Content-Disposition: attachment; filename=box.mime\r\n\r\n'
            b'--n\r\nContent-Type: text/plain\r\n\r\nHIDDEN-nested\r\n--n--\r\n'
            b'--m\r\nContent-Type: message/rfc822\r\n\r\nSubject: Fwd\r\n\r\nHIDDEN-forward\r\n'
            b'--m\r\nContent-Type: multipart/related; boundary=r; start="<root>"\r\n\r\n'
            b'--r\r\nContent-Type: text/plain\r\nContent-ID: <part>\r\n\r\nHIDDEN-resource\r\n'
            b'--r\r\nContent-Type: text/html\r\nContent-ID: <root>\r\n\r\n'
            b'<style>HIDDEN-css</style><script>HIDDEN-js</script><p>R&amp;D</p>'
            b'<img alt="diagram" src="https://example.invalid/pixel">'
            b'<a href="https://example.invalid/path">Link</a>\r\n--r--\r\n--m--\r\n')
        with patch('socket.socket.connect', side_effect=AssertionError('network')) as connect:
            fetched, = mailer.fetch()
            connect.assert_not_called()
        self.assertIn('R&D', fetched['body'])
        self.assertIn('diagram', fetched['body'])
        self.assertIn('Link (https://example.invalid/path)', fetched['body'])
        self.assertEqual(fetched['content_kind'], 'html')
        self.assertFalse(fetched['body_truncated'])
        self.assertEqual(fetched['body_chars'], len(fetched['body']))
        self.assertEqual(fetched['attachments'], ['notes.txt', 'box.mime'])
        entry, = mailroom.ingest([fetched])
        read = agent.TOOL_IMPL['mail_read'](hash=entry['hash'])
        self.assertIn('literal {body} $&', read)
        self.assertIn(fetched['body'], read)
        self.assertIn(frame.text('mail.result.attachment_names', names='["notes.txt", "box.mime"]'), read)
        for absent in ('HIDDEN', 'pixel', '<p>'):
            self.assertNotIn(absent, read)
        self.assertEqual(mailroom.ingest(mailer.fetch()), [])

    def test_storage_cutoff_and_preview_are_distinct_across_language_axes(self):
        msg = EmailMessage()
        msg['Message-ID'] = '<mail-2@example.invalid>'
        msg['Subject'] = 'Тема {title}'
        original = '文' * 11999 + ' ' + 'tail-not-saved'
        msg.set_content(original, cte='base64')
        msg.add_alternative('<b>NOT-PLAIN</b>', subtype='html')
        msg.add_attachment('NOT-THE-BODY', filename='résumé.txt')
        self.inbox(msg.as_bytes())
        saved, = mailroom.ingest(mailer.fetch())
        entry = mailroom.get(saved['hash'])
        self.assertEqual(entry['body'], original[:12000])
        self.assertEqual(entry['content_kind'], 'plain')
        self.assertTrue(entry['body_truncated'])
        self.assertEqual(entry['body_chars'], len(original))
        self.assertEqual(entry['attachments'], ['résumé.txt'])
        for ui, language in [('zh', 'fr'), ('fr', 'en'), ('en', 'ru'), ('ru', 'zh')]:
            with self.subTest(ui=ui, language=language):
                self.languages(ui, language)
                expected = frame.text('mail.result.body_clipped', kept=12000, total=len(original))
                result = agent.TOOL_IMPL['mail_read'](hash=entry['hash'])
                inline = run_manager.RunManager._inline_text(result, agent._tool_inline_chars())
                self.assertTrue(inline['truncated'])
                self.assertIn(expected, agent._result_for_model({'inline': inline}))
                with patch.object(agent.llm, 'configured', return_value=True), \
                        patch.object(agent, '_voice', return_value='') as voice:
                    agent.compose_mail_reply(entry['hash'])
                for text in (result, agent.TOOL_IMPL['check_email'](), voice.call_args.args[0]):
                    self.assertIn(expected, text)
                    self.assertIn('résumé.txt', text)
                    self.assertIn('Тема {title}', text)
                    self.assertNotIn('tail-not-saved', text)
                card = bot._preview(entry)
                self.assertEqual(card['preview'], '文' * 199 + '…')
                self.assertTrue(card['preview_truncated'])
                self.assertTrue(card['body_truncated'])
                self.assertEqual(card['body_chars'], len(original))
                self.assertNotIn('body', card)
                notice = bot._mail_notice(entry)
                with frame.use(ui):
                    self.assertIn(frame.text('mail.result.body_clipped', kept=12000, total=len(original)), notice)
                    self.assertIn(frame.text('mail.result.preview_cut'), notice)
                    self.assertIn(frame.text('mail.result.preview_names', count=1), notice)
                self.assertNotIn('résumé.txt', notice)
                self.assertNotIn(expected, notice)

    def test_poll_sends_one_bounded_preview_for_two_polls_no_external_link_preview(self):
        msg = EmailMessage()
        msg['Message-ID'] = '<mail-3@example.invalid>'
        msg.set_content('<p>https://example.invalid/</p>' + 'x' * 230 + 'not-in-preview', subtype='html')
        self.inbox(msg.as_bytes())
        transport = AsyncMock()
        with patch.object(bot.asyncio, 'sleep', side_effect=[None, asyncio.CancelledError()]):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(bot._poll(transport))
        self.assertEqual(self.imap.fetch.call_count, 2)
        transport.send_message.assert_awaited_once()
        call = transport.send_message.await_args
        self.assertTrue(call.kwargs['link_preview_options'].is_disabled)
        notice = call.args[1]
        self.assertIn('https://example.invalid/', notice)
        self.assertNotIn('not-in-preview', notice)
        with frame.use('zh'):
            self.assertIn(frame.text('mail.result.preview_cut'), notice)
            self.assertIn(frame.text('mail.result.no_subject'), notice)
        entry, = mailroom.list_open()
        self.assertFalse(entry['body_truncated'])
        self.assertIn('not-in-preview', agent.tool_mail_read(entry['hash']))

    def test_legacy_1500_char_entry_is_not_rewritten_or_asserted_complete(self):
        mailroom._save({'old': {'hash': 'old', 'body': 'x' * 1500}})
        original = mailroom.MAILBOX.read_bytes()
        self.assertIn(frame.text('mail.result.legacy_limit'), agent.tool_mail_read('old'))
        self.assertIsNone(bot._preview(mailroom.get('old'))['body_truncated'])
        self.assertEqual(mailroom.MAILBOX.read_bytes(), original)

    def test_complete_text_at_cap_and_missing_subject_use_one_interface_setting(self):
        msg = EmailMessage()
        msg.set_content('x' * 12000)
        self.inbox(msg.as_bytes())
        entry, = mailroom.ingest(mailer.fetch())
        self.assertFalse(entry['body_truncated'])
        self.assertEqual(entry['body_chars'], 12000)
        self.assertEqual(mailroom.body_extent(entry), '')
        with patch.object(bot.interface_language, 'language', side_effect=['en', 'fr']) as select:
            notice = bot._mail_notice(entry)
            select.assert_called_once()
        with frame.use('en'):
            self.assertIn(frame.text('mail.result.no_subject'), notice)
            self.assertIn(frame.text('mail.result.preview_cut'), notice)
        self.assertEqual(frame.language(), 'fr')
