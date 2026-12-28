"""
Tests for the standalone worker entrypoint (worker.py) and JenniferBot's
worker mode.

Discord is replaced by stand-ins: the HTTP layer answers /users/@me with a
fake bot user and application_info() is mocked, so login() runs for real
without a network. No gateway connection is ever opened.
"""

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import bot.client as client_module
import worker as worker_module
from bot.client import JenniferBot
from core.config import JenniferConfig
from core.persistent_queue import PersistentQueue, Task

FAKE_USER = {
    "id": "1100000000000000001",
    "username": "jennifer",
    "discriminator": "0",
    "global_name": None,
    "avatar": None,
    "bot": True,
}


def _config(token: str = "test-token") -> JenniferConfig:
    return JenniferConfig(name="TestJennifer", discord_token=token)


@pytest.fixture
def side_effects(monkeypatch, tmp_path: Path):
    """Run in a temp dir and replace process-wide services with mocks."""
    monkeypatch.chdir(tmp_path)  # TaskManager uses ./data
    mocks = {
        "history_init": AsyncMock(),
        "redis_connect": AsyncMock(),
        "redis_close": AsyncMock(),
        "health_start": AsyncMock(),
        "health_stop": AsyncMock(),
        "metrics": MagicMock(),
    }
    monkeypatch.setattr(client_module.history_manager, "initialize", mocks["history_init"])
    monkeypatch.setattr(client_module.redis_manager, "connect", mocks["redis_connect"])
    monkeypatch.setattr(client_module.redis_manager, "close", mocks["redis_close"])
    monkeypatch.setattr(client_module.health_monitor, "start", mocks["health_start"])
    monkeypatch.setattr(client_module.health_monitor, "stop", mocks["health_stop"])
    monkeypatch.setattr(client_module, "start_metrics_server", mocks["metrics"])
    return mocks


def _stub_discord_http(bot: JenniferBot, calls: list) -> None:
    """Answer the login's REST calls without a network."""

    async def fake_request(route, **kwargs):
        calls.append((route.method, route.path, bot.http.token))
        if route.path == "/users/@me":
            return FAKE_USER
        raise AssertionError(f"unexpected Discord API call: {route.method} {route.path}")

    bot.http.request = fake_request
    bot.application_info = AsyncMock(return_value=MagicMock(
        id=1100000000000000001, interactions_endpoint_url=None, flags=MagicMock(),
    ))


@pytest.mark.asyncio
class TestWorkerModeLogin:
    async def test_login_authenticates_and_prepares_only_worker_state(self, side_effects):
        bot = JenniferBot(_config(), worker_mode="image")
        calls: list = []
        _stub_discord_http(bot, calls)
        bot.tree.sync = AsyncMock()

        await bot.login("test-token")
        try:
            assert ("GET", "/users/@me", "test-token") in calls
            assert bot.http.token == "test-token"
            assert bot.user is not None and bot.user.name == "jennifer"
            # Shared state is ready...
            assert all(q._initialized for q in bot.task_manager.queues.values())
            side_effects["history_init"].assert_awaited_once()
            # ...but nothing that belongs to the main bot process was started.
            side_effects["health_start"].assert_not_called()
            side_effects["metrics"].assert_not_called()
            bot.tree.sync.assert_not_called()
            assert bot._queue_workers == []
        finally:
            await bot.close()

    async def test_worker_refuses_to_process_before_login(self, side_effects):
        bot = JenniferBot(_config(), worker_mode="image")
        bot._process_image_task = AsyncMock()
        try:
            with pytest.raises(RuntimeError, match="Log in to Discord"):
                await bot.run_standalone_worker("image")
            bot._process_image_task.assert_not_called()
        finally:
            await bot.close()

    async def test_rejects_unknown_worker_mode(self):
        with pytest.raises(ValueError):
            JenniferBot(_config(), worker_mode="music")


@pytest.mark.asyncio
class TestStandaloneWorkerEndToEnd:
    async def test_logged_in_worker_processes_task_queued_by_bot_process(self, side_effects):
        """The bot's put() reaches a separate, authenticated worker instance."""
        bot = JenniferBot(_config(), worker_mode="image")
        calls: list = []
        _stub_discord_http(bot, calls)
        for q in bot.task_manager.queues.values():
            q.poll_interval = 0.05

        processed = asyncio.Event()
        seen = {}

        async def fake_process(task: Task):
            # Processing happens with an authenticated HTTP client.
            seen["token"] = bot.http.token
            seen["payload"] = task.payload
            processed.set()

        bot._process_image_task = fake_process

        await bot.login("test-token")
        runner = asyncio.create_task(bot.run_standalone_worker("image"))
        await asyncio.sleep(0.1)

        # A different queue instance on the same file stands in for the bot.
        bot_process_queue = PersistentQueue(str(Path("data") / "image_queue.db"))
        task_id = await bot_process_queue.put(Task(
            id=None, type="image",
            payload={"channel_id": 1, "message_id": 2, "user_id": 3},
            user_id=3, created_at=time.time(),
        ))

        await asyncio.wait_for(processed.wait(), timeout=5)
        deadline = time.monotonic() + 5
        while (await bot_process_queue.get_stats())["done"] != 1:
            assert time.monotonic() < deadline, "task was never marked done"
            await asyncio.sleep(0.05)
        await bot.close()
        await asyncio.wait_for(runner, timeout=5)

        assert seen["token"] == "test-token"
        assert seen["payload"]["message_id"] == 2
        stats = await bot_process_queue.get_stats()
        assert stats["done"] == 1, stats
        assert task_id is not None


class FakeBot:
    """Records the order run_worker drives the client in."""

    def __init__(self, config, config_path, worker_mode, events, fail_with=None):
        self.events = events
        self.fail_with = fail_with
        self.user = None
        events.append(("init", worker_mode))

    async def login(self, token):
        self.events.append(("login", token))
        self.user = "jennifer"

    async def run_standalone_worker(self, worker_type):
        self.events.append(("run", worker_type, self.user))
        if self.fail_with:
            raise self.fail_with

    async def close(self):
        self.events.append(("close",))


@pytest.mark.asyncio
class TestRunWorker:
    async def test_logs_in_before_processing_and_closes(self):
        events: list = []

        def factory(config, config_path, worker_mode):
            return FakeBot(config, config_path, worker_mode, events)

        await worker_module.run_worker("video", _config(" tok "), "cfg.json", bot_cls=factory)

        assert events == [
            ("init", "video"),
            ("login", "tok"),
            ("run", "video", "jennifer"),
            ("close",),
        ]

    async def test_closes_client_when_worker_fails(self):
        events: list = []

        def factory(config, config_path, worker_mode):
            return FakeBot(config, config_path, worker_mode, events, RuntimeError("boom"))

        with pytest.raises(RuntimeError, match="boom"):
            await worker_module.run_worker("message", _config(), "cfg.json", bot_cls=factory)
        assert events[-1] == ("close",)

    async def test_missing_token_stops_before_creating_client(self):
        events: list = []

        def factory(config, config_path, worker_mode):
            return FakeBot(config, config_path, worker_mode, events)

        with pytest.raises(SystemExit, match="discord_token"):
            await worker_module.run_worker("image", _config(token=""), "cfg.json", bot_cls=factory)
        assert events == []
