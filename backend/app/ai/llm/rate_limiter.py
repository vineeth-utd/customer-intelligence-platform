from abc import ABC, abstractmethod
import asyncio
from collections import deque
import random
from typing import Optional
import uuid

from redis import asyncio as redis_asyncio
from redis import exceptions as redis_exceptions

from app.ai.llm.base import LLMTransientError, RateLimiterUnavailableError

_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local member = ARGV[3]
local t = redis.call("TIME")
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local cutoff = now_ms - window_ms
redis.call("ZREMRANGEBYSCORE", key, "-inf", cutoff)
local count = redis.call("ZCARD", key)
if count < limit then
    redis.call("ZADD", key, now_ms, member)
    redis.call("PEXPIRE", key, window_ms + 5000)
    return {1, 0}
end
local oldest = redis.call("ZRANGE", key, 0, 0, "WITHSCORES")
local wait_ms = 50
if #oldest >= 2 then
    wait_ms = tonumber(oldest[2]) + window_ms - now_ms
    if wait_ms < 10 then
        wait_ms = 10
    end
end
return {0, wait_ms}
"""


class LLMRateLimiter(ABC):
    """Abstract rate limiter governing outbound LLM request attempts."""

    @abstractmethod
    async def acquire(self) -> None:
        """Wait until one request slot is admitted under the configured rate limit."""
        pass

    async def close(self) -> None:
        """Release any underlying resources."""
        return None


class RedisSlidingWindowRateLimiter(LLMRateLimiter):
    """Distributed sliding-window RPM limiter backed by atomic Redis Lua + server TIME.

    Raises RateLimiterUnavailableError on Redis failure rather than silently bypassing.
    """

    def __init__(
        self,
        redis_url: str,
        *,
        key_prefix: str = "cip:llm:rate_limit",
        bucket_key: str = "groq:rpm",
        requests_per_minute: int = 25,
        window_seconds: int = 60,
        wait_timeout_seconds: float = 30.0,
        client: Optional[redis_asyncio.Redis] = None,
    ):
        if requests_per_minute < 1:
            raise ValueError("requests_per_minute must be at least 1")
        if window_seconds < 1:
            raise ValueError("window_seconds must be at least 1")
        if wait_timeout_seconds <= 0:
            raise ValueError("wait_timeout_seconds must be positive")

        self.redis_url = redis_url
        self.full_key = f"{key_prefix}:{bucket_key}"
        self.requests_per_minute = requests_per_minute
        self.window_ms = window_seconds * 1000
        self.wait_timeout_seconds = wait_timeout_seconds
        self._owns_client = client is None
        self._client: redis_asyncio.Redis = client or redis_asyncio.from_url(
            redis_url,
            decode_responses=False,
            socket_connect_timeout=5.0,
            socket_timeout=5.0,
        )

    async def acquire(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wait_timeout_seconds

        while True:
            member = uuid.uuid4().hex
            try:
                res = await self._client.eval(
                    _SLIDING_WINDOW_LUA,
                    1,
                    self.full_key,
                    self.requests_per_minute,
                    self.window_ms,
                    member,
                )
            except (redis_exceptions.RedisError, OSError) as exc:
                raise RateLimiterUnavailableError(
                    f"Distributed Redis rate limiter unavailable: {exc}"
                ) from exc

            allowed = int(res[0])
            wait_ms = int(res[1])
            if allowed == 1:
                return

            remaining = deadline - loop.time()
            if remaining <= 0:
                raise LLMTransientError(
                    f"Timed out after {self.wait_timeout_seconds:.1f}s waiting for "
                    f"distributed RPM rate limit ({self.requests_per_minute}/min)."
                )

            sleep_s = min(remaining, (wait_ms / 1000.0) + random.uniform(0.005, 0.025))
            await asyncio.sleep(max(0.005, sleep_s))

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()


class InMemorySlidingWindowRateLimiter(LLMRateLimiter):
    """Hermetic sliding-window RPM limiter for offline multi-coroutine unit tests."""

    def __init__(
        self,
        *,
        requests_per_minute: int = 25,
        window_seconds: float = 60.0,
        wait_timeout_seconds: float = 30.0,
    ):
        if requests_per_minute < 1:
            raise ValueError("requests_per_minute must be at least 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if wait_timeout_seconds <= 0:
            raise ValueError("wait_timeout_seconds must be positive")

        self.requests_per_minute = requests_per_minute
        self.window_seconds = window_seconds
        self.wait_timeout_seconds = wait_timeout_seconds
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wait_timeout_seconds

        while True:
            wait_s = 0.0
            async with self._lock:
                now = loop.time()
                cutoff = now - self.window_seconds
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()

                if len(self._timestamps) < self.requests_per_minute:
                    self._timestamps.append(now)
                    return

                wait_s = max(0.005, self._timestamps[0] + self.window_seconds - now)

            remaining = deadline - loop.time()
            if remaining <= 0:
                raise LLMTransientError(
                    f"Timed out waiting for in-memory RPM rate limit ({self.requests_per_minute}/min)."
                )
            await asyncio.sleep(min(remaining, wait_s))
