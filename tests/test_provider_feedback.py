"""Exercise provider error paths without a network connection."""
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from board_agent.providers import GeminiProvider, ProviderError, _post_json, build


class ProviderFeedback(unittest.TestCase):
    url = "https://example.invalid/v1"
    key = "local-credential-123"

    def failed_request(self, status, body):
        error = HTTPError(self.url, status, "", {}, io.BytesIO(body.encode()))
        with patch("urllib.request.urlopen", side_effect=error), self.assertRaises(ProviderError) as cm:
            _post_json(self.url, {}, {}, secrets=(self.key,))
        self.assertNotIn(self.key, str(cm.exception))
        return str(cm.exception)

    def test_proxy_html_not_echoed(self):
        msg = self.failed_request(503, "<!doctype html><h1>Private gateway</h1>" + self.key)
        self.assertIn("503", msg)
        self.assertIn("稍后重试", msg)
        self.assertNotIn("gateway", msg)

    def test_use_only_redacted_service_message(self):
        msg = self.failed_request(401, json.dumps({
            "error": {"message": "Invalid key\n" + self.key}, "metadata": "private-account"}))
        self.assertIn("Invalid key ***", msg)
        self.assertNotIn("private-account", msg)

    def test_do_not_quote_truncated_bodies(self):
        msg = self.failed_request(429, "x" * 65530 + self.key)
        self.assertIn("额度", msg)
        self.assertNotIn(self.key[:4], msg)

    def test_invalid_success_does_not_quote_body(self):
        for body in ("x" * 196 + self.key, "[]", "null"):
            with self.subTest(body=body), patch("urllib.request.urlopen", return_value=io.BytesIO(body.encode())):
                with self.assertRaises(ProviderError) as cm:
                    _post_json(self.url, {}, {}, secrets=(self.key,))
                self.assertNotIn(self.key[:4], str(cm.exception))

    def test_malformed_tool_calls_are_not_executed(self):
        provider = build("openai_compat", {"base": self.url, "key": self.key})
        for message in (None, {"tool_calls": [None]}, {"tool_calls": [
                {"function": {"name": "analyze_runtime", "arguments": "[1]"}}]}):
            with patch("board_agent.providers._post_json", return_value={"choices": [{"message": message}]}):
                with self.assertRaises(ProviderError):
                    provider.complete("system", [], [])
        for parts in (None, [None], [{"functionCall": {}}]):
            with patch("board_agent.providers._post_json", return_value={"candidates": [{"content": {"parts": parts}}]}):
                with self.assertRaises(ProviderError):
                    GeminiProvider(key=self.key).complete("system", [], [])
