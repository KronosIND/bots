"""A small stand-in for aiohttp.ClientSession with scripted HTTP routes and websockets."""

import asyncio
import json
from types import SimpleNamespace

import aiohttp


class Reply:
    def __init__(self, json_data=None, status=200, body=b""):
        self.status = status
        self.json_data = json_data
        self.body = body
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self.json_data

    async def text(self):
        return json.dumps(self.json_data)

    async def read(self):
        return self.body

    async def iter_chunked(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientError(f"HTTP {self.status}")


class WebSocket:
    """Plays ``greeting`` first, then whatever ``answer(frame)`` returns for each sent frame."""

    def __init__(self, answer, greeting=()):
        self.answer = answer
        self.pending = list(greeting)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send_json(self, frame):
        self.sent.append(frame)
        self.pending.extend(self.answer(frame))

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.pending:
            raise StopAsyncIteration
        message = self.pending.pop(0)
        if isinstance(message, dict):
            return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(message))
        return SimpleNamespace(type=message, data=None)


class FakeWeb:
    """Install with ``monkeypatch.setattr(aiohttp, "ClientSession", web)``."""

    def __init__(self):
        self.routes = []
        self.requests = []
        self.sockets = []

    def on(self, method, url_part, json_data=None, status=200, body=b"", error=None):
        """Answer a request. Repeats for one route are used in order and the last one stays."""
        self.routes.append((method, url_part, error or Reply(json_data, status, body)))
        return self

    def urls(self, method=None):
        return [r.url for r in self.requests if method in (None, r.method)]

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _request(self, method, url, **kwargs):
        self.requests.append(SimpleNamespace(method=method, url=url, **kwargs))
        matches = [r for r in self.routes if r[0] == method and r[1] in url]
        if not matches:
            raise aiohttp.ClientError(f"no route for {method} {url}")
        if len(matches) > 1:
            self.routes.remove(matches[0])
        if isinstance(matches[0][2], Exception):
            raise matches[0][2]
        return matches[0][2]

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._request("POST", url, **kwargs)

    def ws_connect(self, url, **kwargs):
        self.requests.append(SimpleNamespace(method="WS", url=url, **kwargs))
        if not self.sockets:
            raise aiohttp.ClientError("connection refused")
        return self.sockets.pop(0) if len(self.sockets) > 1 else self.sockets[0]


def skip_sleeps(monkeypatch):
    """Make asyncio.sleep return at once and record how long each call asked for."""
    real_sleep = asyncio.sleep
    naps = []

    async def sleep(seconds, result=None):
        naps.append(seconds)
        await real_sleep(0)
        return result

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return naps
