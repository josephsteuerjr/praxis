"""Shared mail/deployment renderers and receipts in the desktop edition.

There is no mail_event_turn, mail_events clock, unattended_mail channel,
_restart_deployment_notice or dual-recipient mailbot subscriber here. See
also test_mail_incoming_2612 and test_restart_marker for the local producers.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import notification_text
from core import events as core_events


def payload(hash="ab2c", subject="Re: agents"):
    return {
        "schema": "praxis.mail.v1", "hash": hash,
        "from": "Hope <hope@example.invalid>", "subject": subject,
        "date": "30.11.2026 12:00 UTC", "preview": "Вопрос по памяти",
        "preview_truncated": False, "body_truncated": False, "attachments": [],
    }


class TextTests(unittest.TestCase):
    def test_mail_card_is_clean_and_complete(self):
        card = notification_text.mail_card(payload() | {"attachments": ["a.pdf"]})
        for expected in ("Почта · новое письмо", "Hope", "Re: agents", "ab2c",
                         "30.11.2026 12:00 UTC", "Вопрос по памяти", "Вложения: 1"):
            self.assertIn(expected, card)
        self.assertNotIn("📬", card)
        self.assertNotIn("`ab2c`", card)

    def test_merge_card_proves_the_merge_and_never_claims_a_restart(self):
        sha = "a" * 40
        body = {
            "schema": "praxis.deployment_notice.v1", "phase": "merged",
            "merge": True, "sha": sha, "reason": "proposal p1 merged",
            "details_ref": "memory/.control/restart_request.txt",
        }
        card = notification_text.deployment_card(body | {"restart_request": True})
        self.assertIn("Пракс · merge", card)
        self.assertIn("смёржено", card)
        # A merge without a restart receipt must not read as «рестарт принят».
        self.assertNotIn("рестарт принят", card)
        self.assertNotIn("перезапуска принят", card)
        self.assertNotIn("Пракс · restart", card)
        self.assertIn("git revert -m 1 " + sha, card)
        self.assertNotIn("🔧", card)
        self.assertIn("заявка на перезапуск записана", card.lower())
        lost = notification_text.deployment_card(body | {"restart_request": False})
        self.assertIn("записать не удалось", lost)
        self.assertNotIn("рестарт принят", lost)
        self.assertNotIn("перезапуска принят", lost)
        silent = notification_text.deployment_card(body)
        self.assertNotIn("заявк", silent.lower())
        # Rollback belongs to the proven merge commit, never to a merge flag without a sha.
        self.assertNotIn("git revert", notification_text.deployment_card(
            body | {"sha": "", "restart_request": True}))

    def test_restart_card_is_its_own_phase_and_carries_no_rollback(self):
        sha = "a" * 40
        card = notification_text.deployment_card({
            "schema": "praxis.deployment_notice.v1", "phase": "restart_requested",
            "merge": False, "sha": sha, "reason": "proposal p1 merged",
            "details_ref": "memory/.state/restart_reason.txt",
        })
        self.assertIn("Пракс · restart", card)
        self.assertIn("запрос перезапуска принят", card)
        self.assertNotIn("рестарт выполнен", card)
        self.assertNotIn("Пракс · merge", card)
        # HEAD at restart time may be anything: no rollback is attached to a guess.
        self.assertNotIn("git revert", card)
        self.assertNotIn("🔧", card)

    def test_boot_and_unnamed_phases_are_rendered_as_themselves(self):
        sha = "a" * 40
        boot = notification_text.deployment_card(
            {"phase": "boot_verified", "sha": sha, "reason": "process ready"})
        self.assertIn("Пракс · запуск", boot)
        self.assertNotIn("рестарт принят", boot)
        self.assertNotIn("git revert", boot)
        unnamed = notification_text.deployment_card({"phase": "", "sha": sha, "reason": "x"})
        self.assertIn("Пракс · деплой", unnamed)
        self.assertIn("фаза не названа", unnamed)
        self.assertNotIn("рестарт принят", unnamed)
        # No phase can arrive by default: an unnamed payload never claims an accepted restart.
        self.assertEqual(notification_text.deployment_payload("x")["phase"], "unknown")
        self.assertNotIn("restart_request", notification_text.deployment_payload("x"))
        self.assertEqual(notification_text.deployment_payload("x", phase="bogus")["phase"], "unknown")
        self.assertNotIn("рестарт принят", notification_text.deployment_card({"reason": "x"}))

    def test_phase_keys_keep_one_sha_apart_in_two_phases(self):
        sha = "b" * 40
        self.assertEqual(notification_text.deployment_key("merged", sha), f"deployment:merged:{sha}")
        self.assertNotEqual(notification_text.deployment_key("merged", sha),
                            notification_text.deployment_key("restart_requested", sha))

    def test_event_seed_is_bounded_and_contains_no_full_body(self):
        rows = [payload(str(i) * 4) | {"body": "must not leak"} for i in range(1, 5)]
        seed = notification_text.mail_event_seed(rows)
        self.assertNotIn("must not leak", seed)
        self.assertNotIn('"body":', seed)
        self.assertEqual(len(rows), 4)


class DeploymentPhaseEvents(unittest.TestCase):
    """Merge and restart are two phases: same SHA, two events, two honest cards."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="deployment_phases_")
        self.addCleanup(self.tmp.cleanup)
        self.original = (core_events.JOURNAL, core_events.DELIVERED)
        core_events.JOURNAL = Path(self.tmp.name) / "events.jsonl"
        core_events.DELIVERED = Path(self.tmp.name) / "delivered.json"

    def tearDown(self):
        core_events.JOURNAL, core_events.DELIVERED = self.original

    def emit_merge(self, sha: str) -> None:
        core_events.emit(
            "deployment_notice", "selfdev.apply",
            notification_text.deployment_payload(
                "proposal p1 merged", phase="merged", sha=sha, merge=True,
                restart_request=True),
            dedup_key=notification_text.deployment_key("merged", sha))

    def test_later_restart_of_the_same_sha_is_not_hidden_by_its_merge(self):
        sha = "c" * 40
        self.emit_merge(sha)
        # These are independent receipt keys even when they refer to one SHA.
        key = notification_text.deployment_key('restart_requested', sha)
        body = notification_text.deployment_payload(
            'proposal p1 merged', phase='restart_requested', sha=sha, merge=False)
        self.assertEqual(body["phase"], "restart_requested")
        self.assertIs(body["merge"], False)
        self.assertEqual(body["sha"], sha)
        core_events.emit("deployment_notice", "agent.restart_self", body, dedup_key=key)
        events = core_events.undelivered({"deployment_notice"})
        self.assertEqual(len(events), 2, "перезапуск того же SHA скрылся за merge-событием")
        cards = [notification_text.deployment_card(event["payload"]) for event in events]
        self.assertTrue(cards[0].startswith("Пракс · merge"), cards[0])
        self.assertTrue(cards[1].startswith("Пракс · restart"), cards[1])
        self.assertIn("запрос перезапуска принят", cards[1])
        self.assertNotIn("рестарт принят", cards[0])
        self.assertNotIn("перезапуска принят", cards[0])
        # A refresh that emits both receipts again adds nothing to deliver and loses nothing.
        self.emit_merge(sha)
        core_events.emit("deployment_notice", "agent.restart_self", body, dedup_key=key)
        self.assertEqual(len(core_events.undelivered({"deployment_notice"})), 2)
        core_events.mark_delivered([notification_text.deployment_key("merged", sha)])
        self.assertEqual([event["dedup_key"] for event in core_events.undelivered({"deployment_notice"})],
                         [key])
