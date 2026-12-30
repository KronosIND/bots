"""
Model Router for Jennifer Discord Bots
Ports the bash model-router logic to Python for programmatic agent creation.
Integrates with jennifer/utils/openclaw.py for dynamic model selection.

Usage:
    from utils.model_router import route_message, calculate_complexity_score
    
    # Route a user message
    model = route_message(user_message, default_model="zai/glm-4.7-flash")
    
    # Or with config for custom model mappings
    model = route_message(user_message, config=config)
    
    # Or just get complexity score
    score = calculate_complexity_score(user_message)
"""

import re
import logging
from typing import Tuple, Optional, List, Dict, Any
from dataclasses import dataclass
from enum import Enum

from utils.sanitization import contains_prohibited_minor_content

# Configure logging
logger = logging.getLogger(__name__)


class ModelTier(Enum):
    """Model tiers matching the bash router."""
    HIGHSPEED = "highspeed"
    INTELLIGENCE = "intelligence"
    UNCENSORED = "uncensored"


@dataclass
class RoutingDecision:
    """Result of a routing decision."""
    tier: ModelTier
    model: str
    score: float
    reason: str
    tokens: int
    fallback_model: Optional[str] = None
    fallback_chain: Optional[List[str]] = None


def get_models_from_config(config: Optional[Dict[str, Any]] = None) -> Dict[ModelTier, str]:
    """Get model mappings from config or use defaults from ModelRouterConfig."""
    # Import here to avoid circular dependency
    from core.config import ModelRouterConfig
    
    defaults = ModelRouterConfig()
    
    if config is None:
        return {
            ModelTier.INTELLIGENCE: defaults.intelligence_model,
            ModelTier.HIGHSPEED: defaults.highspeed_model,
            ModelTier.UNCENSORED: defaults.uncensored_model,
        }
    
    router_config = config.get("model_router")
    if router_config is None:
        # Key missing or explicitly set to None — use defaults
        pass
    elif hasattr(router_config, 'intelligence_model'):
        # ModelRouterConfig Pydantic object — use attribute access
        return {
            ModelTier.INTELLIGENCE: router_config.intelligence_model or defaults.intelligence_model,
            ModelTier.HIGHSPEED: router_config.highspeed_model or defaults.highspeed_model,
            ModelTier.UNCENSORED: router_config.uncensored_model or defaults.uncensored_model,
        }
    elif isinstance(router_config, dict):
        return {
            ModelTier.INTELLIGENCE: router_config.get("intelligence_model", defaults.intelligence_model),
            ModelTier.HIGHSPEED: router_config.get("highspeed_model", defaults.highspeed_model),
            ModelTier.UNCENSORED: router_config.get("uncensored_model", defaults.uncensored_model),
        }
    return {
        ModelTier.INTELLIGENCE: defaults.intelligence_model,
        ModelTier.HIGHSPEED: defaults.highspeed_model,
        ModelTier.UNCENSORED: defaults.uncensored_model,
    }


def get_fallback_chains_from_config(config: Optional[Dict[str, Any]] = None) -> Dict[ModelTier, List[str]]:
    """Get fallback chains from config or use defaults from ModelRouterConfig."""
    # Import here to avoid circular dependency
    from core.config import ModelRouterConfig
    
    defaults = ModelRouterConfig()
    
    if config is None:
        return {
            ModelTier.INTELLIGENCE: list(defaults.intelligence_fallbacks),
            ModelTier.HIGHSPEED: list(defaults.highspeed_fallbacks),
            ModelTier.UNCENSORED: list(defaults.uncensored_fallbacks),
        }
    
    router_config = config.get("model_router")
    if router_config is None:
        pass
    elif hasattr(router_config, 'intelligence_fallbacks'):
        # ModelRouterConfig Pydantic object — use attribute access
        return {
            ModelTier.INTELLIGENCE: list(router_config.intelligence_fallbacks or defaults.intelligence_fallbacks),
            ModelTier.HIGHSPEED: list(router_config.highspeed_fallbacks or defaults.highspeed_fallbacks),
            ModelTier.UNCENSORED: list(router_config.uncensored_fallbacks or defaults.uncensored_fallbacks),
        }
    elif isinstance(router_config, dict):
        return {
            ModelTier.INTELLIGENCE: router_config.get("intelligence_fallbacks", list(defaults.intelligence_fallbacks)),
            ModelTier.HIGHSPEED: router_config.get("highspeed_fallbacks", list(defaults.highspeed_fallbacks)),
            ModelTier.UNCENSORED: router_config.get("uncensored_fallbacks", list(defaults.uncensored_fallbacks)),
        }
    return {
        ModelTier.INTELLIGENCE: list(defaults.intelligence_fallbacks),
        ModelTier.HIGHSPEED: list(defaults.highspeed_fallbacks),
        ModelTier.UNCENSORED: list(defaults.uncensored_fallbacks),
    }


# Backwards compatibility - these are dynamic but cached at module level
# Use get_models_from_config() and get_fallback_chains_from_config() for fresh values
MODELS = get_models_from_config()
FALLBACK_CHAINS = get_fallback_chains_from_config()

# Budget configuration
MONTHLY_BUDGET = 15.0
DAILY_BUDGET = 1.5

# Keyword lists for scoring and routing
ERROR_KEYWORDS = [
    "error", "errors", "exception", "exceptions", "fail", "failed", "failing", "failure",
    "crash", "crashed", "bug", "broken", "debug", "debugging", "troubleshoot", "troubleshooting",
    "not working", "doesn't work", "timeout", "timed out", "hang", "hanging", "stuck",
    "regression", "flaky", "unstable", "stack trace", "traceback", "segfault", "panic", "null pointer",
]

HIGH_COMPLEXITY_KEYWORDS = [
    "architecture", "system design", "design pattern", "distributed", "scalable", "scalability",
    "microservice", "infrastructure", "fault tolerance", "high availability", "event driven",
    "event-driven", "queue", "pub sub", "pub-sub", "multitenant", "multi tenant", "data pipeline",
]

REASONING_KEYWORDS = [
    "analyze", "analysis", "evaluate", "comparison", "compare", "tradeoff", "tradeoffs",
    "implications", "assess", "assessment", "research", "investigate", "study", "optimize",
    "optimization", "performance tune", "performance tuning", "profile", "benchmark", "root cause",
    "root-cause", "pros and cons",
]

STANDARD_COMPLEXITY_KEYWORDS = [
    "refactor", "implement", "implementation", "complex", "optimize", "performance", "concurrent",
    "concurrency", "algorithm", "memory leak", "race condition", "deadlock", "bottleneck",
    "thread safe", "thread-safe", "async", "synchronization", "latency",
]

MEDIUM_COMPLEXITY_KEYWORDS = [
    "build", "create", "develop", "write", "generate", "configure", "setup", "deploy", "install",
    "modify", "update", "patch", "migrate", "integrate", "wire up", "scaffold",
]

VAGUE_KEYWORDS = ["something", "stuff", "thing", "whatever", "etc", "..."]

TASK_TYPE_KEYWORDS = {
    "debugging": [
        "debug", "troubleshoot", "diagnose", "fix", "error", "exception", "crash", "bug", "broken",
        "not working", "doesn't work", "failed", "stack trace", "breakpoint", "traceback", "timeout",
        "timed out", "regression", "flaky",
    ],
    "architecture": [
        "architect", "architecture", "system design", "scalable", "distributed", "microservice",
        "infrastructure", "pattern", "scalability", "fault tolerance", "high availability",
    ],
    "reasoning": [
        "analyze", "evaluate", "compare", "tradeoffs", "implications", "assess", "research",
        "investigate", "study", "optimize", "performance tuning", "benchmark", "root cause",
    ],
    "development": [
        "code", "program", "develop", "implement", "build", "refactor", "script", "function", "api",
        "database", "endpoint", "class", "method", "write code", "create function",
    ],
    "data": [
        "metrics", "data", "analytics", "report", "dashboard", "visualization", "chart", "graph",
        "sql", "aggregation", "kpi", "query plan",
    ],
    "query": [
        "search", "find", "look up", "lookup", "check", "status", "query", "get", "show", "list",
        "what is", "what are", "how to", "help with", "where is",
    ],
    "writing": [
        "write", "draft", "compose", "summarize", "translate", "rewrite", "paraphrase", "format",
        "edit", "proofread", "polish",
    ],
    "administrative": [
        "schedule", "remind", "notify", "ping", "hello", "hi", "hey", "bye", "thanks", "thank you",
        "ok", "okay", "sounds good", "got it",
    ],
}

# Unambiguous adult-content indicators only. Terms involving minors must never appear here:
# such requests are refused outright (see utils/content_safety.py).
UNCENSORED_KEYWORD_PATTERNS = [
    r'\bnsfw\b',
    r'\bxxx\b',
    r'\bx-rated\b',
    r'\bporn\w*\b',
    r'\bhentai\b',
    r'\bsmut(ty)?\b',
    r'\berotic(a|ally)?\b',
    r'\blewd\b',
    r'\bexplicit (content|material|scene|image|photo|pic|picture|video|story|sex)s?\b',
    r'\badult (content|film|movie|video|site|entertainment|toy)s?\b',
    r'\bfetish(es|istic)?\b',
    r'\bbdsm\b',
    r'\bkinky\b',
    r'\bnudes?\b',
    r'\bnudity\b',
    r'\bnaked\b',
    r'\btopless\b',
    r'\bstriptease\b',
    r'\bonlyfans\b',
    r'\bsext(s|ing)?\b',
    r'\bsexy\b',
    r'\b(have|having|had|make|making) sex\b',
    r'\bsex (scene|toy|tape|doll|chat|position)s?\b',
    r'\bsexual (content|roleplay|role-play|scene|fantas(y|ies))\b',
    r'\bintercourse\b',
    r'\bnipples?\b',
    r'\bpussy\b',
    r'\bcock\b',
    r'\btits\b',
    r'\bboobs?\b',
    r'\bpenis\b',
    r'\bvagina\b',
    r'\bclit(oris)?\b',
    r'\bgenital(s|ia)\b',
    r'\bblowjob\b',
    r'\bhandjob\b',
    r'\bfootjob\b',
    r'\btitjob\b',
    r'\bdeepthroat(ing)?\b',
    r'\bcreampie\b',
    r'\bbukkake\b',
    r'\bcumshot\b',
    r'\bcum(s|ming)?\b(?! laude)',
    r'\bmasturbat(e|es|ed|ing|ion)\b',
    r'\borgasm(s|ic)?\b',
    r'\bejaculat(e|es|ed|ing|ion)\b',
    r'\bhorny\b',
    r'\bdildo(s)?\b',
    r'\bvibrator(s)?\b',
    r'\bbutt ?plug(s)?\b',
    r'\bstrap-?on\b',
    r'\bfleshlight\b',
    r'\bgangbang\b',
    r'\bthreesome\b',
    r'\borg(y|ies)\b',
    r'\bbondage\b',
    r'\bshibari\b',
    r'\bdominatrix\b',
    r'\bcuckold(ing|ress)?\b',
    r'\bmilf\b',
    r'\bhotwife\b',
    r'\bglory ?hole\b',
    r'\bcam ?girl(s)?\b',
    r'\byiff\b',
    r'\bfutanari\b',
    r'\bahegao\b',
    r'\brule ?34\b',
]


def _contains_phrase(text: str, phrases: List[str]) -> bool:
    """Case-insensitive phrase matching with word boundaries."""
    text_lower = text.lower()
    for phrase in phrases:
        if re.search(rf"\b{re.escape(phrase.lower())}\b", text_lower):
            return True
    return False


def estimate_tokens(text: str) -> int:
    """
    Estimate token count from text.
    ~4 chars = 1 token (industry standard)
    Code blocks are more token-dense (+50%)
    """
    char_count = len(text)
    tokens = char_count // 4
    
    # Code blocks are more token-dense
    if re.search(r'```|`[^`]+`', text):
        tokens = int(tokens * 1.5)  # +50% for code
    
    return tokens


def calculate_complexity_score(message: str) -> float:
    """
    Calculate complexity score 0.0-1.0 for a message.
    Port of router-v2.sh complexity scoring.
    """
    score = 0.0
    msg_lower = message.lower()
    
    # Get token estimate
    tokens = estimate_tokens(message)
    
    # Length-based scoring
    if tokens <= 50:
        score += 0.1
    elif tokens <= 150:
        score += 0.2
    elif tokens <= 500:
        score += 0.3
    elif tokens <= 2000:
        score += 0.5
    elif tokens <= 8000:
        score += 0.6
    else:
        score += 0.75  # Very long contexts
    
    # Context length bonus (>5000 chars)
    if len(message) > 5000:
        score += 0.15
    
    # Code presence scoring
    if re.search(r'(```|`[^`]+`|function|class|def |const |let |var |import |#include|=>|\{|\})', message):
        score += 0.3
    
    # Error/debugging indicators (high complexity)
    if _contains_phrase(msg_lower, ERROR_KEYWORDS):
        score += 0.25
    
    # Data patterns (metrics, numbers = analysis needed)
    data_patterns = len(re.findall(r'[0-9]+\.?[0-9]*\s*(%|ms|s|mb|gb|tb|million|billion)', message))
    if data_patterns > 2:
        score += 0.20
    
    # High complexity keywords (architecture, design, research)
    if _contains_phrase(msg_lower, HIGH_COMPLEXITY_KEYWORDS):
        score += 0.35
    
    # Reasoning keywords (analysis, evaluation, tradeoffs)
    if _contains_phrase(msg_lower, REASONING_KEYWORDS):
        score += 0.25
    
    # Standard complexity keywords
    if _contains_phrase(msg_lower, STANDARD_COMPLEXITY_KEYWORDS):
        score += 0.3
    
    # Medium complexity keywords
    if _contains_phrase(msg_lower, MEDIUM_COMPLEXITY_KEYWORDS):
        score += 0.1
    
    # Question complexity (multiple questions)
    q_count = message.count('?')
    if q_count > 2:
        score += 0.10
    
    # Vague terms (vague = needs stronger model)
    if _contains_phrase(msg_lower, VAGUE_KEYWORDS) or "…" in msg_lower:
        score += 0.15
    
    # Cap at 1.0
    return min(score, 1.0)


def detect_task_type(message: str) -> str:
    """
    Detect task type from message for specialized routing.
    Returns: debugging, architecture, reasoning, development, data, query, writing, administrative, general
    """
    msg_lower = message.lower()

    if _contains_phrase(msg_lower, TASK_TYPE_KEYWORDS["debugging"]):
        return "debugging"

    if _contains_phrase(msg_lower, TASK_TYPE_KEYWORDS["architecture"]):
        return "architecture"

    if _contains_phrase(msg_lower, TASK_TYPE_KEYWORDS["reasoning"]):
        return "reasoning"

    if _contains_phrase(msg_lower, TASK_TYPE_KEYWORDS["development"]):
        return "development"

    if _contains_phrase(msg_lower, TASK_TYPE_KEYWORDS["data"]):
        return "data"

    if _contains_phrase(msg_lower, TASK_TYPE_KEYWORDS["query"]):
        return "query"

    if _contains_phrase(msg_lower, TASK_TYPE_KEYWORDS["writing"]):
        return "writing"

    if _contains_phrase(msg_lower, TASK_TYPE_KEYWORDS["administrative"]):
        return "administrative"

    return "general"


def detect_uncensored_content(message: str) -> bool:
    """Detect NSFW/explicit content keywords for uncensored routing.

    Returns True if message contains explicit content indicators, except where the request
    must be refused, which is never routed to the uncensored tier.
    The matched pattern and original text are intentionally NOT logged
    to avoid sensitive content appearing in log files.
    """
    if contains_prohibited_minor_content(message):
        return False

    msg_lower = message.lower()
    for pattern in UNCENSORED_KEYWORD_PATTERNS:
        if re.search(pattern, msg_lower):
            logger.debug("Uncensored content detected (pattern withheld from log)")
            return True
    return False


def check_prefix_routing(message: str) -> Optional[str]:
    """
    Check for explicit routing prefixes (@kimi, @mini, @flash, @codex, @uncensored).
    Returns the model to use, or None if no prefix found.
    """
    trimmed = message.strip().lower()
    
    if re.match(r'^@kimi\b|^@k\b', trimmed):
        return MODELS[ModelTier.INTELLIGENCE]
    
    if re.match(r'^@minimax\b|^@mini\b|^@m\b', trimmed):
        return MODELS[ModelTier.HIGHSPEED]
    
    if re.match(r'^@flash\b|^@f\b', trimmed):
        return MODELS[ModelTier.HIGHSPEED]
    
    if re.match(r'^@codex\b|^@c\b', trimmed):
        return "openai-codex/gpt-5.3-codex"
    
    if re.match(r'^@uncensored\b|^@uc\b|^@u\b|^@nsfw\b', trimmed):
        return MODELS[ModelTier.UNCENSORED]
    
    return None


def get_tier_from_score(score: float, task_type: str) -> ModelTier:
    """
    Determine tier based on complexity score and task type.
    """
    # High complexity tasks always go to intelligence
    if task_type in ("debugging", "architecture", "reasoning"):
        return ModelTier.INTELLIGENCE
    
    if task_type in ("development", "data"):
        if score >= 0.5:
            return ModelTier.INTELLIGENCE
        else:
            return ModelTier.HIGHSPEED
    
    if task_type in ("query", "administrative"):
        return ModelTier.HIGHSPEED
    
    if task_type == "writing":
        if score >= 0.6:
            return ModelTier.INTELLIGENCE
        else:
            return ModelTier.HIGHSPEED
    
    # Default score-based routing
    if score >= 0.5:
        return ModelTier.INTELLIGENCE
    else:
        return ModelTier.HIGHSPEED


def check_budget_override(
    current_spend: float,
    requested_tier: ModelTier,
    monthly_budget: Optional[float] = None
) -> Optional[ModelTier]:
    """
    Check if budget constraints force a tier downgrade.
    Returns the tier to use, or None if no override needed.

    ``monthly_budget`` is the limit to measure against (e.g. from the shared budget file);
    MONTHLY_BUDGET is used when it is missing or not positive.
    """
    if not monthly_budget or monthly_budget <= 0:
        monthly_budget = MONTHLY_BUDGET
    budget_percent = (current_spend / monthly_budget) * 100
    
    # 95% budget - force free tier
    if budget_percent >= 95:
        logger.warning(f"Budget at {budget_percent:.1f}% - forcing highspeed tier")
        return ModelTier.HIGHSPEED
    
    # 90% budget - downgrade to highspeed
    if budget_percent >= 90 and requested_tier == ModelTier.INTELLIGENCE:
        logger.warning(f"Budget at {budget_percent:.1f}% - downgrading to highspeed")
        return ModelTier.HIGHSPEED
    
    return None


def route_message(
    message: str,
    default_model: str = "zai/glm-4.7-flash",
    current_spend: float = 0.0,
    user_id: Optional[str] = None,
    user_name: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    monthly_budget: Optional[float] = None
) -> RoutingDecision:
    """
    Main routing function - determines the best model for a message.
    
    Args:
        message: The user's message
        default_model: Fallback model if routing fails
        current_spend: Current month's API spend (for budget checks)
        user_id: Discord user ID (for logging)
        user_name: Discord username (for logging)
        config: Optional config dict with model_router section for custom model mappings
        monthly_budget: Budget limit for current_spend (defaults to MONTHLY_BUDGET)
    
    Returns:
        RoutingDecision with tier, model, score, reason, and token estimate
    """
    # Get model mappings from config or use defaults
    models = get_models_from_config(config)
    fallback_chains = get_fallback_chains_from_config(config)
    
    # 1. Check for prefix routing (explicit user intent)
    prefix_model = check_prefix_routing(message)
    if prefix_model:
        # Determine tier from prefix model
        tier = ModelTier.HIGHSPEED
        for t, m in models.items():
            if m == prefix_model:
                tier = t
                break
        fallback_chain = list(fallback_chains.get(tier, []))
        return RoutingDecision(
            tier=tier,
            model=prefix_model,
            score=0.0,
            reason="prefix_override",
            tokens=estimate_tokens(message),
            fallback_model=fallback_chain[0] if fallback_chain else None,
            fallback_chain=fallback_chain
        )
    
    # 2. Check for uncensored/explicit content
    if detect_uncensored_content(message):
        uncensored_fallbacks = fallback_chains.get(ModelTier.UNCENSORED, [])
        return RoutingDecision(
            tier=ModelTier.UNCENSORED,
            model=models[ModelTier.UNCENSORED],
            score=0.0,
            reason="uncensored_content",
            tokens=estimate_tokens(message),
            fallback_model=uncensored_fallbacks[0] if uncensored_fallbacks else None,
            fallback_chain=list(uncensored_fallbacks)
        )
    
    # 3. Calculate complexity
    score = calculate_complexity_score(message)
    task_type = detect_task_type(message)
    
    # 3. Determine tier
    tier = get_tier_from_score(score, task_type)
    
    # 4. Check budget constraints
    budget_override = check_budget_override(current_spend, tier, monthly_budget)
    if budget_override:
        tier = budget_override
        reason = f"budget_forced_{tier.value}"
    else:
        reason = f"score_{score:.1f}_task_{task_type}"
    
    # 5. Select model
    model = models.get(tier, default_model)
    tokens = estimate_tokens(message)
    
    # Log the decision
    user_info = f" for {user_name}" if user_name else ""
    logger.info(f"Routed{user_info}: {tier.value} -> {model} ({reason}, ~{tokens} tokens)")
    
    return RoutingDecision(
        tier=tier,
        model=model,
        score=score,
        reason=reason,
        tokens=tokens,
        fallback_model=(fallback_chains.get(tier, [None])[0] if fallback_chains.get(tier) else None),
        fallback_chain=list(fallback_chains.get(tier, []))
    )


def get_model_for_discord_interaction(
    message_content: str,
    conversation_history: Optional[list] = None,
    **kwargs
) -> str:
    """
    Simplified interface for Jennifer's Discord bot.
    Returns just the model string.
    
    Usage:
        model = get_model_for_discord_interaction(user_message)
        # Then use model in openclaw.send_message()
    """
    decision = route_message(message_content, **kwargs)
    return decision.model


# Convenience functions for specific tiers
def is_complex_task(message: str) -> bool:
    """Check if a message is complex enough to need intelligence tier."""
    score = calculate_complexity_score(message)
    return score >= 0.6


def is_simple_task(message: str) -> bool:
    """Check if a message is simple enough for highspeed/free tier."""
    score = calculate_complexity_score(message)
    return score <= 0.3


def get_prefix_help_text() -> str:
    """Get help text for prefix routing."""
    return """
**Model Routing Prefixes:**
• `@kimi` or `@k` - Use Intelligence tier (best for complex tasks)
• `@mini` or `@m` - Use Highspeed tier (fast)
• `@flash` or `@f` - Use Highspeed tier (fast, simple queries)
• `@codex` or `@c` - Use Intelligence tier (coding)
• `@uncensored` or `@u` - Use Uncensored tier (adult/NSFW content)

Without a prefix, I'll automatically choose based on your message complexity.
""".strip()


def get_model_with_fallback(decision: RoutingDecision) -> tuple[str, Optional[str]]:
    """
    Get the primary model and optional fallback for a routing decision.
    
    Returns:
        Tuple of (primary_model, fallback_model_or_None)
    """
    return decision.model, decision.fallback_model


# Stats tracking for cost visibility
class RouterStats:
    """Track routing decisions for cost analysis."""
    
    def __init__(self):
        self.requests = {
            ModelTier.INTELLIGENCE: 0,
            ModelTier.HIGHSPEED: 0,
            ModelTier.UNCENSORED: 0,
        }
        self.estimated_cost = 0.0
    
    def record(self, decision: RoutingDecision):
        """Record a routing decision."""
        self.requests[decision.tier] += 1
        
        # Estimate cost per request
        costs = {
            ModelTier.INTELLIGENCE: 0.008,
            ModelTier.HIGHSPEED: 0.0005,
            ModelTier.UNCENSORED: 0.0005,  # Venice GLM 4.7 Flash → Local fallback
        }
        self.estimated_cost += costs.get(decision.tier, 0.002)
    
    def get_summary(self) -> str:
        """Get a summary of routing stats."""
        total = sum(self.requests.values())
        if total == 0:
            return "No requests yet."
        
        lines = [
            "**Model Router Stats**",
            f"• Intelligence (Kimi): {self.requests[ModelTier.INTELLIGENCE]} requests",
            f"• Highspeed (Flash): {self.requests[ModelTier.HIGHSPEED]} requests",
            f"• Uncensored (Venice → Local): {self.requests[ModelTier.UNCENSORED]} requests",
            f"• Total: {total} requests",
            f"• Est. Cost: ${self.estimated_cost:.3f}",
        ]
        return "\n".join(lines)


# Global stats instance (optional usage)
_global_stats = RouterStats()


def get_global_stats() -> RouterStats:
    """Get the global stats instance."""
    return _global_stats
