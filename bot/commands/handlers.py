"""
Command handlers extracted from monolithic app.py.
Organized by category: image, admin, session, voice, music.
"""

import asyncio
import importlib
import logging
import re
import time
from pathlib import Path

import discord

from core.config import JenniferConfig
from core.history import history_manager
from core.persistent_queue import PersistentQueue, Task
from core.redis_client import redis_manager
from utils.interactions import save_message_histories
from utils.openclaw import (
    change_openclaw_model,
    delete_openclaw_agent,
    get_client,
    reset_openclaw_messages,
    start_openclaw_new_session,
)
from utils.content_safety import REFUSAL_MESSAGE
from utils.sanitization import contains_prohibited_minor_content

from .music import get_player, music_players, remove_player, resolve_play_query

logger = logging.getLogger(__name__)

PROHIBITED_REFUSAL = REFUSAL_MESSAGE

# Video --image paths must stay inside this directory.
VIDEO_IMAGE_DIR = Path("data")

# Task queues (initialized by bot)
image_queue: PersistentQueue | None = None
video_queue: PersistentQueue | None = None
message_queue: PersistentQueue | None = None

# Active user tracking for conversation timeout
active_users: dict[int, float] = {}  # user_id: last_interaction_time


# ============================================================================
# Video Command Helpers
# ============================================================================

async def _parse_video_prompt(command: str) -> tuple[str, str | None]:
    """Parse video command to extract prompt and optional image path.
    
    Supports formats:
    - !txt2vid prompt text here
    - !txt2vid prompt text here --image path/to/image.jpg
    """
    # Remove command prefix
    prompt = command[8:].strip()  # After "!txt2vid"

    image_path = None

    # Check for --image flag
    if " --image " in prompt:
        parts = prompt.split(" --image ", 1)
        prompt = parts[0].strip()
        after_flag = parts[1].strip()
        tokens = after_flag.split()
        image_path = tokens[0] if tokens else None

    return prompt, image_path


def _resolve_video_image_path(image_path: str) -> str | None:
    """Return the resolved image path if it is a file inside VIDEO_IMAGE_DIR."""
    base = VIDEO_IMAGE_DIR.resolve()
    candidate = (base / image_path).resolve()
    if not candidate.is_relative_to(base) or not candidate.is_file():
        return None
    return str(candidate)


# ============================================================================
# Permission Checks
# ============================================================================

def is_super_user_or_moderator(message: discord.Message, config: JenniferConfig) -> bool:
    """Check if user has elevated permissions."""
    user_id = message.author.id

    # Power users from config
    if config.is_power_user(user_id):
        return True

    # Discord moderators/admins (only Members in a guild have guild_permissions)
    perms = getattr(message.author, "guild_permissions", None)
    if perms and (
        perms.administrator
        or perms.manage_guild
        or perms.manage_messages
        or perms.moderate_members
    ):
        return True

    return False


def _matches_command(command_lower: str, prefix: str) -> bool:
    """Match a command prefix only on a whole word (``!stop`` but not ``!stopwatch``)."""
    if not command_lower.startswith(prefix):
        return False
    rest = command_lower[len(prefix):]
    return not rest or rest[0].isspace()


def is_guild_admin_command(command: str) -> bool:
    """Commands restricted to admins in guild channels."""
    admin_commands = (
        "!txt2vid",
        "!check models",
        "!load model",
        "!change model",
        "!recreate agent",
        "!teamviewer",
    )
    command_lower = command.lower()
    return any(_matches_command(command_lower, cmd) for cmd in admin_commands)


# ============================================================================
# Command Parsing
# ============================================================================

def extract_prefixed_command(
    message_text: str,
    bot_name: str,
    bot_user_id: int
) -> str | None:
    """
    Extract command from message.
    
    Accepted forms:
    - !command ...
    - <@bot> !command ...
    - BotName !command ...
    """
    stripped = (message_text or "").strip()
    if not stripped:
        return None

    if stripped.startswith("!"):
        return stripped

    match = re.match(
        rf"^(?:<@!?{bot_user_id}>|{re.escape(bot_name)}[^\w\s]*)\s*(!\S.*)$",
        stripped,
        re.IGNORECASE,
    )
    if match:
        return match.group(1).strip()

    return None


# ============================================================================
# Command Router
# ============================================================================

def _command_handlers() -> list[tuple[str, object]]:
    """Return the (prefix, handler) routing table."""
    return [
        ("!draw", handle_draw_command),
        ("!send", handle_draw_command),  # Alias
        ("!txt2vid", handle_txt2vid_command),
        ("!check models", handle_check_models_command),
        ("!load model", handle_load_model_command),
        ("!change model", handle_change_model_command),
        ("!new session", handle_new_session_command),
        ("!recreate agent", handle_recreate_agent_command),
        ("!reset agent", handle_reset_agent_command),
        ("!join_vc", handle_join_vc_command),
        ("!leave_vc", handle_leave_vc_command),
        ("!play", handle_play_command),
        ("!skip", handle_skip_command),
        ("!stop", handle_stop_command),
        ("!volume", handle_volume_command),
        ("!now_playing", handle_now_playing_command),
        ("!queue", handle_queue_command),
        ("!pause", handle_pause_command),
        ("!resume", handle_resume_command),
        ("!help", handle_help_command),
        ("!commands", handle_help_command),
        ("!status", handle_status_command),
        ("!teamviewer", handle_teamviewer_command),
    ]


def get_command_label(command: str) -> str:
    """Map a command to its known prefix (bounded set, safe for metric labels)."""
    command_lower = (command or "").strip().lower()
    for prefix, _ in _command_handlers():
        if _matches_command(command_lower, prefix):
            return prefix
    return "unknown"


async def handle_command(
    message: discord.Message,
    config: JenniferConfig,
    user_message_histories: dict,
    bot: discord.Client,
    history_file_name: str,
    parsed_command: str | None = None,
) -> bool:
    """
    Route and handle bot commands.
    
    Returns True if command was handled, False otherwise.
    """
    bot_name = config.name
    full_message = message.content
    user_id = message.author.id

    # Use pre-parsed command or extract
    if parsed_command:
        command = parsed_command.strip()
    else:
        command = extract_prefixed_command(full_message, bot_name, bot.user.id)
        if not command:
            return False

    if contains_prohibited_minor_content(command):
        logger.warning(f"Refused prohibited command content from user {user_id}")
        await message.channel.send(PROHIBITED_REFUSAL)
        return True

    logger.info(f"Processing command: '{command}' from user {user_id}")
    command_lower = command.lower()

    # Update active user tracking
    await redis_manager.set_active_user(user_id, bot_name, config.interaction_timeout)

    # Guild channel admin command restriction
    if (
        message.channel.type != discord.ChannelType.private
        and is_guild_admin_command(command_lower)
        and not is_super_user_or_moderator(message, config)
    ):
        await message.channel.send(
            "🔒 That command is admin-only in servers. Please DM me or ask a moderator."
        )
        return True

    for prefix, handler in _command_handlers():
        if _matches_command(command_lower, prefix):
            try:
                await handler(
                    message=message,
                    config=config,
                    command=command,
                    command_lower=command_lower,
                    user_message_histories=user_message_histories,
                    bot=bot,
                    history_file_name=history_file_name,
                )
            except Exception as e:
                logger.exception(f"Error handling command '{command}': {e}")
                await message.channel.send(f"❌ Error processing command: {str(e)[:100]}")
            return True

    # Unknown command
    token = command.split()[0][:50].replace("`", "'")
    await message.channel.send(f"❓ Unknown command: `{token}`. Use `!help` for available commands.")
    return True


# ============================================================================
# Image Commands
# ============================================================================

async def queue_image_request(
    channel: discord.abc.Messageable,
    author: discord.abc.User,
    guild: discord.Guild | None,
    command: str,
) -> str | None:
    """Validate and queue an image generation request.

    Posts a placeholder message in ``channel`` that the image worker later edits.

    Returns:
        A user-facing error message, or None if the request was queued.
    """
    if contains_prohibited_minor_content(command):
        logger.warning(f"Refused prohibited image prompt from user {author.id}")
        return PROHIBITED_REFUSAL

    if image_queue is None:
        return "❌ Image generation is not ready yet. Please try again shortly."

    if guild is not None and hasattr(channel, "permissions_for"):
        if not channel.permissions_for(guild.me).attach_files:
            return "❌ I don't have permission to attach files."

    draw_msg = await channel.send("🎨 Hang on while I get that for you...")

    task = Task(
        id=None,
        type="image",
        payload={
            "message_content": command,
            "channel_id": channel.id,
            "message_id": draw_msg.id,
            "user_id": author.id,
            "user_name": author.display_name,
        },
        user_id=author.id,
        created_at=time.time(),
    )

    await image_queue.put(task)
    logger.info(f"Image generation queued for user {author.id}")
    return None


async def handle_draw_command(
    message: discord.Message,
    config: JenniferConfig,
    command: str,
    command_lower: str,
    **kwargs
):
    """Handle !draw and !send commands."""
    error = await queue_image_request(
        channel=message.channel,
        author=message.author,
        guild=message.guild,
        command=command,
    )
    if error:
        await message.channel.send(error)


# ============================================================================
# Admin Commands
# ============================================================================

async def handle_txt2vid_command(
    message: discord.Message,
    config: JenniferConfig,
    command: str,
    **kwargs
):
    """Handle !txt2vid command - video generation."""
    if not config.is_power_user(message.author.id):
        await message.channel.send("🚫 This command is admin-only. Please DM me or ask a moderator.")
        return

    # Check if video backend is configured
    if config.video.backend == "zai" and not config.video.zai_api_key:
        await message.channel.send("❌ Video generation not configured. Set ZaiAPIKey in config.")
        return

    # Parse prompt
    prompt, image_path = await _parse_video_prompt(command)

    if not prompt:
        await message.channel.send(
            "⚠️ Please provide a prompt.\n"
            "Usage: `!txt2vid a cat playing piano`\n"
            "Optional: `!txt2vid a cat playing --image path/to/image.jpg`"
        )
        return

    if contains_prohibited_minor_content(prompt):
        await message.channel.send(PROHIBITED_REFUSAL)
        return

    if image_path:
        image_path = _resolve_video_image_path(image_path)
        if image_path is None:
            await message.channel.send(
                f"⚠️ `--image` must point to an existing file under `{VIDEO_IMAGE_DIR}/`."
            )
            return

    # Check permissions
    if message.guild is not None and hasattr(message.channel, "permissions_for"):
        if not message.channel.permissions_for(message.guild.me).attach_files:
            await message.channel.send("❌ I don't have permission to attach files.")
            return

    # Send initial message
    backend_info = config.video.backend.upper()
    model_info = (
        config.video.zai_model if config.video.backend == "zai"
        else config.video.framepack_model
    )
    safe_prompt = prompt[:50].replace("`", "'")
    vid_msg = await message.channel.send(
        f"🎬 Starting video generation...\n"
        f"   Backend: `{backend_info}`\n"
        f"   Model: `{model_info}`\n"
        f"   Prompt: `{safe_prompt}{'...' if len(prompt) > 50 else ''}`"
    )

    # Create task for video queue
    task = Task(
        id=None,
        type="video",
        payload={
            "prompt": prompt,
            "image_path": image_path,
            "channel_id": message.channel.id,
            "message_id": vid_msg.id,
            "user_id": message.author.id,
            "user_name": message.author.display_name,
        },
        user_id=message.author.id,
        created_at=time.time(),
    )

    await video_queue.put(task)
    logger.info(f"Video generation queued for user {message.author.id}")


async def handle_check_models_command(
    message: discord.Message,
    config: JenniferConfig,
    **kwargs
):
    """Handle !check models command."""
    if not config.is_power_user(message.author.id):
        await message.channel.send("🚫 Permission denied.")
        return

    # Import here to avoid circular deps
    from utils.image_gen import check_models

    try:
        available_models = await check_models(config)
        if available_models:
            models_text = "\n".join(f"• {m}" for m in available_models[:20])
            if len(available_models) > 20:
                models_text += f"\n... and {len(available_models) - 20} more"
            await message.channel.send(f"**Available Models:**\n```\n{models_text}\n```")
        else:
            await message.channel.send("❌ No models available.")
    except Exception as e:
        logger.error(f"Error checking models: {e}")
        await message.channel.send(f"❌ Error: {str(e)[:200]}")


async def handle_load_model_command(
    message: discord.Message,
    config: JenniferConfig,
    command: str,
    **kwargs
):
    """Handle !load model command."""
    if not config.is_power_user(message.author.id):
        await message.channel.send("🚫 Permission denied.")
        return

    model_name = command[11:].strip()  # After "!load model"
    if not model_name:
        await message.channel.send("⚠️ Please specify a model name.")
        return

    load_msg = await message.channel.send(f"⏳ Loading model: `{model_name}`...")

    try:
        from integrations.image_generation import ComfyUIAdapter, create_adapter_from_config
        from utils.image_gen import check_current_model, check_models, fetch_options

        available_models = await check_models(config)
        if model_name not in available_models:
            await load_msg.edit(
                content=f"❌ Unknown model: `{model_name}`. Use `!check models` to list models."
            )
            return

        # Work on a copy so in-flight image tasks never see a half-applied model change.
        trial_config = config.model_copy(deep=True)
        trial_config.sd.model = model_name
        await check_current_model(trial_config, message, load_msg)

        adapter = create_adapter_from_config(trial_config)
        if not isinstance(adapter, ComfyUIAdapter):
            current = adapter.parse_current_model(await fetch_options(trial_config))
            if current is not None and model_name.lower() not in str(current).lower():
                await load_msg.edit(
                    content=f"❌ Failed to load model: `{model_name}` (backend reports `{current}`)"
                )
                return

        config.sd.model = model_name
        await load_msg.edit(content=f"✅ Model loaded: `{model_name}`")
    except Exception as e:
        logger.exception(f"Error loading model: {e}")
        await load_msg.edit(content=f"❌ Failed to load model: {str(e)[:200]}")


async def handle_change_model_command(
    message: discord.Message,
    config: JenniferConfig,
    command: str,
    **kwargs
):
    """Handle !change model command (changes the caller's own agent model)."""
    if not is_super_user_or_moderator(message, config):
        await message.channel.send("🚫 Permission denied.")
        return

    model_name = command[13:].strip()  # After "!change model"
    if not model_name:
        await message.channel.send("⚠️ Please specify a model name.")
        return

    try:
        success = await change_openclaw_model(config, message.author.id, model_name)

        if success:
            await message.channel.send(
                f"✅ Your model changed to `{model_name}`. Your next message will use it."
            )
        else:
            await message.channel.send(f"❌ Failed to change model to `{model_name}`.")
    except Exception as e:
        logger.error(f"Error changing model: {e}")
        await message.channel.send(f"❌ Error: {str(e)[:200]}")


async def handle_teamviewer_command(
    message: discord.Message,
    config: JenniferConfig,
    **kwargs
):
    """Handle !teamviewer command (config power users only)."""
    if not config.is_power_user(message.author.id):
        logger.warning(f"Denied !teamviewer for non-power user {message.author.id}")
        await message.channel.send("🚫 Permission denied.")
        return

    try:
        from utils.teamviewer import teamviewer
        await teamviewer(config, message)
    except Exception as e:
        logger.error(f"Error in teamviewer command: {e}")
        await message.channel.send(f"❌ Error: {str(e)[:200]}")


# ============================================================================
# Session Commands
# ============================================================================

async def _clear_user_history(
    user_id: int,
    user_message_histories: dict | None,
    history_file_name: str | None,
) -> None:
    """Clear a user's conversation history from the legacy dict and the history DB."""
    user_id_str = str(user_id)
    if user_message_histories and user_id_str in user_message_histories:
        user_message_histories[user_id_str] = []
        if history_file_name:
            await save_message_histories(history_file_name, user_message_histories)
    await history_manager.clear_history(user_id_str)


async def handle_new_session_command(
    message: discord.Message,
    config: JenniferConfig,
    user_message_histories: dict,
    history_file_name: str,
    **kwargs
):
    """Handle !new session command."""
    if not is_super_user_or_moderator(message, config):
        await message.channel.send("🚫 Permission denied.")
        return

    try:
        await _clear_user_history(message.author.id, user_message_histories, history_file_name)

        # Reset OpenClaw session
        success = await start_openclaw_new_session(config, message.author.id)

        if success:
            await message.channel.send("✅ New session started. History cleared.")
        else:
            await message.channel.send("⚠️ Local history cleared, but gateway session reset failed.")
    except Exception as e:
        logger.error(f"Error starting new session: {e}")
        await message.channel.send(f"❌ Error: {str(e)[:200]}")


async def handle_recreate_agent_command(
    message: discord.Message,
    config: JenniferConfig,
    user_message_histories: dict,
    history_file_name: str,
    bot: discord.Client,
    **kwargs
):
    """Handle !recreate agent command."""
    if not is_super_user_or_moderator(message, config):
        await message.channel.send("🚫 Permission denied.")
        return

    load_msg = await message.channel.send("🔄 Recreating agent...")

    try:
        await _clear_user_history(message.author.id, user_message_histories, history_file_name)

        # Delete and recreate OpenClaw agent
        deleted = await delete_openclaw_agent(
            config, message.author.id, message.author.display_name
        )

        # Clear verified cache so agent is recreated on next message
        client = get_client(config)
        if client:
            agent_id = client.normalize_id(message.author.id)
            client._verified_agents.pop(agent_id, None)

        if not deleted:
            await load_msg.edit(
                content="⚠️ History cleared, but the gateway agent could not be deleted."
            )
            return

        await load_msg.edit(content="✅ Agent recreated successfully. Send a message to start fresh.")

    except Exception as e:
        logger.exception(f"Error recreating agent: {e}")
        await load_msg.edit(content=f"❌ Error recreating agent: {str(e)[:200]}")


async def handle_reset_agent_command(
    message: discord.Message,
    config: JenniferConfig,
    user_message_histories: dict,
    history_file_name: str,
    **kwargs
):
    """Handle !reset agent command."""
    if not is_super_user_or_moderator(message, config):
        await message.channel.send("🚫 Permission denied.")
        return

    try:
        await _clear_user_history(message.author.id, user_message_histories, history_file_name)

        # Reset OpenClaw messages
        await reset_openclaw_messages(config, message.author.id)

        await message.channel.send("✅ Messages reset. Context cleared.")
    except Exception as e:
        logger.error(f"Error resetting agent: {e}")
        await message.channel.send(f"❌ Error: {str(e)[:200]}")


# ============================================================================
# Voice Commands
# ============================================================================

async def handle_join_vc_command(
    message: discord.Message,
    config: JenniferConfig = None,
    **kwargs
):
    """Handle !join_vc command."""
    if not message.guild:
        await message.channel.send("❌ This command only works in servers.")
        return

    voice_state = getattr(message.author, "voice", None)
    if not voice_state:
        await message.channel.send("⚠️ You must be in a voice channel to use this command.")
        return

    try:
        channel = voice_state.channel

        # Check permissions before joining
        perms = channel.permissions_for(message.guild.me)
        if not perms.connect:
            await message.channel.send("❌ I don't have permission to join voice channels.")
            return
        if not perms.speak:
            await message.channel.send("❌ I don't have permission to speak in voice channels.")
            return

        # The voice module pulls in torch/silero and downloads NLTK data at import time.
        voice_module = await asyncio.to_thread(
            importlib.import_module, "utils.voice_recv_class"
        )
        voice_client_cls = voice_module.VoiceRecvClient

        # Pass config to VoiceRecvClient
        vc = await channel.connect(
            cls=lambda *args, **kwargs: voice_client_cls(config, *args, **kwargs)
        )
        vc.handle_audio_processing(message)

        player = music_players.get(message.guild.id)
        if player is not None:
            player.voice_client = vc

        await message.add_reaction("👍")
        logger.info(f"Joined voice channel: {channel.name}")
    except discord.errors.ClientException as e:
        logger.error(f"Voice join error: {e}")
        await message.channel.send("❌ I'm already in a voice channel or can't join.")
    except Exception as e:
        logger.error(f"Error joining voice channel: {e}")
        await message.channel.send(f"❌ Failed to join: {str(e)[:100]}")


async def handle_leave_vc_command(
    message: discord.Message,
    **kwargs
):
    """Handle !leave_vc command."""
    if not message.guild or not message.guild.voice_client:
        await message.channel.send("ℹ️ I'm not in a voice channel.")
        return

    try:
        # Close the player first so its playback callback doesn't try to continue.
        remove_player(message.guild.id)
        await message.guild.voice_client.disconnect()

        await message.channel.send("👋 Left voice channel.")
        await message.add_reaction("👋")
    except Exception as e:
        logger.error(f"Error leaving voice channel: {e}")
        await message.channel.send(f"❌ Error: {str(e)[:100]}")


# ============================================================================
# Music Commands
# ============================================================================

async def handle_play_command(
    message: discord.Message,
    bot: discord.Client,
    command: str,
    **kwargs
):
    """Handle !play command."""
    if not message.guild:
        await message.channel.send("❌ This command only works in servers.")
        return

    if not getattr(message.author, "voice", None):
        await message.channel.send("⚠️ You must be in a voice channel to use this command.")
        return

    # Extract URL or search terms
    query = command[5:].strip()  # After "!play"
    if not query:
        await message.channel.send("⚠️ Please provide a URL to play.")
        return

    try:
        source = await resolve_play_query(query)
    except ValueError as e:
        await message.channel.send(f"⚠️ {e}")
        return

    try:
        # Get or create player
        player = get_player(message.guild.id, message.channel, bot)

        # Join channel if not already in one
        if not player.is_connected():
            await player.join(message.author.voice.channel)

        # Add to queue
        await player.enqueue(source, display=query)

        if player.is_busy():
            queued = player.get_queue_list()[-1]
            if "://" in queued:
                queued = f"<{queued}>"
            await message.channel.send(f"🎵 Added to queue: {queued}")
        else:
            await player.play_next()

    except Exception as e:
        logger.exception(f"Error in play command: {e}")
        await message.channel.send(f"❌ Error: {str(e)[:100]}")


async def handle_skip_command(
    message: discord.Message,
    **kwargs
):
    """Handle !skip command."""
    if not message.guild:
        return

    player = music_players.get(message.guild.id)
    if not player:
        await message.channel.send("ℹ️ I'm not playing anything right now.")
        return

    await player.skip()


async def handle_stop_command(
    message: discord.Message,
    **kwargs
):
    """Handle !stop command."""
    if not message.guild:
        return

    player = music_players.get(message.guild.id)
    if not player:
        await message.channel.send("ℹ️ I'm not playing anything right now.")
        return

    await player.stop()


async def handle_volume_command(
    message: discord.Message,
    command: str,
    **kwargs
):
    """Handle !volume command."""
    if not message.guild:
        return

    player = music_players.get(message.guild.id)
    if not player:
        await message.channel.send("ℹ️ I'm not in a voice channel.")
        return

    # Parse volume
    try:
        volume = float(command[7:].strip())  # After "!volume"
        if not 0.0 <= volume <= 1.0:
            await message.channel.send("⚠️ Volume must be between 0.0 and 1.0")
            return

        await player.set_volume(volume)
        await message.channel.send(f"🔊 Volume set to {volume:.0%}")
    except ValueError:
        await message.channel.send("⚠️ Please provide a number between 0.0 and 1.0")


async def handle_now_playing_command(
    message: discord.Message,
    **kwargs
):
    """Handle !now_playing command."""
    if not message.guild:
        return

    player = music_players.get(message.guild.id)
    if not player or not player.now_playing:
        await message.channel.send("ℹ️ Nothing is currently playing.")
        return

    title = discord.utils.escape_markdown(player.now_playing)
    await message.channel.send(f"🎵 Now playing: **{title}**")


async def handle_queue_command(
    message: discord.Message,
    **kwargs
):
    """Handle !queue command."""
    if not message.guild:
        return

    player = music_players.get(message.guild.id)
    if not player:
        await message.channel.send("ℹ️ I'm not in a voice channel.")
        return

    queue_list = player.get_queue_list()
    if not queue_list:
        await message.channel.send("📭 The queue is empty.")
        return

    queue_text = "\n".join(f"{i+1}. {item}" for i, item in enumerate(queue_list[:10]))
    if len(queue_list) > 10:
        queue_text += f"\n... and {len(queue_list) - 10} more"

    await message.channel.send(f"**🎵 Song Queue:**\n```\n{queue_text}\n```")


async def handle_pause_command(
    message: discord.Message,
    **kwargs
):
    """Handle !pause command."""
    if not message.guild:
        return

    player = music_players.get(message.guild.id)
    if player:
        await player.pause()


async def handle_resume_command(
    message: discord.Message,
    **kwargs
):
    """Handle !resume command."""
    if not message.guild:
        return

    player = music_players.get(message.guild.id)
    if player:
        await player.resume()


# ============================================================================
# Utility Commands
# ============================================================================

async def build_status_embed(config: JenniferConfig, bot: discord.Client) -> discord.Embed:
    """Run backend health checks and build the system status embed."""
    import aiohttp

    from utils.ssl_config import SSLConfigManager

    embed = discord.Embed(
        title=f"📊 {config.name} System Status",
        color=0x00ff00,
        timestamp=discord.utils.utcnow()
    )

    # Check OpenClaw
    try:
        ssl_context = SSLConfigManager.get_ssl_context(config.openclaw.gateway)
        async with aiohttp.ClientSession() as s, s.get(
            f"{config.openclaw.gateway}/health",
            ssl=ssl_context,
            timeout=aiohttp.ClientTimeout(total=5)
        ) as r:
            openclaw_status = "🟢 Online" if r.status == 200 else f"🟠 HTTP {r.status}"
    except Exception as e:
        openclaw_status = f"🔴 {str(e)[:30]}"

    embed.add_field(name="OpenClaw Gateway", value=openclaw_status, inline=False)

    # Check LocalAI
    try:
        ssl_context = SSLConfigManager.get_ssl_context(config.openclaw.model_endpoint)
        async with aiohttp.ClientSession() as s, s.get(
            f"{config.openclaw.model_endpoint}/models",
            ssl=ssl_context,
            timeout=aiohttp.ClientTimeout(total=5)
        ) as r:
            if r.status == 200:
                data = await r.json()
                model_count = len(data.get("data", []))
                localai_status = f"🟢 {model_count} models"
            else:
                localai_status = f"🟠 HTTP {r.status}"
    except Exception as e:
        localai_status = f"🔴 {str(e)[:30]}"

    embed.add_field(name="LocalAI", value=localai_status, inline=False)

    # Check Image Generation Backend
    try:
        from integrations.image_generation import (
            create_adapter_from_config,
            get_backend_display_name,
        )

        adapter = create_adapter_from_config(config)
        backend_name = get_backend_display_name(config.sd.backend)

        # Use adapter's health check endpoint
        ssl_context = SSLConfigManager.get_ssl_context(adapter.get_base_url())
        async with aiohttp.ClientSession() as s:
            # Use the appropriate endpoint for each backend
            health_url = adapter.get_options_endpoint()
            async with s.get(
                health_url,
                ssl=ssl_context,
                timeout=aiohttp.ClientTimeout(total=5)
            ) as r:
                if r.status == 200:
                    sd_status = f"🟢 {backend_name}"
                else:
                    sd_status = f"🟠 {backend_name} HTTP {r.status}"
    except Exception as e:
        sd_status = f"🔴 {str(e)[:30]}"

    embed.add_field(name="Image Backend", value=sd_status, inline=False)

    # Check Video Generation
    try:
        from utils.video_gen import check_video_health
        video_health = await check_video_health(config.video)
        if video_health.get("healthy"):
            backend = config.video.backend.upper()
            video_status = f"🟢 {backend}"
        else:
            video_status = f"🟠 {str(video_health.get('error') or 'Unavailable')[:30]}"
    except Exception as e:
        video_status = f"🔴 {str(e)[:30]}"

    embed.add_field(name="Video Generation", value=video_status, inline=False)

    # Bot stats
    embed.add_field(
        name="🤖 Bot Stats",
        value=f"Guilds: {len(bot.guilds)}\nLatency: {bot.latency*1000:.0f}ms",
        inline=False
    )

    # Queue stats
    if image_queue and message_queue:
        queue_stats = f"Images: {image_queue.qsize()}\nMessages: {message_queue.qsize()}"
        if video_queue:
            queue_stats += f"\nVideos: {video_queue.qsize()}"
        embed.add_field(name="📋 Queue Depth", value=queue_stats, inline=False)

    # Active voice connections
    voice_count = len(bot.voice_clients)
    embed.add_field(name="🔊 Voice Connections", value=str(voice_count), inline=False)

    # Current model
    embed.add_field(
        name="🧠 Current Model",
        value=f"`{config.openclaw.model}`",
        inline=False
    )

    return embed


async def handle_status_command(
    message: discord.Message,
    config: JenniferConfig,
    bot: discord.Client,
    **kwargs
):
    """Handle !status command - shows system health."""
    embed = await build_status_embed(config, bot)
    await message.channel.send(embed=embed)


async def handle_help_command(
    message: discord.Message,
    config: JenniferConfig,
    **kwargs
):
    """Handle !help command."""
    is_admin = is_super_user_or_moderator(message, config)

    embed = discord.Embed(
        title=f"🆘 {config.name} Commands",
        description=f"My prefix is `!` or mention me by name (`{config.name}`)",
        color=0x0099ff
    )

    # General commands
    general = [
        "`!draw <prompt>` - Generate an image",
        "`!join_vc` - Join your voice channel",
        "`!leave_vc` - Leave voice channel",
        "`!status` - Check system status",
    ]
    embed.add_field(name="📷 General", value="\n".join(general), inline=False)

    # Music commands
    music = [
        "`!play <url or search>` - Play music",
        "`!skip` - Skip current song",
        "`!stop` - Stop and clear queue",
        "`!pause` / `!resume` - Playback control",
        "`!volume <0.0-1.0>` - Set volume",
        "`!queue` - Show song queue",
        "`!now_playing` - Current song info",
    ]
    embed.add_field(name="🎵 Music", value="\n".join(music), inline=False)

    # Session commands (moderators and power users)
    if is_admin:
        session = [
            "`!new session` - Start fresh conversation",
            "`!reset agent` - Clear message history",
            "`!recreate agent` - Full agent rebuild",
            "`!change model <name>` - Switch your LLM model",
        ]
        embed.add_field(name="🔄 Session", value="\n".join(session), inline=False)

    # Admin commands (config power users)
    if config.is_power_user(message.author.id):
        admin = [
            "`!check models` - List available SD models",
            "`!load model <name>` - Load SD model",
            "`!txt2vid` - Generate video",
            "`!teamviewer` - Remote access info",
        ]
        embed.add_field(name="🔐 Admin", value="\n".join(admin), inline=False)

    await message.channel.send(embed=embed)
