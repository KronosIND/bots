"""
Music player functionality extracted from monolithic app.py.
Handles voice channel music playback with queue management.
"""

import asyncio
import ipaddress
import logging
import socket
from urllib.parse import urlparse

import discord
import yt_dlp as youtube_dl

logger = logging.getLogger(__name__)

# Suppress yt-dlp bug reports
youtube_dl.utils.bug_report_message = lambda: ""

YTDL_FORMAT_OPTIONS = {
    "format": "bestaudio/best",
    "outtmpl": "%(extractor)s-%(id)s-%(title)s.%(ext)s",
    "restrictfilenames": True,
    "noplaylist": True,
    "nocheckcertificate": True,
    "ignoreerrors": False,
    "logtostderr": False,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
}

FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",  # Disable video
}

MAX_QUERY_LENGTH = 500
MAX_DISPLAY_LENGTH = 200

ytdl = youtube_dl.YoutubeDL(YTDL_FORMAT_OPTIONS)


def _is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_global and not ip.is_multicast


async def resolve_play_query(query: str) -> str:
    """Validate a user-supplied !play argument and return the yt-dlp input.

    Plain text is treated as a YouTube search. URLs must be http(s) and resolve
    only to public addresses so the bot can't be used to reach internal services.

    Raises:
        ValueError: If the query is not allowed.
    """
    query = query.strip()
    if not query:
        raise ValueError("Please provide a URL or search terms.")
    if len(query) > MAX_QUERY_LENGTH:
        raise ValueError("That request is too long.")

    if "://" not in query:
        return f"ytsearch1:{query}"

    parsed = urlparse(query)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Only http(s) links are supported.")

    host = parsed.hostname
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise ValueError("That link has an invalid port.") from None

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ValueError("I couldn't resolve that link.") from None

    addresses = {info[4][0] for info in infos}
    if not addresses or not all(_is_public_address(addr) for addr in addresses):
        raise ValueError("That link points to an address I'm not allowed to access.")

    return query


def _log_future_error(future) -> None:
    if not future.cancelled() and future.exception() is not None:
        logger.error(f"Error advancing music queue: {future.exception()}")


def _display_text(text: str | None) -> str:
    text = (text or "Unknown").replace("`", "'")
    if len(text) > MAX_DISPLAY_LENGTH:
        text = text[:MAX_DISPLAY_LENGTH - 3] + "..."
    return text


class MusicPlayer:
    """Manages music playback for a guild."""

    def __init__(self, channel: discord.TextChannel, bot: discord.Client):
        self.bot = bot
        self.channel = channel
        # _display_queue mirrors the asyncio.Queue for safe iteration without
        # accessing the private ._queue attribute.
        self._display_queue: list[str] = []
        self.queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        self.now_playing: str | None = None
        self.loop = False
        self.volume = 0.5
        self.voice_client: discord.VoiceClient | None = None
        self._lock = asyncio.Lock()
        self._loading = False
        self._closed = False
        self._stop_requested = False

    def is_connected(self) -> bool:
        """Check if the player has a connected voice client."""
        return self.voice_client is not None and self.voice_client.is_connected()

    async def safe_disconnect(self):
        """Safely disconnect from voice channel."""
        try:
            if self.voice_client and self.voice_client.is_connected():
                await self.voice_client.disconnect()
                logger.info("Disconnected from voice channel")
        except Exception as e:
            logger.error(f"Error during disconnect: {e}")
        finally:
            self.voice_client = None

    async def join(self, channel: discord.VoiceChannel):
        """Join a voice channel, reusing an existing guild connection if present."""
        try:
            existing = channel.guild.voice_client
            if existing is not None and existing.is_connected():
                self.voice_client = existing
                if existing.channel != channel:
                    await existing.move_to(channel)
                    logger.info(f"Moved to voice channel: {channel.name}")
            else:
                self.voice_client = await channel.connect()
                logger.info(f"Joined voice channel: {channel.name}")
        except Exception as e:
            logger.error(f"Error joining voice channel: {e}")
            raise

    async def disconnect(self):
        """Disconnect from voice channel."""
        await self.safe_disconnect()

    def is_playing(self) -> bool:
        """Check if anything is playing."""
        return (
            self.voice_client is not None
            and self.voice_client.is_playing()
        )

    def is_busy(self) -> bool:
        """Check if a track is playing, paused or being loaded."""
        if self._loading:
            return True
        if self.voice_client is None:
            return False
        return self.voice_client.is_playing() or self.voice_client.is_paused()

    async def enqueue(self, url: str, display: str | None = None):
        """Add a song to the queue."""
        display = _display_text(display or url)
        await self.queue.put((url, display))
        self._display_queue.append(display)
        logger.info(f"Enqueued: {url}")

    def _clear_queue(self):
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._display_queue.clear()

    def close(self):
        """Mark the player as closed so pending callbacks do nothing."""
        self._closed = True
        self._clear_queue()
        self.now_playing = None

    async def play_next(self):
        """Play the next song in the queue."""
        if self._closed:
            return

        async with self._lock:
            if self._closed:
                return

            if self._stop_requested:
                self._stop_requested = False
                self.now_playing = None
                return

            if not self.is_connected():
                logger.warning("Voice client not connected, cannot play")
                return

            if self.voice_client.is_playing() or self.voice_client.is_paused():
                return

            while True:
                if self.queue.empty():
                    self.now_playing = None
                    await self.channel.send("Queue is empty. Leaving voice channel.")
                    await self.safe_disconnect()
                    return

                url, display = self.queue.get_nowait()
                if display in self._display_queue:
                    self._display_queue.remove(display)

                self._loading = True
                try:
                    # Extract info in executor to avoid blocking
                    loop = asyncio.get_running_loop()
                    data = await loop.run_in_executor(
                        None,
                        lambda: ytdl.extract_info(url, download=False)
                    )
                except Exception as e:
                    logger.error(f"Error extracting video info: {e}")
                    await self.channel.send(f"Error processing song: {str(e)[:300]}")
                    continue
                finally:
                    self._loading = False

                if self._closed or not self.is_connected():
                    return

                # Handle playlists and searches
                if data and "entries" in data:
                    entries = [entry for entry in data["entries"] if entry]
                    data = entries[0] if entries else None

                if not data or not data.get("url"):
                    await self.channel.send("I couldn't find anything playable for that.")
                    continue
                break

            filename = data["url"]
            self.now_playing = _display_text(data.get("title"))

            # Create audio source with volume control
            source = discord.PCMVolumeTransformer(
                discord.FFmpegPCMAudio(filename, **FFMPEG_OPTIONS),
                volume=self.volume,
            )

            # Capture the running loop now (in async context) for use in the
            # sync `after` callback which runs in a different thread.
            event_loop = asyncio.get_running_loop()

            def after_playing(error):
                if error:
                    logger.error(f"Playback error: {error}")
                if self._closed:
                    return
                future = asyncio.run_coroutine_threadsafe(self.play_next(), event_loop)
                future.add_done_callback(_log_future_error)

            self.voice_client.play(source, after=after_playing)

        title = discord.utils.escape_markdown(self.now_playing)
        await self.channel.send(f"🎵 Now playing: **{title}**")
        logger.info(f"Started playing: {self.now_playing}")

    async def set_volume(self, volume: float):
        """Set playback volume (0.0 to 1.0)."""
        self.volume = max(0.0, min(1.0, volume))

        if self.voice_client and self.voice_client.source:
            self.voice_client.source.volume = self.volume

        logger.info(f"Volume set to {self.volume:.2f}")

    async def stop(self):
        """Stop playback and clear queue."""
        self._clear_queue()
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self._stop_requested = True
            self.voice_client.stop()
        self.now_playing = None

        await self.channel.send("⏹️ Playback stopped and queue cleared.")
        logger.info("Playback stopped")

    async def skip(self):
        """Skip current song."""
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self.voice_client.stop()  # This triggers after callback
            await self.channel.send("⏭️ Song skipped.")
            logger.info("Song skipped")
        else:
            await self.channel.send("Nothing is playing to skip.")

    async def pause(self):
        """Pause playback."""
        if self.voice_client and self.voice_client.is_playing():
            self.voice_client.pause()
            await self.channel.send("⏸️ Paused.")

    async def resume(self):
        """Resume playback."""
        if self.voice_client and self.voice_client.is_paused():
            self.voice_client.resume()
            await self.channel.send("▶️ Resumed.")

    def get_queue_list(self) -> list[str]:
        """Get list of queued items (for display)."""
        return list(self._display_queue)


# Guild music player registry
music_players: dict[int, MusicPlayer] = {}


def get_player(guild_id: int, channel: discord.TextChannel, bot: discord.Client) -> MusicPlayer:
    """Get or create music player for guild."""
    if guild_id not in music_players:
        music_players[guild_id] = MusicPlayer(channel, bot)
    return music_players[guild_id]


def remove_player(guild_id: int):
    """Remove and close the music player for guild."""
    player = music_players.pop(guild_id, None)
    if player is not None:
        player.close()


def close_all_players():
    """Close every music player (used on shutdown)."""
    for guild_id in list(music_players):
        remove_player(guild_id)


async def cleanup_empty_voice_channels(bot: discord.Client):
    """Background task to disconnect from empty voice channels."""
    while True:
        await asyncio.sleep(30)  # Check every 30 seconds

        # Guard: bot may not be ready yet
        if bot.user is None:
            continue

        try:
            for voice_client in list(bot.voice_clients):
                channel = getattr(voice_client, "channel", None)
                if channel is None or not voice_client.is_connected():
                    continue
                members = channel.members
                if len(members) == 1 and bot.user in members:
                    guild_id = channel.guild.id
                    logger.info(f"Auto-disconnecting from empty channel in guild {guild_id}")
                    remove_player(guild_id)
                    await voice_client.disconnect()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception(f"Error in voice channel cleanup: {e}")
