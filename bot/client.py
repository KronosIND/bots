"""
Discord bot client setup and event handlers.
Refactored for improved observability, architecture, and security.
"""

import asyncio
import contextlib
import logging
import os
import time
import weakref
from types import SimpleNamespace
from typing import Optional

import discord
from discord.ext import tasks
from discord import app_commands

from core.config import JenniferConfig, watch_config
from core.logging_config import setup_logging
from core.persistent_queue import PersistentQueue, Task, TaskManager
from core.tracing import get_tracer
from core.history import history_manager
from core.metrics import (
    MESSAGES_RECEIVED, COMMANDS_EXECUTED, ACTIVE_USERS,
    QUEUE_DEPTH, start_metrics_server, MetricsContext
)
from core.health import monitor as health_monitor
from core.redis_client import redis_manager
from utils import content_safety
from utils.sanitization import contains_prohibited_minor_content, get_sanitizer

import bot.commands.handlers as handlers
from bot.commands.handlers import (
    PROHIBITED_REFUSAL,
    extract_prefixed_command,
    get_command_label,
    handle_command,
)
from bot.commands.music import cleanup_empty_voice_channels, close_all_players
from bot.commands.slash_commands import register_slash_commands

logger = logging.getLogger(__name__)
tracer = get_tracer()

MESSAGE_WORKER_COUNT = 4
DEFAULT_FILE_SIZE_LIMIT = 10 * 1024 * 1024
WORKER_TYPES = ("image", "video", "message")


class JenniferBot(discord.AutoShardedClient):
    """Jennifer Discord Bot - Production ready version."""
    
    def __init__(
        self,
        config: JenniferConfig,
        config_path: str = "config/config.json",
        worker_mode: Optional[str] = None,
        **kwargs,
    ):
        """Create the bot.

        ``worker_mode`` ("image", "video" or "message") builds a standalone
        worker for ``worker.py``: ``setup_hook`` then only prepares the shared
        queues and history, and starts no health/metrics servers, background
        workers or slash-command sync. The caller logs in over HTTP with
        ``login()`` (no gateway session, so no events) and then calls
        ``run_standalone_worker()``.
        """
        if worker_mode is not None and worker_mode not in WORKER_TYPES:
            raise ValueError(f"Unknown worker_mode {worker_mode!r}; expected one of {WORKER_TYPES}")
        # Enable all intents
        intents = discord.Intents.all()
        kwargs.setdefault("allowed_mentions", discord.AllowedMentions.none())

        super().__init__(
            intents=intents,
            **kwargs
        )

        self.config = config
        self._config_path = config_path
        self.worker_mode = worker_mode
        self.sanitizer = get_sanitizer(config)
        content_safety.set_gateway(config.openclaw.gateway, config.openclaw.token)
        self.tree = app_commands.CommandTree(self)

        # Task queues
        self.task_manager = TaskManager(data_dir="data")
        self.image_queue: PersistentQueue = self.task_manager.get_queue("image")
        self.video_queue: PersistentQueue = self.task_manager.get_queue("video")
        self.message_queue: PersistentQueue = self.task_manager.get_queue("message")

        # Share queues with command handlers
        handlers.image_queue = self.image_queue
        handlers.video_queue = self.video_queue
        handlers.message_queue = self.message_queue

        # Background tasks
        self._cleanup_task = None
        self._config_watcher_task = None
        self._queue_workers = []
        self._background_tasks: set[asyncio.Task] = set()
        self._user_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._closing = False
    
    async def setup_hook(self):
        """Called when bot is starting up."""
        if self.worker_mode is not None:
            await self._setup_standalone_worker()
            return

        # Initialize databases
        await self.task_manager.initialize_all()
        await history_manager.initialize(bot_name=self.config.name)

        try:
            await redis_manager.connect()
        except Exception as e:
            logger.error(f"Redis unavailable, continuing without active-user tracking: {e}")

        # Start health and metrics servers
        health_monitor.bot = self
        await health_monitor.start()
        start_metrics_server(9090)
        
        # Start background tasks
        self._cleanup_task = self.loop.create_task(cleanup_empty_voice_channels(self))
        self._queue_workers.append(self.loop.create_task(self._image_worker()))
        self._queue_workers.append(self.loop.create_task(self._video_worker()))
        for _ in range(MESSAGE_WORKER_COUNT):
            self._queue_workers.append(self.loop.create_task(self._message_worker()))

        # Start live config watcher
        self._config_watcher_task = self.loop.create_task(
            watch_config(self._config_path, self._on_config_reload)
        )

        # Start periodic cleanup & metrics update
        if not self._periodic_updates.is_running():
            self._periodic_updates.start()

        # Register and sync slash commands
        register_slash_commands(self)
        try:
            await self.tree.sync()
            logger.info("Slash commands synced successfully.")
        except Exception as e:
            logger.error(f"Failed to sync slash commands: {e}")

        logger.info("Bot setup complete (Health: 8080, Metrics: 9090)")

    async def _setup_standalone_worker(self) -> None:
        """Prepare shared state for a standalone worker process.

        Runs from ``login()``. The health (8080) and metrics (9090) servers
        stay with the main bot process; the workers use host networking, so
        starting them here would collide on those ports.
        """
        await self.task_manager.initialize_all()
        await history_manager.initialize(bot_name=self.config.name)
        try:
            await redis_manager.connect()
        except Exception as e:
            logger.error(f"Redis unavailable, continuing without active-user tracking: {e}")
        logger.info(f"Standalone {self.worker_mode} worker ready")

    async def run_standalone_worker(self, worker_type: Optional[str] = None) -> None:
        """Process one task type until the client is closed.

        Requires an authenticated client: queued tasks resolve channels and
        upload results through the Discord HTTP API, which needs the token
        that ``login()`` installs.
        """
        worker_type = worker_type or self.worker_mode
        if worker_type not in WORKER_TYPES:
            raise ValueError(f"Unknown worker type {worker_type!r}; expected one of {WORKER_TYPES}")
        if self.user is None or self.is_closed():
            raise RuntimeError(
                "Log in to Discord (await bot.login(token)) before processing worker tasks"
            )

        worker = {
            "image": self._image_worker,
            "video": self._video_worker,
            "message": self._message_worker,
        }[worker_type]
        task = asyncio.create_task(worker())
        self._queue_workers.append(task)
        try:
            await task
        except asyncio.CancelledError:
            # close() cancelling the worker is a normal stop; our own
            # cancellation (e.g. Ctrl+C) must still propagate.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    def _on_config_reload(self, new_config: JenniferConfig) -> None:
        """Called by watch_config() whenever config.json changes."""
        old_log_level = self.config.log_level
        self.config = new_config
        self.sanitizer = get_sanitizer(new_config)
        content_safety.set_gateway(new_config.openclaw.gateway, new_config.openclaw.token)

        # Re-apply log level if it changed
        if new_config.log_level != old_log_level:
            setup_logging(
                log_level=new_config.log_level,
                log_dir="logs",
                use_json=True,
                app_name=new_config.name,
            )
            logger.info(f"Log level changed to {new_config.log_level}")

        logger.info(f"Config reloaded live - name={new_config.name}")

    def _mark_failed_in_background(self, queue: PersistentQueue, task: Task, error: str) -> None:
        """Run mark_failed (which may sleep for retry backoff) without stalling the worker."""
        bg_task = asyncio.create_task(queue.mark_failed(task, error))
        self._background_tasks.add(bg_task)
        bg_task.add_done_callback(self._background_tasks.discard)
    
    async def _image_worker(self):
        """Worker for processing image generation tasks."""
        logger.info("Image worker started")
        while not self.is_closed():
            try:
                task = await self.image_queue.get()
                with MetricsContext("image_gen"):
                    with tracer._otel_tracer.start_as_current_span("image_worker_task") as span:
                        span.set_attribute("task_id", task.id)
                        span.set_attribute("user_id", task.user_id)
                        
                        try:
                            await self._process_image_task(task)
                            await self.image_queue.mark_done(task)
                        except Exception as e:
                            logger.exception(f"Error in image task: {e}")
                            self._mark_failed_in_background(self.image_queue, task, str(e))
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Unexpected image worker error: {e}")
                await asyncio.sleep(1)

    async def _resolve_author(self, channel, user_id: int, user_name: Optional[str]):
        """Resolve the requesting user, falling back to a minimal stand-in."""
        guild = getattr(channel, "guild", None)
        if guild is not None:
            member = guild.get_member(user_id)
            if member is not None:
                return member
        user = self.get_user(user_id)
        if user is not None:
            return user
        return SimpleNamespace(id=user_id, display_name=user_name or str(user_id))

    async def _process_image_task(self, task: Task):
        """Process a single image generation task."""
        payload = task.payload
        channel = await self._resolve_channel(
            payload["channel_id"], user_id=payload.get("user_id")
        )
        if not channel:
            logger.error(f"Channel {payload['channel_id']} not found")
            return
        
        try:
            draw_msg = await channel.fetch_message(payload["message_id"])
        except discord.NotFound:
            return

        author = await self._resolve_author(
            channel, payload.get("user_id", task.user_id), payload.get("user_name")
        )
        request = SimpleNamespace(
            id=payload["message_id"],
            channel=channel,
            author=author,
            guild=getattr(channel, "guild", None),
            content=payload.get("message_content", ""),
        )

        async with channel.typing():
            from utils.image_gen import handle_image_generation
            # Pass None for histories to trigger HistoryManager fallback in interactions.py
            await handle_image_generation(self.config, request, None, self, draw_msg)

    async def _video_worker(self):
        """Worker for processing video generation tasks."""
        logger.info("Video worker started")
        while not self.is_closed():
            try:
                task = await self.video_queue.get()
                with MetricsContext("video_gen"):
                    try:
                        await self._process_video_task(task)
                        await self.video_queue.mark_done(task)
                    except Exception as e:
                        logger.exception(f"Error in video task: {e}")
                        self._mark_failed_in_background(self.video_queue, task, str(e))
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Unexpected video worker error: {e}")
                await asyncio.sleep(1)

    async def _process_video_task(self, task: Task):
        """Process a single video generation task.

        Generation is expensive, so failures are reported to the user instead of retried.
        """
        payload = task.payload
        channel = await self._resolve_channel(
            payload["channel_id"], user_id=payload.get("user_id")
        )
        if not channel:
            logger.error(f"Channel {payload['channel_id']} not found")
            return
        
        try:
            vid_msg = await channel.fetch_message(payload["message_id"])
        except discord.NotFound:
            return

        base_content = vid_msg.content.split("\n\n⏳")[0]
        await vid_msg.edit(content=f"{base_content}\n\n⏳ Generating video...")

        video_path = None
        try:
            from utils.video_gen import VideoGenerator
            generator = VideoGenerator(self.config.video)

            history = await history_manager.get_history(str(task.user_id))
            video_path = await generator.generate(
                prompt=payload["prompt"],
                output_dir="data/videos",
                user_id=task.user_id,
                image_path=payload.get("image_path"),
                history=history,
            )

            guild = getattr(channel, "guild", None)
            size_limit = getattr(guild, "filesize_limit", None) or DEFAULT_FILE_SIZE_LIMIT
            file_size = await asyncio.to_thread(os.path.getsize, video_path)
            if file_size > size_limit:
                await vid_msg.edit(
                    content=f"{base_content}\n\n❌ The video is too large to upload "
                    f"({file_size / (1024 * 1024):.1f} MB)."
                )
                return

            await channel.send("🎬 Done!", file=discord.File(video_path))
            await vid_msg.delete()
        except content_safety.ContentRefused as refusal:
            with contextlib.suppress(discord.HTTPException):
                await vid_msg.edit(content=str(refusal))
        except Exception as e:
            logger.exception(f"Video generation failed for task {task.id}: {e}")
            with contextlib.suppress(discord.HTTPException):
                await vid_msg.edit(
                    content=f"{base_content}\n\n❌ Video generation failed: {str(e)[:200]}"
                )
        finally:
            if video_path:
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(os.remove, video_path)

    async def _message_worker(self):
        """Worker for processing chat message tasks."""
        logger.info("Message worker started")
        while not self.is_closed():
            try:
                task = await self.message_queue.get()
                with MetricsContext("message_chat"):
                    try:
                        await self._process_message_task(task)
                        await self.message_queue.mark_done(task)
                    except Exception as e:
                        logger.exception(f"Error in message task: {e}")
                        self._mark_failed_in_background(self.message_queue, task, str(e))
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Unexpected message worker error: {e}")
                await asyncio.sleep(1)

    def _get_user_lock(self, user_id: int) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    async def _process_message_task(self, task: Task):
        """Process a single chat message task."""
        from utils.interactions import handle_message_processing
        payload = task.payload
        channel = await self._resolve_channel(
            payload["channel_id"], user_id=payload.get("user_id")
        )
        if not channel:
            logger.error(f"Channel {payload['channel_id']} not found")
            return
        
        try:
            message = await channel.fetch_message(payload["message_id"])
        except discord.NotFound:
            return

        # Keep each user's messages in order while different users run in parallel.
        async with self._get_user_lock(task.user_id):
            # Pass None for histories to trigger HistoryManager fallback
            await handle_message_processing(self.config, message, None, None)

    @tasks.loop(minutes=1)
    async def _periodic_updates(self):
        """Update metrics and cleanup data."""
        try:
            # Update Queue Metrics
            QUEUE_DEPTH.labels(queue_name="image").set(self.image_queue.qsize())
            QUEUE_DEPTH.labels(queue_name="video").set(self.video_queue.qsize())
            QUEUE_DEPTH.labels(queue_name="message").set(self.message_queue.qsize())
            
            # Active users are tracked in Redis; until we expose a count API,
            # keep this metric best-effort instead of raising NameError.
            ACTIVE_USERS.set(0)
            
            # Cleanup old tasks (keep 12 hours)
            for q in [self.image_queue, self.video_queue, self.message_queue]:
                await q.cleanup_old_tasks(max_age_hours=12)
        except Exception as e:
            logger.error(f"Periodic update error: {e}")

    # =======================================================================
    # Access Checks
    # =======================================================================

    def can_respond_in(self, channel, user_id: int) -> bool:
        """Check ignored users, the channel allowlist and the DM allowlist.

        Threads are allowed when their parent channel is allowed.
        """
        config = self.config
        if config.is_ignored_user(user_id):
            return False

        if channel is None:
            return False

        if isinstance(channel, discord.DMChannel):
            return (
                config.allow_dm_responses
                or user_id in config.allowed_dm_users
                or config.is_power_user(user_id)
            )

        if isinstance(channel, discord.Thread):
            return config.is_allowed_channel(channel.parent_id)

        return config.is_allowed_channel(channel.id)

    # =======================================================================
    # Discord Event Handlers
    # =======================================================================
    
    async def on_ready(self):
        logger.info(f"Logged in as {self.user} (ID: {self.user.id})")
    
    async def on_message(self, message: discord.Message):
        if message.author.bot: return
        
        MESSAGES_RECEIVED.inc()
        
        with tracer._otel_tracer.start_as_current_span("on_message") as span:
            span.set_attribute("user_id", message.author.id)
            span.set_attribute("channel_id", message.channel.id)
            await self._process_incoming_message(message)

    async def _process_incoming_message(self, message: discord.Message):
        if not self.can_respond_in(message.channel, message.author.id):
            return

        if contains_prohibited_minor_content(message.content):
            await message.channel.send(content_safety.REFUSAL_MESSAGE)
            return

        parsed_command = extract_prefixed_command(
            message.content.strip(), self.config.name, self.user.id
        )

        if not parsed_command and not await self._should_respond(message):
            return

        # Safety check only on messages we are going to act on
        is_safe, reason = self.sanitizer.check_safety(message.content)
        if not is_safe:
            logger.warning(f"Unsafe message from {message.author.id}: {reason}")
            if reason == "PROHIBITED_CONTENT":
                await message.channel.send(PROHIBITED_REFUSAL)
            return

        if parsed_command:
            label = get_command_label(parsed_command)
            try:
                # Histories are passed as {} to maintain legacy handler signature compatibility
                await handle_command(message, self.config, {}, self, "", parsed_command)
            except Exception:
                COMMANDS_EXECUTED.labels(command=label, status="error").inc()
                raise
            COMMANDS_EXECUTED.labels(command=label, status="success").inc()
            return

        await redis_manager.set_active_user(
            message.author.id, self.config.name, self.config.interaction_timeout
        )
        await self._queue_message(message)

    async def _should_respond(self, message: discord.Message) -> bool:
        """Decide whether a non-command message should get a conversational reply."""
        if isinstance(message.channel, discord.DMChannel):
            return True

        if await redis_manager.is_user_active(message.author.id, self.config.name):
            return True

        if self.config.respond_to_mentions and self.user in message.mentions:
            return True

        if self.config.name.lower() in message.content.lower():
            return True

        return not self.config.only_when_called

    async def _queue_message(self, message: discord.Message):
        task = Task(id=None, type="message", payload={
            "channel_id": message.channel.id, "message_id": message.id,
            "user_id": message.author.id, "user_name": message.author.display_name,
        }, user_id=message.author.id, created_at=time.time())
        await self.message_queue.put(task)

    async def _resolve_channel(
        self,
        channel_id: int,
        user_id: Optional[int] = None,
    ) -> Optional[discord.abc.Messageable]:
        """Resolve guild or DM channels for queued tasks.

        `get_channel()` only checks cache and commonly misses DM channels, so
        queued work needs API fallbacks.
        """
        channel = self.get_channel(channel_id)
        if channel is not None:
            return channel

        with contextlib.suppress(discord.NotFound, discord.Forbidden, discord.HTTPException):
            channel = await self.fetch_channel(channel_id)
            if channel is not None:
                return channel

        if user_id is None:
            return None

        user = self.get_user(user_id)
        if user is None:
            with contextlib.suppress(discord.NotFound, discord.Forbidden, discord.HTTPException):
                user = await self.fetch_user(user_id)

        if user is None:
            return None

        dm_channel = getattr(user, "dm_channel", None)
        if dm_channel is not None:
            return dm_channel

        with contextlib.suppress(discord.Forbidden, discord.HTTPException):
            return await user.create_dm()

        return None

    async def close(self):
        if self._closing:
            return
        self._closing = True
        logger.info("Shutting down...")

        background = [self._cleanup_task, self._config_watcher_task, *self._queue_workers]
        background = [t for t in background if t is not None]
        for t in background:
            t.cancel()
        if self._periodic_updates.is_running():
            self._periodic_updates.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)

        close_all_players()

        try:
            await self.task_manager.close_all()
        except Exception as e:
            logger.error(f"Error closing task queues: {e}")

        try:
            await redis_manager.close()
        except Exception as e:
            logger.error(f"Error closing Redis connection: {e}")

        try:
            from integrations.text_generation.openai_provider import close_all_clients
            await close_all_clients()
        except Exception as e:
            logger.error(f"Error closing OpenAI clients: {e}")

        try:
            await health_monitor.stop()
        except Exception as e:
            logger.error(f"Error stopping health monitor: {e}")

        if not hasattr(self, "_AutoShardedClient__queue"):
            # login() never started (e.g. a worker that failed before
            # authenticating). AutoShardedClient.close() assumes it did, so
            # only release the HTTP session here.
            await self.http.close()
            return

        await super().close()


async def start_bot(config: JenniferConfig, config_path: str = "config/config.json"):
    setup_logging(log_level=config.log_level, log_dir="logs", use_json=True, app_name=config.name)
    bot = JenniferBot(config, config_path=config_path)
    try:
        await bot.start(config.discord_token)
    except KeyboardInterrupt: pass
    finally: await bot.close()
