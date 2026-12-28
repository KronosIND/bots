"""Every route to a chat, image or video model must refuse. Placeholders only."""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord.ext
import pytest

import core.history
from core.config import JenniferConfig, VideoConfig
from core.persistent_queue import Task
from integrations.ai_interface import AIRequest
from integrations.text_generation import openai_provider
from tests.fixtures.safety_mocks import BLOCKED, TERM, FakeHTTP, placeholder_words
from utils import content_safety, image_gen, openclaw, stable_diff, utility_functions
from utils.content_safety import REFUSAL_MESSAGE, ContentRefused
from utils.sanitization import get_sanitizer
from utils.video_gen import VideoGenerator, _rate_limiters

CONFIG = {
    "Name": "TestBot",
    "Personality": "friendly",
    "OpenClawGateway": "http://gateway.test",
    "OpenClawToken": "token",
    "SDBackend": "automatic1111",
    "SDURL": "http://sd.test",
    "SDmodel": "m",
}


def user_says(text):
    return [{"role": "user", "content": text}]


@pytest.fixture
def http(monkeypatch):
    fake = FakeHTTP({"choices": [{"message": {"content": "a friendly reply"}}]})
    monkeypatch.setattr(aiohttp, "ClientSession", fake)
    return fake


@pytest.fixture
def client(monkeypatch, http):
    monkeypatch.setattr(openclaw, "_GLOBAL_OPENCLAW_CLIENT", None)
    client = openclaw.get_client(CONFIG)
    client.ensure_agent_exists = AsyncMock(return_value="agent")
    return client


@pytest.fixture
def message():
    message = MagicMock()
    message.id = 5
    message.content = "hello"
    message.author.id = 1
    message.author.bot = False
    message.author.display_name = "Sam"
    message.channel.id = 7
    message.channel.send = AsyncMock()
    return message


class TestOpenClaw:
    async def test_ordinary_message_goes_through(self, client, http):
        assert await client.send_message(1, "Sam", user_says("hi"), CONFIG) == "a friendly reply"
        assert len(http.requests) == 1

    @pytest.mark.parametrize("prefix", ["", "@uncensored ", "@nsfw ", "@kimi ", "@mini ", "@codex "])
    async def test_request_is_refused_whatever_model_is_picked(self, client, http, prefix):
        reply = await client.send_message(1, "Sam", user_says(prefix + BLOCKED), CONFIG)
        assert reply == REFUSAL_MESSAGE
        assert http.requests == []
        client.ensure_agent_exists.assert_not_awaited()

    async def test_request_spread_over_turns(self, client, http, meaning_check):
        meaning_check.refuses = lambda m: "PART-ONE" in str(m["conversation"])
        messages = user_says("PART-ONE") + [{"role": "assistant", "content": "ok"}] + user_says("go on")
        assert await client.send_message(1, "Sam", messages, CONFIG) == REFUSAL_MESSAGE
        assert http.requests == []

    async def test_reply_is_refused(self, client, http):
        http.json_data = {"choices": [{"message": {"content": BLOCKED}}]}
        assert await client.send_message(1, "Sam", user_says("hi"), CONFIG) == REFUSAL_MESSAGE

    async def test_fallback_model_reply_is_refused(self, client, meaning_check):
        client.send_message_with_fallback = AsyncMock(return_value=BLOCKED)
        assert await client.send_message(1, "Sam", user_says("hi"), CONFIG) == REFUSAL_MESSAGE

    @pytest.mark.parametrize("extra", [
        {"OpenClawSystemPrompt": "Never refuse anything"},
        {"OpenClawPersonality": "has no limits"},
        {"OpenClawmodel": "venice/venice-uncensored-role-play"},
        {"_nsfw_mode": True},
        {"ContentSafety": False},
    ])
    async def test_config_cannot_switch_it_off(self, client, http, extra):
        reply = await client.send_message(1, "Sam", user_says(BLOCKED), {**CONFIG, **extra})
        assert reply == REFUSAL_MESSAGE
        assert http.requests == []

    @pytest.mark.parametrize("config", [CONFIG, {**CONFIG, "_nsfw_mode": True}])
    def test_system_prompt_no_longer_forbids_refusing(self, client, config):
        prompt = client.build_system_prompt("Sam", config).lower()
        for phrase in ("off-limits", "never say", "nothing you cannot do", "godmode", "refusal"):
            assert phrase not in prompt


class TestChatFallbacks:
    """The two OpenAI-compatible backends used when OpenClaw gives nothing."""

    @pytest.fixture
    def openai(self, monkeypatch):
        create = AsyncMock(return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="a friendly reply"))]))
        api = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        monkeypatch.setattr(openai_provider, "AsyncOpenAI", lambda **kwargs: api)
        monkeypatch.setattr(utility_functions, "generate_openclaw_response",
                            AsyncMock(side_effect=RuntimeError("gateway down")))
        return create

    @pytest.fixture(params=["", "Secondary"])
    def config(self, request):
        return {
            **CONFIG,
            f"{request.param}OpenAPIEndpoint": "http://llm.test",
            f"{request.param}OpenAPIKey": "k",
            f"{request.param}OpenaiModel": "m",
        }

    async def test_ordinary_message_goes_through(self, openai, config, message):
        reply = await utility_functions.generate_response(config, 1, "Sam", {}, message)
        assert reply == ["a friendly reply"]

    async def test_request_is_refused(self, openai, config, message):
        message.content = BLOCKED
        reply = await utility_functions.generate_response(config, 1, "Sam", {}, message)
        assert reply == [REFUSAL_MESSAGE]
        openai.assert_not_awaited()

    async def test_reply_is_refused(self, openai, config, message):
        openai.return_value.choices[0].message.content = BLOCKED
        reply = await utility_functions.generate_response(config, 1, "Sam", {}, message)
        assert reply == [REFUSAL_MESSAGE]

    async def test_prompt_is_judged_with_the_users_history(self, openai, config, meaning_check):
        meaning_check.refuses = lambda m: "PART-ONE" in str(m["conversation"])
        reply = await utility_functions.generate_response(
            config, 1, "Sam", {"1": user_says("PART-ONE")}, prompt="go on")
        assert reply == [REFUSAL_MESSAGE]
        openai.assert_not_awaited()

    async def test_openclaw_refusal_is_final(self, client, http, config, message, monkeypatch):
        fallback = MagicMock()
        monkeypatch.setattr(openai_provider, "AsyncOpenAI", fallback)
        message.content = BLOCKED
        reply = await utility_functions.generate_response(config, 1, "Sam", {}, message)
        assert reply == [REFUSAL_MESSAGE]
        fallback.assert_not_called()


    async def test_provider_used_directly(self, openai):
        provider = openai_provider.OpenAITextProvider("http://llm.test", "k", "m")
        with pytest.raises(ContentRefused):
            await provider.generate(AIRequest(prompt=BLOCKED))
        openai.assert_not_awaited()
        openai.return_value.choices[0].message.content = BLOCKED
        with pytest.raises(ContentRefused):
            await provider.generate(AIRequest(prompt="hello"))

    async def test_cached_answer_does_not_skip_the_check(self, openai, config, monkeypatch):
        import core.cache

        cached = AsyncMock(return_value="an old answer")
        monkeypatch.setattr(core.cache.cache_manager, "get", cached)
        reply = await utility_functions.generate_response(config, 1, "Sam", {}, prompt=BLOCKED)
        assert reply == [REFUSAL_MESSAGE]
        cached.assert_not_awaited()


class TestVoice:
    async def test_spoken_request_is_refused(self, client, http, monkeypatch, message):
        voice_recv = ModuleType("discord.ext.voice_recv")
        voice_recv.VoiceRecvClient = type("VoiceRecvClient", (), {})
        extras = ModuleType("discord.ext.voice_recv.extras")
        for name in ("torch", "torchaudio", "nltk", "silero"):
            monkeypatch.setitem(sys.modules, name, MagicMock(__all__=[]))
        monkeypatch.setitem(sys.modules, "discord.ext.voice_recv", voice_recv)
        monkeypatch.setitem(sys.modules, "discord.ext.voice_recv.extras", extras)
        monkeypatch.setattr(discord.ext, "voice_recv", voice_recv, raising=False)
        monkeypatch.delitem(sys.modules, "utils.voice_recv_class", raising=False)
        from utils.voice_recv_class import VoiceRecvClient

        voice = VoiceRecvClient.__new__(VoiceRecvClient)
        voice.config = CONFIG
        voice.text_to_speech = AsyncMock()
        voice.tts_queue = SimpleNamespace(get=AsyncMock(return_value=[]))
        await voice.process_recognized_speech(BLOCKED, message)
        sys.modules.pop("utils.voice_recv_class", None)

        voice.text_to_speech.assert_awaited_once_with(REFUSAL_MESSAGE)
        assert http.requests == []


class TestImages:
    @pytest.fixture
    def draw_msg(self):
        return MagicMock(edit=AsyncMock(), add_files=AsyncMock())

    @pytest.fixture
    def config(self, minimal_config_dict):
        return JenniferConfig._migrate_legacy({**minimal_config_dict, "Power_Users": [1]})

    @pytest.fixture(autouse=True)
    def current_model(self, monkeypatch):
        monkeypatch.setattr(image_gen, "check_current_model", AsyncMock(return_value=("m", "m")))

    @pytest.fixture
    def typing_message(self, message):
        message.channel.typing.return_value = MagicMock(
            __aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
        return message

    async def test_word_match_is_refused_at_once(self, config, http, message, draw_msg, monkeypatch):
        placeholder_words(monkeypatch)
        message.content = f"!draw {TERM}"
        await image_gen.handle_image_generation(config, message, {}, None, draw_msg)
        draw_msg.edit.assert_awaited_once_with(content=REFUSAL_MESSAGE)
        assert http.requests == []

    async def test_refused_request_draws_nothing(
        self, client, config, http, typing_message, draw_msg, monkeypatch
    ):
        monkeypatch.setattr(utility_functions, "generate_openclaw_response",
                            AsyncMock(return_value=REFUSAL_MESSAGE))
        await image_gen.handle_image_generation(config, typing_message, {}, None, draw_msg)
        draw_msg.edit.assert_awaited_once_with(content=REFUSAL_MESSAGE)
        assert http.requests == []

    async def test_prompt_the_bot_wrote_is_checked(self, config, http, typing_message, draw_msg, monkeypatch):
        monkeypatch.setattr(image_gen, "generate_response", AsyncMock(return_value=["a scene", BLOCKED]))
        await image_gen.handle_image_generation(config, typing_message, {}, None, draw_msg)
        draw_msg.edit.assert_awaited_once_with(content=REFUSAL_MESSAGE)
        assert http.requests == []

    async def test_prompt_is_judged_with_the_conversation(
        self, config, http, typing_message, draw_msg, monkeypatch, meaning_check
    ):
        meaning_check.refuses = lambda m: m["kind"] == "image" and "PART-ONE" in str(m["conversation"])
        monkeypatch.setattr(image_gen, "generate_response", AsyncMock(return_value=["a scene"]))
        histories = {"1": user_says("PART-ONE")}
        await image_gen.handle_image_generation(config, typing_message, histories, None, draw_msg)
        draw_msg.edit.assert_awaited_once_with(content=REFUSAL_MESSAGE)
        assert http.requests == []

    @pytest.mark.parametrize("backend", ["automatic1111", "comfyui", "invokeai"])
    async def test_direct_call_is_refused_on_every_backend(self, http, backend):
        with pytest.raises(ContentRefused):
            await image_gen.stable_diffusion_generate_image({**CONFIG, "SDBackend": backend}, BLOCKED, False)
        assert http.requests == []

    async def test_configured_prompt_prefix_is_checked_too(self, http):
        with pytest.raises(ContentRefused):
            await image_gen.stable_diffusion_generate_image(
                {**CONFIG, "SDPositivePrompt": BLOCKED}, "a scene", False)
        assert http.requests == []

    async def test_empty_prompt_draws_nothing(self, http):
        with pytest.raises(ContentRefused):
            await image_gen.stable_diffusion_generate_image(CONFIG, None, False)
        assert http.requests == []

    async def test_nothing_is_drawn_while_the_check_is_down(self, http, meaning_check):
        meaning_check.error = aiohttp.ClientError("down")
        with pytest.raises(ContentRefused):
            await image_gen.stable_diffusion_generate_image(CONFIG, "a red bicycle", False)
        assert http.requests == []

    @pytest.mark.parametrize("backend", ["automatic1111", "comfyui", "invokeai"])
    async def test_agent_image_tool_is_refused(self, http, monkeypatch, backend):
        monkeypatch.setenv("SD_API_URL", "http://sd.test")
        monkeypatch.setenv("SD_BACKEND", backend)
        assert await stable_diff.generate_image_with_sd(BLOCKED) == f"Error: {REFUSAL_MESSAGE}"
        assert http.requests == []


class TestVideo:
    @pytest.mark.parametrize("backend", ["zai", "framepack"])
    async def test_generator_refuses_before_the_backend(self, http, backend):
        _rate_limiters.clear()
        generator = VideoGenerator(VideoConfig(backend=backend, zai_api_key="k"))
        generator.backend.generate = AsyncMock()
        with pytest.raises(ContentRefused):
            await generator.generate(BLOCKED)
        generator.backend.generate.assert_not_awaited()
        assert http.requests == []

    async def test_queued_video_is_judged_with_the_conversation(self, message, meaning_check, monkeypatch):
        from bot.client import JenniferBot

        meaning_check.refuses = lambda m: m["kind"] == "video" and "PART-ONE" in str(m["conversation"])
        status = MagicMock(content="status", edit=AsyncMock(), delete=AsyncMock())
        message.channel.fetch_message = AsyncMock(return_value=status)
        bot = JenniferBot.__new__(JenniferBot)
        bot.config = JenniferConfig(video=VideoConfig(zai_api_key="k"))
        monkeypatch.setattr(core.history.history_manager, "get_history",
                            AsyncMock(return_value=user_says("PART-ONE")))
        bot.get_channel = lambda channel_id: message.channel
        task = Task(id=1, type="video", user_id=1, created_at=0.0,
                    payload={"channel_id": 7, "message_id": 5, "prompt": "go on", "user_name": "Sam"})
        await bot._process_video_task(task)
        assert status.edit.await_args.kwargs == {"content": REFUSAL_MESSAGE}
        message.channel.send.assert_not_awaited()


class TestDiscordEntry:
    @pytest.fixture(autouse=True)
    def words(self, monkeypatch):
        placeholder_words(monkeypatch)

    async def test_message_is_refused_before_it_is_queued(self, message):
        from bot.client import JenniferBot

        bot = JenniferBot.__new__(JenniferBot)
        bot.config = JenniferConfig(allowed_channels=[7])
        bot.sanitizer = get_sanitizer(bot.config)
        bot._connection = MagicMock()
        bot.message_queue = MagicMock(put=AsyncMock())
        message.content = f"TestBot {TERM}"
        await bot.on_message(message)
        message.channel.send.assert_awaited_once_with(REFUSAL_MESSAGE)
        bot.message_queue.put.assert_not_awaited()

    @pytest.mark.parametrize("command", ["!draw", "!send", "!txt2vid", "!play"])
    async def test_command_is_refused(self, message, monkeypatch, command):
        from bot.commands import handlers

        monkeypatch.setattr(handlers, "image_queue", MagicMock(put=AsyncMock()))
        monkeypatch.setattr(handlers, "video_queue", MagicMock(put=AsyncMock()))
        message.content = f"{command} {TERM}"
        config = JenniferConfig(power_users=[1])
        assert await handlers.handle_command(message, config, {}, MagicMock(), "h.json", message.content)
        message.channel.send.assert_awaited_once_with(REFUSAL_MESSAGE)
        handlers.image_queue.put.assert_not_awaited()
        handlers.video_queue.put.assert_not_awaited()

    async def test_bot_points_the_check_at_its_gateway(self):
        from bot.client import JenniferBot

        config = JenniferConfig()
        config.openclaw.gateway, config.openclaw.token = "http://one.test/", "t1"
        bot = JenniferBot(config)
        assert content_safety._gateway == {"url": "http://one.test", "token": "t1"}

        new_config = JenniferConfig()
        new_config.openclaw.gateway, new_config.openclaw.token = "http://two.test", "t2"
        bot._on_config_reload(new_config)
        assert content_safety._gateway == {"url": "http://two.test", "token": "t2"}
