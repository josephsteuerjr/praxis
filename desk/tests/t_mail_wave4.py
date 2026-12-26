"""Exercise real imaplib framing against an in-memory, read-only INBOX."""
from contextlib import ExitStack
from io import BytesIO
import imaplib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import mailer
import mailroom
from localharness.mail_pilot import MailPilot


class OfflineIMAP(imaplib.IMAP4):
    def __init__(self, server):
        self.server = server
        super().__init__()

    def open(self, *args):
        self.wire = BytesIO(b'* OK offline\r\n')

    # IMAP4.file is read-only in the bundled Python 3.14. Supply the byte
    # transport through the public hooks, keeping imaplib's parser intact.
    def read(self, size):
        return self.wire.read(size)

    def readline(self):
        return self.wire.readline()

    def shutdown(self):
        self.wire.close()

    def send(self, data):
        tag, command = data.rstrip().split(b' ', 1)
        s = self.server
        if command == b'CAPABILITY':
            reply = b'* CAPABILITY IMAP4rev1\r\n'
        elif command.startswith(b'LOGIN '):
            reply = b''
        elif command == b'EXAMINE INBOX':
            reply = b'* %d EXISTS\r\n* OK [UIDVALIDITY %d] stable\r\n' % (len(s.uids), s.validity)
        elif command.startswith(b'UID SEARCH '):
            start, end = map(int, command.split()[2].split(b':'))
            assert 1 <= start <= end <= len(s.uids) and end - start < 12
            s.probes += 1
            reply = b'* SEARCH ' + b' '.join(str(i).encode() for i in reversed(s.uids[start-1:end])) + b'\r\n'
            if s.expunge:
                reply += b'* 1 EXPUNGE\r\n'
        elif command.startswith(b'UID FETCH ') and command.endswith(b' (UID BODY.PEEK[])'):
            uid = int(command.split()[2])
            s.fetched.append(uid)
            seq = s.uids.index(uid) + 1
            raw = s.raw.get(uid, b'Subject: %d\r\n\r\nfixture' % uid)
            if uid == s.missing:
                reply = b''  # tagged OK but no literal
            elif uid % 2:
                reply = b'* %d FETCH (BODY[] {%d}\r\n%s FLAGS () UID %d)\r\n' % (seq, len(raw), raw, uid+s.offset)
            else:
                reply = b'* %d FETCH (UID %d FLAGS (\\Seen) BODY[] {%d}\r\n%s)\r\n' % (seq, uid+s.offset, len(raw), raw)
            if s.reset:
                reply += b'* OK [UIDVALIDITY 26] reset\r\n'
        elif command == b'LOGOUT':
            reply = b'* BYE done\r\n'
        else:
            raise AssertionError(command)
        self.wire = BytesIO(reply + tag + b' OK done\r\n')


class MailCatchUp(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.cursor = self.root/'memory/.control/inbox-cursor.json'
        stack.enter_context(patch.object(mailroom, 'MAILBOX', self.root/'memory/mailbox.json'))
        stack.enter_context(patch.dict(os.environ, {
            'HELENE_MAIL_POLL': '1', 'PRAXIS_EMAIL_ADDR': 'local@example.invalid',
            'PRAXIS_EMAIL_PASS': 'fixture-only', 'PRAXIS_IMAP_HOST': 'imap.example.invalid',
            'HELENE_CONFIG': str(self.root/'config.json')}))
        self.server = SimpleNamespace(uids=[], validity=23, fetched=[], probes=0,
                                      expunge=False, missing=None, offset=0, reset=False, raw={})
        stack.enter_context(patch.object(mailer.ssl, 'create_default_context', return_value=None))
        self.connect = stack.enter_context(patch.object(mailer, 'IMAP4_SSL',
                                          side_effect=lambda *a, **kw: OfflineIMAP(self.server)))
        smtp = stack.enter_context(patch.object(mailer, 'SMTP_SSL'))
        self.addCleanup(smtp.assert_not_called)
        self.owner = Mock(return_value='local-profile')
        clock = SimpleNamespace(continuity=SimpleNamespace(owner_stamp=self.owner),
                                admits_owner=lambda *args: True)
        self.agent = SimpleNamespace(mailer=mailer, mailroom=mailroom,
            _helene_continuity=SimpleNamespace(alarm_clock=clock),
            run_context=SimpleNamespace(current_run=lambda: True),
            _TURN_CHANNEL=SimpleNamespace(get=lambda: SimpleNamespace(scope='owner')))
        self.control = SimpleNamespace(paused=lambda: False, stopped=lambda: False)
        self.restart()

    def restart(self):
        self.pilot = MailPilot(self.agent, self.root, self.control, restarting=lambda: False)

    def poll(self):
        self.server.fetched.clear()
        self.server.probes = 0
        self.pilot.poll()
        self.assertLessEqual(self.server.probes, 34)
        self.assertLessEqual(len(self.server.fetched), 12)
        return self.pilot.last_poll

    def test_initial_limit_then_sparse_burst_with_expunges_restart_and_local_pages(self):
        s = self.server
        s.uids = list(range(1, 20001))
        self.assertEqual(self.poll()['before_start'], 19988)
        first = s.uids[-12:]
        self.assertEqual(s.fetched, first)
        s.uids = s.uids[200:]
        burst = list(range(4000000001, 4000000030))
        s.uids.extend(burst)
        for n, left in enumerate([17, 5, 0]):
            self.restart()
            result = self.poll()
            self.assertEqual(result['remaining'], left)
            self.assertEqual(s.fetched, burst[12*n:12*n+12])
            self.assertEqual(result['added'], len(s.fetched))
        self.assertEqual(self.poll()['fetched'], 0)
        page = json.loads(self.pilot.tool(action='inbox'))
        subjects = []
        while True:
            subjects.extend(int(item['subject']) for item in page['items'])
            if not page['more']:
                break
            page = json.loads(self.pilot.tool(**page['next']))
        self.assertCountEqual(subjects, first + burst)
        self.assertEqual(json.loads(self.pilot.tool(action='inbox',id='absent'))['error'],
                         'inbox_cursor_not_found')

    def test_empty_setup_and_no_progress_on_expunge_or_wrong_literal(self):
        self.assertEqual(self.poll()['added'], 0)
        before = self.cursor.read_bytes()
        self.server.uids = list(range(1, 16))
        for key, value in (('expunge', True), ('offset', 1), ('reset', True)):
            with patch.object(self.server, key, value), self.assertRaises(imaplib.IMAP4.error):
                self.poll()
            self.assertEqual(self.cursor.read_bytes(), before)
            self.assertIn('error', self.pilot.last_poll)
        self.assertEqual(self.poll()['remaining'], 3)
        self.assertEqual(self.server.fetched, list(range(1, 13)))

    def test_first_failed_fetch_does_not_shift_boundary_on_retry(self):
        s = self.server
        s.uids = list(range(1, 16))
        s.missing = 7
        with self.assertRaises(imaplib.IMAP4.error):
            self.poll()
        self.restart()
        s.missing = None
        s.uids.extend(range(16, 36))
        self.assertEqual(self.poll()['remaining'], 20)
        self.assertEqual(s.fetched, list(range(4, 16)))

    def test_disk_failure_then_replay_preserves_draft_and_upgrade(self):
        self.poll()
        before = self.cursor.read_bytes()
        self.server.uids = [4, 5]
        with patch.object(mailroom, '_save', side_effect=OSError), self.assertRaises(OSError):
            self.poll()
        self.assertEqual(self.cursor.read_bytes(), before)
        replace = mailroom.replace_text
        def interrupt(path, text):
            if path == self.cursor:
                raise OSError
            replace(path, text)
        with patch.object(mailroom, 'replace_text', side_effect=interrupt), self.assertRaises(OSError):
            self.poll()
        self.assertEqual(self.cursor.read_bytes(), before)
        key = mailroom.list_open()[0]['hash']
        mailroom.set_draft(key, 'keep this draft')
        original = mailroom.MAILBOX.read_bytes()
        self.restart()
        self.assertEqual(self.poll()['added'], 0)
        self.cursor.unlink()  # Archive without a cursor, like the previous release.
        self.assertEqual(self.poll()['added'], 0)
        self.assertEqual(mailroom.MAILBOX.read_bytes(), original)

    def test_profile_and_generation_changes_do_not_rebase(self):
        self.poll()
        before = self.cursor.read_bytes()
        self.server.uids = [10]
        self.server.validity += 1
        with self.assertRaises(mailroom.UIDValidityChanged):
            self.poll()
        self.assertFalse(self.server.fetched)
        self.connect.reset_mock()
        with patch.dict(os.environ, {'PRAXIS_EMAIL_ADDR': 'other@example.invalid'}), \
                self.assertRaises(mailroom.InboxBindingChanged):
            self.poll()
        self.assertEqual(self.cursor.read_bytes(), before)
        self.assertNotIn(b'fixture-only', before)
        self.cursor.write_bytes(b'{incomplete')
        with self.assertRaises(ValueError):
            self.poll()
        self.assertEqual(self.cursor.read_bytes(), b'{incomplete')
        self.connect.assert_not_called()

    def test_distinct_bodies_with_one_message_id_and_legacy_draft(self):
        prefix = b'Message-ID: <reused@example.invalid>\r\nSubject: A\r\n\r\n'
        previous = prefix + b'previous message'
        old, = mailroom.ingest([mailer._message(previous)])
        mailroom.set_draft(old['hash'], 'previous reply')
        a = prefix + b'x'*12000 + b'A'
        b = prefix + b'x'*12000 + b'B'
        self.server.uids = [1, 2, 3, 4]
        self.server.raw = {1: previous, 2: a, 3: b, 4: a}
        self.assertEqual(self.poll()['added'], 2)
        self.assertEqual(len(mailroom.list_open()), 3)
        self.assertEqual(mailroom.get(old['hash'])['draft'], 'previous reply')
        self.server.uids.append(5)
        self.server.raw[5] = b
        self.restart()
        self.assertEqual(self.poll()['added'], 0)

    def test_pause_mid_page_keeps_boundary(self):
        self.server.uids = [1, 2, 3]
        self.control.paused = lambda: bool(self.server.fetched)
        self.assertIsNone(self.poll())
        self.assertEqual(self.server.fetched, [1])
        self.assertFalse(mailroom.MAILBOX.exists())
        self.control.paused = lambda: False
        self.assertEqual(self.poll()['added'], 3)
