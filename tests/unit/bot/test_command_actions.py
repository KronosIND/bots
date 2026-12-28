"""What each bot command does, one class per group of commands."""

import sys
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from bot.commands import handlers
from bot.commands.handlers import handle_command
from core.config import JenniferConfig
from utils import image_gen, openclaw

ADMIN = 987654321


@pytest.fixture
def config(minimal_config_dict):
    return JenniferConfig._migrate_legacy(minimal_config_dict)


@pytest.fixture
def message(mock_discord_message):
    """A message from an admin in a server text channel."""
    message = mock_discord_message
    message.channel.type = discord.ChannelType.text
    message.author.id = ADMIN
    message.add_reaction = AsyncMock()
    message.channel.send = AsyncMock(return_value=MagicMock(id=50, edit=AsyncMock()))
    return message


@pytest.fixture
def histories(temp_dir):
    return {str(ADMIN): [{"content": "old"}]}


@pytest.fixture
def run(message, config, histories, temp_dir):
    async def run(command):
        """Send a command and return everything the bot said, edits included."""
        message.channel.send.reset_mock()
        message.channel.send.return_value.edit.reset_mock()
        message.content = command
        bot = MagicMock(guilds=[1, 2], latency=0.05, voice_clients=[])
        assert await handle_command(message, config, histories, bot, str(temp_dir / "h.json"), command)
        calls = message.channel.send.await_args_list + message.channel.send.return_value.edit.await_args_list
        return "\n".join(str(call.args[0] if call.args else call.kwargs.get("content")) for call in calls)
    return run


def ordinary_user(message):
    message.author.id = 5
    message.author.guild_permissions = SimpleNamespace(
        administrator=False, manage_guild=False, manage_messages=False, moderate_members=False)
    message.channel.type = discord.ChannelType.private


class TestPermissions:
    @pytest.mark.parametrize("command", [
        "!txt2vid a cat", "!check models", "!load model x", "!change model x", "!new session",
        "!recreate agent", "!reset agent",
    ])
    async def test_ordinary_users_are_turned_away(self, run, message, histories, web, command):
        ordinary_user(message)
        reply = await run(command)
        assert "denied" in reply or "admin-only" in reply
        assert web.requests == [] and histories[str(ADMIN)]

    @pytest.mark.parametrize("command", ["!draw a cat", "!txt2vid a cat"])
    async def test_bot_needs_to_attach_files(self, run, message, config, command, monkeypatch):
        queue = MagicMock(put=AsyncMock())
        monkeypatch.setattr(handlers, "image_queue", queue)
        monkeypatch.setattr(handlers, "video_queue", queue)
        config.video.zai_api_key = "k"
        send = message.channel.send
        message.channel = MagicMock(spec=discord.TextChannel, send=send, type=discord.ChannelType.text)
        message.guild.me.guild_permissions.attach_files = False
        assert "permission to attach files" in await run(command)
        queue.put.assert_not_awaited()


class TestModels:
    async def test_list(self, run, monkeypatch):
        check = AsyncMock(return_value=[f"m{i}" for i in range(25)])
        monkeypatch.setattr(image_gen, "check_models", check)
        reply = await run("!check models")
        assert "m19" in reply and "m20" not in reply and "5 more" in reply
        check.return_value = []
        assert "No models" in await run("!check models")
        check.side_effect = RuntimeError("offline")
        assert "offline" in await run("!check models")

    async def test_load(self, run, config, monkeypatch):
        seen = []

        async def switch(config, message, load_msg):
            seen.append(config.sd.model)
            return result

        monkeypatch.setattr(image_gen, "check_current_model", switch)
        assert "specify a model" in await run("!load model")
        result = None
        assert "Failed to load" in await run("!load model new")
        assert config.sd.model == "test-model"
        result = ("new", "new")
        assert "Model loaded: `new`" in await run("!load model new")
        assert config.sd.model == "new" and seen == ["new", "new"]

    async def test_load_error_restores_the_model(self, run, config, monkeypatch):
        monkeypatch.setattr(image_gen, "check_current_model", AsyncMock(side_effect=RuntimeError("offline")))
        assert "offline" in await run("!load model new")
        assert config.sd.model == "test-model"

    async def test_change(self, run, config, monkeypatch):
        change = AsyncMock(return_value=False)
        monkeypatch.setattr(openclaw, "change_openclaw_model", change)
        assert "specify a model" in await run("!change model")
        assert "Failed to change" in await run("!change model new")
        assert config.openclaw.model == "test-model"
        change.return_value = True
        assert "Model changed" in await run("!change model new")
        assert config.openclaw.model == "new"
        change.side_effect = RuntimeError("offline")
        assert "offline" in await run("!change model new")


class TestSessions:
    async def test_new_session(self, run, histories, monkeypatch):
        start = AsyncMock(return_value=True)
        monkeypatch.setattr(openclaw, "start_openclaw_new_session", start)
        assert "New session started" in await run("!new session")
        assert histories[str(ADMIN)] == []
        start.return_value = False
        assert "gateway session reset failed" in await run("!new session")
        start.side_effect = RuntimeError("offline")
        assert "offline" in await run("!new session")

    async def test_reset_agent(self, run, histories, monkeypatch):
        reset = AsyncMock()
        monkeypatch.setattr(openclaw, "reset_openclaw_messages", reset)
        assert "Messages reset" in await run("!reset agent")
        assert histories[str(ADMIN)] == []
        reset.side_effect = RuntimeError("offline")
        assert "offline" in await run("!reset agent")

    async def test_recreate_agent_error(self, run, monkeypatch):
        monkeypatch.setattr(openclaw, "delete_openclaw_agent", AsyncMock(side_effect=RuntimeError("offline")))
        assert "offline" in await run("!recreate agent")


class TestVoiceChannel:
    @pytest.fixture
    def room(self, message, monkeypatch):
        module = ModuleType("utils.voice_recv_class")
        module.VoiceRecvClient = MagicMock()
        monkeypatch.setitem(sys.modules, "utils.voice_recv_class", module)
        message.author.voice.channel.connect = AsyncMock(return_value=MagicMock())
        return message.author.voice.channel

    async def test_join(self, run, message, room, config):
        await run("!join_vc")
        room.connect.return_value.handle_audio_processing.assert_called_once_with(message)
        message.add_reaction.assert_awaited_once_with("👍")
        room.connect.await_args.kwargs["cls"]("client", "channel")
        sys.modules["utils.voice_recv_class"].VoiceRecvClient.assert_called_once_with(config, "client", "channel")

    @pytest.mark.parametrize("missing", ["connect", "speak"])
    async def test_join_needs_permission(self, run, message, room, missing):
        setattr(message.guild.me.guild_permissions, missing, False)
        assert "don't have permission" in await run("!join_vc")
        room.connect.assert_not_awaited()

    @pytest.mark.parametrize("error, text", [
        (discord.errors.ClientException("x"), "already in a voice channel"),
        (RuntimeError("no codec"), "no codec"),
    ])
    async def test_join_errors(self, run, room, error, text):
        room.connect.side_effect = error
        assert text in await run("!join_vc")

    async def test_leave(self, run, message, monkeypatch):
        monkeypatch.setattr(handlers, "music_players", {message.guild.id: MagicMock()})
        message.guild.voice_client = MagicMock(disconnect=AsyncMock())
        assert "Left voice channel" in await run("!leave_vc")
        assert handlers.music_players == {}
        message.guild.voice_client.disconnect.side_effect = RuntimeError("stuck")
        assert "stuck" in await run("!leave_vc")


class TestMusicCommands:
    @pytest.fixture
    def player(self, message, monkeypatch):
        player = MagicMock(now_playing=None, voice_client=None)
        for name in ("join", "enqueue", "play_next", "skip", "stop", "pause", "resume", "set_volume"):
            setattr(player, name, AsyncMock())
        player.is_playing.return_value = False
        monkeypatch.setattr(handlers, "music_players", {message.guild.id: player})
        monkeypatch.setattr(handlers, "get_player", lambda *args: player)
        return player

    async def test_play(self, run, message, player):
        assert "provide a URL" in await run("!play")
        await run("!play http://song.test")
        player.join.assert_awaited_once_with(message.author.voice.channel)
        player.enqueue.assert_awaited_once_with("http://song.test")
        player.play_next.assert_awaited_once()

        player.voice_client = MagicMock()
        player.is_playing.return_value = True
        assert "Added to queue" in await run("!play http://song.test")
        player.join.assert_awaited_once()
        player.play_next.assert_awaited_once()

        player.enqueue.side_effect = RuntimeError("bad link")
        assert "bad link" in await run("!play http://song.test")

    @pytest.mark.parametrize("command", ["skip", "stop", "pause", "resume"])
    async def test_controls(self, run, player, command):
        await run(f"!{command}")
        getattr(player, command).assert_awaited_once_with()

    async def test_volume(self, run, player):
        assert "Volume set to 40%" in await run("!volume 0.4")
        player.set_volume.assert_awaited_once_with(0.4)

    async def test_now_playing(self, run, player):
        assert "Nothing" in await run("!now_playing")
        player.now_playing = "A Song"
        assert "A Song" in await run("!now_playing")

    async def test_queue(self, run, player):
        player.get_queue_list.return_value = []
        assert "empty" in await run("!queue")
        player.get_queue_list.return_value = [f"song{i}" for i in range(12)]
        reply = await run("!queue")
        assert "10. song9" in reply and "song10" not in reply and "2 more" in reply

    @pytest.mark.parametrize("command", ["skip", "stop", "volume 1", "now_playing", "queue", "pause", "resume"])
    async def test_without_a_player_or_a_server(self, run, message, player, command, monkeypatch):
        monkeypatch.setattr(handlers, "music_players", {})
        reply = await run(f"!{command}")
        assert bool(reply) is (command not in ("pause", "resume"))
        message.guild = None
        assert await run(f"!{command}") == ""


class TestStatus:
    def fields(self, message):
        return {f.name: f.value for f in message.channel.send.await_args.kwargs["embed"].fields}

    async def test_everything_up(self, run, message, config, web, monkeypatch):
        config.openclaw.model_endpoint = "http://local.test"
        for number, queue in enumerate(("image_queue", "video_queue", "message_queue")):
            monkeypatch.setattr(handlers, queue, MagicMock(**{"qsize.return_value": number}))
        web.on("GET", "/health").on("GET", "/models", {"data": [1, 2]}).on("GET", "/options", {})
        await run("!status")
        fields = self.fields(message)
        assert fields["OpenClaw Gateway"] == "🟢 Online"
        assert fields["LocalAI"] == "🟢 2 models"
        assert fields["Image Backend"].startswith("🟢")
        assert fields["🤖 Bot Stats"] == "Guilds: 2\nLatency: 50ms"
        assert fields["📋 Queue Depth"] == "Images: 0\nMessages: 2\nVideos: 1"

    async def test_problems_are_shown(self, run, message, web):
        web.on("GET", "/health", status=500).on("GET", "/models", status=502).on("GET", "/options", status=503)
        await run("!status")
        assert [v.split()[-1] for v in list(self.fields(message).values())[:3]] == ["500", "502", "503"]
        web.routes.clear()
        await run("!status")
        assert all(v.startswith("🔴") for v in list(self.fields(message).values())[:3])


class TestOtherCommands:
    async def test_teamviewer(self, run, message, config, monkeypatch):
        from utils import teamviewer

        call = AsyncMock()
        monkeypatch.setattr(teamviewer, "teamviewer", call)
        await run("!teamviewer")
        call.assert_awaited_once_with(config, message)
        call.side_effect = RuntimeError("no ssh")
        assert "no ssh" in await run("!teamviewer")

    async def test_help_hides_admin_commands(self, run, message):
        async def sections():
            await run("!help")
            return [f.name for f in message.channel.send.await_args.kwargs["embed"].fields]

        assert len(await sections()) == 4
        ordinary_user(message)
        assert len(await sections()) == 3
        message.channel.type = discord.ChannelType.text
        assert len(await sections()) == 2

    async def test_framepack_needs_no_key(self, run, config, monkeypatch):
        queue = MagicMock(put=AsyncMock())
        monkeypatch.setattr(handlers, "video_queue", queue)
        config.video.backend = "framepack"
        assert "FRAMEPACK" in await run("!txt2vid a cat --image p.png")
        assert queue.put.await_args.args[0].payload["image_path"] == "p.png"


class TestHandleMessages:
    """The handler-level entry point, which filters messages and queues the rest."""

    @pytest.fixture(autouse=True)
    def queue(self, monkeypatch):
        queue = MagicMock(put=AsyncMock())
        monkeypatch.setattr(handlers, "message_queue", queue)
        monkeypatch.setattr(handlers, "active_users", {})
        monkeypatch.setattr(handlers, "remove_user_from_active", AsyncMock())
        return queue

    @pytest.fixture
    def send(self, message, config, queue):
        me = SimpleNamespace(id=99)
        message.channel.id = config.allowed_channels[0]
        message.channel.fetch_message = AsyncMock()
        message.channel.typing.return_value = MagicMock(
            __aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))

        async def send(content="hello"):
            """Handle a message and say whether it was queued for an answer."""
            message.content = content
            queue.put.reset_mock()
            await handlers.handle_messages(message, config, {}, "h.json", MagicMock(user=me))
            return queue.put.await_count == 1

        send.me = me
        return send

    async def test_named_then_continued(self, send, queue):
        assert not await send("hello")
        assert await send("hello TestJennifer")
        assert queue.put.await_args.args[0].payload["message_content"] == "hello TestJennifer"
        assert await send("and then?")

    async def test_timed_out_conversation(self, send, message, config):
        handlers.active_users[message.author.id] = time.time() - config.interaction_timeout - 5
        assert not await send("hello")

    async def test_mention(self, send, message):
        message.mentions = [send.me]
        assert await send("hello")

    async def test_replies(self, send, message):
        message.reference = SimpleNamespace(message_id=4)
        message.channel.fetch_message.return_value = SimpleNamespace(author=SimpleNamespace(id=5))
        assert not await send("TestJennifer")
        message.channel.fetch_message.return_value = SimpleNamespace(author=send.me)
        assert await send("hello")

    async def test_reply_to_a_deleted_message(self, send, message):
        message.reference = SimpleNamespace(message_id=4)
        message.channel.fetch_message.side_effect = discord.NotFound(MagicMock(status=404), "gone")
        assert not await send("TestJennifer")

    async def test_everything_when_configured(self, send, config):
        config.only_when_called = False
        assert await send("hello")

    async def test_filters(self, send, message, config):
        assert not await send("TestJennifer spam")
        config.ignored_users.append(message.author.id)
        assert not await send("TestJennifer")
        config.ignored_users.clear()
        message.channel.id = 1
        assert not await send("TestJennifer")

    async def test_direct_messages(self, send, message, config):
        message.channel.type = discord.ChannelType.private
        assert await send("hello")
        config.allow_dm_responses = False
        assert not await send("hello")
        assert "cannot talk here" in message.channel.send.await_args.args[0]

    async def test_command_is_not_queued(self, send, message):
        assert not await send("!nonsense")
        assert "Unknown command" in message.channel.send.await_args.args[0]

    async def test_without_a_queue(self, send, message, config, monkeypatch, queue):
        monkeypatch.setattr(handlers, "message_queue", None)
        assert not await send("hello TestJennifer")


async def test_active_user_expires(monkeypatch):
    from tests.fixtures.web_mocks import skip_sleeps

    naps = skip_sleeps(monkeypatch)
    monkeypatch.setattr(handlers, "active_users", {1: 0.0, 2: 0.0})
    await handlers.remove_user_from_active(1, 60)
    await handlers.remove_user_from_active(3, 60)
    assert handlers.active_users == {2: 0.0} and naps == [60, 60]
