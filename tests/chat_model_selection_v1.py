"""Exercise the paired selector with isolated Ollama fixtures and no network or storage."""
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import adaptive_model_inventory_v1 as inventory, providers
from app.services.local_executor_r7 import Route


class SelectedChatModelTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.provider = {"enabled": True, "model": "default:7b", "base_url": "http://127.0.0.1:11434"}
        self.tags = [{"name": "default:7b"}, {"name": "local:14b"}, {"name": "large:cloud"},
                     {"name": "hosted", "remote_host": "remote"}, {"name": "vector", "capabilities": ["embedding"]}]
        for row in self.tags:
            row.update(size=1024, digest="f"*64)
        self.info = {"details":{"format":"gguf"}, "capabilities":["completion"],
                     "model_info":{"general.architecture":"fixture"}}
        self.reply = {"model": "local:14b", "message": {"role": "assistant", "content": "Local reply"}}
        self.reply.update(done=True, prompt_eval_count=8, eval_count=3)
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
        return httpx.Response(200, json={"/api/tags": {"models": self.tags}, "/api/ps": {"models": self.tags},
                                         "/api/show": self.info,
                                         "/api/chat": self.reply}[path])

    def resolve(self, model="local:14b"):
        return Route.resolve({"provider": "ollama", "model": model})

    def test_inventory_is_explicit_and_does_not_run_a_prompt(self):
        self.assertNotIn("local_candidates", providers.discover_ollama_models())
        view = inventory.collect_inventory()
        self.assertEqual(view["chat_selection_v1"], ["default:7b", "local:14b"])
        self.assertTrue(all(not item["routing_eligible"] for item in view["models"]))
        self.assertEqual({path for path,_ in self.calls}, {"/api/tags", "/api/show"})

    def test_early_denial_for_untrusted_or_cloud_turns(self):
        from app import delegation_api
        from fastapi import HTTPException
        from pydantic import ValidationError
        data = dict(message="test", delegation={"name":"Agent"}, external_conversation_id="session")
        with self.assertRaises(ValidationError):
            delegation_api.DelegationRequest(**data, chat_model_v1=b"local:14b")
        with patch.object(delegation_api.delegation, "chat") as chat:
            for app_key, cloud_allowed in (("other", False), ("vp3", True), ("vp3", None)):
                payload = delegation_api.DelegationRequest(**data, chat_model_v1="local:14b", cloud_allowed=cloud_allowed)
                with self.assertRaises(HTTPException) as rejected:
                    delegation_api._delegate(payload, {"app_key":app_key,"permissions":["agent.chat"]})
                self.assertEqual(rejected.exception.status_code, 403)
            chat.assert_not_called()
        self.assertFalse(self.calls)

    def test_malformed_discovery_is_rejected(self):
        for self.tags in (None, {}, "bad"):
            with self.assertRaises(providers.ProviderError):
                providers.discover_ollama_models()
            self.assertNotIn("chat_selection_v1", inventory.collect_inventory())

    def test_exact_model_every_round_and_default_restored(self):
        route = self.resolve()
        for _ in range(2):
            reply = route.generate([])
            self.assertEqual(reply["model"], "local:14b")
        self.assertEqual([data["model"] for path,data in self.calls if path=="/api/chat"], ["local:14b"]*2)
        self.assertEqual(self.provider["model"], "default:7b")
        self.reply["model"] = "default:7b"
        self.assertEqual(providers.generate_ollama_step([])["model"], "default:7b")

    def test_no_prompt_for_removed_or_hosted_models(self):
        for name in ("large:cloud", "hosted", "vector", "uninstalled", "../invalid"):
            with self.assertRaises(providers.ProviderError):
                self.resolve(name)
        self.assertTrue(all(path == "/api/tags" for path, _ in self.calls))

    def test_show_must_confirm_local_completion_before_inference(self):
        for change in ({"remote_model": "hosted"}, {"capabilities": ["embedding"]}, {"model_info": {}}, {"model_info": ["invalid"]}):
            with patch.dict(self.info, change), self.assertRaises(providers.ProviderError):
                self.resolve()
        self.assertNotIn("/api/chat", [path for path, _ in self.calls])

    def test_changed_response_or_endpoint_fails_closed(self):
        route = self.resolve()
        with patch.dict(self.reply, model="other"), self.assertRaises(providers.ProviderError):
            route.generate([])
        self.calls.clear()
        self.provider["base_url"] = "http://localhost:11435"
        with self.assertRaises(providers.ProviderError):
            route.generate([])
        self.assertFalse(self.calls)

    def test_disabled_and_external_services(self):
        for enabled in (False, True):
            self.provider.update(enabled=enabled, base_url="https://external.invalid")
            with self.assertRaises(providers.ProviderError):
                self.resolve()
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
