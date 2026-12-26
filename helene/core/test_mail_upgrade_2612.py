"""Hélène incoming mail compatibility. All messages and transport are synthetic."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from email.message import EmailMessage
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import agent
import mailer
import mailroom
import mailroom_bot


_SENDER = 'Sender <sender@example.invalid>'
_DATE = 'Tue, 15 Dec 2026 12:00:00 +0000'
_HEADERS = f'From: {_SENDER}\r\nSubject: Same\r\nDate: {_DATE}\r\n'.encode('ascii')


class MailUpgrade(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {
            'HELENE_CONFIG': str(root / 'config.json'), 'PRAXIS_EMAIL_ADDR': 'owner@example.invalid',
            'PRAXIS_EMAIL_PASS': 'fake', 'PRAXIS_IMAP_HOST': 'imap.example.invalid',
        }))
        stack.enter_context(patch.object(mailroom, 'MAILBOX', root / 'mailbox.json'))
        stack.enter_context(patch.object(mailer.ssl, 'create_default_context', return_value=None))
        self.imap = stack.enter_context(patch.object(mailer, 'IMAP4_SSL')).return_value
        self.imap.search.return_value = ('OK', [b'1'])
        smtp = stack.enter_context(patch.object(mailer, 'SMTP_SSL'))
        self.addCleanup(smtp.assert_not_called)

    def receive(self, raw):
        self.imap.fetch.return_value = ('OK', [(b'1 (RFC822)', _HEADERS + raw)])
        msg, = mailer.fetch()
        return msg

    def old_entry(self, body, status='sent'):
        # Before this upgrade: stripped 1500 chars at fetch, first 200 in the key,
        # stripped again at storage. No MIME metadata or raw-message fingerprint.
        body = body.strip()[:1500]
        key_text = '|'.join((_SENDER, 'Same', _DATE, body[:200]))
        entry = {'hash': 'old2', 'key': 'sha:' + hashlib.sha1(key_text.encode()).hexdigest()[:16],
                 'msg_id': '', 'from': _SENDER, 'subject': 'Same', 'date': _DATE,
                 'body': body.strip(), 'status': status, 'draft': 'Edited by owner',
                 'owner_note': 'Retain this too'}
        mailroom._save({'old2': entry})
        return entry

    def test_legacy_html_does_not_notify_again_or_rewrite_owner_state(self):
        self.old_entry('<p>Hello</p>', 'rejected')
        before = mailroom.MAILBOX.read_bytes()
        msg = self.receive(b'Content-Type: text/html\r\n\r\n<p>Hello</p>\r\n')
        self.assertEqual(msg['body'], 'Hello')
        self.assertNotIn('<p>', repr(msg))
        bot = AsyncMock()
        with patch.object(mailroom_bot.asyncio, 'sleep', side_effect=[None, asyncio.CancelledError()]):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(mailroom_bot._poll(bot))
        self.assertEqual(self.imap.fetch.call_count, 3)
        bot.send_message.assert_not_awaited()
        self.assertEqual(mailroom.MAILBOX.read_bytes(), before)

    def test_plain_code_retains_layout_in_live_result_and_stored_body(self):
        code = '    if x:\n\tprint("a  b")  \n\n\n    return x'
        message = EmailMessage()
        message.set_content(code, cte='quoted-printable')
        message.add_alternative('<p>Other</p>', subtype='html')
        fetched = self.receive(message.as_bytes())
        self.assertEqual(fetched['body'], code)
        self.assertEqual(fetched['body_chars'], len(code))
        self.assertIn(code, agent.tool_check_email())
        self.assertFalse(mailroom.MAILBOX.exists())  # Direct check is not polling.
        saved, = mailroom.ingest([fetched])
        self.assertIn(code, agent.tool_mail_read(saved['hash']))

    def test_old_plain_alternative_matches_before_line_ending_conversion(self):
        self.old_entry('def f():\r\n    return 3')
        fetched = self.receive(b'Content-Type: multipart/alternative; boundary=a\r\n\r\n'
                               b'--a\r\nContent-Type: text/plain\r\n\r\ndef f():\r\n    return 3\r\n'
                               b'--a\r\nContent-Type: text/html\r\n\r\n<p>f</p>\r\n--a--\r\n')
        self.assertEqual(mailroom.ingest([fetched]), [])

    def test_no_match_by_preview_or_normalized_text(self):
        prefix = '<p>' + 'a' * 210 + '</p>'
        old = self.old_entry(prefix + '<b>A</b>')
        data = [self.receive(b'Content-Type: text/html\r\n\r\n' + (prefix + suffix).encode())
                for suffix in ('<b>A</b>', '<i>A</i>', '<b>B</b>')]
        self.assertEqual(data[0]['body'], data[1]['body'])
        self.assertEqual([row['body'] for row in mailroom.ingest(data)],
                         [data[1]['body'], data[2]['body']])
        self.assertEqual(mailroom.ingest(data), [])
        self.assertEqual(mailroom.get('old2'), old)

    def test_new_no_id_mail_deduplicates_wire_not_clipped_body(self):
        data = [self.receive(b'\r\n' + b'x' * 12000 + suffix) for suffix in (b'A', b'B')]
        self.assertEqual(data[0]['body'], data[1]['body'])
        saved = mailroom.ingest(data + data)
        self.assertEqual(len(saved), 2)
        self.assertNotEqual(saved[0]['key'], saved[1]['key'])
        self.assertEqual(mailroom.ingest(data), [])

    def test_empty_old_multipart_body_is_not_identity_evidence(self):
        old = self.old_entry('')
        items = [self.receive(b'Content-Type: multipart/mixed; boundary=a\r\n\r\n'
                              b'--a\r\nContent-Type: text/html\r\n\r\n' + body + b'\r\n--a--\r\n')
                 for body in (b'<p>A</p>', b'<p>B</p>')]
        self.assertEqual([row['body'] for row in mailroom.ingest(items)], ['A', 'B'])
        self.assertEqual(mailroom.ingest(items), [])
        self.assertEqual(mailroom.get('old2'), old)

    def test_legacy_prefix_or_first_part_alone_cannot_hide_new_content(self):
        for previous, raw in [
            ('x' * 1500, b'\r\n' + b'x' * 1500 + b'unseen'),
            ('first', b'Content-Type: multipart/alternative; boundary=a\r\n\r\n'
                      b'--a\r\nContent-Type: text/plain\r\n\r\nfirst\r\n'
                      b'--a\r\nContent-Type: text/plain\r\n\r\nunseen\r\n--a--\r\n'),
        ]:
            with self.subTest(length=len(previous)):
                old = self.old_entry(previous)
                fetched = self.receive(raw)
                entry, = mailroom.ingest([fetched])
                self.assertIn('unseen', entry['body'])
                self.assertEqual(mailroom.ingest([fetched]), [])
                self.assertEqual(mailroom.get('old2'), old)
