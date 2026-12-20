# Jennifer

A human-like Discord AI bot built on Python 3.12 and `discord.py`, originally inspired by [IsaBot](https://github.com/Raw-Darkness/IsaBot/). Jennifer supports natural conversation without commands, persistent per-user memory, multi-backend image and video generation, voice chat with speech recognition and TTS, and music playback.

## Features

- **Conversational AI**: OpenAI-compatible APIs (LocalAI, OpenAI, OpenRouter, vLLM, etc.) and OpenClaw Gateway integration with per-user agents and intelligent model routing (`highspeed`, `intelligence`, `uncensored`).
- **Persistent Memory & Queues**: Per-user conversation history in SQLite, Redis-backed active-conversation tracking, and crash-resilient SQLite task queues (`aiosqlite`) that recover in-flight tasks on restart.
- **Image Generation**: `!draw` and `/draw` supporting **Automatic1111**, **ComfyUI**, and **InvokeAI** backends with per-user rate limiting and automatic Discord upload size handling.
- **Video Generation**: `!txt2vid` supporting **Z.AI** (cloud) and **FramePack** (local Gradio) backends.
- **Voice & Music**: Voice channel speech-to-text (Whisper), Silero TTS, and YouTube/URL music playback (`!join_vc`, `!leave_vc`, `!play`, `!skip`, `!stop`).
- **Safety & Permissions**: Channel/DM allowlists, ignored-user filtering, prompt sanitization, hard refusal of prohibited content involving minors, mention suppression (`AllowedMentions.none()`), and role/power-user gating on admin commands (`!teamviewer` is power-user-only).
- **Observability**: Structured JSON logging with rotation, OpenTelemetry tracing, and an HTTP health endpoint (`:8080/health`).

## Quick Start

1. Copy `config.json.template` to `config/config.json` and fill in your Discord token, LLM/OpenClaw settings, and image/video backend URLs.
2. Run the setup profile once to initialize data directories:
   ```bash
   docker compose -f docker-compose-jennifer.yml --profile setup run --rm init
   ```
3. Build and start the bot (choose the profile matching your stack):
   ```bash
   # Bot only (connecting to external backends)
   docker compose -f docker-compose-jennifer.yml up -d --build jennifer

   # Full stack with NVIDIA GPU
   docker compose -f docker-compose-jennifer.yml --profile all up -d --build
   ```

## Configuration

Configuration lives in `config/config.json` (validated by Pydantic in `core/config.py`). Both the nested schema and legacy flat keys are supported, and `JENNIFER_*` environment variables override values from `config.json` (use `__` for nested fields, e.g. `JENNIFER_SD__URL`).

Key sections:
- **Bot identity & access**: `Name`, `Personality`, `Appearance`, `DiscordToken`, `AllowedChannels`, `IgnoredUsers`, `IgnoredWords`, `PowerUsers`, `OnlyWhenCalled`.
- **LLM & OpenClaw**: `OpenAPIEndpoint`, `OpenAPIKey`, `OpenaiModel`, `OpenClawGateway`, `OpenClawToken`, `OpenClawModel`, `model_router` (`highspeed_model`, `intelligence_model`, `uncensored_model`, fallbacks).
- **Stable Diffusion (`sd`)**: `SDBackend` (`automatic1111`, `comfyui`, `invokeai`), `SDURL`, `SDComfyURL`, `SDInvokeURL`, `SDmodel`, `SDSteps`, `SDWidth`, `SDHeight`, `SDSampler`, `SDPositivePrompt`, `SDNegativePrompt`, `SDRateLimit`.
- **Video (`video`)**: `VideoBackend` (`zai`, `framepack`), `ZaiApiKey`, `ZaiModel`, `FramePackURL`, `VideoRateLimit`.
- **Remote access**: `TEAMVIEWER_SSH_HOST`, `TEAMVIEWER_SSH_USER`, `TEAMVIEWER_SSH_KEY_PATH` (env vars; power-user-only).

## Commands

| Command | Description | Access |
|---------|-------------|--------|
| `!draw <prompt>` / `/draw` | Generate an image (`--upscale` supported) | Allowed channels / DMs |
| `!txt2vid <prompt>` | Generate a video | Server admins / DMs |
| `!status` / `/status` | Check bot and backend health | Everyone |
| `!help` | List commands available to you | Everyone |
| `!join_vc` / `!leave_vc` | Join or leave your voice channel | Guild |
| `!play <url or query>` / `!skip` / `!stop` | Music playback controls | Guild |
| `!new session` / `!reset` | Clear your conversation history / start fresh | Everyone |
| `!check models` / `!load model <name>` | Inspect or switch SD checkpoint | Server admins / DMs |
| `!change model <name>` | Change your personal OpenClaw model | Server admins / DMs |
| `!recreate agent` | Rebuild your OpenClaw agent | Server admins / DMs |
| `!teamviewer` | Trigger remote TeamViewer script over SSH | Power users only |

## Testing

```bash
pytest
```

See [tests/README.md](tests/README.md) for markers, fixtures, and coverage commands, and [AGENTS.md](AGENTS.md) for architecture and contributor documentation.
