"""Speech in a voice channel: hearing the bot's name, answering, and speaking."""

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord.ext
import pytest

from utils import utility_functions


@pytest.fixture
def voice_module(monkeypatch):
    """utils.voice_recv_class with its audio libraries replaced."""
    voice_recv = ModuleType("discord.ext.voice_recv")
    voice_recv.VoiceRecvClient = type("VoiceRecvClient", (), {
        "__init__": lambda self, *args: None, "listen": lambda self, sink: setattr(self, "sink", sink)})
    extras = ModuleType("discord.ext.voice_recv.extras")
    extras.SpeechRecognitionSink = lambda **kwargs: SimpleNamespace(**kwargs)
    for name in ("torch", "torchaudio", "nltk", "silero"):
        monkeypatch.setitem(sys.modules, name, MagicMock(__all__=[]))
    monkeypatch.setitem(sys.modules, "discord.ext.voice_recv", voice_recv)
    monkeypatch.setitem(sys.modules, "discord.ext.voice_recv.extras", extras)
    monkeypatch.setattr(discord.ext, "voice_recv", voice_recv, raising=False)
    monkeypatch.delitem(sys.modules, "utils.voice_recv_class", raising=False)
    import utils.voice_recv_class as module

    module.torch.hub.load.return_value = (MagicMock(), "example")
    monkeypatch.setattr(discord, "FFmpegPCMAudio", MagicMock())
    yield module
    sys.modules.pop("utils.voice_recv_class", None)


@pytest.fixture
def join(voice_module):
    """Make a connected client. Called inside the test, because the client needs the running loop."""
    return lambda: voice_module.VoiceRecvClient({"Name": "TestBot", "SileroSpeaker": "en_1"}, "client", "channel")


@pytest.fixture
def message(mock_discord_message):
    player = MagicMock()
    player.play.side_effect = lambda source, after: after(None)
    mock_discord_message.author.voice.channel.guild.voice_client = player
    mock_discord_message.player = player
    return mock_discord_message


@pytest.fixture
def answer(monkeypatch):
    answer = AsyncMock(return_value=["Hello.", "How are you?"])
    monkeypatch.setattr(utility_functions, "generate_response", answer)
    return answer


async def test_only_reacts_to_its_name(join, message):
    voice = join()
    voice.process_recognized_speech = AsyncMock()
    voice.handle_audio_processing(message)
    assert voice.sink.default_recognizer == "whisper"
    voice.sink.text_cb("Sam", "hello there")
    voice.sink.text_cb("Sam", "hey testbot")
    await asyncio.sleep(0.01)
    voice.process_recognized_speech.assert_awaited_once_with("hey testbot", message)


async def test_speaks_and_writes_the_answer(join, voice_module, message, answer):
    voice = join()
    voice_module.torchaudio.save.side_effect = lambda out, **kwargs: out.write(b"wav")
    await voice.process_recognized_speech("hey testbot", message)
    assert answer.await_args.kwargs == {"message": None, "prompt": "hey testbot"}
    assert message.player.play.call_count == 2
    message.channel.send.assert_awaited_once_with("Hello.How are you?")
    spoken = [call.kwargs["text"] for call in voice.silero_model.apply_tts.call_args_list]
    assert spoken == ["Hello.", "How are you?"]


async def test_playback_error_does_not_stop_the_answer(join, voice_module, message, answer):
    voice = join()
    voice_module.torchaudio.save.side_effect = lambda out, **kwargs: out.write(b"wav")
    message.player.play.side_effect = lambda source, after: after(RuntimeError("no codec"))
    await voice.process_recognized_speech("hey testbot", message)
    message.channel.send.assert_awaited_once()


async def test_nothing_to_say(join, message, answer):
    voice = join()
    answer.return_value = None
    await voice.process_recognized_speech("hey testbot", message)
    message.channel.send.assert_not_awaited()


async def test_speaker_left_the_room(join, voice_module, message, answer):
    voice = join()
    voice_module.torchaudio.save.side_effect = lambda out, **kwargs: out.write(b"wav")
    message.author.voice = None
    await voice.process_recognized_speech("hey testbot", message)
    message.channel.send.assert_not_awaited()


async def test_trouble_is_reported(join, voice_module, message, answer):
    voice = join()
    voice.silero_model = None
    await voice.process_recognized_speech("hey testbot", message)
    assert "having trouble" in message.channel.send.await_args.args[0]


async def test_needs_a_speaker_name(join):
    voice = join()
    voice.config["SileroSpeaker"] = ""
    with pytest.raises(ValueError, match="SileroSpeaker"):
        await voice.text_to_speech("hi")
    await voice.text_to_speech("")
    assert voice.tts_queue.empty()


async def test_model_that_does_not_load(voice_module):
    voice_module.torch.hub.load.side_effect = RuntimeError("offline")
    assert voice_module.VoiceRecvClient({}).silero_model is None


async def test_long_text_is_split(join, message):
    voice = join()
    await voice._send_chunks(message.channel, "word " * 500 + "\nlast")
    sent = [call.args[0] for call in message.channel.send.await_args_list]
    assert len(sent) == 3 and sent[-1] == "last"
