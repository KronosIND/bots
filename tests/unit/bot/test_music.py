"""The music player and its voice channel clean-up."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from bot.commands import music
from bot.commands.music import MusicPlayer


@pytest.fixture(autouse=True)
def no_players(monkeypatch):
    monkeypatch.setattr(music, "music_players", {})


@pytest.fixture
def voice():
    voice = MagicMock(disconnect=AsyncMock(), move_to=AsyncMock())
    voice.is_connected.return_value = True
    voice.is_playing.return_value = True
    voice.is_paused.return_value = True
    return voice


@pytest.fixture
def player(voice):
    player = MusicPlayer(MagicMock(send=AsyncMock()), MagicMock())
    player.voice_client = voice
    return player


@pytest.fixture
def song(monkeypatch):
    """Stand in for yt-dlp and ffmpeg."""
    extract = MagicMock(return_value={"url": "http://cdn.test/a", "title": "A Song"})
    monkeypatch.setattr(music, "ytdl", SimpleNamespace(extract_info=extract))
    monkeypatch.setattr(discord, "FFmpegPCMAudio", MagicMock())
    monkeypatch.setattr(discord, "PCMVolumeTransformer", MagicMock())
    return extract


def said(player):
    return " ".join(call.args[0] for call in player.channel.send.await_args_list)


class TestPlaying:
    async def test_plays_the_queue_and_leaves(self, player, voice, song):
        for url in ("one", "two"):
            await player.enqueue(url)
        await player.play_next()
        await asyncio.sleep(0.01)
        song.assert_called_once_with("one", download=False)
        assert discord.PCMVolumeTransformer.call_args.kwargs == {"volume": 0.5}
        assert player.now_playing == "A Song" and "Now playing: **A Song**" in said(player)
        assert player.get_queue_list() == ["two"]

        # The voice client calls back when a song ends, which starts the next one.
        song.return_value = {"entries": [{"url": "http://cdn.test/b"}]}
        voice.play.call_args.kwargs["after"](RuntimeError("glitch"))
        for _ in range(50):
            await asyncio.sleep(0.01)
            if voice.play.call_count == 2:
                break
        assert player.now_playing == "Unknown" and player.get_queue_list() == []

        await player.play_next()
        assert player.now_playing is None and "Queue is empty" in said(player)
        voice.disconnect.assert_awaited_once()

    async def test_song_problems_are_reported(self, player, voice, song):
        await player.enqueue("one")
        await player.enqueue("two")
        song.side_effect = RuntimeError("private video")
        await player.play_next()
        assert "private video" in said(player)
        song.side_effect, song.return_value = None, {"entries": []}
        await player.play_next()
        assert "Playlist is empty" in said(player)
        voice.play.assert_not_called()

    async def test_needs_a_voice_client(self, player, song):
        player.voice_client = None
        await player.enqueue("one")
        await player.play_next()
        assert player.get_queue_list() == ["one"] and not player.is_playing()


class TestControls:
    async def test_stop_clears_everything(self, player, voice):
        await player.enqueue("one")
        await player.stop()
        voice.stop.assert_called_once()
        assert player.queue.empty() and player.get_queue_list() == []

    async def test_skip_pause_resume(self, player, voice):
        await player.skip()
        await player.pause()
        await player.resume()
        voice.stop.assert_called_once()
        voice.pause.assert_called_once()
        voice.resume.assert_called_once()

    async def test_when_nothing_plays(self, player, voice):
        voice.is_playing.return_value = voice.is_paused.return_value = False
        for action in (player.stop, player.pause, player.resume, player.skip):
            await action()
        assert said(player) == "Nothing is playing to skip."

    async def test_volume_is_kept_in_range(self, player, voice):
        await player.set_volume(3)
        assert player.volume == voice.source.volume == 1.0
        player.voice_client = None
        await player.set_volume(-1)
        assert player.volume == 0.0


class TestVoiceConnection:
    async def test_join_and_move(self, player, voice):
        room = MagicMock(connect=AsyncMock(return_value=voice))
        await player.join(room)
        voice.move_to.assert_awaited_once_with(room)
        player.voice_client = None
        await player.join(room)
        assert player.voice_client is voice
        room.connect.side_effect = RuntimeError("full")
        player.voice_client = None
        with pytest.raises(RuntimeError):
            await player.join(room)

    async def test_disconnect_errors_are_contained(self, player, voice):
        voice.disconnect.side_effect = RuntimeError("stuck")
        await player.disconnect()
        assert player.voice_client is voice


def test_registry():
    player = music.get_player(1, "channel", "bot")
    assert music.get_player(1, "other", "bot") is player
    music.remove_player(1)
    music.remove_player(1)
    assert music.music_players == {}


async def test_empty_rooms_are_left(monkeypatch, player, voice):
    me, sam = object(), object()
    busy = MusicPlayer(MagicMock(), None)
    busy.voice_client = MagicMock(channel=SimpleNamespace(members=[me, sam]))
    voice.channel.members = [me]
    music.music_players.update({1: player, 2: busy})
    bot = SimpleNamespace(user=None)
    rounds = []

    async def sleep(seconds):
        rounds.append(seconds)
        if len(rounds) == 2:
            assert set(music.music_players) == {1, 2}
            bot.user = me
        if len(rounds) == 3:
            raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await music.cleanup_empty_voice_channels(bot)
    assert music.music_players == {2: busy}
    voice.disconnect.assert_awaited_once()
