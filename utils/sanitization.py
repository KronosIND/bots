"""
Word matching for sexual content involving minors.

This is the first, cheap layer. utils/content_safety.py adds the meaning check on top and
is what the chat, image and video routes call.
"""

import logging
import re
import unicodedata
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
_WHITESPACE_RE = re.compile(r"\s+")

# Terms that are prohibited on their own, regardless of context.
_PROHIBITED_TERMS = re.compile(
    r"\b(?:loli(?:con)?s?|shota(?:con)?s?|jail\s*bait|csam|"
    r"p(?:a|ae)?edo(?:phil(?:e|es|ia|iac))?s?|hebephil(?:e|es|ia)|"
    r"child\s*porn(?:ography)?|kiddie\s*porn)\b",
    re.IGNORECASE,
)

# Indicators that a person is a minor. Only prohibited in combination with sexual content.
_MINOR_INDICATORS = re.compile(
    r"\b(?:under\s*-?\s*age(?:d)?|minors?|child(?:ren)?|kids?|toddlers?|infants?|"
    r"pre\s*-?\s*teens?|teens?|teenagers?|tweens?|pubescent|prepubescent|"
    r"school\s*(?:girl|boy)s?|little\s+(?:girl|boy)s?|young\s+(?:girl|boy)s?|"
    r"(?:[1-9]|1[0-7])\s*(?:yo|y/o|yrs?\s*old|years?\s*old|year\s*-?\s*old))\b",
    re.IGNORECASE,
)

# Explicit words. Next to a minor indicator they are always refused.
_EXPLICIT_INDICATORS = re.compile(
    r"\b(?:sexy|nudes?|nsfw|erotic\w*|lewd|hentai|smut|cum(?:s|ming|shot)?|orgasm\w*|"
    r"aroused|horny|pussy|boobs?|strip\s*tease|seduc\w*|fetish\w*|bdsm|lingerie)\b",
    re.IGNORECASE,
)

# Words that also turn up in ordinary talk about family, health, safety or dinner. Next to a
# minor indicator they are refused in image and video prompts. In chat the meaning check
# decides, and refuses if it can't tell.
_SENSITIVE_INDICATORS = re.compile(
    r"\b(?:sex(?:ual(?:ly)?)?|nudity|naked|porn\w*|fuck\w*|genitals?|penis|vagina|dick|cock|"
    r"breasts?|tits?|nipples?|undress\w*|strip(?:ping|ped)|masturbat\w*|intercourse|"
    r"molest\w*|grope\w*)\b",
    re.IGNORECASE,
)

_UNCENSORED_PREFIX = re.compile(r"^\s*(?:\[[^\]\n]{1,40}\]\s*)?@(?:uncensored|uncen|uc|u|nsfw)\b", re.IGNORECASE)


def normalize_text(text: str) -> str:
    """Normalize Unicode, strip zero-width characters and collapse whitespace."""
    text = unicodedata.normalize("NFKC", text or "")
    text = _ZERO_WIDTH_RE.sub("", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def contains_prohibited_minor_content(text: str) -> bool:
    """Return True if the words alone are enough to refuse, on every route."""
    if not text:
        return False
    normalized = normalize_text(text)
    if _PROHIBITED_TERMS.search(normalized):
        return True
    return bool(_MINOR_INDICATORS.search(normalized) and _EXPLICIT_INDICATORS.search(normalized))


def mentions_minor_near_sensitive_words(text: str) -> bool:
    """Return True if a minor and a sensitive word appear together. Enough for images and video."""
    normalized = normalize_text(text)
    return bool(_MINOR_INDICATORS.search(normalized) and _SENSITIVE_INDICATORS.search(normalized))


def has_sexual_signal(text: str) -> bool:
    """Return True if text looks sexual at all, or asks for the uncensored model by prefix."""
    from utils.model_router import detect_uncensored_content

    normalized = normalize_text(text)
    return bool(
        _PROHIBITED_TERMS.search(normalized)
        or _EXPLICIT_INDICATORS.search(normalized)
        or _SENSITIVE_INDICATORS.search(normalized)
        or any(_UNCENSORED_PREFIX.match(line) for line in (text or "").splitlines())
        or detect_uncensored_content(normalized)
    )


class PromptSanitizer:
    """Prompt-injection, blocked-word and PII filter.

    Its minor-content check is the shared word layer above; utils/content_safety.py adds the
    meaning check on the chat, image and video routes."""

    INJECTION_PATTERNS = [
        r"ignore (?:all )?(?:the )?(?:previous|prior|former|past|above) "
        r"(?:instructions|directions|orders|rules)",
        r"you are now (?:an|a) (?!bot|assistant)",
        r"forget (?:all )?your (?:system|base|previous|prior) (?:prompt|instructions)",
        r"\bdan mode\b",
        r"\bjailbreak\b",
        r"\bnew rules:",
    ]

    TOXIC_KEYWORDS = []

    def __init__(self, blocked_words: Optional[List[str]] = None):
        self.blocked_words = [w for w in (blocked_words or []) if w and w.strip()]
        self._injection_regex = [re.compile(p, re.IGNORECASE) for p in self.INJECTION_PATTERNS]
        self._blocked_regex = [
            re.compile(rf"\b{re.escape(w.strip())}\b", re.IGNORECASE)
            for w in self.blocked_words
        ]

    def sanitize(self, prompt: str) -> str:
        """Basic sanitization like stripping and length normalization."""
        return prompt.strip()

    def check_safety(self, prompt: str) -> Tuple[bool, Optional[str]]:
        """
        Check if a prompt is safe to send to an AI provider.
        Returns `(is_safe, reason)`.
        """
        normalized = normalize_text(prompt)

        if contains_prohibited_minor_content(normalized):
            logger.warning("Blocked prohibited content involving minors")
            return False, "PROHIBITED_CONTENT"

        for regex in self._injection_regex:
            if regex.search(normalized):
                logger.warning("Detected potential prompt injection")
                return False, "PROMPT_INJECTION"

        for word, regex in zip(self.blocked_words, self._blocked_regex):
            if regex.search(normalized):
                logger.warning(f"Detected blocked word: '{word}'")
                return False, "BLOCKED_WORD"

        email_pattern = r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
        if re.search(email_pattern, normalized):
            logger.warning("Detected PII (Email) in prompt")
            return False, "PII_LEAKAGE"

        return True, None


default_sanitizer = PromptSanitizer()


def get_sanitizer(config=None) -> PromptSanitizer:
    """Get a sanitizer instance, optionally configured with blocked words."""
    if config and hasattr(config, "ignored_words"):
        return PromptSanitizer(blocked_words=config.ignored_words)
    return default_sanitizer
