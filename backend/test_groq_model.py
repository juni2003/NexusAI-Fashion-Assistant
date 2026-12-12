"""Regression tests for the Groq BadRequestError chat failure.

Root cause: model="llama3-8b-8192" was decommissioned by Groq (2025-08-30),
so every chat returned HTTP 400. Tenacity retried it 3x and surfaced an
opaque RetryError. These tests pin: the replacement model, no retry on 400,
retry-with-reraise on transient errors, and history sanitisation.

Run:  python -m unittest test_groq_model -v   (from backend/)
Heavy deps (fastembed/flashrank/supabase) are stubbed — no network, no keys.
"""
import os
import sys
import types
import unittest
from unittest.mock import patch

# --- stub heavy / network deps before importing graph -----------------------
_db = types.ModuleType("database")
_db.embed_query = lambda text: [0.0] * 384
_db.search_products = lambda vec, top_k=15: []
_db.search_support = lambda vec, top_k=5: []
sys.modules["database"] = _db

_fr = types.ModuleType("flashrank")
_fr.Ranker = object
_fr.RerankRequest = dict
sys.modules["flashrank"] = _fr

sys.path.insert(0, os.path.dirname(__file__))
import graph  # noqa: E402


class _Msg:
    def __init__(self, content):
        self.content = content


class _Choice:
    def __init__(self, content):
        self.message = _Msg(content)


class _Resp:
    def __init__(self, content):
        self.choices = [_Choice(content)]


class FakeCompletions:
    def __init__(self, behaviour):
        self.behaviour = behaviour  # content str, or exception to raise
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.behaviour, Exception):
            raise self.behaviour
        return _Resp(self.behaviour)


class FakeGroq:
    def __init__(self, behaviour):
        self.chat = types.SimpleNamespace(completions=FakeCompletions(behaviour))
        self.completions = self.chat.completions


class OldSDKCompletions:
    """Mimics groq==0.13.0 (pinned in requirements.txt): create() accepts
    only the legacy max_tokens. Passing max_completion_tokens raises
    TypeError — exactly the live-site failure this guards against."""

    def __init__(self):
        self.calls = []

    def create(self, *, model, messages, temperature, max_tokens=None):
        self.calls.append(
            {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
        )
        return _Resp("old-sdk-ok")


def _bad_request():
    import httpx
    from groq import BadRequestError

    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp = httpx.Response(
        400, request=req,
        json={"error": {"message": "model decommissioned", "code": "model_decommissioned"}},
    )
    return BadRequestError("Error code: 400 - model decommissioned", response=resp, body=None)


class TestModelSelection(unittest.TestCase):
    def test_default_model_is_not_the_decommissioned_one(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(graph.get_groq_model(), "openai/gpt-oss-20b")
            self.assertNotEqual(graph.get_groq_model(), "llama3-8b-8192")

    def test_env_override_wins(self):
        with patch.dict(os.environ, {"GROQ_MODEL": "llama-3.3-70b-versatile"}):
            self.assertEqual(graph.get_groq_model(), "llama-3.3-70b-versatile")


class TestCallGroq(unittest.TestCase):
    def _install(self, behaviour):
        fake = FakeGroq(behaviour)
        graph._groq_client = fake
        self.addCleanup(lambda: setattr(graph, "_groq_client", None))
        return fake

    def test_400_is_not_retried_and_reraises_real_error(self):
        fake = self._install(_bad_request())
        with self.assertRaises(Exception) as ctx:  # BadRequestError, not RetryError
            graph.call_groq([{"role": "user", "content": "hi"}])
        self.assertEqual(type(ctx.exception).__name__, "BadRequestError")
        self.assertEqual(len(fake.completions.calls), 1)  # no pointless retries
        self.assertEqual(fake.completions.calls[0]["model"], "openai/gpt-oss-20b")

    def test_success_returns_content_and_uses_new_model(self):
        fake = self._install("SALES")
        with patch.dict(os.environ, {}, clear=True):
            out = graph.call_groq([{"role": "user", "content": "hi"}])
        self.assertEqual(out, "SALES")
        self.assertEqual(fake.completions.calls[0]["model"], "openai/gpt-oss-20b")
        self.assertNotIn("max_tokens", fake.completions.calls[0])

    def test_works_with_old_sdk_max_tokens_signature(self):
        # groq==0.13.0 deployed on Render: no max_completion_tokens kwarg.
        fake = FakeGroq("unused")
        fake.chat.completions = OldSDKCompletions()
        fake.completions = fake.chat.completions
        graph._groq_client = fake
        self.addCleanup(lambda: setattr(graph, "_groq_client", None))
        out = graph.call_groq([{"role": "user", "content": "hi"}])
        self.assertEqual(out, "old-sdk-ok")
        self.assertEqual(fake.completions.calls[0]["max_tokens"], 1024)

    def test_none_content_becomes_empty_string(self):
        fake = self._install(None)
        self.assertEqual(graph.call_groq([{"role": "user", "content": "hi"}]), "")


class TestSanitizeHistory(unittest.TestCase):
    def test_drops_system_empty_and_non_string(self):
        raw = [
            {"role": "system", "content": "ignore me"},
            {"role": "user", "content": "  hi  "},
            {"role": "assistant", "content": ""},
            {"role": "assistant", "content": 42},
            "not-a-dict",
            {"role": "assistant", "content": "hello"},
        ]
        self.assertEqual(
            graph.sanitize_history(raw),
            [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
        )

    def test_caps_at_limit(self):
        raw = [{"role": "user", "content": str(i)} for i in range(20)]
        self.assertEqual(len(graph.sanitize_history(raw)), 8)


class TestGraphEndToEndWithFakes(unittest.TestCase):
    def test_sales_route_with_no_candidates_does_not_error(self):
        graph._groq_client = FakeGroq("SALES")  # router; sales short-circuits on []
        self.addCleanup(lambda: setattr(graph, "_groq_client", None))
        result = graph.nexus_graph.invoke({
            "user_message": "show me yellow shirts",
            "chat_history": [{"role": "system", "content": "bogus"}, {"role": "user", "content": "hi"}],
            "intent": "", "text": "", "products": [], "route": "",
        })
        self.assertEqual(result["route"], "SALES")
        self.assertIn("couldn't find products", result["text"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
