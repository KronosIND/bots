"""
Rate limiting utilities for Jennifer.

Provides token bucket rate limiter for controlling API call rates.
"""

import threading
import time


class TokenBucket:
    """Token bucket rate limiter.
    
    Thread-safe implementation for use across multiple async tasks.
    
    Example:
        bucket = TokenBucket(capacity=5, refill_rate=1.0)  # 5 requests per second
        if bucket.consume(1):
            # Proceed with API call
        else:
            # Rate limit exceeded
    """

    def __init__(self, capacity: float, refill_rate: float):
        """Initialize token bucket.
        
        Args:
            capacity: Maximum number of tokens in the bucket
            refill_rate: Tokens added per second
        """
        self.capacity = capacity
        self.tokens = capacity
        self.refill_rate = refill_rate
        self.last_refill_time = time.time()
        self._lock = threading.Lock()

    def consume(self, tokens: float) -> bool:
        """Try to consume tokens from the bucket.
        
        Args:
            tokens: Number of tokens to consume
            
        Returns:
            True if tokens were consumed, False if not enough tokens available
        """
        with self._lock:
            current_time = time.time()
            elapsed = current_time - self.last_refill_time

            # Refill tokens based on elapsed time
            self.tokens = min(
                self.capacity,
                self.tokens + elapsed * self.refill_rate
            )
            self.last_refill_time = current_time

            # Check if we have enough tokens
            if tokens <= self.tokens:
                self.tokens -= tokens
                return True
            return False

    def get_tokens(self) -> float:
        """Get current token count (for monitoring)."""
        with self._lock:
            current_time = time.time()
            elapsed = current_time - self.last_refill_time
            return min(self.capacity, self.tokens + elapsed * self.refill_rate)

    def reconfigure(self, capacity: float, refill_rate: float) -> None:
        """Change capacity and refill rate, preserving the current fill ratio.

        Args:
            capacity: New maximum number of tokens
            refill_rate: New tokens added per second
        """
        with self._lock:
            current_time = time.time()
            elapsed = current_time - self.last_refill_time
            tokens = min(self.capacity, self.tokens + elapsed * self.refill_rate)
            ratio = tokens / self.capacity if self.capacity else 1.0
            self.capacity = capacity
            self.refill_rate = refill_rate
            self.tokens = min(capacity, ratio * capacity)
            self.last_refill_time = current_time


class RateLimiterManager:
    """Manages multiple named rate limiters."""

    USER_PREFIX = "image_user_"
    # Per-user buckets idle (and full) for this long are evicted
    USER_IDLE_TTL_SECONDS = 3600.0
    _EVICT_CHECK_INTERVAL = 300.0

    _instance = None
    _limiters: dict = {}

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._limiters = {}
            cls._manager_lock = threading.Lock()
            cls._last_evict = time.time()
        return cls._instance

    def get_limiter(self, name: str, capacity: float, refill_rate: float) -> TokenBucket:
        """Get or create a named rate limiter.

        If an existing limiter has different parameters (e.g. after a config
        reload) it is reconfigured in place, preserving its fill ratio.
        """
        with self._manager_lock:
            bucket = self._limiters.get(name)
            if bucket is None:
                bucket = TokenBucket(capacity, refill_rate)
                self._limiters[name] = bucket
            elif bucket.capacity != capacity or bucket.refill_rate != refill_rate:
                bucket.reconfigure(capacity, refill_rate)
            self._maybe_evict_idle_locked()
            return bucket

    def _maybe_evict_idle_locked(self) -> None:
        now = time.time()
        if now - self._last_evict < self._EVICT_CHECK_INTERVAL:
            return
        type(self)._last_evict = now
        stale = [
            name for name, bucket in self._limiters.items()
            if name.startswith(self.USER_PREFIX)
            and now - bucket.last_refill_time >= self.USER_IDLE_TTL_SECONDS
            and bucket.get_tokens() >= bucket.capacity
        ]
        for name in stale:
            del self._limiters[name]

    def get_user_limiter(self, user_id: int, requests_per_minute: float) -> TokenBucket:
        """Get or create a per-user rate limiter for image generation.

        The bucket holds a burst of ``max(1, requests_per_minute)`` and refills
        at exactly ``requests_per_minute / 60`` tokens per second, so rates
        below 1/min are honoured.

        Args:
            user_id: Discord user ID
            requests_per_minute: Allowed requests per minute for this user

        Returns:
            TokenBucket scoped to this user
        """
        rpm = max(float(requests_per_minute), 0.0)
        capacity = max(1.0, rpm)
        refill_rate = rpm / 60.0
        return self.get_limiter(f"{self.USER_PREFIX}{user_id}", capacity, refill_rate)

    def wait_seconds_for_user(self, user_id: int, requests_per_minute: float) -> float:
        """Approximate seconds until the user's bucket has 1 token.

        Returns 0 if the user is not rate-limited.
        """
        bucket = self.get_user_limiter(user_id, requests_per_minute)
        tokens = bucket.get_tokens()
        if tokens >= 1.0:
            return 0.0
        if bucket.refill_rate <= 0:
            return float("inf")
        deficit = 1.0 - tokens
        return deficit / bucket.refill_rate

    def reset(self, name: str | None = None):
        """Reset a specific limiter or all limiters."""
        with self._manager_lock:
            if name:
                self._limiters.pop(name, None)
            else:
                self._limiters.clear()


# Convenience function for common rate limits
def create_rate_limiter(requests_per_minute: float) -> TokenBucket:
    """Create a rate limiter for N requests per minute.
    
    Example:
        # 10 requests per minute
        limiter = create_rate_limiter(10)
    """
    return TokenBucket(
        capacity=requests_per_minute,
        refill_rate=requests_per_minute / 60.0
    )
