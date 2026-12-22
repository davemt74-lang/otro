"""Exercise the paired selector with isolated Ollama fixtures and no network or storage."""
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import adaptive_model_inventory_v1 as inventory, providers


class SelectedChatModelTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.provider = {"enabled": True, "model": "default:7b", "base_url": "http://127.0.0.1:11434"}
        self.tags = [{"name": "default:7b"}, {"name": "local:14b"}, {"name": "large:cloud"},
                     {"name": "hosted", "remote_host": "remote"}, {"name": "vector", "capabilities": ["embedding"]}]
        self.info = {"capabilities": ["completion"], "model_info": {"general.architecture": "fixture"}}
        self.reply = {"model": "local:14b", "message": {"role": "assistant", "content": "Local reply"}}
        client = httpx.Client
        for mock in (patch.object(providers, "get_ollama", return_value=self.provider),
                     patch.object(providers.httpx, "Client", side_effect=lambda **args:
                                  client(transport=httpx.MockTransport(self.transport), **args))):
            mock.start()
            self.addCleanup(mock.stop)

    def transport(self, request):
        self.assertEqual(request.url.host, "127.0.0.1")
        data = json.loads(request.content) if request.content else {}
        path = request.url.path
        self.calls.append((path, data))
        return httpx.Response(200, json={"/api/tags": {"models": self.tags}, "/api/show": self.info,
                                         "/api/chat": self.reply}[path])

    def test_inventory_is_explicit_and_does_not_run_a_prompt(self):
        self.assertNotIn("local_candidates", providers.discover_ollama_models())
        view = inventory.collect_inventory()
        self.assertEqual(view["chat_selection_v1"], ["default:7b", "local:14b"])
        self.assertTrue(all(not item["routing_eligible"] for item in view["models"]))
        self.assertEqual(self.calls, [("/api/tags", {}), ("/api/tags", {})])

    def test_exact_model_every_round_and_default_restored(self):
        with providers.local_chat_model("local:14b"):
            for _ in range(2):
                reply = providers.generate_ollama_step([], model_override="local:14b")
                self.assertEqual(reply["model"], "local:14b")
                self.assertEqual(self.calls[-1][1]["model"], "local:14b")
            with self.assertRaises(providers.ProviderError):
                providers.generate_ollama_step([])
        self.assertEqual(self.provider["model"], "default:7b")
        self.reply["model"] = "default:7b"
        self.assertEqual(providers.generate_ollama_step([])["model"], "default:7b")

    def test_no_prompt_for_removed_or_hosted_models(self):
        for name in ("large:cloud", "hosted", "vector", "uninstalled", "../invalid"):
            with self.assertRaises(providers.ProviderError), providers.local_chat_model(name):
                self.fail("unexpected provider access")
        self.assertTrue(all(path == "/api/tags" for path, _ in self.calls))

    def test_show_must_confirm_local_completion_before_inference(self):
        for change in ({"remote_model": "hosted"}, {"capabilities": ["embedding"]}, {"model_info": {}}):
            self.info.update(change)
            with self.assertRaises(providers.ProviderError), providers.local_chat_model("local:14b"):
                self.fail("unexpected provider access")
            self.info = {"capabilities": ["completion"], "model_info": {"general.architecture": "fixture"}}
        self.assertNotIn("/api/chat", [path for path, _ in self.calls])

    def test_changed_response_or_endpoint_fails_closed(self):
        with self.assertRaises(providers.ProviderError), providers.local_chat_model("local:14b"):
            self.reply["model"] = "other"
            providers.generate_ollama_step([], model_override="local:14b")
        self.assertIsNone(providers._chat_pin.get())
        with self.assertRaises(providers.ProviderError), providers.local_chat_model("local:14b"):
            self.provider["base_url"] = "http://localhost:11435"
            providers.generate_ollama_step([], model_override="local:14b")
        self.assertIsNone(providers._chat_pin.get())

    def test_disabled_and_external_services(self):
        for enabled in (False, True):
            self.provider.update(enabled=enabled, base_url="https://external.invalid")
            with self.assertRaises(providers.ProviderError), providers.local_chat_model("local:14b"):
                self.fail("unexpected provider access")
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
