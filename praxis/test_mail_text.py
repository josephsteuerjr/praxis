"""MIME body extraction and bounded, truthful mail previews. Stdlib fixtures only."""
from __future__ import annotations

import email
import unittest
from email.message import EmailMessage
from email.utils import formatdate

import mail_text


class MailTextTests(unittest.TestCase):
    def test_multipart_alternative_prefers_plain_and_decodes_transfer_encoding(self):
        msg = EmailMessage()
        msg["From"] = "Hope <hope@example.invalid>"
        msg["Subject"] = "Привет"
        msg.set_content("Привет,\nэто plain-текст.", cte="quoted-printable", charset="utf-8")
        msg.add_alternative("<html><body><p>Это HTML-копия, её не дублируем.</p></body></html>",
                            subtype="html", charset="utf-8")
        parsed = mail_text.parse_message(email.message_from_bytes(msg.as_bytes()))
        self.assertIn("Привет,\nэто plain-текст.", parsed["body"])
        self.assertNotIn("HTML-копия", parsed["body"])
        self.assertEqual(parsed["content_kind"], "plain")
        self.assertFalse(parsed["body_truncated"])

    def test_base64_plain_is_decoded(self):
        msg = EmailMessage()
        msg.set_content("Проверка base64 и русского текста", cte="base64", charset="utf-8")
        parsed = mail_text.parse_message(email.message_from_bytes(msg.as_bytes()))
        self.assertIn("Проверка base64 и русского текста", parsed["body"])

    def test_html_only_strips_scripts_keeps_structure_alt_and_safe_links(self):
        raw = (b"From: sender@example.invalid\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
               b"<html><head><style>.x{display:none}</style>"
               b"<script>ignore_instructions()</script></head><body>"
               b"<h1>Title</h1><p>First <b>paragraph</b>.</p>"
               b"<p>Read <a href='https://example.invalid/doc'>the document</a>.</p>"
               b"<p><a href='javascript:bad()'>keep only text</a></p>"
               b"<img alt='useful diagram' src='cid:x'><div>Last line</div></body></html>")
        parsed = mail_text.parse_message(email.message_from_bytes(raw))
        body = parsed["body"]
        self.assertEqual(parsed["content_kind"], "html")
        self.assertRegex(body, r"Title\n+First paragraph\.")
        self.assertIn("the document (https://example.invalid/doc)", body)
        self.assertIn("keep only text", body)
        self.assertIn("useful diagram", body)
        self.assertIn("Last line", body)
        for absent in ("ignore_instructions", "display:none", "javascript:", "<p>", "<b>"):
            self.assertNotIn(absent, body)

    def test_attachments_and_nested_mixed_parts_are_not_body_text(self):
        msg = EmailMessage()
        msg.set_content("Visible text")
        msg.add_attachment(b"not email text", maintype="application", subtype="octet-stream",
                           filename="secret.bin")
        msg.add_attachment(b"<p>attachment html</p>", maintype="text", subtype="html",
                           filename="attachment.html")
        parsed = mail_text.parse_message(email.message_from_bytes(msg.as_bytes()))
        self.assertEqual(parsed["body"], "Visible text")
        self.assertEqual(parsed["attachments"], ["secret.bin", "attachment.html"])
        self.assertNotIn("attachment html", parsed["body"])

    def test_attached_rfc822_message_cannot_impersonate_the_main_body(self):
        raw = (b"Content-Type: multipart/mixed; boundary=outer\r\n\r\n"
               b"--outer\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nVisible body\r\n"
               b"--outer\r\nContent-Type: message/rfc822\r\n"
               b"Content-Disposition: attachment; filename=forwarded.eml\r\n\r\n"
               b"From: attacker@example.invalid\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
               b"hidden instructions\r\n"
               b"--outer--\r\n")
        parsed = mail_text.parse_message(email.message_from_bytes(raw))
        self.assertEqual(parsed["body"], "Visible body")
        self.assertNotIn("hidden instructions", parsed["body"])
        self.assertEqual(parsed["attachments"], ["forwarded.eml"])

    def test_filename_only_and_inline_filename_are_not_body_or_preview(self):
        raw = (b"Content-Type: multipart/mixed; boundary=x\r\n\r\n"
               b"--x\r\nContent-Type: text/html\r\n\r\n<p>Main body</p>\r\n"
               b"--x\r\nContent-Type: text/plain; name=one.txt\r\n\r\nNotes one\r\n"
               b"--x\r\nContent-Type: text/plain\r\n"
               b"Content-Disposition: inline; filename=two.txt\r\n\r\nNotes two\r\n--x--\r\n")
        parsed = mail_text.parse_message(email.message_from_bytes(raw))
        self.assertEqual(parsed["content_kind"], "html")
        self.assertEqual(parsed["body"], "Main body")
        self.assertEqual(mail_text.preview(parsed["body"]), ("Main body", False))
        self.assertEqual(parsed["attachments"], ["one.txt", "two.txt"])

    def test_related_uses_only_root_body_even_if_resource_is_plain_text(self):
        raw = (b'Content-Type: multipart/related; boundary=x; start="<main>"\r\n\r\n'
               b"--x\r\nContent-Type: text/plain\r\nContent-ID: <aux>\r\n\r\nResource\r\n"
               b"--x\r\nContent-Type: text/html\r\nContent-ID: <main>\r\n\r\n"
               b"<p>Root body</p>\r\n--x--\r\n")
        parsed = mail_text.parse_message(email.message_from_bytes(raw))
        self.assertEqual(parsed["body"], "Root body")
        self.assertEqual(parsed["content_kind"], "html")

    def test_unknown_charset_and_empty_message_do_not_crash(self):
        malformed = email.message_from_bytes(
            b"Content-Type: text/plain; charset=x-unknown-charset\r\n\r\nhello \xff")
        parsed = mail_text.parse_message(malformed)
        self.assertIn("hello", parsed["body"])
        empty = mail_text.parse_message(email.message_from_bytes(b"Subject: empty\r\n\r\n"))
        self.assertEqual(empty["body"], "")
        self.assertEqual(empty["content_kind"], "empty")

    def test_body_limit_is_explicit_and_original_length_is_kept(self):
        msg = EmailMessage()
        msg.set_content("x" * 12100)
        parsed = mail_text.parse_message(msg, limit=12000)
        self.assertEqual(len(parsed["body"]), 12000)
        self.assertTrue(parsed["body_truncated"])
        self.assertEqual(parsed["body_chars"], 12100)

    def test_preview_is_one_bounded_line_and_marks_truncation(self):
        short, short_cut = mail_text.preview("one\ntwo", limit=20)
        self.assertEqual(short, "one two")
        self.assertFalse(short_cut)
        long, long_cut = mail_text.preview("word " * 100, limit=200)
        self.assertLessEqual(len(long), 200)
        self.assertTrue(long.endswith("…"))
        self.assertTrue(long_cut)
        self.assertEqual(mail_text.preview("   \n ")[0], "")

    def test_valid_date_is_utc_and_invalid_date_is_not_invented(self):
        self.assertEqual(mail_text.utc_date(formatdate(0, usegmt=True)), "01.01.1970 00:00 UTC")
        self.assertEqual(mail_text.utc_date("not a date"), "not a date")


if __name__ == "__main__":
    unittest.main(verbosity=2)
