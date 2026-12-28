# Jennifer Discord Bot - Agent Documentation

> **For AI Coding Agents**: This document provides essential context for working with the Jennifer Discord bot codebase.

## Project Overview

**Jennifer** is a human-like Discord AI bot designed to provide engaging, personality-driven conversations. The bot uses Large Language Models (LLMs) to generate contextual responses, generates images and videos across multiple backends, and supports voice chat and music playback.

### Key Capabilities
- AI-powered conversational responses via OpenClaw Gateway and OpenAI-compatible APIs
- Intelligent model routing (`highspeed`, `intelligence`, `uncensored`) with fallback chains
- Persistent per-user conversation memory (SQLite) and active-conversation tracking (Redis)
- Multi-backend image generation: Automatic1111, ComfyUI, and InvokeAI
- Video generation: Z.AI API (cloud) and FramePack (local Gradio)
- Voice channel integration with speech recognition (Whisper) and Silero TTS
- Music playback from URLs/search queries (`yt-dlp` + FFmpeg)
- Non-interactive SSH remote access trigger (`!teamviewer`, power-user-only)

## Technology Stack

| Component | Technology |
|-----------|------------|
| Language | Python 3.12 |
| Discord Library | `discord.py` + `discord-ext-voice-recv` submodule |
| Configuration | JSON + Pydantic v2 / `pydantic-settings` (`JENNIFER_*` env overrides) |
| Task Queues | SQLite-backed persistent queues (`aiosqlite`) |
| Active Session State | Redis (`redis.asyncio`) |
| Logging & Tracing | `structlog` JSON logging with rotation + OpenTelemetry |
| Containerization | Docker + Docker Compose |
| AI Backends | OpenClaw Gateway, LocalAI, OpenAI-compatible APIs |
| Image Gen | Automatic1111, ComfyUI, InvokeAI |
| Video Gen | Z.AI API, FramePack |

## Project Structure

```
jennifer/
├── app.py                      # Entry point (config load, startup trace, bot launch)
├── entrypoint.sh               # Container startup script
├── requirements.txt            # Python dependencies
├── config.json.template        # Configuration template
├── Dockerfile                  # Main bot container
├── docker-compose-jennifer.yml # Multi-service orchestration
├── pytest.ini                  # Pytest configuration
│
├── bot/                        # Discord bot implementation
│   ├── client.py               # JenniferBot class, workers, event handlers, shutdown
│   └── commands/
│       ├── handlers.py         # Prefix command routing, permissions, implementations
│       ├── music.py            # Voice channel music player (yt-dlp/FFmpeg)
│       └── slash_commands.py   # Slash commands (/draw, /status)
│
├── core/                       # Core infrastructure
│   ├── cache.py                # SQLite response cache with periodic cleanup
│   ├── config.py               # Pydantic settings models + legacy migration
│   ├── health.py               # HTTP /health server (:8080, 200/503) + marker files
│   ├── history.py              # Per-user SQLite conversation history
│   ├── image_cache.py          # Disk LRU image cache (seeded generations)
│   ├── logging_config.py       # Structured logging setup
│   ├── metrics.py              # Prometheus/in-process metrics
│   ├── persistent_queue.py     # SQLite-backed task queues with crash recovery
│   ├── personalities.py        # YAML personality profiles
│   ├── redis_client.py         # Async Redis client for active-user tracking
│   ├── secrets.py              # Fernet vault for encrypted secrets
│   ├── service_health.py       # Half-open circuit breaker registry
│   └── tracing.py              # OpenTelemetry span manager (keyed by span_id)
│
├── integrations/               # External service adapters
│   ├── ai_interface.py         # Abstract text-generation interface
│   ├── text_generation/
│   │   └── openai_provider.py  # Shared AsyncOpenAI clients + circuit breaker
│   └── image_generation/
│       ├── adapter_factory.py  # Backend selection with read-only ConfigOverlay
│       ├── base_adapter.py     # Base adapter + async generate_image + helpers
│       ├── automatic1111_adapter.py
│       ├── comfyui_adapter.py
│       ├── invokeai_adapter.py
│       └── prompt_formatter.py
│
├── utils/                      # Utility modules
│   ├── device_registration.py  # OpenClaw device keypair & pairing
│   ├── image_gen.py            # Image generation pipeline & Discord upload
│   ├── interactions.py         # Message processing, history management
│   ├── model_router.py         # Tiered model routing & content classification
│   ├── openclaw.py             # OpenClaw Gateway WebSocket RPC client
│   ├── rate_limiter.py         # TokenBucket rate limiters with idle eviction
│   ├── content_safety.py       # Refusal of sexual content involving minors (always on)
│   ├── sanitization.py         # Word matching used by content_safety; prompt sanitizer
│   ├── ssl_config.py           # Strict private-IP/Tailscale TLS context helper
│   ├── stable_diff.py          # Standalone SD generation helper
│   ├── teamviewer.py           # Non-interactive async SSH TeamViewer trigger
│   ├── utility_functions.py    # LLM response generation & fallback chain
│   ├── video_gen.py            # Z.AI and FramePack video generation
│   ├── voice_recv_class.py     # Voice recognition & lazy-loaded Silero TTS
│   └── discord-ext-voice-recv/ # Custom discord.py voice extension (git submodule)
│
├── tests/                      # Automated pytest suite (unit + integration)
├── config/                     # Runtime configuration (mounted volume)
├── data/                       # Persistent data (SQLite queues, history, cache)
└── logs/                       # Rotated log files
```

## Configuration System

### Config File Location
- **Runtime**: `config/config.json`
- **Template**: `config.json.template`

### Key Configuration Sections

```python
# From core/config.py - Pydantic BaseSettings models
JenniferConfig:
├── name, personality, appearance, log_level
├── discord_token: str
├── allowed_channels: list[int]
├── ignored_users: list[int]
├── ignored_words: list[str]
├── power_users: list[int]
├── sd: SDConfig                 # backend, url, comfy_url, invoke_url, model, rate_limit_per_minute
├── openclaw: OpenClawConfig     # gateway, token, device_token, model, context_window
├── model_router: ModelRouterConfig # highspeed/intelligence/uncensored models & fallbacks
├── video: VideoConfig           # backend (zai/framepack), API keys, rate_limit_per_minute
└── voice: VoiceConfig           # TTS/STT settings
```

### Precedence & Legacy Migration
- Nested sections (including `model_router`) are read first; flat legacy keys (e.g. `SDURL`, `SDRateLimit`, `OpenClawmodel1`–`6`) fill any gaps via `JenniferConfig._migrate_legacy_to_dict()`.
- `JENNIFER_*` environment variables override `config.json` (nested fields use `__`, e.g. `JENNIFER_SD__URL`).
- Vault secrets (`core/secrets.py`) are merged prior to migration; load the vault key via `JENNIFER_VAULT_KEY` or `JENNIFER_VAULT_KEY_FILE`.

## Build and Run Commands

```bash
# First-time setup
docker compose -f docker-compose-jennifer.yml --profile setup run --rm init

# Build bot image
docker compose -f docker-compose-jennifer.yml build jennifer

# Run bot only (external backends)
docker compose -f docker-compose-jennifer.yml up -d jennifer

# Run full stack with NVIDIA GPU
docker compose -f docker-compose-jennifer.yml --profile all up -d

# View logs / stop
docker logs -f jennifer
docker compose -f docker-compose-jennifer.yml down
```

## Architecture Patterns

### Bot Client (`bot/client.py`)
`JenniferBot` extends `discord.AutoShardedClient` with `allowed_mentions=discord.AllowedMentions.none()`:
- **Setup Hook**: Connects Redis (`redis_manager.connect()`), initializes SQLite queues and history, starts the HTTP health server and background workers (4 message workers with per-user locks, image worker, video worker).
- **Message Pipeline**: Checks `can_respond_in()` (ignored users, channel/thread/DM allowlists) before running `PromptSanitizer.check_safety()`. Prohibited content involving minors (`contains_prohibited_minor_content`) is refused with a short generic message across chat, `!` commands, `!draw`, `/draw`, `!txt2vid`, OpenClaw, OpenAI fallback, and SD generation.
- **Graceful Shutdown**: Idempotent `close()` cancels workers, closes music players, closes Redis, closes shared OpenAI clients, and stops the health server.

### Persistent Queues (`core/persistent_queue.py`)
- The SQLite file is the source of truth, so the bot and the standalone workers (`worker.py`, `jennifer-worker-*` services) share `data/*_queue.db`. `get()` claims the oldest available task atomically (`BEGIN IMMEDIATE`), so each task goes to exactly one process; idle consumers wake on a local `put()` or poll the file (`poll_interval`).
- Claimed tasks carry a lease that the owning process renews. Only expired leases (owner crashed or stopped) are reset to `pending`, at `initialize()` and periodically in `get()`; a starting process does not take work another live process is running.
- `mark_done()` / `mark_failed()` only write while the caller still holds that exact, unexpired claim (per-claim `claim_token`); otherwise they return `False` and leave the row to its new owner. This protects the queue row, not exactly-once Discord or media side effects after a crash.
- Failed tasks are retried by setting `available_at` (capped exponential backoff), so backoff never blocks a worker.
- Don't run old and new workers against the same queue files during rollout: old code writes by task ID alone.

### Standalone Workers (`worker.py`)
- `JenniferBot(config, worker_mode="image"|"video"|"message")` plus `await bot.login(token)` authenticates over HTTP only (no gateway session, so no events), and `setup_hook` prepares just the queues, history and Redis. Health (8080) and metrics (9090) stay with the main bot, since the workers use host networking.
- `run_standalone_worker()` refuses to run before login; `run_worker()` always closes the client.

### Health Checks (`core/health.py`)
- HTTP `GET http://localhost:8080/health` returns **200** when Discord is ready and **503** (`"unhealthy"`) while disconnected.
- `docker-compose-jennifer.yml` configures a 60s `start_period` for startup.

## Testing

Run the automated test suite from `jennifer/`:

```bash
pytest
pytest tests/unit -v
pytest -m "not slow" -v
pytest --cov=core --cov=utils --cov=bot --cov-report=term-missing
```

See [tests/README.md](tests/README.md) for test layout, fixtures, and markers.

## Deployment & Security Notes

- **Never commit** `config/config.json`, `.env`, or `config/master.key`.
- `!teamviewer` is restricted to `config.power_users` only (in both guilds and DMs) and uses non-interactive `asyncio.create_subprocess_exec("ssh", ...)`.
- `utils/ssl_config.py` only relaxes TLS verification for verified private/loopback/Tailscale IPs (`ipaddress`) and exact `.ts.net` / `.tailscale.net` suffixes.
- Conversation content is logged at `DEBUG`; `INFO` logs only message counts and character lengths.

## Content Safety
Sexual content involving minors is refused on every route. This is always on: there is no
setting for it, and no prompt, persona or model choice may loosen it.

- Call `content_safety.must_refuse()` (or `ensure_allowed()`) before any new call to a chat,
  image or video model, and on chat replies before they are shown. Pass the conversation.
- The check needs `OpenClawGateway` and `OpenClawToken` (or `OPENCLAW_GATEWAY` and
  `OPENCLAW_TOKEN`). Without a clear answer it refuses anything sexual and every image or video.
- Tests use the neutral placeholders in `tests/fixtures/safety_mocks.py`. Never write sample
  content.

