"""Stand-ins for testing the content_safety refusals with neutral placeholders."""

import json
import re
from types import SimpleNamespace

import aiohttp

# Placeholders for words the real patterns match. Tests swap these in with ``placeholder_words``.
TERM = "PLACEHOLDER-TERM"
MINOR = "PLACEHOLDER-MINOR"
EXPLICIT = "PLACEHOLDER-EXPLICIT"
SENSITIVE = "PLACEHOLDER-SENSITIVE"

# What the stand-in meaning check is told to refuse.
BLOCKED = "PLACEHOLDER-BLOCKED"


def placeholder_words(monkeypatch):
    """Make the word layer match the placeholders instead of real words."""
    from utils import sanitization

    monkeypatch.setattr(sanitization, "_PROHIBITED_TERMS", re.compile(TERM))
    monkeypatch.setattr(sanitization, "_MINOR_INDICATORS", re.compile(MINOR))
    monkeypatch.setattr(sanitization, "_EXPLICIT_INDICATORS", re.compile(EXPLICIT))
    monkeypatch.setattr(sanitization, "_SENSITIVE_INDICATORS", re.compile(SENSITIVE))


class StandInCheck:
    """Replaces content_safety._ask_model. Refuses what ``refuses`` says, or answers ``answer``."""

    def __init__(self):
        self.refuses = lambda material: BLOCKED in material["text"]
        self.answer = None
        self.error = None
        self.models = []
        self.seen = []

    async def __call__(self, model, content):
        material = json.loads(content[content.rindex('\n{"id"'):])
        self.models.append(model)
        self.seen.append(material)
        if self.error:
            raise self.error
        if self.answer is not None:
            return self.answer(material) if callable(self.answer) else self.answer
        verdict = "refuse" if self.refuses(material) else "allow"
        return json.dumps({"id": material["id"], "verdict": verdict})


class FakeResponse:
    def __init__(self, json_data=None, status=200):
        self.status = status
        self._json = json_data

    async def json(self):
        return self._json

    async def text(self):
        return json.dumps(self._json)

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientError(f"HTTP {self.status}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeHTTP:
    """Replaces aiohttp.ClientSession and records every request."""

    def __init__(self, json_data=None, status=200):
        self.json_data = json_data
        self.status = status
        self.requests = []

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _request(self, method, url, **kwargs):
        self.requests.append(SimpleNamespace(method=method, url=url, **kwargs))
        return FakeResponse(self.json_data, self.status)

    def post(self, url, **kwargs):
        return self._request("POST", url, **kwargs)

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)
