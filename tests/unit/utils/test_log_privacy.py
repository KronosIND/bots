"""Chat text and model replies stay out of INFO logs (sizes and ids only)."""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.config import VideoConfig
from utils import content_safety, utility_functions, video_gen

USER_TEXT = "UNIQUE-USER-MESSAGE-TEXT"
REPLY_TEXT = "UNIQUE-MODEL-REPLY-TEXT"


def _records(caplog, level):
    return "\n".join(r.getMessage() for r in caplog.records if r.levelname == level)


class TestGenerateResponseLogging:
    async def _run(self, monkeypatch, caplog, level):
        monkeypatch.setattr(
            utility_functions, "generate_openclaw_response", AsyncMock(return_value=REPLY_TEXT)
        )
        message = SimpleNamespace(content=USER_TEXT)
        with caplog.at_level(level):
            reply = await utility_functions.try_generate_response(
                None, {"Name": "TestBot", "Personality": "friendly"}, 1, "Sam", {}, message,
                None, None, openai_valid=True, use_openclaw=True,
            )
        assert reply == [REPLY_TEXT]

    async def test_info_has_sizes_but_no_text(self, monkeypatch, caplog):
        await self._run(monkeypatch, caplog, "INFO")
        info = _records(caplog, "INFO")
        assert "Sending data to OpenClaw: user=1 messages=1" in info
        assert f"chars={len(USER_TEXT)}" in info
        assert f"OpenClaw Response: user=1 type=str chars={len(REPLY_TEXT)}" in info
        everything = "\n".join(r.getMessage() for r in caplog.records)
        assert USER_TEXT not in everything
        assert REPLY_TEXT not in everything

    async def test_full_text_is_still_available_at_debug(self, monkeypatch, caplog):
        await self._run(monkeypatch, caplog, "DEBUG")
        assert USER_TEXT not in _records(caplog, "INFO")
        assert REPLY_TEXT not in _records(caplog, "INFO")
        debug = _records(caplog, "DEBUG")
        assert USER_TEXT in debug
        assert REPLY_TEXT in debug


PROMPT_TEXT = "zebrawalrus quokka prompt"


class TestVideoLogging:
    async def test_prompt_is_in_neither_the_filename_nor_info_logs(
        self, monkeypatch, caplog, tmp_path
    ):
        monkeypatch.setattr(content_safety, "ensure_allowed", AsyncMock())
        monkeypatch.setattr(video_gen, "_rate_limiters", {})
        generator = video_gen.VideoGenerator(VideoConfig(backend="zai", zai_api_key="test"))

        async def fake_generate(prompt, output_path, image_path=None, **kwargs):
            Path(output_path).write_bytes(b"12345")
            return output_path

        monkeypatch.setattr(generator.backend, "generate", fake_generate)
        with caplog.at_level(logging.DEBUG):
            path = await generator.generate(PROMPT_TEXT, output_dir=str(tmp_path), user_id=7)

        name = Path(path).name
        assert name.startswith("video_") and "_user7_" in name and name.endswith(".mp4")
        assert "zebrawalrus" not in name and "quokka" not in name
        info = _records(caplog, "INFO")
        assert "zebrawalrus" not in info and str(tmp_path) not in info
        assert "bytes=5" in info
        assert path in _records(caplog, "DEBUG")

    async def test_two_videos_in_the_same_second_get_different_names(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(content_safety, "ensure_allowed", AsyncMock())
        monkeypatch.setattr(video_gen, "_rate_limiters", {})
        monkeypatch.setattr(video_gen.time, "time", lambda: 1000.0)
        generator = video_gen.VideoGenerator(VideoConfig(backend="zai", zai_api_key="test"))

        async def fake_generate(prompt, output_path, image_path=None, **kwargs):
            return output_path

        monkeypatch.setattr(generator.backend, "generate", fake_generate)
        first = await generator.generate(PROMPT_TEXT, output_dir=str(tmp_path))
        second = await generator.generate(PROMPT_TEXT, output_dir=str(tmp_path))
        assert first != second
