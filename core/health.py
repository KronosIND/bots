"""
Advanced health check system for Jennifer Bot.
Provides detailed insights into the bot's sub-systems.
"""

import json
import logging
import math
import time
from pathlib import Path

from aiohttp import web

logger = logging.getLogger(__name__)


class HealthMonitor:
    """Monitors bot health and exposes it via an HTTP endpoint."""

    def __init__(self, bot=None, port: int = 8080):
        self.bot = bot
        self.port = port
        self.start_time = time.time()
        self._app = web.Application()
        self._app.router.add_get("/health", self.health_handler)
        self._app.router.add_get("/metrics", self.metrics_redirect)
        self._runner: web.AppRunner | None = None

    async def health_handler(self, request: web.Request) -> web.Response:
        """Return detailed health status as JSON.

        Responds with HTTP 503 while the Discord connection is not ready so
        container healthchecks can detect a dead gateway connection.
        """
        status = {
            "status": "healthy",
            "uptime_seconds": int(time.time() - self.start_time),
            "version": "2.0.0",
            "subsystems": {
                "discord": "unknown",
                "queues": {},
                "ai_backends": {},
            },
        }
        healthy = True

        if self.bot:
            ready = self.bot.is_ready() and not self.bot.is_closed()
            status["subsystems"]["discord"] = "connected" if ready else "disconnected"
            if not ready:
                healthy = False

            latency = self.bot.latency
            if isinstance(latency, (int, float)) and math.isfinite(latency):
                status["latency_ms"] = int(latency * 1000)
            else:
                status["latency_ms"] = None

            if hasattr(self.bot, "image_queue"):
                status["subsystems"]["queues"]["image"] = self.bot.image_queue.qsize()
            if hasattr(self.bot, "message_queue"):
                status["subsystems"]["queues"]["message"] = self.bot.message_queue.qsize()

        if not healthy:
            status["status"] = "unhealthy"

        self._write_health_files(status, healthy)
        return web.json_response(status, status=200 if healthy else 503)

    @staticmethod
    def _write_health_files(status: dict, healthy: bool) -> None:
        try:
            health_path = Path("logs/health.json")
            health_path.parent.mkdir(parents=True, exist_ok=True)
            with open(health_path, "w", encoding="utf-8") as f:
                json.dump(status, f)
        except Exception as e:
            logger.error(f"Failed to write health file: {e}")

        if not healthy:
            return
        for marker in (Path("/app/healthy"), Path("logs/healthy")):
            try:
                marker.touch()
            except OSError as e:
                logger.debug(f"Could not touch health marker {marker}: {e}")

    async def metrics_redirect(self, request: web.Request) -> web.Response:
        """Redirect to the Prometheus metrics port (if separate)."""
        return web.Response(text="Metrics are on port 9090", status=200)

    async def start(self):
        """Start the health check HTTP server."""
        if self._runner is not None:
            return
        runner = web.AppRunner(self._app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", self.port)
        await site.start()
        self._runner = runner
        logger.info(f"Health monitor server started on port {self.port}")

    async def stop(self):
        """Stop the health check HTTP server."""
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()


monitor = HealthMonitor()
