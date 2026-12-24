"""
Voice recognition and TTS client for Jennifer.
"""

import asyncio
import io
import logging
import textwrap
import threading

import discord
import nltk
import torch
import torchaudio
from discord.ext import voice_recv
from discord.ext.voice_recv.extras import *
from silero import *

# Download NLTK data quietly
nltk.download('punkt', quiet=True)
nltk.download('punkt_tab', quiet=True)

logger = logging.getLogger(__name__)

PLAYBACK_TIMEOUT_SECONDS = 300

_silero_models: dict[tuple[str, str], object] = {}
_silero_lock = threading.Lock()


def _get_silero_model(language: str, model_id: str, device: torch.device):
    """Load (once per process) and return the Silero TTS model.

    Blocking: call from a worker thread, never from the event loop.
    """
    key = (language, model_id)
    with _silero_lock:
        model = _silero_models.get(key)
        if model is None:
            model, _ = torch.hub.load(
                repo_or_dir='snakers4/silero-models',
                model='silero_tts',
                language=language,
                speaker=model_id,
                trust_repo=True
            )
            model.to(device)
            _silero_models[key] = model
            logger.info("Silero TTS model loaded successfully")
        return model


def _resolve_future(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)


def _log_future_exception(future) -> None:
    if future.cancelled():
        return
    exc = future.exception()
    if exc is not None:
        logger.error("Unhandled error in speech processing", exc_info=exc)


class VoiceRecvClient(voice_recv.VoiceRecvClient):
    """Voice client with TTS/STT capabilities."""

    def __init__(self, bot_config, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.config = bot_config
        self.language = 'en'
        self.model_id = 'v3_en'
        self.device = torch.device("cpu")
        self._speech_lock = asyncio.Lock()

    def handle_audio_processing(self, ctx):
        """Handle audio processing with speech recognition.

        Args:
            ctx: The message that started listening; its channel receives
                text replies and its author is the fallback speaker.
        """
        def on_speech_recognized(user, text):
            if not text:
                return
            bot_name = self.config.get("Name", "Jennifer").lower()
            logger.info(f"Speech recognized: {text}")
            if bot_name in text.lower():
                speaker_id = getattr(user, "id", user)
                future = asyncio.run_coroutine_threadsafe(
                    self.process_recognized_speech(text, ctx, speaker_id=speaker_id),
                    self.loop
                )
                future.add_done_callback(_log_future_exception)

        recognizer = self.config.get("recognizer", "whisper")
        sink = SpeechRecognitionSink(
            default_recognizer=recognizer,
            text_cb=on_speech_recognized
        )
        self.listen(sink)

    def _resolve_speaker(self, speaker_id):
        if speaker_id is None:
            return None
        guild = getattr(self.channel, "guild", None)
        if guild is None:
            return None
        return guild.get_member(speaker_id)

    async def process_recognized_speech(self, text: str, message, speaker_id=None):
        """Process recognized speech and generate a spoken + text response.

        Args:
            text: Recognized utterance
            message: Message whose channel receives the text reply
            speaker_id: Discord user id of the speaker, if known
        """
        from utils.utility_functions import generate_response

        speaker = self._resolve_speaker(speaker_id) or message.author

        async with self._speech_lock:
            try:
                response_chunks = await generate_response(
                    self.config,
                    speaker.id,
                    speaker.display_name,
                    {},
                    message=None,
                    prompt=text
                )

                if not response_chunks:
                    logger.warning("No response generated for speech input")
                    return

                spoken = []
                for chunk in response_chunks:
                    if not chunk or not chunk.strip():
                        continue
                    spoken.append(chunk)
                    audio_bytes_list = await self.text_to_speech(chunk)
                    if not self.is_connected():
                        continue
                    for audio_bytes in audio_bytes_list:
                        if not await self._play_audio(audio_bytes):
                            break

                if spoken:
                    await self._send_chunks(message.channel, "".join(spoken))
                else:
                    logger.warning("Speech response was empty")

            except Exception:
                logger.exception("Error processing speech")
                try:
                    await message.channel.send("Sorry, I'm having trouble processing your request.")
                except discord.HTTPException:
                    logger.exception("Could not send speech error message")

    async def _play_audio(self, audio_bytes: bytes) -> bool:
        """Play WAV bytes and wait for playback to finish.

        Returns:
            False if playback could not start (e.g. music is already playing)
        """
        if self.is_playing():
            logger.info("Voice client is busy; skipping TTS playback")
            return False

        loop = asyncio.get_running_loop()
        finished = loop.create_future()

        def after_playback(error):
            if error:
                logger.error(f"Playback error: {error}")
            loop.call_soon_threadsafe(_resolve_future, finished)

        audio_source = discord.FFmpegPCMAudio(io.BytesIO(audio_bytes), pipe=True)
        try:
            self.play(audio_source, after=after_playback)
        except discord.ClientException as e:
            audio_source.cleanup()
            logger.warning(f"Could not start TTS playback: {e}")
            return False

        try:
            await asyncio.wait_for(finished, timeout=PLAYBACK_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning("TTS playback timed out; stopping")
            self.stop()
            return False
        return True

    async def _send_chunks(self, channel, text: str):
        """Send text in Discord-sized chunks."""
        max_length = 1900
        lines = text.split('\n')
        chunks = []

        for line in lines:
            wrapped = textwrap.wrap(line, width=max_length, break_long_words=True)
            chunks.extend(wrapped)

        for chunk in chunks:
            await channel.send(chunk)

    async def text_to_speech(self, text: str) -> list[bytes]:
        """Convert text to speech.

        Returns:
            List of WAV byte strings (empty if there is nothing to say or TTS failed)
        """
        if not text or not text.strip():
            logger.warning("Received empty text for TTS")
            return []

        try:
            audio_bytes_list = await asyncio.to_thread(self._text_to_speech_blocking, text)
            logger.info("TTS conversion completed")
            return audio_bytes_list or []
        except Exception:
            logger.exception("TTS conversion failed")
            return []

    def _text_to_speech_blocking(self, text: str):
        """Blocking TTS conversion (runs in a worker thread)."""
        model = _get_silero_model(self.language, self.model_id, self.device)

        sample_rate = 48000
        speaker = self.config.get('SileroSpeaker', 'en_107')

        if not speaker:
            raise ValueError("SileroSpeaker not configured")

        put_accent = True
        put_yo = True

        chunks = textwrap.wrap(text, width=950, break_long_words=False)
        audio_bytes_list = []

        for chunk in chunks:
            audio = model.apply_tts(
                text=chunk,
                speaker=speaker,
                sample_rate=sample_rate,
                put_accent=put_accent,
                put_yo=put_yo
            )

            audio_tensor = audio.unsqueeze(0)
            audio_bytes_io = io.BytesIO()
            torchaudio.save(
                audio_bytes_io,
                src=audio_tensor,
                sample_rate=sample_rate,
                format="wav"
            )
            audio_bytes_list.append(audio_bytes_io.getvalue())

        logger.debug(f"Generated {len(audio_bytes_list)} audio chunks")
        return audio_bytes_list
