"""Conversation history and answering a chat message."""

import json
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from core.config import JenniferConfig
from tests.fixtures.web_mocks import skip_sleeps
from utils import interactions
from utils.interactions import add_message_to_history, handle_message_processing, split_into_chunks


@pytest.fixture
def config(minimal_config_dict):
    return JenniferConfig._migrate_legacy(minimal_config_dict)


@pytest.fixture
def message(mock_discord_message):
    mock_discord_message.channel.typing.return_value = MagicMock(
        __aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
    return mock_discord_message


@pytest.fixture
def answer(monkeypatch):
    reply = AsyncMock(return_value=["Hello", "there"])
    monkeypatch.setattr(interactions, "generate_response", reply)
    skip_sleeps(monkeypatch)
    return reply


class TestHistory:
    async def test_is_saved_to_disk(self, config, temp_dir):
        histories, path = {}, str(temp_dir / "h.json")
        await add_message_to_history(config, "user", 1, "Sam", "héllo", histories, path)
        assert json.loads(open(path, encoding="utf-8").read()) == histories
        entry = histories["1"][0]
        assert (entry["role"], entry["name"], entry["content"]) == ("user", "Sam", "héllo")

    async def test_oldest_messages_are_dropped(self, config, temp_dir):
        config.history_length = 10
        histories, path = {}, str(temp_dir / "h.json")
        for text in ("aaaaa", "bbbbb", "ccccc"):
            await add_message_to_history(config, "user", 1, "Sam", text, histories, path)
        assert [e["content"] for e in histories["1"]] == ["bbbbb", "ccccc"]
        await add_message_to_history(config, "user", 1, "Sam", "d" * 11, histories, path)
        assert histories["1"] == []

    async def test_a_failed_save_keeps_the_message(self, config, temp_dir):
        histories = {}
        await add_message_to_history(config, "user", 1, "Sam", "hi", histories, str(temp_dir / "no" / "h.json"))
        assert len(histories["1"]) == 1

    @pytest.mark.parametrize("error", [TimeoutError(), OSError("disk full")])
    async def test_save_errors_are_contained(self, monkeypatch, config, error):
        import asyncio

        async def fail(coroutine, timeout):
            coroutine.close()
            raise asyncio.TimeoutError() if isinstance(error, TimeoutError) else error

        monkeypatch.setattr(asyncio, "wait_for", fail)
        histories = {}
        await interactions.save_message_histories("h.json", histories)
        await add_message_to_history(config, "user", 1, "Sam", "hi", histories, "h.json")
        assert len(histories["1"]) == 1

    async def test_save_all(self, temp_dir):
        path = str(temp_dir / "h.json")
        await interactions.save_message_histories(path, {"1": []})
        assert json.loads(open(path).read()) == {"1": []}


class TestAnswering:
    async def test_answer_is_sent_and_remembered(self, config, message, answer, temp_dir):
        histories = {}
        await handle_message_processing(config, message, histories, str(temp_dir / "h.json"))
        message.channel.send.assert_awaited_once_with("Hello there")
        assert histories[str(message.author.id)][0]["content"] == message.content
        assert histories["TestJennifer"][0]["content"] == "Hello there"

    async def test_long_answer_is_split(self, config, message, answer, temp_dir):
        answer.return_value = "word " * 1000
        await handle_message_processing(config, message, {}, str(temp_dir / "h.json"))
        sent = [call.args[0] for call in message.channel.send.await_args_list]
        assert len(sent) == 3 and all(len(chunk) <= 1900 for chunk in sent)

    @pytest.mark.parametrize("nothing", [None, "  "])
    async def test_no_answer(self, config, message, answer, temp_dir, nothing):
        answer.return_value = nothing
        await handle_message_processing(config, message, {}, str(temp_dir / "h.json"))
        message.channel.send.assert_not_awaited()

    @pytest.mark.parametrize("error", [
        discord.Forbidden(MagicMock(status=403), "no"),
        discord.HTTPException(MagicMock(status=500), "no"),
        RuntimeError("no"),
    ])
    async def test_errors_are_contained(self, config, message, answer, temp_dir, error):
        message.channel.send.side_effect = error
        await handle_message_processing(config, message, {}, str(temp_dir / "h.json"))


class TestSplit:
    def test_short_and_empty(self):
        assert split_into_chunks("") == []
        assert split_into_chunks("hi") == ["hi"]

    def test_keeps_lines_together(self):
        text = "\n".join(["a" * 40, "b" * 40, "", "c" * 40])
        assert split_into_chunks(text, 85) == ["a" * 40 + "\n" + "b" * 40 + "\n", "c" * 40]

    def test_long_line_is_broken(self):
        chunks = split_into_chunks("start\n" + "x" * 250, 100)
        assert "".join(chunks).replace("\n", "") == "start" + "x" * 250
        assert max(map(len, chunks)) <= 100
