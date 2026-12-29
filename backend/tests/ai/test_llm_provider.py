import asyncio
import json
import subprocess
import sys
from unittest.mock import AsyncMock
import uuid
import pytest
import httpx
from redis import exceptions as redis_exceptions

from app.ai.llm.base import (
    LLMClientError,
    LLMConfigurationError,
    LLMError,
    LLMMessage,
    LLMQuotaExhaustedError,
    LLMResponse,
    LLMTokenBudgetExceededError,
    LLMTransientError,
    RateLimiterUnavailableError,
)
from app.ai.llm.fake import FakeLLMProvider
from app.ai.llm.groq import GroqLLMProvider
from app.ai.llm.rate_limiter import (
    InMemorySlidingWindowRateLimiter,
    RateLimitReservation,
    RedisSlidingWindowRateLimiter,
)
from app.ai.llm import get_llm_provider
from app.config.settings import Settings, settings as global_settings


def test_groq_missing_api_key_raises_configuration_error():
    """Verify that GroqLLMProvider refuses to initialize without an API key."""
    with pytest.raises(LLMConfigurationError, match="Groq API key is required"):
        GroqLLMProvider(api_key=None)

    with pytest.raises(LLMConfigurationError, match="Groq API key is required"):
        GroqLLMProvider(api_key="   ")

    # Factory also fails clearly when Groq is configured without key
    test_settings = Settings(llm_provider="groq", groq_api_key=None)
    with pytest.raises(LLMConfigurationError, match="Groq API key is required"):
        get_llm_provider(test_settings)


def test_get_llm_provider_factory():
    """Verify factory returns appropriate provider based on settings."""
    test_settings_fake = Settings(llm_provider="fake")
    provider = get_llm_provider(test_settings_fake)
    assert isinstance(provider, FakeLLMProvider)

    test_settings_groq = Settings(llm_provider="groq", groq_api_key="test-key-123")
    groq_provider = get_llm_provider(test_settings_groq)
    assert isinstance(groq_provider, GroqLLMProvider)
    assert groq_provider.api_key == "test-key-123"
    assert groq_provider.model == "qwen/qwen3.8-27b"
    assert groq_provider.estimated_output_tokens == 300
    assert groq_provider._rate_limiter is not None
    assert groq_provider._rate_limiter.requests_per_minute == 25
    assert groq_provider._rate_limiter.tokens_per_minute == 7000

    # Higher-quota provider settings remain unconstrained
    test_settings_high_quota = Settings(
        llm_provider="groq",
        groq_api_key="test-key-123",
        groq_model="custom/model",
        groq_requests_per_minute=200,
        groq_tokens_per_minute=100000,
        groq_estimated_output_tokens=1024,
    )
    high_quota_provider = get_llm_provider(test_settings_high_quota)
    assert isinstance(high_quota_provider, GroqLLMProvider)
    assert high_quota_provider.model == "custom/model"
    assert high_quota_provider.estimated_output_tokens == 1024
    assert high_quota_provider._rate_limiter.requests_per_minute == 200
    assert high_quota_provider._rate_limiter.tokens_per_minute == 100000

    test_settings_invalid = Settings(llm_provider="unsupported_provider")
    with pytest.raises(LLMConfigurationError, match="Unsupported llm_provider"):
        get_llm_provider(test_settings_invalid)


@pytest.mark.asyncio
async def test_fake_llm_provider_scripted_responses():
    """Verify FakeLLMProvider returns scripted responses and tracks calls."""
    provider = FakeLLMProvider(
        responses=["Summary response one.", "Summary response two."],
        model="test-fake-model",
    )
    messages = [
        LLMMessage(role="system", content="System instruction"),
        LLMMessage(role="user", content="User facts"),
    ]

    resp1 = await provider.complete(messages, temperature=0.0, max_tokens=256)
    assert resp1.content == "Summary response one."
    assert resp1.model == "test-fake-model"

    resp2 = await provider.complete(messages)
    assert resp2.content == "Summary response two."

    # When exhausted, returns default deterministic text
    resp3 = await provider.complete(messages)
    assert "deterministic test summary" in resp3.content

    assert len(provider.calls) == 3
    assert provider.calls[0]["messages"] == messages
    assert provider.calls[0]["temperature"] == 0.0
    assert provider.calls[0]["max_tokens"] == 256


@pytest.mark.asyncio
async def test_fake_llm_provider_configurable_failures():
    """Verify FakeLLMProvider raises configured exceptions in sequence."""
    provider = FakeLLMProvider(
        responses=["Success after error."],
        failures=[LLMTransientError("Simulated rate limit")],
    )
    messages = [LLMMessage(role="user", content="Hello")]

    with pytest.raises(LLMTransientError, match="Simulated rate limit"):
        await provider.complete(messages)

    # Next attempt succeeds
    resp = await provider.complete(messages)
    assert resp.content == "Success after error."


@pytest.mark.asyncio
async def test_groq_payload_and_header_construction():
    """Verify GroqLLMProvider constructs correct headers, body, and parses response."""
    captured_request = None

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_request
        captured_request = request
        return httpx.Response(
            status_code=200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "model": "llama-3.3-70b-versatile",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "This is a valid test summary of the facts.",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 45},
            },
        )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = GroqLLMProvider(
        api_key="gsk_test_secret_123",
        model="llama-3.3-70b-versatile",
        client=mock_client,
        rate_limiter=InMemorySlidingWindowRateLimiter(requests_per_minute=100),
    )

    messages = [
        LLMMessage(role="system", content="Be concise."),
        LLMMessage(role="user", content="Revenue is 100."),
    ]
    resp = await provider.complete(messages, temperature=0.0, max_tokens=512)

    assert resp.content == "This is a valid test summary of the facts."
    assert resp.model == "llama-3.3-70b-versatile"
    assert resp.prompt_tokens == 120
    assert resp.completion_tokens == 45

    assert captured_request is not None
    assert captured_request.url == "https://api.groq.com/openai/v1/chat/completions"
    assert captured_request.headers["Authorization"] == "Bearer gsk_test_secret_123"
    assert captured_request.headers["Content-Type"] == "application/json"

    body = json.loads(captured_request.content.decode("utf-8"))
    assert body["model"] == "llama-3.3-70b-versatile"
    assert body["temperature"] == 0.0
    assert body["max_tokens"] == 512
    assert len(body["messages"]) == 2
    assert body["messages"][0]["role"] == "system"


@pytest.mark.asyncio
async def test_groq_transient_retry_handling():
    """Verify GroqLLMProvider retries on transient errors (429/5xx) and succeeds."""
    attempt_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count == 1:
            return httpx.Response(status_code=429, text="Rate limit exceeded")
        return httpx.Response(
            status_code=200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "Summary after retry."}}
                ],
                "model": "llama-3.3-70b-versatile",
            },
        )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = GroqLLMProvider(
        api_key="gsk_test",
        initial_delay_seconds=0.01,
        max_retries=2,
        client=mock_client,
        rate_limiter=InMemorySlidingWindowRateLimiter(requests_per_minute=100),
    )

    resp = await provider.complete([LLMMessage(role="user", content="facts")])
    assert resp.content == "Summary after retry."
    assert attempt_count == 2


@pytest.mark.asyncio
async def test_groq_transient_retry_exhaustion_raises():
    """Verify GroqLLMProvider raises LLMTransientError when retries are exhausted."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=503, text="Service Unavailable")

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = GroqLLMProvider(
        api_key="gsk_test",
        initial_delay_seconds=0.01,
        max_retries=2,
        client=mock_client,
        rate_limiter=InMemorySlidingWindowRateLimiter(requests_per_minute=100),
    )

    with pytest.raises(LLMTransientError, match="status 503 after 3 attempts"):
        await provider.complete([LLMMessage(role="user", content="facts")])


@pytest.mark.asyncio
async def test_groq_client_error_fails_fast_without_retry():
    """Verify GroqLLMProvider raises LLMClientError immediately without retrying on 401."""
    attempt_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt_count
        attempt_count += 1
        return httpx.Response(status_code=401, text="Invalid API Key")

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = GroqLLMProvider(
        api_key="gsk_bad",
        initial_delay_seconds=0.01,
        max_retries=3,
        client=mock_client,
        rate_limiter=InMemorySlidingWindowRateLimiter(requests_per_minute=100),
    )

    with pytest.raises(LLMClientError, match="non-retryable status 401"):
        await provider.complete([LLMMessage(role="user", content="facts")])

    assert attempt_count == 1  # No retries for 401


@pytest.mark.asyncio
async def test_groq_counts_every_outbound_attempt_against_rate_limiter():
    """Verify rate limiter acquire() is invoked for initial attempt and every retry."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(status_code=503, text="Temporary unavailable")
        return httpx.Response(
            status_code=200,
            json={"choices": [{"message": {"role": "assistant", "content": "Recovered summary."}}]},
        )

    acquire_count = 0

    class CountingLimiter(InMemorySlidingWindowRateLimiter):
        async def acquire(self, estimated_tokens: int = 0) -> RateLimitReservation:
            nonlocal acquire_count
            acquire_count += 1
            return await super().acquire(estimated_tokens)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = GroqLLMProvider(
        api_key="gsk_test",
        initial_delay_seconds=0.01,
        max_retries=3,
        client=mock_client,
        rate_limiter=CountingLimiter(requests_per_minute=100),
    )

    resp = await provider.complete([LLMMessage(role="user", content="facts")])
    assert resp.content == "Recovered summary."
    assert calls == 3
    assert acquire_count == 3


@pytest.mark.asyncio
async def test_groq_quota_exhaustion_and_large_retry_after_fail_fast():
    """Verify quota exhaustion (402 / daily limit / huge Retry-After) stops without wasteful retries."""
    attempts = 0

    def handler_quota(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            status_code=429,
            json={"error": {"message": "Rate limit reached: tokens per day (TPD) exceeded."}},
        )

    provider_quota = GroqLLMProvider(
        api_key="gsk_test",
        max_retries=3,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler_quota)),
        rate_limiter=InMemorySlidingWindowRateLimiter(requests_per_minute=100),
    )
    with pytest.raises(LLMQuotaExhaustedError, match="quota exhausted"):
        await provider_quota.complete([LLMMessage(role="user", content="facts")])
    assert attempts == 1

    attempts_retry_after = 0

    def handler_retry_after(request: httpx.Request) -> httpx.Response:
        nonlocal attempts_retry_after
        attempts_retry_after += 1
        return httpx.Response(
            status_code=429,
            headers={"Retry-After": "300"},
            text="Rate limit reached",
        )

    provider_retry_after = GroqLLMProvider(
        api_key="gsk_test",
        max_retries=3,
        max_retry_delay_seconds=60.0,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler_retry_after)),
        rate_limiter=InMemorySlidingWindowRateLimiter(requests_per_minute=100),
    )
    with pytest.raises(LLMQuotaExhaustedError, match="Retry-After"):
        await provider_retry_after.complete([LLMMessage(role="user", content="facts")])
    assert attempts_retry_after == 1


@pytest.mark.asyncio
async def test_redis_rate_limiter_never_silently_bypasses_when_unavailable():
    """Verify Redis errors raise RateLimiterUnavailableError instead of letting HTTP requests through."""
    broken_redis = AsyncMock()
    broken_redis.eval.side_effect = redis_exceptions.ConnectionError("Connection refused")

    limiter = RedisSlidingWindowRateLimiter(
        redis_url="redis://localhost:6379/0",
        requests_per_minute=25,
        client=broken_redis,
    )

    http_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_called
        http_called = True
        return httpx.Response(status_code=200, json={})

    provider = GroqLLMProvider(
        api_key="gsk_test",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        rate_limiter=limiter,
    )

    with pytest.raises(RateLimiterUnavailableError, match="Redis rate limiter unavailable"):
        await provider.complete([LLMMessage(role="user", content="facts")])

    assert http_called is False


@pytest.mark.asyncio
async def test_redis_rate_limiter_coordinates_independent_limiters():
    """Verify two independent RedisSlidingWindowRateLimiter instances share one distributed window."""
    bucket = f"test:rpm:{uuid.uuid4().hex[:8]}"
    limiter_a = RedisSlidingWindowRateLimiter(
        redis_url=global_settings.redis_url,
        key_prefix=global_settings.redis_rate_limit_key_prefix,
        bucket_key=bucket,
        requests_per_minute=2,
        window_seconds=1,
        wait_timeout_seconds=3.0,
    )
    limiter_b = RedisSlidingWindowRateLimiter(
        redis_url=global_settings.redis_url,
        key_prefix=global_settings.redis_rate_limit_key_prefix,
        bucket_key=bucket,
        requests_per_minute=2,
        window_seconds=1,
        wait_timeout_seconds=3.0,
    )

    try:
        try:
            await limiter_a._client.ping()
        except Exception as exc:
            pytest.skip(f"Live Redis not reachable at {global_settings.redis_url}: {exc}")

        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await asyncio.gather(
            limiter_a.acquire(),
            limiter_b.acquire(),
            limiter_a.acquire(),
        )
        elapsed = loop.time() - t0
        # Two requests fit in the 1s window immediately; the 3rd shared request must wait for rollover
        assert elapsed >= 0.85
    finally:
        try:
            await limiter_a._client.delete(limiter_a.full_key)
        except Exception:
            pass
        await limiter_a.close()
        await limiter_b.close()


@pytest.mark.asyncio
async def test_redis_rate_limiter_coordinates_across_independent_subprocesses():
    """Verify two separate OS Python processes share one Redis distributed RPM window."""
    bucket = f"test:mp:{uuid.uuid4().hex[:8]}"
    probe = RedisSlidingWindowRateLimiter(
        redis_url=global_settings.redis_url,
        key_prefix=global_settings.redis_rate_limit_key_prefix,
        bucket_key=bucket,
        requests_per_minute=2,
        window_seconds=1,
    )
    try:
        try:
            await probe._client.ping()
        except Exception as exc:
            pytest.skip(f"Live Redis not reachable at {global_settings.redis_url}: {exc}")

        worker_script = (
            "import asyncio, time\n"
            "from app.ai.llm.rate_limiter import RedisSlidingWindowRateLimiter\n"
            "from app.config.settings import settings\n"
            f"lim = RedisSlidingWindowRateLimiter(settings.redis_url, key_prefix=settings.redis_rate_limit_key_prefix, bucket_key={bucket!r}, requests_per_minute=2, window_seconds=1, wait_timeout_seconds=4.0)\n"
            "async def main():\n"
            "  try:\n"
            "    await lim.acquire(); print(time.monotonic())\n"
            "    await lim.acquire(); print(time.monotonic())\n"
            "  finally:\n"
            "    await lim.close()\n"
            "asyncio.run(main())"
        )

        p1 = subprocess.Popen([sys.executable, "-c", worker_script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen([sys.executable, "-c", worker_script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        assert p1.returncode == 0, err1
        assert p2.returncode == 0, err2

        timestamps = sorted(float(line) for line in (out1.splitlines() + out2.splitlines()) if line.strip())
        assert len(timestamps) == 4
        # With capacity=2 per 1s window across both processes, 4 requests cannot all fit inside 1s
        assert timestamps[-1] - timestamps[0] >= 0.85
    finally:
        try:
            await probe._client.delete(probe.full_key, probe.token_hash_key)
        except Exception:
            pass
        await probe.close()


@pytest.mark.asyncio
async def test_in_memory_rate_limiter_tpm_reconciliation_and_oversized_rejection():
    """Verify TPM reservation, actual-usage reconciliation refund, and oversized prompt rejection."""
    limiter = InMemorySlidingWindowRateLimiter(
        requests_per_minute=20,
        tokens_per_minute=100,
        window_seconds=2.0,
        wait_timeout_seconds=1.0,
    )

    with pytest.raises(LLMTokenBudgetExceededError, match="exceed configured TPM limit"):
        await limiter.acquire(101)

    res1 = await limiter.acquire(80)
    assert res1.reserved_tokens == 80

    # Reconciling down to 30 actual tokens frees 50 TPM immediately, allowing a 60-token request without waiting
    await limiter.reconcile(res1, 30)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    res2 = await limiter.acquire(60)
    elapsed = loop.time() - t0
    assert res2.reserved_tokens == 60
    assert elapsed < 0.2


@pytest.mark.asyncio
async def test_groq_provider_reconciles_actual_tokens_and_refunds_on_failure():
    """Verify GroqLLMProvider reconciles actual usage on 200 and refunds known unbilled 429 rejections."""
    limiter = InMemorySlidingWindowRateLimiter(
        requests_per_minute=20,
        tokens_per_minute=500,
        window_seconds=2.0,
        wait_timeout_seconds=1.0,
    )
    attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return httpx.Response(status_code=429, json={"error": {"message": "rate limit"}})
        return httpx.Response(
            status_code=200,
            json={
                "model": "qwen/qwen3.8-27b",
                "choices": [{"message": {"content": "Grounded merchant summary output."}}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 40, "total_tokens": 120},
            },
        )

    provider = GroqLLMProvider(
        api_key="gsk_test",
        estimated_output_tokens=300,
        max_retries=0,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        rate_limiter=limiter,
    )

    with pytest.raises(LLMTransientError):
        await provider.complete([LLMMessage(role="user", content="short facts")])
    # Known non-consumption (HTTP 429) refunded to 0 tokens, leaving full TPM headroom
    assert sum(entry[2] for entry in limiter._entries) == 0

    response = await provider.complete([LLMMessage(role="user", content="short facts")])
    assert response.content == "Grounded merchant summary output."
    # Reconciled down from ~300+ reservation to exact total_tokens=120
    assert sum(entry[2] for entry in limiter._entries) == 120

    # Oversized prompt exceeding configured TPM fails immediately before HTTP call
    oversized = "x" * 2000
    calls_before = attempt
    with pytest.raises(LLMTokenBudgetExceededError):
        await provider.complete([LLMMessage(role="user", content=oversized)])
    assert attempt == calls_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected_exc", "should_refund"),
    [
        (httpx.Response(status_code=429, text="rate limited"), LLMTransientError, True),
        (httpx.Response(status_code=401, text="unauthorized"), LLMClientError, True),
        (httpx.ConnectTimeout("connect timeout"), LLMTransientError, True),
        (httpx.ConnectError("connection refused"), LLMTransientError, True),
        (httpx.PoolTimeout("pool timeout"), LLMTransientError, True),
        (httpx.ReadTimeout("read timeout"), LLMTransientError, False),
        (httpx.ReadError("read reset"), LLMTransientError, False),
        (httpx.WriteTimeout("write timeout"), LLMTransientError, False),
        (httpx.Response(status_code=500, text="server error"), LLMTransientError, False),
        (httpx.Response(status_code=504, text="gateway timeout"), LLMTransientError, False),
        (httpx.Response(status_code=200, json={"unexpected": "shape"}), KeyError, False),
    ],
)
async def test_groq_conservative_refund_distinguishes_known_vs_ambiguous_failures(
    outcome, expected_exc, should_refund
):
    """Verify only known non-consumption errors refund TPM; ambiguous failures keep reserved tokens."""
    limiter = InMemorySlidingWindowRateLimiter(
        requests_per_minute=20,
        tokens_per_minute=5000,
        window_seconds=2.0,
        wait_timeout_seconds=1.0,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    provider = GroqLLMProvider(
        api_key="gsk_test",
        estimated_output_tokens=300,
        max_retries=0,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        rate_limiter=limiter,
    )

    with pytest.raises(expected_exc):
        await provider.complete([LLMMessage(role="user", content="short facts")])

    total_recorded = sum(entry[2] for entry in limiter._entries)
    if should_refund:
        assert total_recorded == 0
    else:
        assert total_recorded > 300


@pytest.mark.asyncio
async def test_redis_reconcile_raises_when_unavailable():
    """Verify Redis errors during reconcile raise RateLimiterUnavailableError."""
    broken_redis = AsyncMock()
    broken_redis.eval.side_effect = redis_exceptions.ConnectionError("Connection refused")

    limiter = RedisSlidingWindowRateLimiter(
        redis_url="redis://localhost:6379/0",
        requests_per_minute=25,
        tokens_per_minute=7000,
        client=broken_redis,
    )
    reservation = RateLimitReservation(ticket_id="entry-1", reserved_tokens=400, bucket_key="groq:rpm")
    with pytest.raises(RateLimiterUnavailableError, match="Redis rate limiter unavailable"):
        await limiter.reconcile(reservation, 120)


@pytest.mark.asyncio
async def test_redis_rate_limiter_tpm_coordinates_across_independent_subprocesses():
    """Verify two separate OS Python processes share one Redis distributed TPM window and reconcile."""
    bucket = f"test:mp:tpm:{uuid.uuid4().hex[:8]}"
    probe = RedisSlidingWindowRateLimiter(
        redis_url=global_settings.redis_url,
        key_prefix=global_settings.redis_rate_limit_key_prefix,
        bucket_key=bucket,
        requests_per_minute=20,
        tokens_per_minute=100,
        window_seconds=1,
    )
    try:
        try:
            await probe._client.ping()
        except Exception as exc:
            pytest.skip(f"Live Redis not reachable at {global_settings.redis_url}: {exc}")

        worker_script = (
            "import asyncio, time\n"
            "from app.ai.llm.rate_limiter import RedisSlidingWindowRateLimiter\n"
            "from app.config.settings import settings\n"
            f"lim = RedisSlidingWindowRateLimiter(settings.redis_url, key_prefix=settings.redis_rate_limit_key_prefix, bucket_key={bucket!r}, requests_per_minute=20, tokens_per_minute=100, window_seconds=1, wait_timeout_seconds=4.0)\n"
            "async def main():\n"
            "  try:\n"
            "    r1 = await lim.acquire(80)\n"
            "    print(time.monotonic())\n"
            "    await lim.reconcile(r1, 60)\n"
            "  finally:\n"
            "    await lim.close()\n"
            "asyncio.run(main())"
        )

        p1 = subprocess.Popen([sys.executable, "-c", worker_script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen([sys.executable, "-c", worker_script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        assert p1.returncode == 0, err1
        assert p2.returncode == 0, err2

        timestamps = sorted(float(line) for line in (out1.splitlines() + out2.splitlines()) if line.strip())
        assert len(timestamps) == 2
        # 60 actual tokens + 80 estimated tokens = 140 > 100 TPM, so 2nd OS process must wait for rollover
        assert timestamps[1] - timestamps[0] >= 0.85
    finally:
        try:
            await probe._client.delete(probe.full_key, probe.token_hash_key)
        except Exception:
            pass
        await probe.close()
