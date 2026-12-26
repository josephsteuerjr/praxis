from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import browser_session
import run_context


class BrowserSessionContract(unittest.TestCase):
    def test_target_accepts_http_and_an_existing_html_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            page = Path(temporary) / "page.html"
            page.write_text("<html></html>", encoding="utf-8")
            self.assertEqual(browser_session._target(str(page)), page.resolve().as_uri())
        self.assertEqual(browser_session._target("https://example.test"), "https://example.test")
        for value in ("", "javascript:alert(1)", "missing.html"):
            with self.assertRaises(ValueError):
                browser_session._target(value)

    def test_invalid_action_and_missing_run_are_honest_json_refusals(self):
        self.assertEqual(json.loads(browser_session.command("unknown"))["error"], "browser_action")
        with run_context.bind_run(None):
            answer = json.loads(browser_session.command("status"))
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["error"], "RuntimeError")

    def test_one_run_reuses_its_session_and_close_is_verified(self):
        current = run_context.RunContext.create(
            kind="task_window", goal="browser fixture", principal_id="praxis:self", scope="owner")
        session = mock.Mock()
        session.thread.is_alive.return_value = True
        session.call.return_value = {"url": "https://example.test", "title": "Fixture"}
        with run_context.bind_run(current), mock.patch.object(
                browser_session, "_Session", return_value=session) as factory:
            first = json.loads(browser_session.command("open", url="https://example.test"))
            second = json.loads(browser_session.command("read"))
            self.assertTrue(first["ok"] and second["ok"])
            factory.assert_called_once_with(current.run_id)
            self.assertEqual(session.call.call_count, 2)
            session.thread.is_alive.return_value = False
            closed = json.loads(browser_session.command("close"))
        self.assertTrue(closed["closed"])

    def test_tool_schema_has_reviewed_translations_for_every_description(self):
        import agent
        import frame_language
        import tool_language
        tool = next(item for item in agent.OWNER_TOOLS if item.get("name") == "browser")
        self.assertEqual(tool_language.fingerprint(tool),
                         "79fe8674bfe1d12f06982e56c21b2c0a0105d4c2a80a1f79bccd9729d2631ece")
        for language in frame_language.LANGUAGES:
            with frame_language.use(language):
                rendered = tool_language.apply([tool])[0]
                expected = "浏览器" if language == "zh" else "headless"
                self.assertIn(expected, rendered["description"].casefold())
                self.assertTrue(rendered["input_schema"]["properties"]["selector"]["description"])

    def test_terminal_run_cleanup_closes_only_its_own_session(self):
        with mock.patch.object(browser_session, "_SESSIONS", {"one": mock.Mock(), "two": mock.Mock()}):
            browser_session.close("one")
            self.assertEqual(list(browser_session._SESSIONS), ["two"])


if __name__ == "__main__":
    unittest.main()
