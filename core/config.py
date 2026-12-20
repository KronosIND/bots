"""
Pydantic-based configuration management for Jennifer.
Replaces the messy dict-based config with validated, typed settings.
"""

import asyncio
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.secrets import vault

logger = logging.getLogger(__name__)

# Load encrypted secrets into environment before Pydantic evaluates BaseSettings
# vault.load_secrets_to_env() -- REMOVED for security

class SDConfig(BaseModel):
    """Stable Diffusion configuration."""
    backend: str = "automatic1111"  # automatic1111, comfyui, invokeai
    url: str = ""
    comfy_url: str = ""
    invoke_url: str = ""
    model: str = "cyberrealistic_classic40"
    clip_skip: int = 0
    cfg_scale: float = 7.0
    height: int = 1024
    width: int = 512
    negative_prompt: str = "CyberRealistic_Negative-neg"
    positive_prompt_prefix: str = "((best quality)), ((masterpiece)), (detailed), RAW photo, 8k uhd"
    sampler: str = "DPM++ 2M"
    scheduler: str = "automatic"
    steps: int = 20
    openai_prompt: str = ""  # Additional instructions for image prompt generation
    rate_limit_per_minute: float = 3.0  # Per-user image generations per minute


class OpenClawConfig(BaseModel):
    """OpenClaw gateway configuration."""
    gateway: str = ""
    token: str = ""
    device_token: str = ""
    device_identity_path: str = ""
    model: str = "localai/Qwen3-14B-Nexa-Uncensored"
    agent: str = ""
    async_mode: bool = True
    bearer: str = "password"
    context_window: int = 10240
    embedding: str = "text-embedding-ada-002"
    embedding_dim: int = 1024
    embedding_endpoint: str = ""
    embedding_endpoint_type: str = "openai"
    model_endpoint: str = ""
    model_endpoint_type: str = "openai"
    personality: str = ""
    system_prompt: str = ""
    use_assistant_message: bool = False
    stream: bool = False
    timeout: int = 600
    primer: str = ""  # Initial greeting/message primer

    # Fields accessed via dict-style config["OpenClawPersona"]
    persona: str = ""  # Alias for personality (legacy compatibility)

    # Fallback chain (replaces numbered models)
    fallback_models: list[str] = Field(default_factory=list)

    # Legacy endpoint lists (for compatibility)
    embedding_endpoints: list[str] = Field(default_factory=list)
    model_endpoints: list[str] = Field(default_factory=list)


class VoiceConfig(BaseModel):
    """Voice/TTS configuration."""
    silero_speaker: str = "en_107"
    openai_tts_backend: str = "bark"
    openai_tts_voice_model: str = ""
    recognizer: str = "whisper"


class VideoConfig(BaseModel):
    """Video generation configuration.
    
    Supports two backends:
    - "zai": Z.AI API (cloud-based, models: CogVideoX-3, ViduQ1, Vidu2)
    - "framepack": Local FramePack instance (self-hosted)
    """
    # Backend selection
    backend: str = "zai"  # "zai" or "framepack"

    # Z.AI API settings
    zai_api_key: str = ""
    zai_api_endpoint: str = "https://api.z.ai/api/paas/v4"
    zai_model: str = "CogVideoX-3"  # CogVideoX-3, ViduQ1, Vidu2
    zai_resolution: str = "720p"  # 480p, 720p, 1080p (model dependent)
    zai_duration: int = 5  # seconds (model dependent)

    # FramePack local settings
    framepack_url: str = "http://localhost:7860"
    framepack_model: str = "FramePack (Original)"  # or "FramePack-F1"
    framepack_steps: int = 25
    framepack_width: int = 640
    framepack_height: int = 480
    framepack_video_length: float = 4.0  # seconds
    framepack_use_teacache: bool = True

    # Rate limiting (shared across backends)
    rate_limit_per_minute: int = 3
    max_prompt_length: int = 500


class ModelRouterConfig(BaseModel):
    """Model routing configuration for intelligent tier selection.
    
    Models are selected based on task complexity and content type.
    Each tier can have a primary model and optional fallback chain.
    """
    # High-speed tier: Fast, cheap models for simple queries
    highspeed_model: str = "zai/glm-4.7-flash"
    highspeed_fallbacks: list[str] = Field(default_factory=list)

    # Intelligence tier: Capable models for complex tasks
    intelligence_model: str = "moonshot/kimi-k2.5"
    intelligence_fallbacks: list[str] = Field(default_factory=lambda: [
        "zai/glm-4.7-flash",
    ])

    # Uncensored tier: Models for NSFW/sensitive content
    uncensored_model: str = "venice/venice-uncensored-role-play"
    uncensored_fallbacks: list[str] = Field(default_factory=lambda: [
        "venice/olafangensan-glm-4.7-flash-heretic",
        "localai/Qwen3-14B-Nexa-Uncensored",
    ])


_NESTED_SECTIONS = ("sd", "openclaw", "voice", "video", "model_router")

# Legacy flat config key -> attribute path. Shared by migration and dict-style access.
_LEGACY_KEY_MAP: dict[str, str] = {
    # Bot identity
    "Name": "name",
    "Personality": "personality",
    "Appearance": "appearance",
    # Logging
    "LogLevel": "log_level",
    "LogLevel1": "log_level_debug",
    # Behavior
    "TypingDelay": "typing_delay",
    "History_Length": "history_length",
    "OnlyWhenCalled": "only_when_called",
    "RespondToMentions": "respond_to_mentions",
    "InteractionTimeout": "interaction_timeout",
    "AllowDMResponses": "allow_dm_responses",
    # Discord
    "DiscordToken": "discord_token",
    "AllowedChannels": "allowed_channels",
    "Power_Users": "power_users",
    "AllowedDMUsers": "allowed_dm_users",
    "bot_user": "bot_users",
    "IgnoredUsers": "ignored_users",
    "IgnoredWords": "ignored_words",
    # SD Config
    "SDBackend": "sd.backend",
    "SDURL": "sd.url",
    "SDComfyURL": "sd.comfy_url",
    "SDInvokeURL": "sd.invoke_url",
    "SDmodel": "sd.model",
    "SDClipSkip": "sd.clip_skip",
    "SDConfig": "sd.cfg_scale",
    "SDHeight": "sd.height",
    "SDWidth": "sd.width",
    "SDNegativePrompt": "sd.negative_prompt",
    "SDPositivePrompt": "sd.positive_prompt_prefix",
    "SDSampler": "sd.sampler",
    "SDScheduler": "sd.scheduler",
    "SDSteps": "sd.steps",
    "SDOpenAI": "sd.openai_prompt",
    "SDRateLimit": "sd.rate_limit_per_minute",
    # OpenClaw Config
    "OpenClawGateway": "openclaw.gateway",
    "OpenClawToken": "openclaw.token",
    "OpenClawDeviceToken": "openclaw.device_token",
    "OpenClawDeviceIdentityPath": "openclaw.device_identity_path",
    "OpenClawmodel": "openclaw.model",
    "OpenClawAgent": "openclaw.agent",
    "OpenClawAsync": "openclaw.async_mode",
    "OpenClawBearer": "openclaw.bearer",
    "OpenClawContextWindow": "openclaw.context_window",
    "OpenClawEmbedding": "openclaw.embedding",
    "OpenClawEmbeddingDim": "openclaw.embedding_dim",
    "OpenClawEmbeddingEndpoint": "openclaw.embedding_endpoint",
    "OpenClawEmbeddingEndpointType": "openclaw.embedding_endpoint_type",
    "OpenClawModelEndpoint": "openclaw.model_endpoint",
    "OpenClawModelEndpointType": "openclaw.model_endpoint_type",
    "OpenClawPersonality": "openclaw.personality",
    "OpenClawSystemPrompt": "openclaw.system_prompt",
    "OpenClawUseAssistantMessage": "openclaw.use_assistant_message",
    "OpenClawPrimer": "openclaw.primer",
    "OpenClawPersona": "openclaw.persona",
    "OpenClawStream": "openclaw.stream",
    "OpenClawtimeout": "openclaw.timeout",
    # Voice Config
    "SileroSpeaker": "voice.silero_speaker",
    "OpenaiTTSBackend": "voice.openai_tts_backend",
    "OpenaiTTSVoiceModel": "voice.openai_tts_voice_model",
    "recognizer": "voice.recognizer",
    # Legacy OpenAI
    "OpenAPIEndpoint": "openapi_endpoint",
    "OpenAPIKey": "openapi_key",
    "OpenaiModel": "openai_model",
    "SecondaryOpenAPIEndpoint": "secondary_openapi_endpoint",
    "SecondaryOpenAPIKey": "secondary_openapi_key",
    "SecondaryOpenaiModel": "secondary_openai_model",
    # Video Config
    "VideoBackend": "video.backend",
    "ZaiAPIKey": "video.zai_api_key",
    "ZaiAPIEndpoint": "video.zai_api_endpoint",
    "ZaiVideoModel": "video.zai_model",
    "ZaiVideoResolution": "video.zai_resolution",
    "ZaiVideoDuration": "video.zai_duration",
    "FramePackURL": "video.framepack_url",
    "FramePackModel": "video.framepack_model",
    "FramePackSteps": "video.framepack_steps",
    "FramePackWidth": "video.framepack_width",
    "FramePackHeight": "video.framepack_height",
    "FramePackVideoLength": "video.framepack_video_length",
    "FramePackUseTeaCache": "video.framepack_use_teacache",
    "VideoRateLimit": "video.rate_limit_per_minute",
    "VideoMaxPromptLength": "video.max_prompt_length",
    # Model router (flat legacy fallbacks for the nested "model_router" block)
    "ModelRouterHighspeed": "model_router.highspeed_model",
    "ModelRouterHighspeedFallbacks": "model_router.highspeed_fallbacks",
    "ModelRouterIntelligence": "model_router.intelligence_model",
    "ModelRouterIntelligenceFallbacks": "model_router.intelligence_fallbacks",
    "ModelRouterUncensored": "model_router.uncensored_model",
    "ModelRouterUncensoredFallbacks": "model_router.uncensored_fallbacks",
}


def _setdefault_path(target: dict, attr_path: str, value) -> None:
    """Set a dotted path in a nested dict only if it is not already set."""
    parts = attr_path.split(".")
    for part in parts[:-1]:
        child = target.get(part)
        if not isinstance(child, dict):
            child = {}
            target[part] = child
        target = child
    target.setdefault(parts[-1], value)


def _set_path(target: dict, parts: list[str], value) -> None:
    """Set a path in a nested dict, overwriting any existing value."""
    for part in parts[:-1]:
        child = target.get(part)
        if not isinstance(child, dict):
            child = {}
            target[part] = child
        target = child
    target[parts[-1]] = value


class JenniferConfig(BaseSettings):
    """Main Jennifer bot configuration."""
    model_config = SettingsConfigDict(
        env_prefix="JENNIFER_",
        env_nested_delimiter="__",
        extra="ignore",
        env_ignore_empty=True,
    )

    # Bot identity
    name: str = "Jennifer"
    personality: str = ""
    appearance: str = ""

    # Logging
    log_level: str = "INFO"
    log_level_debug: str = "DEBUG"

    # Behavior
    typing_delay: int = 1
    history_length: int = 12000
    only_when_called: bool = True
    respond_to_mentions: bool = True
    interaction_timeout: int = 60
    allow_dm_responses: bool = True

    # Discord settings
    discord_token: str = ""
    allowed_channels: list[int] = Field(default_factory=list)
    power_users: list[int] = Field(default_factory=list)
    allowed_dm_users: list[int] = Field(default_factory=list)
    bot_users: list[int] = Field(default_factory=list)
    ignored_users: list[int] = Field(default_factory=list)
    ignored_words: list[str] = Field(default_factory=list)

    # Nested configs
    sd: SDConfig = Field(default_factory=SDConfig)
    openclaw: OpenClawConfig = Field(default_factory=OpenClawConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    video: VideoConfig = Field(default_factory=VideoConfig)
    model_router: ModelRouterConfig = Field(default_factory=ModelRouterConfig)

    # Legacy compatibility
    openapi_endpoint: str = "disabled"
    openapi_key: str = "password"
    openai_model: str = "dolphin-2.9-llama3-8b:Q6_K"
    secondary_openapi_endpoint: str = "disabled"
    secondary_openapi_key: str = "None"
    secondary_openai_model: str = "dolphin-llama3:8b"

    @classmethod
    def load(cls, path: str = "config/config.json") -> "JenniferConfig":
        """Load configuration from JSON file with migration support and ENV override.

        Precedence (highest first): ``JENNIFER_*`` environment variables,
        vault secrets, values from the JSON file, model defaults.
        """
        config_path = Path(path)
        raw = {}

        if config_path.exists():
            with open(config_path, encoding='utf-8') as f:
                raw = json.load(f)

        cls._merge_vault_secrets(raw, vault.get_all_decrypted())

        migrated_dict = cls._migrate_legacy_to_dict(raw)
        return cls(**migrated_dict)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        """Give environment variables priority over values passed to the constructor."""
        return env_settings, init_settings, dotenv_settings, file_secret_settings

    @classmethod
    def _merge_vault_secrets(cls, raw: dict, vault_secrets: dict[str, str]) -> None:
        """Merge decrypted vault secrets into the raw config dict in place.

        ``JENNIFER_``-prefixed names use the env-var convention (``__`` for
        nesting, e.g. ``JENNIFER_OPENCLAW__TOKEN``). Other names are treated
        as legacy flat keys (e.g. ``DiscordToken``) or top-level field names.
        """
        if not vault_secrets:
            return

        prefix = "JENNIFER_"
        for key, value in vault_secrets.items():
            if key.startswith(prefix):
                parts = [p.lower() for p in key[len(prefix):].split("__") if p]
                if not parts:
                    continue
                if parts[0] in cls.model_fields:
                    _set_path(raw, parts, value)
                    continue
            elif key in _LEGACY_KEY_MAP or key in cls.model_fields:
                raw[key] = value
                continue
            logger.warning(f"Vault secret '{key}' does not match any config field; ignored")

    @classmethod
    def _migrate_legacy(cls, raw: dict) -> "JenniferConfig":
        """Legacy method for backward compatibility in tests."""
        return cls(**cls._migrate_legacy_to_dict(raw))

    @classmethod
    def _migrate_legacy_to_dict(cls, raw: dict) -> dict:
        """Migrate legacy flat config to new structure dict."""
        # Build fallback models list from numbered entries
        fallback_models = []
        for i in range(1, 10):
            key = f"OpenClawmodel{i}"
            if key in raw and raw[key]:
                fallback_models.append(raw[key])

        # Build endpoint lists
        model_endpoints = []
        for i in range(1, 10):
            key = f"OpenClawModelEndpoint{i}"
            if key in raw and raw[key]:
                model_endpoints.append(raw[key])

        embedding_endpoints = []
        for i in range(1, 10):
            key = f"OpenClawEmbeddingEndpoint{i}"
            if key in raw and raw[key]:
                embedding_endpoints.append(raw[key])

        result: dict = {}

        # New-format nested blocks and top-level field names take precedence
        for section in _NESTED_SECTIONS:
            block = raw.get(section)
            if isinstance(block, dict):
                result[section] = {
                    k: v for k, v in block.items()
                    if not k.startswith("_") and v is not None
                }
        for field_name in cls.model_fields:
            if field_name not in _NESTED_SECTIONS and raw.get(field_name) is not None:
                result[field_name] = raw[field_name]

        # Legacy flat keys fill anything not already set; absent keys use model defaults
        for legacy_key, attr_path in _LEGACY_KEY_MAP.items():
            if raw.get(legacy_key) is not None:
                _setdefault_path(result, attr_path, raw[legacy_key])

        if raw.get("OpenClawPersona") is not None:
            _setdefault_path(result, "openclaw.personality", raw["OpenClawPersona"])
        if fallback_models:
            _setdefault_path(result, "openclaw.fallback_models", fallback_models)
        if embedding_endpoints:
            _setdefault_path(result, "openclaw.embedding_endpoints", embedding_endpoints)
        if model_endpoints:
            _setdefault_path(result, "openclaw.model_endpoints", model_endpoints)

        return result

    def get_history_file_name(self) -> str:
        """Generate history filename based on bot name."""
        return f"{self.name}_message_histories.json"

    def is_power_user(self, user_id: int) -> bool:
        """Check if user is a power user."""
        return user_id in self.power_users

    def is_allowed_channel(self, channel_id: int) -> bool:
        """Check if channel is allowed."""
        return channel_id in self.allowed_channels

    def is_ignored_user(self, user_id: int) -> bool:
        """Check if user should be ignored."""
        return user_id in self.ignored_users

    # =========================================================================
    # Backward Compatibility - Dict-style access for legacy code
    # =========================================================================

    def __getitem__(self, key: str):
        """Allow dict-style access: config['key']"""
        if key in _LEGACY_KEY_MAP:
            attr_path = _LEGACY_KEY_MAP[key]
            # Handle nested attributes like "sd.url"
            value = self
            for part in attr_path.split("."):
                value = getattr(value, part)
            return value

        # Try direct attribute access
        if hasattr(self, key):
            return getattr(self, key)

        # Check extra config for dynamically set keys
        if hasattr(self, '_extra_config') and key in self._extra_config:
            return self._extra_config[key]

        raise KeyError(f"Config key not found: {key}")

    def get(self, key: str, default=None):
        """Allow dict-style .get() method: config.get('key', default)"""
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: str) -> bool:
        """Allow 'in' operator: 'key' in config"""
        # Check _extra_config first
        if hasattr(self, '_extra_config') and key in self._extra_config:
            return True
        try:
            self[key]
            return True
        except KeyError:
            return False

    def __setitem__(self, key: str, value):
        """Allow dict-style assignment: config['key'] = value"""
        if key in _LEGACY_KEY_MAP:
            attr_path = _LEGACY_KEY_MAP[key]
            # Handle nested attributes
            parts = attr_path.split(".")
            target = self
            for part in parts[:-1]:
                target = getattr(target, part)
            setattr(target, parts[-1], value)
        elif hasattr(self, key):
            setattr(self, key, value)
        else:
            # Store in a special dict for dynamic keys (like _routing)
            if not hasattr(self, '_extra_config'):
                object.__setattr__(self, '_extra_config', {})
            self._extra_config[key] = value

    def get_extra(self, key: str, default=None):
        """Get value from extra config storage."""
        if hasattr(self, '_extra_config'):
            return self._extra_config.get(key, default)
        return default


# Global config instance
_config: JenniferConfig | None = None


def load_config(path: str = "config/config.json") -> JenniferConfig:
    """Load and cache configuration."""
    global _config
    if _config is None:
        _config = JenniferConfig.load(path)
    return _config


def _carry_extra_config(old: JenniferConfig | None, new: JenniferConfig) -> None:
    """Copy runtime-only dynamic keys (e.g. ``_routing``) onto a reloaded config."""
    old_extra = getattr(old, "_extra_config", None) if old is not None else None
    if old_extra and not hasattr(new, "_extra_config"):
        object.__setattr__(new, "_extra_config", dict(old_extra))


def reload_config(path: str = "config/config.json") -> JenniferConfig:
    """Force reload configuration."""
    global _config
    new_config = JenniferConfig.load(path)
    _carry_extra_config(_config, new_config)
    _config = new_config
    return _config


async def watch_config(
    path: str,
    callback: Callable[["JenniferConfig"], None],
    poll_interval: float = 5.0,
) -> None:
    """Watch a config file for changes and invoke callback on reload.

    Polls the file's mtime every *poll_interval* seconds.  On a detected
    change it attempts to reload and calls *callback(new_config)*.  Errors
    in the JSON / validation are logged but do not crash the watcher — the
    previous config stays active until a valid file is saved.

    Note: Discord token and queue-backend settings cannot be hot-applied
    (they require a full reconnect).  The callback in bot/client.py skips
    those fields intentionally.

    Args:
        path: Absolute or relative path to config.json.
        callback: Async-compatible callable that receives the new config.
        poll_interval: Seconds between mtime checks (default 5).
    """
    config_path = Path(path)
    warning_cooldown_seconds = 60.0
    last_warning_at = 0.0
    in_error_state = False

    def log_transient_warning(exc: Exception) -> None:
        nonlocal last_warning_at, in_error_state
        now = time.monotonic()
        in_error_state = True
        if now - last_warning_at >= warning_cooldown_seconds:
            logger.warning(f"Config watcher transient filesystem error for {path}: {exc}")
            last_warning_at = now

    try:
        last_mtime = config_path.stat().st_mtime
    except FileNotFoundError:
        logger.error(f"watch_config: file not found: {path}")
        return
    except OSError as exc:
        log_transient_warning(exc)
        last_mtime = None

    logger.info(f"Config watcher started for {path} (poll every {poll_interval}s)")

    while True:
        await asyncio.sleep(poll_interval)
        try:
            current_mtime = config_path.stat().st_mtime
        except asyncio.CancelledError:
            logger.info("Config watcher cancelled")
            break
        except FileNotFoundError as exc:
            log_transient_warning(exc)
            continue
        except OSError as exc:
            log_transient_warning(exc)
            continue

        try:
            if in_error_state:
                logger.info(f"Config watcher access restored for {path}")
                in_error_state = False

            if last_mtime is None:
                last_mtime = current_mtime
                continue

            if current_mtime == last_mtime:
                continue
            last_mtime = current_mtime
            logger.info(f"Config file changed — reloading {path}")
            try:
                new_config = await asyncio.to_thread(JenniferConfig.load, path)
            except Exception as parse_err:
                logger.error(
                    f"Config reload failed (keeping previous config): {parse_err}"
                )
                continue

            # Update the global singleton so load_config() callers also see the change
            global _config
            _carry_extra_config(_config, new_config)
            _config = new_config

            try:
                result = callback(new_config)
                if asyncio.iscoroutine(result):
                    await result
            except Exception as cb_err:
                logger.error(f"Config reload callback raised an error: {cb_err}")
        except asyncio.CancelledError:
            logger.info("Config watcher cancelled")
            break
        except Exception as e:
            logger.warning(f"Config watcher encountered an error: {e}")
