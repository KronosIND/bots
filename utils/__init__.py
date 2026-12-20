"""
utils package — public API surface.

Import from here instead of reaching into submodules directly. Exports are resolved lazily so
importing a single submodule (e.g. ``utils.sanitization``) does not pull in Discord, OpenAI and
the rest of the bot.
"""

from importlib import import_module

_EXPORTS = {
    # Rate limiting
    "TokenBucket": "utils.rate_limiter",
    "RateLimiterManager": "utils.rate_limiter",
    "create_rate_limiter": "utils.rate_limiter",
    # Model routing
    "route_message": "utils.model_router",
    "ModelTier": "utils.model_router",
    "RoutingDecision": "utils.model_router",
    # OpenClaw
    "OpenClawClient": "utils.openclaw",
    "generate_openclaw_response": "utils.openclaw",
    # LLM response helpers
    "generate_response": "utils.utility_functions",
    "try_generate_response": "utils.utility_functions",
}

__all__ = list(_EXPORTS)


def __getattr__(name):
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value
