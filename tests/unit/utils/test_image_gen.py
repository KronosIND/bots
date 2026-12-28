"""Drawing an image: parsing, model switching, the three backends and the Discord replies."""

import asyncio
import base64
import io
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from PIL import Image

from core.config import JenniferConfig
from core.service_health import ServiceRegistry
from tests.fixtures.web_mocks import skip_sleeps
from utils import image_gen, stable_diff

BACKENDS = ["automatic1111", "comfyui", "invokeai"]


def png(size=(4, 3)):
    data = io.BytesIO()
    Image.new("RGB", size, "red").save(data, "PNG")
    return data.getvalue()


PNG = png()
B64 = base64.b64encode(PNG).decode()
COMFY_DONE = {"job": {"outputs": {"6": {}, "7": {"images": [{"filename": "a.png", "subfolder": "s"}]}}}}


@pytest.fixture
def config(minimal_config_dict):
    return JenniferConfig._migrate_legacy(minimal_config_dict)


@pytest.fixture
def message(mock_discord_message):
    mock_discord_message.channel.typing.return_value = MagicMock(
        __aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
    return mock_discord_message


@pytest.fixture
def draw_msg():
    return MagicMock(content="drawing", edit=AsyncMock(), add_files=AsyncMock())


def comfy_routes(web, history=COMFY_DONE, queued={"prompt_id": "job"}):
    return (web.on("POST", "/prompt", queued)
            .on("GET", "/history/job", history)
            .on("GET", "/view", body=PNG))


class TestHandleImageGeneration:
    @pytest.fixture(autouse=True)
    def writes_a_prompt(self, monkeypatch):
        reply = AsyncMock(return_value=["a red bicycle"])
        monkeypatch.setattr(image_gen, "generate_response", reply)
        return reply

    @pytest.fixture
    def backend(self, web):
        return (web.on("GET", "/options", {"sd_model_checkpoint": "test-model"})
                .on("POST", "/txt2img", {"images": [B64]}))

    async def test_draws_and_sends_the_image(self, config, message, draw_msg, backend):
        message.content = "!draw a bicycle"
        await image_gen.handle_image_generation(config, message, {}, None, draw_msg)
        assert backend.requests[-1].json["prompt"].endswith("a red bicycle")
        sent = draw_msg.add_files.await_args.args[0]
        assert sent.filename == "output.png"
        draw_msg.edit.assert_awaited_with(content="a red bicycle")

    async def test_backend_failure_is_reported_and_counted(self, config, message, draw_msg, web):
        web.on("GET", "/options", {"sd_model_checkpoint": "test-model"})
        web.on("POST", "/txt2img", status=500)
        await image_gen.handle_image_generation(config, message, {}, None, draw_msg)
        assert "not able to do that" in draw_msg.edit.await_args.kwargs["content"]
        assert ServiceRegistry.get("sd_backend")._failure_count == 2

    async def test_skips_a_backend_that_keeps_failing(self, config, message, draw_msg, web):
        for _ in range(3):
            ServiceRegistry.get("sd_backend").mark_failure("down")
        await image_gen.handle_image_generation(config, message, {}, None, draw_msg)
        assert "temporarily unavailable" in draw_msg.edit.await_args.kwargs["content"]
        assert web.requests == []

    async def test_rate_limit_applies_to_ordinary_users_only(
        self, config, message, draw_msg, backend, monkeypatch
    ):
        from utils.rate_limiter import RateLimiterManager

        monkeypatch.setattr(image_gen, "_rate_manager", RateLimiterManager())
        config.video.rate_limit_per_minute = 1
        message.author.id = 5
        for _ in range(2):
            await image_gen.handle_image_generation(config, message, {}, None, draw_msg)
        assert "too quickly" in draw_msg.edit.await_args.kwargs["content"]
        assert len(backend.urls("POST")) == 1

        config.power_users.append(5)
        await image_gen.handle_image_generation(config, message, {}, None, draw_msg)
        assert len(backend.urls("POST")) == 2


class TestPrompt:
    def test_parse_prompt(self, config):
        assert image_gen.parse_prompt("testjennifer !draw a cat --upscale", "TestJennifer", config) == (
            "!draw a cat", True, [])

    def test_parse_prompt_adds_the_configured_instruction(self, config):
        config.sd.openai_prompt = "Describe: "
        assert image_gen.parse_prompt("a cat", "TestJennifer", config)[0] == "Describe: a cat"

    def test_parse_prompt_survives_a_broken_config(self):
        assert image_gen.parse_prompt("a cat --upscale", "Bot", None) == ("", True, [])

    @pytest.mark.parametrize("router, expected", [
        (None, "venice/venice-uncensored-role-play"),
        ({"uncensored_model": "adult-model"}, "adult-model"),
        (MagicMock(spec=["uncensored_model"], uncensored_model="other-model"), "other-model"),
    ])
    async def test_adult_prompt_goes_to_the_adult_model(self, message, monkeypatch, router, expected):
        monkeypatch.setattr(image_gen, "detect_uncensored_content", lambda text: True)
        reply = AsyncMock(return_value=["ok"])
        monkeypatch.setattr(image_gen, "generate_response", reply)
        config = {"model_router": router, "OpenClawmodel": "usual", "OpenClawAgent": "mine"}
        assert await image_gen.generate_openai_response(config, 1, {}, message, "x", False, []) == ["ok"]
        used = reply.await_args.args[0]
        assert (used["OpenClawmodel"], used["OpenClawAgent"]) == (expected, "")
        assert config["OpenClawmodel"] == "usual"

    async def test_user_is_told_when_the_prompt_step_fails(self, config, message, monkeypatch):
        monkeypatch.setattr(image_gen, "generate_response", AsyncMock(side_effect=RuntimeError("down")))
        assert await image_gen.generate_openai_response(config, 1, {}, message, "x", False, []) is None
        assert "without additional processing" in message.channel.send.await_args.args[0]


class TestSendImage:
    async def test_without_a_written_prompt(self, message, draw_msg):
        await image_gen.send_image_response(message, Image.new("RGB", (1, 1)), None, draw_msg)
        draw_msg.add_files.assert_awaited_once()

    async def test_without_an_image(self, message, draw_msg):
        with pytest.raises(ValueError):
            await image_gen.send_image_response(message, None, ["x"], draw_msg)
        draw_msg.add_files.assert_not_awaited()

    async def test_thread_message_errors_are_contained(self):
        thread = MagicMock(send=AsyncMock(side_effect=RuntimeError("gone")))
        await image_gen.send_message_in_thread(thread, "hi")
        thread.send.assert_awaited_once_with("hi")

    def test_image_generated(self):
        assert image_gen.image_generated(Image.new("RGB", (1, 1))) is True
        assert image_gen.image_generated(None) is False


class TestBackends:
    @pytest.fixture(params=["bot", "agent tool"])
    def draw(self, request, config, monkeypatch):
        """The bot's drawing function and the agent's tool share the same three backends."""
        async def with_bot(backend):
            config.sd.backend = backend
            return (await image_gen.generate_image(config, "a red bicycle", False)).size

        async def with_tool(backend):
            monkeypatch.setenv("SD_API_URL", "http://sd.test")
            monkeypatch.setenv("SD_BACKEND", backend)
            result = await stable_diff.generate_image_with_sd("a red bicycle")
            if result.startswith("Error"):
                raise ValueError(result)
            return Image.open(io.BytesIO(base64.b64decode(result))).size

        return with_bot if request.param == "bot" else with_tool

    async def test_automatic1111(self, draw, web):
        web.on("POST", "/sdapi/v1/txt2img", {"images": [B64]})
        assert await draw("automatic1111") == (4, 3)
        assert "a red bicycle" in web.requests[0].json["prompt"]

    async def test_invokeai(self, draw, web):
        web.on("POST", "/api/v1/images/generate", {"items": [{"image": B64}]})
        assert await draw("invokeai") == (4, 3)

    async def test_comfyui_waits_for_the_job(self, draw, web, monkeypatch):
        naps = skip_sleeps(monkeypatch)
        web.on("GET", "/history/job", {})
        comfy_routes(web)
        assert await draw("comfyui") == (4, 3)
        assert naps == [1, 1]
        assert "filename=a.png" in web.urls()[-1]

    async def test_comfyui_gives_up_in_the_end(self, draw, web, monkeypatch):
        naps = skip_sleeps(monkeypatch)
        comfy_routes(web, history={})
        with pytest.raises(Exception, match="timed out"):
            await draw("comfyui")
        assert len(naps) == 300

    @pytest.mark.parametrize("queued, history, problem", [
        ({}, {}, "No prompt_id"),
        ({"prompt_id": "job"}, {"job": {}}, "No outputs"),
        ({"prompt_id": "job"}, {"job": {"outputs": {"7": {"images": []}}}}, "No image found"),
    ])
    async def test_comfyui_reports_a_broken_job(self, draw, web, monkeypatch, queued, history, problem):
        skip_sleeps(monkeypatch)
        comfy_routes(web, history, queued)
        with pytest.raises(ValueError, match=problem):
            await draw("comfyui")

    @pytest.mark.parametrize("backend", ["automatic1111", "invokeai"])
    async def test_error_status(self, draw, web, backend):
        web.on("POST", "http", status=503)
        with pytest.raises(ValueError):
            await draw(backend)

    @pytest.mark.parametrize("error", [asyncio.TimeoutError(), aiohttp.ClientError("x"), RuntimeError("x")])
    async def test_bot_reports_transport_errors(self, config, web, error):
        web.on("POST", "/txt2img", error=error)
        with pytest.raises(ValueError, match="Failed to get response"):
            await image_gen.generate_image(config, "a red bicycle", False)

    async def test_agent_tool_needs_an_address(self, monkeypatch):
        monkeypatch.delenv("SD_API_URL", raising=False)
        assert "SD_API_URL" in await stable_diff.generate_image_with_sd("a red bicycle")

    async def test_agent_tool_with_an_unknown_backend(self, monkeypatch, web):
        monkeypatch.setenv("SD_API_URL", "http://sd.test")
        monkeypatch.setenv("SD_BACKEND", "no-such-backend")
        assert "Error preparing request" in await stable_diff.generate_image_with_sd("a red bicycle")
        assert web.requests == []


class TestModels:
    async def test_loaded_model_is_left_alone(self, config, message, draw_msg, web):
        web.on("GET", "/options", {"sd_model_checkpoint": "test-model"})
        assert await image_gen.check_current_model(config, message, draw_msg) == ("test-model", "test-model")
        assert web.urls("POST") == []

    async def test_other_model_is_switched(self, config, message, draw_msg, web):
        web.on("GET", "/options", {"sd_model_checkpoint": "old"}).on("POST", "/options")
        await image_gen.check_current_model(config, message, draw_msg)
        assert web.requests[-1].json == {"sd_model_checkpoint": "test-model"}
        assert "be patient" in draw_msg.edit.await_args.kwargs["content"]

    async def test_direct_message_gets_its_own_wording(self, config, message, draw_msg, web):
        message.channel = MagicMock(spec=discord.DMChannel)
        web.on("GET", "/options", {"sd_model_checkpoint": "old"}).on("POST", "/options")
        await image_gen.check_current_model(config, message, draw_msg)
        assert "switching models" in draw_msg.edit.await_args.kwargs["content"]

    @pytest.mark.parametrize("options", [{}, None])
    async def test_unknown_model_does_not_block_drawing(self, config, message, draw_msg, web, options):
        if options is not None:
            web.on("GET", "/options", options)
        assert await image_gen.check_current_model(config, message, draw_msg) == ("test-model", "test-model")

    async def test_comfyui_has_no_global_model(self, config, message, draw_msg, web):
        config.sd.backend = "comfyui"
        assert await image_gen.check_current_model(config, message, draw_msg) == ("test-model", "test-model")
        assert web.requests == []

    @pytest.mark.parametrize("error", [None, RuntimeError("bad")])
    async def test_fetch_options_raises(self, config, web, error):
        if error:
            web.on("GET", "/options", error=error)
        with pytest.raises((aiohttp.ClientError, RuntimeError)):
            await image_gen.fetch_options(config)

    async def test_list_models_even_if_the_refresh_fails(self, config, message, web):
        web.on("GET", "/sd-models", [{"model_name": "one"}, {"model_name": "two"}])
        await image_gen.print_available_models(config, message)
        assert message.channel.send.await_args.args[0].endswith("one\ntwo")
        assert web.urls("POST")[0].endswith("refresh-checkpoints")

    async def test_no_models(self, config, message, web):
        web.on("POST", "/refresh").on("GET", "/sd-models", [])
        await image_gen.print_available_models(config, message)
        assert "no models" in message.channel.send.await_args.args[0]

    async def test_model_list_failure(self, config, web):
        with pytest.raises(RuntimeError, match="checking available models"):
            await image_gen.check_models(config)


class TestLegacyHelpers:
    def test_payload(self, config):
        assert "a cat" in image_gen.prepare_json_payload(config, "a cat", False)["prompt"]

    def test_payload_failure(self):
        with pytest.raises(RuntimeError, match="preparing JSON payload"):
            image_gen.prepare_json_payload({"SDBackend": "no-such-backend"}, "a cat", False)

    @pytest.mark.parametrize("response, size", [
        ({"images": [B64]}, (4, 3)),
        ({"image": B64}, (4, 3)),
        ({"prompt_id": "job"}, None),
        ({"other": 1}, None),
        ({"image": "not an image"}, None),
    ])
    def test_response_formats(self, response, size):
        image = image_gen.process_response(response)
        assert (image and image.size) == size

    def test_adapter_reads_its_own_format(self):
        adapter = MagicMock()
        assert image_gen.process_response({}, adapter) is adapter.process_response.return_value
