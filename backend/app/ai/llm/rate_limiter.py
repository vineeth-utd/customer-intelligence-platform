from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
import random
from typing import Optional
import uuid

from redis import asyncio as redis_asyncio
from redis import exceptions as redis_exceptions

from app.ai.llm.base import (
    LLMTokenBudgetExceededError,
    LLMTransientError,
    RateLimiterUnavailableError,
)

_ACQUIRE_RPM_TPM_LUA = """
local zset_key = KEYS[1]
local hash_key = KEYS[2]
local rpm_limit = tonumber(ARGV[1])
local tpm_limit = tonumber(ARGV[2])
local window_ms = tonumber(ARGV[3])
local estimated_tokens = tonumber(ARGV[4])
local ticket_id = ARGV[5]

if tpm_limit > 0 and estimated_tokens > tpm_limit then
    return {-1, 0}
end

local t = redis.call("TIME")
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local cutoff = now_ms - window_ms

local expired = redis.call("ZRANGEBYSCORE", zset_key, "-inf", cutoff)
if #expired > 0 then
    redis.call("ZREMRANGEBYSCORE", zset_key, "-inf", cutoff)
    redis.call("HDEL", hash_key, unpack(expired))
end

local req_count = redis.call("ZCARD", zset_key)
local active_tokens = 0
local entries = redis.call("ZRANGE", zset_key, 0, -1, "WITHSCORES")

if tpm_limit > 0 and #entries > 0 then
    for i = 1, #entries, 2 do
        local m = entries[i]
        local tok = tonumber(redis.call("HGET", hash_key, m) or "0")
        active_tokens = active_tokens + tok
    end
end

if req_count < rpm_limit and (tpm_limit <= 0 or (active_tokens + estimated_tokens) <= tpm_limit) then
    redis.call("ZADD", zset_key, now_ms, ticket_id)
    if tpm_limit > 0 then
        redis.call("HSET", hash_key, ticket_id, estimated_tokens)
        redis.call("PEXPIRE", hash_key, window_ms + 5000)
    end
    redis.call("PEXPIRE", zset_key, window_ms + 5000)
    return {1, 0}
end

local sim_reqs = req_count
local sim_tokens = active_tokens
local wait_ms = 50
for i = 1, #entries, 2 do
    local m = entries[i]
    local score_ms = tonumber(entries[i + 1])
    local m_tok = 0
    if tpm_limit > 0 then
        m_tok = tonumber(redis.call("HGET", hash_key, m) or "0")
    end
    sim_reqs = sim_reqs - 1
    sim_tokens = sim_tokens - m_tok
    if sim_reqs < rpm_limit and (tpm_limit <= 0 or (sim_tokens + estimated_tokens) <= tpm_limit) then
        wait_ms = (score_ms + window_ms) - now_ms
        if wait_ms < 10 then
            wait_ms = 10
        end
        break
    end
end
return {0, wait_ms}
"""

_RECONCILE_TPM_LUA = """
local zset_key = KEYS[1]
local hash_key = KEYS[2]
local ticket_id = ARGV[1]
local actual_tokens = tonumber(ARGV[2])
local window_ms = tonumber(ARGV[3])

if redis.call("ZSCORE", zset_key, ticket_id) ~= false then
    redis.call("HSET", hash_key, ticket_id, actual_tokens)
    redis.call("PEXPIRE", hash_key, window_ms + 5000)
    return 1
end
return 0
"""


@dataclass(frozen=True)
class RateLimitReservation:
    """Ticket representing an acquired RPM+TPM slot prior to reconciliation."""

    ticket_id: str
    reserved_tokens: int
    bucket_key: str


class LLMRateLimiter(ABC):
    """Abstract distributed or local rate limiter governing outbound LLM attempts."""

    @abstractmethod
    async def acquire(self, estimated_tokens: int = 0) -> RateLimitReservation:
        """Reserve an RPM slot (and optional token budget) before sending a request."""
        pass

    async def reconcile(
        self, reservation: RateLimitReservation, actual_tokens: int
    ) -> None:
        """Reconcile reserved tokens with actual billed usage (or 0 to refund unbilled attempts)."""
        return None

    async def close(self) -> None:
        """Release any underlying resources."""
        return None


class RedisSlidingWindowRateLimiter(LLMRateLimiter):
    """Distributed sliding-window RPM + optional TPM limiter backed by atomic Redis Lua.

    Uses Redis server TIME for cross-process consistency. Raises RateLimiterUnavailableError
    if Redis is unreachable rather than silently bypassing rate limits, and raises
    LLMTokenBudgetExceededError when a single request exceeds the configured TPM limit.
    """

    def __init__(
        self,
        redis_url: str,
        *,
        key_prefix: str = "cip:llm:rate_limit",
        bucket_key: str = "groq:rpm",
        requests_per_minute: int = 25,
        tokens_per_minute: Optional[int] = None,
        window_seconds: int = 60,
        wait_timeout_seconds: float = 65.0,
        client: Optional[redis_asyncio.Redis] = None,
    ):
        if requests_per_minute < 1:
            raise ValueError("requests_per_minute must be at least 1")
        if tokens_per_minute is not None and tokens_per_minute < 1:
            raise ValueError("tokens_per_minute must be at least 1 when set")
        if window_seconds < 1:
            raise ValueError("window_seconds must be at least 1")
        if wait_timeout_seconds <= 0:
            raise ValueError("wait_timeout_seconds must be positive")

        self.redis_url = redis_url
        self.bucket_key = bucket_key
        self.full_key = f"{key_prefix}:{bucket_key}"
        self.token_hash_key = f"{self.full_key}:tokens"
        self.requests_per_minute = requests_per_minute
        self.tokens_per_minute = tokens_per_minute
        self.window_ms = window_seconds * 1000
        self.wait_timeout_seconds = wait_timeout_seconds
        self._owns_client = client is None
        self._client: redis_asyncio.Redis = client or redis_asyncio.from_url(
            redis_url,
            decode_responses=False,
            socket_connect_timeout=5.0,
            socket_timeout=5.0,
        )

    async def acquire(self, estimated_tokens: int = 0) -> RateLimitReservation:
        est_tok = max(0, int(estimated_tokens))
        tpm_limit = self.tokens_per_minute or 0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wait_timeout_seconds

        while True:
            ticket_id = uuid.uuid4().hex
            try:
                res = await self._client.eval(
                    _ACQUIRE_RPM_TPM_LUA,
                    2,
                    self.full_key,
                    self.token_hash_key,
                    self.requests_per_minute,
                    tpm_limit,
                    self.window_ms,
                    est_tok,
                    ticket_id,
                )
            except (redis_exceptions.RedisError, OSError) as exc:
                raise RateLimiterUnavailableError(
                    f"Distributed Redis rate limiter unavailable: {exc}"
                ) from exc

            allowed = int(res[0])
            wait_ms = int(res[1])
            if allowed == -1:
                raise LLMTokenBudgetExceededError(
                    f"Request estimated tokens ({est_tok}) exceed configured TPM limit ({tpm_limit})."
                )
            if allowed == 1:
                return RateLimitReservation(
                    ticket_id=ticket_id,
                    reserved_tokens=est_tok if tpm_limit > 0 else 0,
                    bucket_key=self.bucket_key,
                )

            remaining = deadline - loop.time()
            if remaining <= 0:
                raise LLMTransientError(
                    f"Timed out after {self.wait_timeout_seconds:.1f}s waiting for "
                    f"distributed rate limit (RPM={self.requests_per_minute}, TPM={self.tokens_per_minute})."
                )

            sleep_s = min(remaining, (wait_ms / 1000.0) + random.uniform(0.005, 0.025))
            await asyncio.sleep(max(0.005, sleep_s))

    async def reconcile(
        self, reservation: RateLimitReservation, actual_tokens: int
    ) -> None:
        if self.tokens_per_minute is None:
            return None
        bounded_actual = max(0, int(actual_tokens))
        try:
            await self._client.eval(
                _RECONCILE_TPM_LUA,
                2,
                self.full_key,
                self.token_hash_key,
                reservation.ticket_id,
                bounded_actual,
                self.window_ms,
            )
        except (redis_exceptions.RedisError, OSError) as exc:
            raise RateLimiterUnavailableError(
                f"Distributed Redis rate limiter unavailable during reconciliation: {exc}"
            ) from exc

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()


class InMemorySlidingWindowRateLimiter(LLMRateLimiter):
    """Hermetic sliding-window RPM + optional TPM limiter for offline multi-coroutine tests."""

    def __init__(
        self,
        *,
        requests_per_minute: int = 25,
        tokens_per_minute: Optional[int] = None,
        window_seconds: float = 60.0,
        wait_timeout_seconds: float = 65.0,
    ):
        if requests_per_minute < 1:
            raise ValueError("requests_per_minute must be at least 1")
        if tokens_per_minute is not None and tokens_per_minute < 1:
            raise ValueError("tokens_per_minute must be at least 1 when set")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if wait_timeout_seconds <= 0:
            raise ValueError("wait_timeout_seconds must be positive")

        self.requests_per_minute = requests_per_minute
        self.tokens_per_minute = tokens_per_minute
        self.window_seconds = window_seconds
        self.wait_timeout_seconds = wait_timeout_seconds
        self._entries: list[list] = []  # [[timestamp, ticket_id, tokens]]
        self._lock = asyncio.Lock()

    async def acquire(self, estimated_tokens: int = 0) -> RateLimitReservation:
        est_tok = max(0, int(estimated_tokens))
        if self.tokens_per_minute is not None and est_tok > self.tokens_per_minute:
            raise LLMTokenBudgetExceededError(
                f"Request estimated tokens ({est_tok}) exceed configured TPM limit ({self.tokens_per_minute})."
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wait_timeout_seconds

        while True:
            wait_s = 0.0
            async with self._lock:
                now = loop.time()
                cutoff = now - self.window_seconds
                self._entries = [e for e in self._entries if e[0] > cutoff]

                active_reqs = len(self._entries)
                active_tokens = sum(e[2] for e in self._entries)
                if active_reqs < self.requests_per_minute and (
                    self.tokens_per_minute is None
                    or (active_tokens + est_tok) <= self.tokens_per_minute
                ):
                    ticket_id = uuid.uuid4().hex
                    stored_tok = est_tok if self.tokens_per_minute is not None else 0
                    self._entries.append([now, ticket_id, stored_tok])
                    return RateLimitReservation(
                        ticket_id=ticket_id,
                        reserved_tokens=stored_tok,
                        bucket_key="memory",
                    )

                sim_reqs = active_reqs
                sim_tokens = active_tokens
                wait_s = 0.01
                for ts, _tid, tok in self._entries:
                    sim_reqs -= 1
                    sim_tokens -= tok
                    if sim_reqs < self.requests_per_minute and (
                        self.tokens_per_minute is None
                        or (sim_tokens + est_tok) <= self.tokens_per_minute
                    ):
                        wait_s = max(0.005, ts + self.window_seconds - now)
                        break

            remaining = deadline - loop.time()
            if remaining <= 0:
                raise LLMTransientError(
                    f"Timed out waiting for in-memory rate limit (RPM={self.requests_per_minute}, TPM={self.tokens_per_minute})."
                )
            await asyncio.sleep(min(remaining, wait_s))

    async def reconcile(
        self, reservation: RateLimitReservation, actual_tokens: int
    ) -> None:
        if self.tokens_per_minute is None:
            return None
        bounded_actual = max(0, int(actual_tokens))
        async with self._lock:
            for entry in self._entries:
                if entry[1] == reservation.ticket_id:
                    entry[2] = bounded_actual
                    break
