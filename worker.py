"""
Standalone worker entrypoint for Jennifer Bot.
Enables running image, video, or message workers as separate processes.

Each worker:
* claims tasks from the shared SQLite queues in ``data/`` (the bot process
  enqueues them; see ``core.persistent_queue``), and
* logs in to Discord over HTTP before processing anything, because every task
  resolves channels and posts results through the Discord API. It does not
  open a gateway connection, so it never receives or answers messages itself.
"""

import argparse
import asyncio
import logging

from bot.client import WORKER_TYPES, JenniferBot
from core.config import JenniferConfig, load_config
from core.logging_config import setup_logging

logger = logging.getLogger(__name__)


async def run_worker(
    worker_type: str,
    config: JenniferConfig,
    config_path: str,
    bot_cls=JenniferBot,
) -> None:
    """Authenticate with Discord, process ``worker_type`` tasks, then clean up."""
    token = (config.discord_token or "").strip()
    if not token:
        raise SystemExit(
            "discord_token is not set; standalone workers need it to reach Discord"
        )

    bot = bot_cls(config, config_path=config_path, worker_mode=worker_type)
    try:
        # HTTP-only login: installs the token and runs setup_hook (queues,
        # history, Redis). No gateway session is opened.
        await bot.login(token)
        logger.info(f"Logged in to Discord as {bot.user}; starting {worker_type} worker")
        await bot.run_standalone_worker(worker_type)
    finally:
        await bot.close()


async def main():
    parser = argparse.ArgumentParser(description="Jennifer Worker Process")
    parser.add_argument("--type", required=True, choices=list(WORKER_TYPES), help="Worker type")
    parser.add_argument("--config", default="config/config.json", help="Path to config file")
    args = parser.parse_args()

    # Load config and setup logging
    config = load_config(args.config)
    setup_logging(
        log_level=config.log_level,
        log_dir="logs",
        use_json=True,
        app_name=f"jennifer-worker-{args.type}"
    )

    logger.info(f"Starting {args.type} worker process...")
    await run_worker(args.type, config, args.config)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
