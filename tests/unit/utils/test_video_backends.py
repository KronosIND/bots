"""Video backends: submit, wait, download, and the errors in between."""

import sys
from types import ModuleType

import pytest

from core.config import VideoConfig
from tests.fixtures.web_mocks import skip_sleeps
from utils import video_gen
from utils.video_gen import (
    FramePackBackend,
    VideoGenerationError,
    VideoGenerator,
    ZAIVideoBackend,
    check_video_health,
    generate_video,
)


@pytest.fixture(autouse=True)
def fresh_limits(monkeypatch):
    monkeypatch.setattr(video_gen, "_rate_limiters", {})


@pytest.fixture
def zai():
    return VideoConfig(backend="zai", zai_api_key="k", zai_api_endpoint="http://zai.test/", max_prompt_length=20)


class TestZai:
    async def test_whole_run(self, zai, web, temp_dir, monkeypatch):
        naps = skip_sleeps(monkeypatch)
        web.on("POST", "/video/generation", {"id": "job"})
        for status in ("queued", "something new"):
            web.on("GET", "/video/result", {"status": status})
        web.on("GET", "/video/result", {"status": "success", "video_url": "http://cdn.test/v.mp4"})
        web.on("GET", "cdn.test", body=b"x" * 10000)
        path = await generate_video(zai, "a red bicycle", str(temp_dir / "new"), user_id=7, duration=9)
        assert "_user7_a_red_bicycle" in path
        assert open(path, "rb").read() == b"x" * 10000
        job = web.requests[0].json
        assert job == {"model": zai.zai_model, "prompt": "a red bicycle", "resolution": "720x1280", "duration": 9}
        assert naps == [5, 5]

    async def test_start_picture_is_sent(self, zai, web, temp_dir):
        web.on("POST", "/video/generation", {"id": "job"})
        for name, kind in (("a.png", "image/png"), ("a.jpg", "image/jpeg")):
            (temp_dir / name).write_bytes(b"pic")
            await ZAIVideoBackend(zai)._submit_job("x", str(temp_dir / name))
            assert web.requests[-1].json["image_url"][0].startswith(f"data:{kind};base64,")

    async def test_bad_start_pictures(self, zai, temp_dir):
        backend = ZAIVideoBackend(zai)
        with pytest.raises(VideoGenerationError, match="not found"):
            await backend._encode_image(str(temp_dir / "missing.png"))
        (temp_dir / "big.png").write_bytes(b"0" * (5 * 1024 * 1024 + 1))
        with pytest.raises(VideoGenerationError, match="too large"):
            await backend._encode_image(str(temp_dir / "big.png"))

    async def test_needs_a_key(self, web):
        with pytest.raises(VideoGenerationError, match="not configured"):
            await ZAIVideoBackend(VideoConfig(zai_api_key="")).generate("x", "y.mp4")
        assert web.requests == []

    @pytest.mark.parametrize("reply, problem", [
        ({"status": 500}, "API error: 500"),
        ({"json_data": {}}, "No task ID"),
    ])
    async def test_submit_errors(self, zai, web, reply, problem):
        web.on("POST", "/video/generation", **reply)
        with pytest.raises(VideoGenerationError, match=problem):
            await VideoGenerator(zai).generate("x")

    @pytest.mark.parametrize("reply, problem", [
        ({"status": 502}, "Poll error: 502"),
        ({"json_data": {"status": "success"}}, "No video URL"),
        ({"json_data": {"status": "failed", "error": "bad prompt"}}, "bad prompt"),
    ])
    async def test_poll_errors(self, zai, web, reply, problem):
        web.on("GET", "/video/result", **reply)
        with pytest.raises(VideoGenerationError, match=problem):
            await ZAIVideoBackend(zai)._poll_for_completion("job")

    async def test_poll_gives_up(self, zai, web):
        with pytest.raises(VideoGenerationError, match="Timeout"):
            await ZAIVideoBackend(zai)._poll_for_completion("job", max_wait=0)

    async def test_download_error(self, zai, web, temp_dir):
        web.on("GET", "cdn.test", status=404)
        with pytest.raises(VideoGenerationError, match="Download failed: 404"):
            await ZAIVideoBackend(zai)._download_video("http://cdn.test/v", str(temp_dir / "v.mp4"))
        assert not (temp_dir / "v.mp4").exists()


class TestFramePack:
    @pytest.fixture
    def gradio(self, monkeypatch, temp_dir):
        made = temp_dir / "made.mp4"
        made.write_bytes(b"video")
        module = ModuleType("gradio_client")
        module.calls = []
        module.result = (str(made), "extra")

        class Client:
            def __init__(self, url):
                self.url = url

            def predict(self, **params):
                module.calls.append((self.url, params))
                if isinstance(module.result, Exception):
                    raise module.result
                return module.result

        module.Client = Client
        module.handle_file = lambda path: f"file:{path}"
        monkeypatch.setitem(sys.modules, "gradio_client", module)
        module.made = made
        return module

    async def test_generates_and_copies(self, gradio, temp_dir):
        backend = FramePackBackend(VideoConfig(backend="framepack", framepack_url="http://fp.test/"))
        out = temp_dir / "sub" / "v.mp4"
        assert await backend.generate("a cat", str(out), image_path="p.png", steps=3) == str(out)
        assert out.read_bytes() == b"video"
        url, params = gradio.calls[0]
        assert (url, params["prompt"], params["steps"], params["image"]) == (
            "http://fp.test", "a cat", 3, "file:p.png")

        gradio.result = str(gradio.made)
        assert await backend.generate("a cat", str(temp_dir / "w.mp4")) == str(temp_dir / "w.mp4")

    async def test_failure_is_wrapped(self, gradio, temp_dir):
        gradio.result = RuntimeError("no memory")
        with pytest.raises(VideoGenerationError, match="no memory"):
            await FramePackBackend(VideoConfig()).generate("a cat", str(temp_dir / "v.mp4"))

    async def test_missing_client_package(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "gradio_client", None)
        with pytest.raises(VideoGenerationError, match="pip install gradio_client"):
            await FramePackBackend(VideoConfig()).generate("a cat", "v.mp4")


class TestHealth:
    @pytest.mark.parametrize("backend", ["zai", "framepack"])
    async def test_health(self, web, backend):
        config = VideoConfig(backend=backend, zai_api_key="k")
        assert (await check_video_health(config))["healthy"] is False
        web.on("GET", "http", status=503).on("GET", "http", {})
        assert await check_video_health(config) == {"healthy": False, "status": "HTTP 503"}
        assert await check_video_health(config) == {"healthy": True, "status": "available"}

    async def test_unknown_backend(self):
        assert "Unknown backend" in (await check_video_health(VideoConfig(backend="none")))["error"]

    def test_backend_info_for_an_unknown_backend(self, zai):
        generator = VideoGenerator(zai)
        generator.backend = None
        assert generator.get_backend_info() == {"backend": "unknown"}
