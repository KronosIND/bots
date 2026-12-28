"""The Discord client: which messages it answers, its queue workers, start and shutdown."""

import asyncio
import json
import logging
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from bot import client as client_module
from bot.client import JenniferBot, start_bot
from bot.commands import handlers
from core.config import JenniferConfig
from core.persistent_queue import Task
from tests.fixtures.web_mocks import skip_sleeps
from utils import content_safety

CHANNEL = 7
USER = 1


def typing():
    return MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))


def not_found():
    return discord.NotFound(MagicMock(status=404), "gone")


@pytest.fixture
def config():
    return JenniferConfig(name="TestBot", allowed_channels=[CHANNEL], log_level="INFO")


@pytest.fixture
def me():
    return SimpleNamespace(id=99)


@pytest.fixture
def bot(config, me, monkeypatch, temp_dir):
    """A client that never connects. Its queues are mocks."""
    monkeypatch.setattr(client_module, "active_users", {})
    monkeypatch.setattr(JenniferBot, "user", me, raising=False)
    monkeypatch.chdir(temp_dir)
    bot = JenniferBot.__new__(JenniferBot)
    bot.config = config
    bot.user_message_histories = {}
    bot.history_file_name = str(temp_dir / "h.json")
    for name in ("image_queue", "video_queue", "message_queue"):
        setattr(bot, name, MagicMock(put=AsyncMock(), get=AsyncMock(), mark_done=AsyncMock(),
                                     mark_failed=AsyncMock(), cleanup_old_tasks=AsyncMock()))
    return bot


@pytest.fixture
def channel():
    channel = MagicMock(id=CHANNEL, send=AsyncMock(), fetch_message=AsyncMock())
    channel.typing.side_effect = typing
    return channel


@pytest.fixture
def message(channel):
    message = MagicMock(id=5, content="hello", mentions=[], reference=None, channel=channel)
    message.author.id = USER
    message.author.bot = False
    message.author.display_name = "Sam"
    return message


def task(**payload):
    return Task(id=3, type="x", user_id=USER, created_at=time.time(),
                payload={"channel_id": CHANNEL, "message_id": 5, "user_name": "Sam", "prompt": "a cat", **payload})


class TestWhichMessagesAreAnswered:
    async def answered(self, bot, message):
        await bot.on_message(message)
        return bot.message_queue.put.await_count == 1

    async def test_named(self, bot, message):
        message.content = "hey testbot"
        assert await self.answered(bot, message)
        queued = bot.message_queue.put.await_args.args[0]
        assert (queued.type, queued.user_id, queued.payload["message_id"]) == ("message", USER, 5)
        assert USER in client_module.active_users

    async def test_mentioned(self, bot, message, me):
        message.mentions = [me]
        assert await self.answered(bot, message)

    async def test_reply_to_the_bot(self, bot, message, me):
        message.reference = SimpleNamespace(message_id=1, resolved=SimpleNamespace(author=me))
        assert await self.answered(bot, message)

    async def test_ordinary_talk(self, bot, message):
        assert not await self.answered(bot, message)
        bot.config.only_when_called = False
        assert await self.answered(bot, message)

    async def test_conversation_continues_until_it_times_out(self, bot, message):
        client_module.active_users[USER] = time.time() - bot.config.interaction_timeout - 5
        assert not await self.answered(bot, message)
        client_module.active_users[USER] = time.time() - 5
        assert await self.answered(bot, message)

    @pytest.mark.parametrize("change", [
        lambda bot, message: setattr(message.author, "bot", True),
        lambda bot, message: bot.config.ignored_users.append(USER),
        lambda bot, message: bot.config.ignored_words.append("HEY"),
        lambda bot, message: setattr(message.channel, "id", 8),
    ])
    async def test_ignored(self, bot, message, change):
        message.content = "hey testbot"
        change(bot, message)
        assert not await self.answered(bot, message)
        message.channel.send.assert_not_awaited()

    async def test_direct_messages(self, bot, message):
        message.channel = MagicMock(spec=discord.DMChannel, id=8, send=AsyncMock(), typing=typing)
        bot.config.allow_dm_responses = False
        assert not await self.answered(bot, message)
        assert "can't respond to DMs" in message.channel.send.await_args.args[0]
        bot.config.allowed_dm_users.append(USER)
        assert await self.answered(bot, message)

    async def test_command(self, bot, message, monkeypatch):
        handle = AsyncMock(return_value=True)
        monkeypatch.setattr(client_module, "handle_command", handle)
        message.content = "TestBot !help"
        assert not await self.answered(bot, message)
        assert handle.await_args.kwargs["parsed_command"] == "!help"
        handle.return_value = False
        assert await self.answered(bot, message)

    async def test_errors_do_not_escape(self, bot, message, monkeypatch):
        monkeypatch.setattr(client_module, "handle_command", AsyncMock(side_effect=RuntimeError("x")))
        message.content = "!help"
        assert not await self.answered(bot, message)


class TestWorkers:
    """Each worker takes tasks until the client closes."""

    @pytest.fixture(params=["image", "video", "message"])
    def worker(self, request, bot, monkeypatch):
        skip_sleeps(monkeypatch)
        monkeypatch.setattr(JenniferBot, "is_closed", lambda self: False)
        queue = getattr(bot, f"{request.param}_queue")
        process = AsyncMock()
        monkeypatch.setattr(bot, f"_process_{request.param}_task", process, raising=False)
        bot._notify_video_failure = AsyncMock()
        return SimpleNamespace(run=getattr(bot, f"_{request.param}_worker"), queue=queue, process=process,
                               kind=request.param)

    async def test_done(self, worker):
        job = task()
        worker.queue.get.side_effect = [job, asyncio.CancelledError()]
        await worker.run()
        worker.process.assert_awaited_once_with(job)
        worker.queue.mark_done.assert_awaited_once_with(job)
        worker.queue.mark_failed.assert_not_awaited()

    async def test_failed(self, worker, bot):
        job = task()
        worker.process.side_effect = RuntimeError("no backend")
        worker.queue.get.side_effect = [job, asyncio.CancelledError()]
        await worker.run()
        worker.queue.mark_failed.assert_awaited_once_with(job, "no backend")
        worker.queue.mark_done.assert_not_awaited()
        assert bot._notify_video_failure.await_count == (worker.kind == "video")

    async def test_survives_a_queue_error(self, worker):
        worker.queue.get.side_effect = [RuntimeError("locked"), task(), asyncio.CancelledError()]
        await worker.run()
        worker.queue.mark_done.assert_awaited_once()

    async def test_stops_when_the_client_closes(self, worker, monkeypatch):
        monkeypatch.setattr(JenniferBot, "is_closed", lambda self: True)
        await worker.run()
        worker.queue.get.assert_not_awaited()


class TestTasks:
    @pytest.fixture(autouse=True)
    def known_channel(self, bot, channel):
        bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL else None

    @pytest.fixture
    def draw(self, monkeypatch):
        from utils import image_gen

        draw = AsyncMock()
        monkeypatch.setattr(image_gen, "handle_image_generation", draw)
        return draw

    async def test_image(self, bot, channel, draw):
        status, original = MagicMock(), MagicMock()
        channel.fetch_message = AsyncMock(side_effect=lambda i: {5: status, 4: original}[i])
        await bot._process_image_task(task(original_message_id=4))
        draw.assert_awaited_once_with(bot.config, original, {}, bot, status)

    async def test_image_when_the_request_was_deleted(self, bot, channel, draw):
        status = MagicMock()
        channel.fetch_message.side_effect = [status, not_found()]
        await bot._process_image_task(task(original_message_id=4))
        assert draw.await_args.args[1] is status

    async def test_image_error_reaches_the_worker(self, bot, channel, draw):
        draw.side_effect = RuntimeError("x")
        with pytest.raises(RuntimeError):
            await bot._process_image_task(task())

    @pytest.mark.parametrize("kind", ["image", "video", "message"])
    async def test_gone_channel_or_message(self, bot, channel, draw, monkeypatch, kind):
        from utils import interactions, video_gen

        answer, video = AsyncMock(), MagicMock()
        monkeypatch.setattr(interactions, "handle_message_processing", answer)
        monkeypatch.setattr(video_gen, "VideoGenerator", video)
        process = getattr(bot, f"_process_{kind}_task")
        await process(task(channel_id=1))
        channel.fetch_message.assert_not_awaited()
        channel.fetch_message.side_effect = not_found()
        await process(task())
        draw.assert_not_awaited()
        answer.assert_not_awaited()
        video.assert_not_called()

    async def test_chat(self, bot, channel, monkeypatch):
        from utils import interactions

        answer = AsyncMock()
        monkeypatch.setattr(interactions, "handle_message_processing", answer)
        await bot._process_message_task(task())
        answer.assert_awaited_once_with(
            bot.config, channel.fetch_message.return_value, {}, bot.history_file_name)

    async def test_video(self, bot, channel, monkeypatch, temp_dir):
        from utils import video_gen

        (temp_dir / "v.mp4").write_bytes(b"v")
        generate = AsyncMock(return_value=str(temp_dir / "v.mp4"))
        monkeypatch.setattr(video_gen, "VideoGenerator", lambda config: SimpleNamespace(generate=generate))
        status = MagicMock(content="status", edit=AsyncMock(), delete=AsyncMock())
        channel.fetch_message.return_value = status
        await bot._process_video_task(task(image_path="p.png"))
        assert (generate.await_args.kwargs["prompt"], generate.await_args.kwargs["image_path"]) == ("a cat", "p.png")
        assert channel.send.await_args.kwargs["file"].filename == "v.mp4"
        status.delete.assert_awaited_once()

        generate.side_effect = RuntimeError("no memory")
        await bot._process_video_task(task())
        assert "no memory" in status.edit.await_args.kwargs["content"]

    async def test_video_failure_note(self, bot, channel):
        await bot._notify_video_failure(task(), "no memory")
        assert "Sorry Sam, video generation failed: no memory" in channel.send.await_args.args[0]
        channel.send.side_effect = RuntimeError("x")
        await bot._notify_video_failure(task(), "no memory")


class TestHistoryFile:
    def test_round_trip(self, bot):
        bot._load_message_histories()
        assert os.path.exists(bot.history_file_name) and bot.user_message_histories == {}
        bot.user_message_histories = {"1": [{"content": "hi"}]}
        bot._save_message_histories()
        bot.user_message_histories = {}
        bot._load_message_histories()
        assert bot.user_message_histories == {"1": [{"content": "hi"}]}

    @pytest.mark.parametrize("content", ["null", "{broken"])
    def test_unusable_file(self, bot, content):
        with open(bot.history_file_name, "w") as f:
            f.write(content)
        bot._load_message_histories()
        assert bot.user_message_histories == {}

    def test_save_error_is_contained(self, bot):
        bot.history_file_name = "/no/such/folder/h.json"
        bot._save_message_histories()


class TestLifecycle:
    @pytest.fixture(autouse=True)
    def no_shared_state(self, monkeypatch):
        """Constructing the client points the command handlers at its queues."""
        for name in ("image_queue", "video_queue", "message_queue"):
            monkeypatch.setattr(handlers, name, None)

    @pytest.fixture
    def app_dir(self, monkeypatch, temp_dir):
        """Send the container's /app paths to a temporary folder."""
        real = client_module.Path
        monkeypatch.setattr(client_module, "Path", lambda p: real(str(p).replace("/app", str(temp_dir), 1)))
        return temp_dir

    async def test_start_and_stop(self, config, temp_dir, app_dir, monkeypatch):
        monkeypatch.chdir(temp_dir)
        config_path = temp_dir / "config.json"
        config_path.write_text(json.dumps({"Name": "TestBot"}))
        bot = JenniferBot(config, str(config_path))
        assert handlers.message_queue is bot.message_queue
        bot.loop = asyncio.get_running_loop()
        bot.task_manager.initialize_all = AsyncMock()
        monkeypatch.setattr(JenniferBot, "is_closed", lambda self: False)
        for name in ("image_queue", "video_queue", "message_queue"):
            setattr(bot, name, MagicMock(get=asyncio.Event().wait))
        start = MagicMock()
        monkeypatch.setattr(bot._cleanup_old_data, "start", start)

        await bot.setup_hook()
        await asyncio.sleep(0)
        assert (app_dir / "healthy").exists()
        assert len(bot._queue_workers) == 3 and not any(w.done() for w in bot._queue_workers)
        start.assert_called_once()

        bot.user_message_histories = {"1": []}
        monkeypatch.setattr(discord.AutoShardedClient, "close", AsyncMock())
        await bot.close()
        assert all(w.done() for w in bot._queue_workers)
        assert json.loads((temp_dir / "TestBot_message_histories.json").read_text()) == {"1": []}
        discord.AutoShardedClient.close.assert_awaited_once()

    def test_config_reload(self, bot, monkeypatch):
        setup = MagicMock()
        monkeypatch.setattr(client_module, "setup_logging", setup)
        same = JenniferConfig(name="Renamed", log_level="INFO")
        bot._on_config_reload(same)
        assert bot.config is same
        setup.assert_not_called()
        bot._on_config_reload(JenniferConfig(name="Renamed", log_level="DEBUG"))
        assert setup.call_args.kwargs["log_level"] == "DEBUG"

    @pytest.mark.parametrize("value, seconds", [(9, 9), ("9", 9), (None, 15), ("", 15), ("soon", 15)])
    async def test_reload_applies_the_safety_check_timeout(self, bot, value, seconds):
        raw = {"OpenClawSafetyCheckTimeout": value}
        bot._on_config_reload(JenniferConfig._migrate_legacy(raw))
        assert content_safety._check_timeout["seconds"] == seconds

    async def test_hourly_cleanup(self, bot, app_dir):
        videos = app_dir / "data" / "videos"
        videos.mkdir(parents=True)
        for name, age in (("old.mp4", 8), ("new.mp4", 1)):
            (videos / name).write_bytes(b"")
            stamp = time.time() - age * 24 * 3600
            os.utime(videos / name, (stamp, stamp))
        await bot._cleanup_old_data()
        assert [p.name for p in videos.iterdir()] == ["new.mp4"]
        bot.video_queue.cleanup_old_tasks.assert_awaited_once_with(max_age_hours=24)

        bot.image_queue.cleanup_old_tasks.side_effect = RuntimeError("locked")
        await bot._cleanup_old_data()

    async def test_cleanup_waits_for_the_connection(self, bot):
        bot.wait_until_ready = AsyncMock()
        await bot._before_cleanup()
        bot.wait_until_ready.assert_awaited_once()

    async def test_connection_events_are_logged(self, bot, monkeypatch, caplog):
        caplog.set_level(logging.INFO, logger="bot.client")
        monkeypatch.setattr(JenniferBot, "guilds", [1, 2], raising=False)
        bot.task_manager = MagicMock(get_all_stats=AsyncMock(return_value={"image": 0}))
        await bot.on_ready()
        await bot.on_disconnect()
        await bot.on_resumed()
        member, out, room = SimpleNamespace(name="Sam"), SimpleNamespace(channel=None), SimpleNamespace(
            channel=SimpleNamespace(name="Lounge"))
        await bot.on_voice_state_update(member, out, room)
        await bot.on_voice_state_update(member, room, out)
        text = caplog.text
        for part in ("Connected to 2 guilds", "Disconnected", "Resumed", "Sam joined voice channel Lounge",
                     "Sam left voice channel Lounge"):
            assert part in text

    @pytest.mark.parametrize("error", [None, KeyboardInterrupt()])
    async def test_start_bot_always_closes(self, config, monkeypatch, error):
        made = MagicMock(start=AsyncMock(side_effect=error), close=AsyncMock())
        monkeypatch.setattr(client_module, "JenniferBot", MagicMock(return_value=made))
        monkeypatch.setattr(client_module, "setup_logging", MagicMock())
        config.discord_token = "t"
        await start_bot(config, "c.json")
        made.start.assert_awaited_once_with("t")
        made.close.assert_awaited_once()
