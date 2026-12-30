"""Chat text and model replies stay out of INFO logs (sizes and ids only)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from utils import utility_functions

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
