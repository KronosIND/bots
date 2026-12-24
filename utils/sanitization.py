"""
Prompt sanitization and security filtering for Jennifer Bot.
Protects against prompt injection, toxic content, and PII leakage.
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

_SEXUAL_INDICATORS = re.compile(
    r"\b(?:sex(?:ual(?:ly)?|y)?|nude|nudity|naked|nsfw|porn\w*|erotic\w*|lewd|"
    r"hentai|smut|fuck\w*|cum(?:s|ming|shot)?|orgasm\w*|aroused|horny|genitals?|penis|"
    r"vagina|pussy|dick|cock|breasts?|boobs?|tits?|nipples?|undress\w*|"
    r"strip(?:ping|tease|ped)|"
    r"seduc\w*|fetish\w*|bdsm|masturbat\w*|intercourse|molest\w*|grope\w*|lingerie)\b",
    re.IGNORECASE,
)


def normalize_text(text: str) -> str:
    """Normalize Unicode, strip zero-width characters and collapse whitespace."""
    text = unicodedata.normalize("NFKC", text or "")
    text = _ZERO_WIDTH_RE.sub("", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def contains_prohibited_minor_content(text: str) -> bool:
    """Return True if text requests sexual content involving minors.

    This must result in a hard refusal; such requests are never routed to any model
    or image backend.
    """
    if not text:
        return False
    normalized = normalize_text(text)
    if _PROHIBITED_TERMS.search(normalized):
        return True
    return bool(_MINOR_INDICATORS.search(normalized) and _SEXUAL_INDICATORS.search(normalized))


class PromptSanitizer:
    """Sanitizes and filters AI prompts for safety and security."""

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
