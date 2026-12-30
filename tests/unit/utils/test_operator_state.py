"""Operator stop flag and shared budget file (utils/operator_state.py) and their consumers."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from core.config import JenniferConfig, VideoConfig
from tests.fixtures.safety_mocks import FakeHTTP
from utils import image_gen, interactions, model_router, openclaw, operator_state
from utils import stable_diff, utility_functions
from utils.model_router import ModelTier, route_message
from utils.operator_state import PAUSED_MESSAGE, OperatorPaused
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

# Routed to the intelligence tier when there is no budget pressure.
COMPLEX = "analyze the tradeoffs of this distributed architecture and debug the failure"


def user_says(text):
    return [{"role": "user", "content": text}]


def set_flag(root, content='{"ts": "2026-01-01T00:00:00Z", "reason": "maintenance"}'):
    flag = root / "skills" / "enforce-safety" / "state" / "kill" / "GLOBAL.flag"
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text(content, encoding="utf-8")
    operator_state.clear_cache()
    return flag


def set_budget(root, line):
    path = root / "skills" / "model-router" / ".budget_info"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(line, encoding="utf-8")
    operator_state.clear_cache()
    return path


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


class TestStopFlagReader:
    def test_default_path_is_under_root(self, operator_files):
        expected = operator_files / "skills" / "enforce-safety" / "state" / "kill" / "GLOBAL.flag"
        assert operator_state.stop_flag_path() == expected

    def test_missing_directory_means_not_stopped(self, operator_files):
        assert not operator_files.exists()
        assert operator_state.stop_state() is None
        assert not operator_state.is_paused()
        operator_state.ensure_not_paused()

    def test_flag_is_read(self, operator_files):
        set_flag(operator_files)
        state = operator_state.stop_state()
        assert (state.ts, state.reason) == ("2026-01-01T00:00:00Z", "maintenance")
        with pytest.raises(OperatorPaused):
            operator_state.ensure_not_paused()

    @pytest.mark.parametrize("content", ["", "not json", "[]", '{"other": 1}'])
    def test_existence_alone_means_stop(self, operator_files, content):
        set_flag(operator_files, content)
        assert operator_state.is_paused()
        assert operator_state.stop_state().reason == ""

    def test_env_override(self, operator_files, tmp_path, monkeypatch):
        flag = tmp_path / "elsewhere.flag"
        monkeypatch.setenv("OPENCLAW_STOP_FLAG", str(flag))
        assert not operator_state.is_paused()
        flag.write_text("{}")
        operator_state.clear_cache()
        assert operator_state.is_paused()

    def test_error_while_checking_fails_open(self, operator_files, monkeypatch):
        set_flag(operator_files)

        def denied(path):
            raise PermissionError("denied")

        monkeypatch.setattr(operator_state.os, "stat", denied)
        assert not operator_state.is_paused()

    def test_result_is_cached_briefly(self, operator_files, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(operator_state.time, "monotonic", lambda: now[0])
        assert not operator_state.is_paused()
        flag = set_flag(operator_files)
        operator_state._stop_cache.update(
            at=100.0, path=operator_state.stop_flag_path(), state=None)
        assert not operator_state.is_paused()  # still the cached answer
        now[0] += operator_state.CACHE_SECONDS + 0.1
        assert operator_state.is_paused()
        flag.unlink()
        assert operator_state.is_paused()  # cached
        now[0] += operator_state.CACHE_SECONDS + 0.1
        assert not operator_state.is_paused()


class TestStopFlagConsumers:
    async def test_openclaw_chat_is_not_sent(self, operator_files, client, http, meaning_check):
        set_flag(operator_files)
        assert await client.send_message(1, "Sam", user_says("hi"), CONFIG) == PAUSED_MESSAGE
        assert http.requests == []
        assert meaning_check.seen == []
        client.ensure_agent_exists.assert_not_awaited()

    async def test_chat_resumes_when_flag_is_removed(self, operator_files, client, http):
        flag = set_flag(operator_files)
        assert await client.send_message(1, "Sam", user_says("hi"), CONFIG) == PAUSED_MESSAGE
        flag.unlink()
        operator_state.clear_cache()
        assert await client.send_message(1, "Sam", user_says("hi"), CONFIG) == "a friendly reply"

    @pytest.mark.parametrize("prefix", ["", "Secondary"])
    async def test_openai_fallback_is_not_called(self, operator_files, monkeypatch, prefix):
        create = AsyncMock()
        api = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        monkeypatch.setattr(utility_functions, "AsyncOpenAI", lambda **kwargs: api)
        monkeypatch.setattr(utility_functions, "generate_openclaw_response",
                            AsyncMock(side_effect=RuntimeError("gateway down")))
        config = {**CONFIG, f"{prefix}OpenAPIEndpoint": "http://llm.test",
                  f"{prefix}OpenAPIKey": "k", f"{prefix}OpenaiModel": "m"}
        set_flag(operator_files)
        reply = await utility_functions.generate_response(config, 1, "Sam", {}, prompt="hi")
        assert reply == [PAUSED_MESSAGE]
        create.assert_not_awaited()

    async def test_message_gets_short_reply_and_no_history(self, operator_files, monkeypatch):
        generate = AsyncMock()
        add = AsyncMock()
        monkeypatch.setattr(interactions, "generate_response", generate)
        monkeypatch.setattr(interactions, "add_message_to_history", add)
        message = MagicMock()
        message.channel.send = AsyncMock()
        set_flag(operator_files)
        await interactions.handle_message_processing(JenniferConfig(), message, {}, "h.json")
        message.channel.send.assert_awaited_once_with(PAUSED_MESSAGE)
        generate.assert_not_awaited()
        add.assert_not_awaited()

    @pytest.mark.parametrize("backend", ["automatic1111", "comfyui", "invokeai"])
    async def test_image_is_not_generated(self, operator_files, http, meaning_check, backend):
        set_flag(operator_files)
        with pytest.raises(OperatorPaused):
            await image_gen.stable_diffusion_generate_image(
                {**CONFIG, "SDBackend": backend}, "a red bicycle", False)
        assert http.requests == []
        assert meaning_check.seen == []

    async def test_draw_request_is_answered_with_pause(self, operator_files, http):
        message = MagicMock(content="!draw a red bicycle")
        draw_msg = MagicMock(edit=AsyncMock())
        set_flag(operator_files)
        await image_gen.handle_image_generation(JenniferConfig(), message, {}, None, draw_msg)
        draw_msg.edit.assert_awaited_once_with(content=PAUSED_MESSAGE)
        assert http.requests == []

    async def test_agent_image_tool_is_paused(self, operator_files, http, monkeypatch):
        monkeypatch.setenv("SD_API_URL", "http://sd.test")
        set_flag(operator_files)
        reply = await stable_diff.generate_image_with_sd("a red bicycle")
        assert reply == f"Error: {PAUSED_MESSAGE}"
        assert http.requests == []

    @pytest.mark.parametrize("backend", ["zai", "framepack"])
    async def test_video_is_not_generated(self, operator_files, http, backend):
        _rate_limiters.clear()
        generator = VideoGenerator(VideoConfig(backend=backend, zai_api_key="k"))
        generator.backend.generate = AsyncMock()
        set_flag(operator_files)
        with pytest.raises(OperatorPaused):
            await generator.generate("a red bicycle")
        generator.backend.generate.assert_not_awaited()

    @pytest.mark.parametrize("command", ["!draw a red bicycle", "!txt2vid a red bicycle"])
    async def test_commands_do_not_queue(self, operator_files, monkeypatch, command):
        from bot.commands import handlers

        monkeypatch.setattr(handlers, "image_queue", MagicMock(put=AsyncMock()))
        monkeypatch.setattr(handlers, "video_queue", MagicMock(put=AsyncMock()))
        message = MagicMock(content=command)
        message.author.id = 1
        message.channel.send = AsyncMock()
        config = JenniferConfig(power_users=[1], video=VideoConfig(zai_api_key="k"))
        set_flag(operator_files)
        assert await handlers.handle_command(message, config, {}, MagicMock(), "h.json", command)
        message.channel.send.assert_awaited_once_with(PAUSED_MESSAGE)
        handlers.image_queue.put.assert_not_awaited()
        handlers.video_queue.put.assert_not_awaited()

    @pytest.mark.parametrize("stopped", [True, False])
    async def test_status_shows_the_flag(self, operator_files, http, stopped):
        from bot.commands import handlers

        if stopped:
            set_flag(operator_files)
        message = MagicMock()
        message.channel.send = AsyncMock()
        bot = MagicMock(guilds=[], latency=0.0, voice_clients=[])
        await handlers.handle_status_command(message, JenniferConfig(), bot)
        embed = message.channel.send.await_args.kwargs["embed"]
        field = next(f for f in embed.fields if f.name == "Operator Stop Flag")
        if stopped:
            assert "Paused by operator" in field.value
            assert "maintenance" in field.value
        else:
            assert "Paused" not in field.value


class TestBudgetReader:
    def test_default_path_is_under_root(self, operator_files):
        expected = operator_files / "skills" / "model-router" / ".budget_info"
        assert operator_state.budget_file_path() == expected

    def test_absent_file(self, operator_files):
        assert operator_state.read_budget() is None

    def test_line_is_parsed(self, operator_files):
        set_budget(operator_files, "12.50:30.00:41:true\n")
        budget = operator_state.read_budget()
        assert (budget.spent, budget.limit, budget.percent, budget.from_openrouter) == (
            12.5, 30.0, 41, True)

    def test_session_tracking_source(self, operator_files):
        set_budget(operator_files, "1:30:3:false")
        assert operator_state.read_budget().from_openrouter is False

    @pytest.mark.parametrize("line", [
        "", "garbage", "1:2:3", "abc:30:10:true", "5:xyz:10:true", "5:0:10:true",
        "5:-1:10:true", "-5:30:10:true", "nan:30:10:true", "5:nan:10:true", ":::",
    ])
    def test_unparsable_file(self, operator_files, line):
        set_budget(operator_files, line)
        assert operator_state.read_budget() is None

    def test_env_override(self, operator_files, tmp_path, monkeypatch):
        path = tmp_path / "budget"
        path.write_text("3:10:30:false")
        monkeypatch.setenv("OPENCLAW_BUDGET_FILE", str(path))
        operator_state.clear_cache()
        assert operator_state.read_budget().limit == 10.0


class TestBudgetReachesTheRouter:
    def test_tier_names_match_the_shared_vocabulary(self):
        assert {tier.value for tier in ModelTier} == {"highspeed", "intelligence", "uncensored"}

    def test_limit_from_the_file_is_used(self):
        assert route_message(COMPLEX).tier == ModelTier.INTELLIGENCE
        # 14 of the built-in 15 would be over 90%; 14 of 100 is not.
        relaxed = route_message(COMPLEX, current_spend=14.0, monthly_budget=100.0)
        assert relaxed.tier == ModelTier.INTELLIGENCE
        forced = route_message(COMPLEX, current_spend=95.0, monthly_budget=100.0)
        assert forced.tier == ModelTier.HIGHSPEED
        assert forced.reason == "budget_forced_highspeed"

    def test_missing_limit_falls_back_to_constant(self):
        spend = model_router.MONTHLY_BUDGET * 0.96
        assert route_message(COMPLEX, current_spend=spend).tier == ModelTier.HIGHSPEED
        decision = route_message(COMPLEX, current_spend=spend, monthly_budget=0)
        assert decision.tier == ModelTier.HIGHSPEED

    async def test_caller_passes_real_spend(self, operator_files, client):
        set_budget(operator_files, "28.50:30.00:95:true")
        routed = await client.route_and_update_config(1, "Sam", dict(CONFIG), user_says(COMPLEX))
        assert routed["_routing"]["tier"] == "highspeed"
        assert routed["_routing"]["reason"] == "budget_forced_highspeed"

    async def test_low_spend_changes_nothing(self, operator_files, client):
        baseline = await client.route_and_update_config(1, "Sam", dict(CONFIG), user_says(COMPLEX))
        set_budget(operator_files, "1.00:30.00:3:true")
        routed = await client.route_and_update_config(1, "Sam", dict(CONFIG), user_says(COMPLEX))
        assert routed["_routing"] == baseline["_routing"]
        assert routed["_routing"]["tier"] == "intelligence"

    @pytest.mark.parametrize("line", [None, "garbage", "5:0:10:true"])
    async def test_absent_or_unparsable_file_behaves_as_before(
        self, operator_files, client, monkeypatch, line
    ):
        if line is not None:
            set_budget(operator_files, line)
        spy = MagicMock(wraps=route_message)
        monkeypatch.setattr(openclaw, "route_message", spy)
        routed = await client.route_and_update_config(1, "Sam", dict(CONFIG), user_says(COMPLEX))
        assert set(spy.call_args.kwargs) == {"message", "default_model", "user_id", "user_name"}
        assert routed["_routing"]["tier"] == "intelligence"


class TestOutboundLogging:
    async def test_message_text_is_not_logged_at_info(self, client, http, caplog):
        secret = "UNIQUE-MESSAGE-TEXT"
        http.json_data = {
            "id": "resp-1", "choices": [{"message": {"content": "UNIQUE-REPLY-TEXT"}}]}
        with caplog.at_level("INFO"):
            await client.send_message(1, "Sam", user_says(secret), CONFIG)
        info = "\n".join(r.getMessage() for r in caplog.records if r.levelname != "DEBUG")
        assert "Outbound chat request" in info and "messages=" in info
        assert "Inbound chat response" in info and "resp-1" in info
        assert secret not in info
        assert "UNIQUE-REPLY-TEXT" not in info
        assert json.dumps(secret) not in info
