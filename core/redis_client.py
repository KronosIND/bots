"""
Redis client for distributed global state.
Handles active user tracking and rate limiting across multiple worker processes.
"""

import os
import logging
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

import redis.asyncio as redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)


def mask_redis_url(url: str) -> str:
    """Return the URL with any password replaced by ``***`` for safe logging.

    Args:
        url: Redis connection URL, e.g. ``redis://:secret@host:6379/0``.

    Returns:
        The URL with credentials masked.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid redis url>"
    if parts.password is None:
        return url
    user = parts.username or ""
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    netloc = f"{user}:***@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


class RedisManager:
    """Manages connections to Redis and provides high-level state operations."""

    def __init__(self, url: str = "redis://localhost:6379/0"):
        # Allow override via environment variable (useful in Docker Compose)
        self.url = os.getenv("REDIS_URL", url)
        self.client: Optional[redis.Redis] = None

    async def connect(self):
        """Establish connection to Redis with pooling and reliability settings."""
        if self.client:
            return
        client = redis.from_url(
            self.url,
            decode_responses=True,
            max_connections=20,
            socket_connect_timeout=5,
            socket_timeout=5,
            health_check_interval=30,
            retry_on_timeout=True
        )
        try:
            await client.ping()
        except (RedisError, OSError) as e:
            logger.error(f"Failed to connect to Redis at {mask_redis_url(self.url)}: {e}")
            await self._close_client(client)
            return
        self.client = client
        logger.info(f"Connected to Redis at {mask_redis_url(self.url)} (pool_size=20)")

    async def close(self):
        """Close the Redis connection."""
        client, self.client = self.client, None
        if client:
            await self._close_client(client)

    @staticmethod
    async def _close_client(client: redis.Redis) -> None:
        try:
            if hasattr(client, "aclose"):
                await client.aclose()
            else:
                await client.close()
        except Exception as e:
            logger.debug(f"Error closing Redis client: {e}")

    async def set_active_user(self, user_id: int, bot_name: str, timeout: int):
        """Mark a user as active in a conversation with a specific bot."""
        if not self.client:
            return
        key = f"active_user:{bot_name}:{user_id}"
        try:
            await self.client.setex(key, timeout, "active")
        except (RedisError, OSError) as e:
            logger.warning(f"Redis set_active_user failed: {e}")

    async def is_user_active(self, user_id: int, bot_name: str) -> bool:
        """Check if a user is currently active."""
        if not self.client:
            return False
        key = f"active_user:{bot_name}:{user_id}"
        try:
            return bool(await self.client.exists(key))
        except (RedisError, OSError) as e:
            logger.warning(f"Redis is_user_active failed: {e}")
            return False

    async def remove_active_user(self, user_id: int, bot_name: str):
        """Manually remove a user from the active state."""
        if not self.client:
            return
        key = f"active_user:{bot_name}:{user_id}"
        try:
            await self.client.delete(key)
        except (RedisError, OSError) as e:
            logger.warning(f"Redis remove_active_user failed: {e}")

# Global singleton
redis_manager = RedisManager()
