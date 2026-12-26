"""Switch saved model endpoints through the desktop, phone and server writers."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deskd import agentcfg, phone_settings
from localharness import boot, config_cli


A = "https://first.example.invalid/v1"
B = "https://second.example.invalid/v1"


class ProviderCredentials(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "helene.json"
        self.config = {"model": {"framework": "openai", "model": "fixture", "base_url": A,
                                 "key": "first-fixture-key", "keys": {"anthropic": "legacy-unbound"}}}
        self.path.write_text(json.dumps(self.config), encoding="utf-8")

    def desktop_save(self, **changes):
        config = json.loads(self.path.read_bytes())
        config["model"].update(changes)
        receipt = config_cli.save(self.path, json.dumps(config), config_cli.mtime_ns(self.path))
        self.assertTrue(receipt["ok"])
        return json.loads(self.path.read_bytes())

    def test_desktop_round_trip_preserves_two_credentials_in_one_protocol(self):
        blank = self.desktop_save(base_url=B)
        self.assertEqual(blank["model"]["key"], "")
        self.assertEqual(boot._brain_config(blank)["frameworks"]["voice_primary"]["api_key"], "")
        self.desktop_save(key="second-fixture-key")
        first = self.desktop_save(base_url=A + "/")
        self.assertEqual(first["model"]["key"], "first-fixture-key")
        second = self.desktop_save(base_url=B)
        self.assertEqual(second["model"]["key"], "second-fixture-key")
        self.assertEqual(second["model"]["keys"]["anthropic"], "legacy-unbound")

    def test_a_clear_stays_cleared_on_return_and_same_url_different_protocol_starts_empty(self):
        self.desktop_save(key="")
        self.desktop_save(base_url=B, key="second-fixture-key")
        self.assertEqual(self.desktop_save(base_url=A)["model"]["key"], "")
        self.desktop_save(base_url=B)
        self.assertEqual(self.desktop_save(framework="anthropic")["model"]["key"], "")
        self.assertEqual(self.desktop_save(framework="openai")["model"]["key"], "second-fixture-key")

    def test_fallback_is_separate_and_restores_its_original_key(self):
        self.desktop_save(fallback_model="spare", fallback_framework="openai",
                          fallback_base_url=A, fallback_key="fallback-first")
        switched = self.desktop_save(fallback_base_url=B)
        self.assertEqual(switched["model"]["fallback_key"], "")
        self.assertEqual(switched["model"]["key"], "first-fixture-key")
        self.desktop_save(fallback_key="fallback-second")
        restored = self.desktop_save(fallback_base_url=A)
        endpoints = boot._brain_config(restored)["frameworks"]
        self.assertEqual(endpoints["voice_primary"]["api_key"], "first-fixture-key")
        self.assertEqual(endpoints["voice_fallback"]["api_key"], "fallback-first")

    def test_phone_round_trip_and_write_only_fields(self):
        first = phone_settings.prepare(self.config, {"model.base_url": B})
        self.assertEqual(first["model"]["key"], "")
        second = phone_settings.prepare(first, {"model.key": "second-fixture-key"})
        restored = phone_settings.prepare(second, {"model.base_url": A})
        self.assertEqual(restored["model"]["key"], "first-fixture-key")
        self.path.write_text(json.dumps(restored), encoding="utf-8")
        with patch.object(phone_settings.readers, "config_path", return_value=self.path), \
             patch.object(phone_settings.readers, "tree", return_value=self.path.parent):
            view = json.dumps(phone_settings.snapshot())
        self.assertNotIn("first-fixture-key", view)
        self.assertNotIn("second-fixture-key", view)

    def test_server_restores_saved_key_and_does_not_export_other_providers(self):
        with patch.object(agentcfg.readers, "config_path", return_value=self.path):
            state = agentcfg.state()
            model = {**state["config"]["model"], "base_url": B}
            self.assertTrue(agentcfg.save({"model": model}, state["mtime_ns"])["ok"])
            state = agentcfg.state()
            self.assertEqual(state["config"]["model"]["key"], "")
            model = {**state["config"]["model"], "key": "second-fixture-key"}
            self.assertTrue(agentcfg.save({"model": model}, state["mtime_ns"])["ok"])
            state = agentcfg.state()
            self.assertNotIn("keys", state["config"]["model"])
            self.assertNotIn("first-fixture-key", json.dumps(state))
            model = {**state["config"]["model"], "base_url": A}
            model.pop("key")
            self.assertTrue(agentcfg.save({"model": model}, state["mtime_ns"])["ok"])
            self.assertEqual(agentcfg.state()["config"]["model"]["key"], "first-fixture-key")

    def test_projection_will_not_reuse_a_key_from_an_old_address(self):
        saved = self.desktop_save(key="rotated-first-fixture-key")
        current = boot._brain_config(saved)
        saved["model"]["base_url"] = B
        merged = boot._merge_brain(current, boot._brain_config(saved))
        for alias in ("voice_primary", "openai"):
            self.assertEqual(merged["frameworks"][alias]["base_url"], B)
            self.assertFalse(merged["frameworks"][alias].get("api_key"))

    def test_legacy_api_key_and_provider_metadata_stay_at_the_original_route(self):
        model = self.config["model"]
        model["api_key"] = model.pop("key")
        model.update(provider_id="first-fixture", api_mode="responses")
        self.path.write_text(json.dumps(self.config), encoding="utf-8")
        changed = self.desktop_save(base_url=B, provider_id="second-fixture")["model"]
        self.assertEqual(changed["api_key"], "")
        self.assertEqual(changed["key"], "")
        self.assertEqual(changed["provider_id"], "second-fixture")
        self.assertNotIn("api_mode", changed)
        self.assertEqual(self.desktop_save(base_url=A)["model"]["api_key"], "first-fixture-key")


if __name__ == "__main__":
    unittest.main()
