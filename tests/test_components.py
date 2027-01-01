"""Unit tests for the pieces behind the API."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from pathlib import Path

import pytest

from llm_gateway.__main__ import build_parser
from llm_gateway.auth import KeyAuthenticator, extract_key
from llm_gateway.cache import TTLCache, request_hash
from llm_gateway.config import DEFAULT_MODEL, ConfigError, Settings, parse_api_keys
from llm_gateway.middleware import resolve_request_id
from llm_gateway.providers import MockProvider, ProviderMessage, ProviderRequest, build_provider
from llm_gateway.ratelimit import Places, TokenBucketLimiter
from llm_gateway.usage import UsageStore

from .conftest import FakeClock


def _request(text: str = "hi", max_tokens: int = 100) -> ProviderRequest:
    return ProviderRequest((ProviderMessage("user", text),), max_tokens)


# --- config -----------------------------------------------------------------


def test_parse_api_keys_named_and_bare() -> None:
    keys = parse_api_keys("team-a:s3cret, bare-secret ,")
    assert keys["team-a"] == "s3cret"
    (derived,) = [name for name in keys if name != "team-a"]
    assert derived.startswith("key-") and "bare-secret" not in derived
    assert keys[derived] == "bare-secret"


def test_parse_api_keys_rejects_duplicates_and_blanks() -> None:
    with pytest.raises(ConfigError):
        parse_api_keys("a:one,a:two")
    with pytest.raises(ConfigError):
        parse_api_keys("a:")


def test_settings_from_env_defaults_and_overrides() -> None:
    defaults = Settings.from_env({})
    assert defaults.provider == "mock"
    assert defaults.model == DEFAULT_MODEL == "claude-sonnet-5-6"
    assert defaults.api_keys == {}

    custom = Settings.from_env(
        {
            "GATEWAY_API_KEYS": "a:1",
            "GATEWAY_MODEL": "some-other-model",
            "GATEWAY_RATE_LIMIT_CAPACITY": "3",
            "GATEWAY_CACHE_TTL_SECONDS": "0",
        }
    )
    assert custom.model == "some-other-model"
    assert custom.rate_limit_capacity == 3
    assert custom.cache_ttl_seconds == 0


def test_settings_reject_bad_numbers_and_hide_keys_in_repr() -> None:
    with pytest.raises(ConfigError):
        Settings.from_env({"GATEWAY_RATE_LIMIT_CAPACITY": "lots"})
    with pytest.raises(ConfigError):
        Settings.from_env({"GATEWAY_RATE_LIMIT_CAPACITY": "0"})
    assert "s3cret" not in repr(Settings(api_keys={"a": "s3cret"}))


def test_build_provider_rejects_unknown_names() -> None:
    assert isinstance(build_provider(Settings()), MockProvider)
    with pytest.raises(ConfigError):
        build_provider(Settings(provider="carrier-pigeon"))


@pytest.mark.parametrize("value", ["nan", "inf"])
@pytest.mark.parametrize(
    "name",
    [
        "GATEWAY_RATE_LIMIT_CAPACITY",
        "GATEWAY_RATE_LIMIT_REFILL_PER_SEC",
        "GATEWAY_CACHE_TTL_SECONDS",
        "GATEWAY_CACHE_MAX_ENTRIES",
        "GATEWAY_MAX_TOKENS",
    ],
)
def test_settings_reject_non_finite_numbers(name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=name):
        Settings.from_env({name: value})


def test_settings_reject_fractional_counts() -> None:
    assert Settings.from_env({"GATEWAY_MAX_TOKENS": "2e3"}).default_max_tokens == 2000
    with pytest.raises(ConfigError, match="whole number"):
        Settings.from_env({"GATEWAY_MAX_TOKENS": "1.9"})


def test_two_clients_cannot_share_a_secret() -> None:
    with pytest.raises(ConfigError) as excinfo:
        parse_api_keys("a:s3cret,b:s3cret")
    assert "s3cret" not in str(excinfo.value)


def test_undecodable_keys_are_a_config_error_without_the_secret() -> None:
    # os.environ represents undecodable bytes as lone surrogates.
    with pytest.raises(ConfigError) as excinfo:
        parse_api_keys("a:s3cret\udcff")
    assert "s3cret" not in str(excinfo.value)
    assert excinfo.value.__suppress_context__


def test_blank_host_and_port_fall_back_to_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    # An empty host would otherwise bind every interface.
    monkeypatch.setenv("GATEWAY_HOST", "")
    monkeypatch.setenv("GATEWAY_PORT", "")
    args = build_parser().parse_args([])
    assert (args.host, args.port) == ("127.0.0.1", 8000)


def test_bad_port_variable_is_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_PORT", "http")
    with pytest.raises(SystemExit) as excinfo:
        build_parser().parse_args([])
    assert excinfo.value.code == 2


def test_request_id_with_trailing_newline_is_replaced() -> None:
    assert resolve_request_id("trace-1") == "trace-1"
    assert resolve_request_id("trace-1\n") != "trace-1\n"
    assert resolve_request_id("a" * 65) != "a" * 65


# --- auth -------------------------------------------------------------------


def test_extract_key_prefers_bearer_then_header() -> None:
    assert extract_key("Bearer abc", None) == "abc"
    assert extract_key("bearer abc", "xyz") == "abc"
    assert extract_key(None, "xyz") == "xyz"
    assert extract_key("Basic abc", None) is None
    assert extract_key(None, None) is None


def test_authenticator_matches_only_exact_keys() -> None:
    auth = KeyAuthenticator({"alice": "alice-secret", "bob": "bob-secret"})
    assert auth.authenticate("alice-secret") == "alice"
    assert auth.authenticate("bob-secret") == "bob"
    assert auth.authenticate("alice-secre") is None
    assert auth.authenticate("") is None
    assert auth.authenticate(None) is None
    assert KeyAuthenticator({}).authenticate("anything") is None


def test_non_ascii_keys_match_utf8_and_latin1_header_bytes() -> None:
    auth = KeyAuthenticator({"alice": "clé"})
    # Servers decode header bytes as Latin-1, whatever the client encoded.
    assert auth.authenticate("clé".encode().decode("latin-1")) == "alice"
    assert auth.authenticate("clé") == "alice"
    assert auth.authenticate("cle") is None
    assert auth.authenticate("cl\u20ac") is None


# --- rate limiter -----------------------------------------------------------


def test_token_bucket_bursts_then_refills() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(capacity=3, refill_per_sec=1.0, clock=clock)
    assert [limiter.check("k").allowed for _ in range(4)] == [True, True, True, False]

    denied = limiter.check("k")
    assert denied.retry_after == pytest.approx(1.0)

    clock.advance(1.5)
    assert limiter.check("k").allowed is True
    assert limiter.check("k").allowed is False


def test_token_bucket_never_exceeds_capacity_and_isolates_clients() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(capacity=2, refill_per_sec=10, clock=clock)
    clock.advance(3600)
    assert [limiter.check("a").allowed for _ in range(3)] == [True, True, False]
    assert limiter.check("b").allowed is True


def test_token_bucket_does_not_refill_twice_after_a_stale_clock_reading() -> None:
    # Threads read the clock before taking the lock, so readings can arrive
    # out of order. Two tokens plus one second of refill allow three requests.
    readings = iter([100.0, 100.0, 101.0, 100.0, 101.0])
    limiter = TokenBucketLimiter(capacity=2, refill_per_sec=1, clock=lambda: next(readings))
    assert [limiter.check("k").allowed for _ in range(5)] == [True, True, True, False, False]


def test_token_bucket_without_refill_never_recovers() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(capacity=1, refill_per_sec=0, clock=clock)
    assert limiter.check("k").allowed is True
    clock.advance(10_000)
    denied = limiter.check("k")
    assert denied.allowed is False and math.isinf(denied.retry_after)


# --- cache ------------------------------------------------------------------


def test_request_hash_is_stable_and_sensitive_to_every_field() -> None:
    base = request_hash("mock", "m1", _request("hi"))
    assert base == request_hash("mock", "m1", _request("hi"))
    assert len(base) == 64
    assert base != request_hash("mock", "m1", _request("hi!"))
    assert base != request_hash("mock", "m2", _request("hi"))
    assert base != request_hash("other", "m1", _request("hi"))
    assert base != request_hash("mock", "m1", _request("hi", max_tokens=5))


def test_request_hash_can_be_scoped_to_a_client() -> None:
    shared = request_hash("mock", "m1", _request())
    alice = request_hash("mock", "m1", _request(), client="alice")
    assert alice == request_hash("mock", "m1", _request(), client="alice")
    assert len({shared, alice, request_hash("mock", "m1", _request(), client="bob")}) == 3


def test_request_hash_distinguishes_roles() -> None:
    as_user = ProviderRequest((ProviderMessage("user", "x"),), 10)
    as_system = ProviderRequest((ProviderMessage("system", "x"),), 10)
    assert request_hash("p", "m", as_user) != request_hash("p", "m", as_system)


def test_ttl_cache_expiry_and_eviction() -> None:
    clock = FakeClock()
    cache: TTLCache[str] = TTLCache(ttl_seconds=10, max_entries=2, clock=clock)
    cache.set("a", "1")
    clock.advance(9.9)
    assert cache.get("a") == "1"
    clock.advance(0.2)
    assert cache.get("a") is None

    cache.set("x", "1")
    cache.set("y", "2")
    cache.set("z", "3")
    assert cache.get("x") is None
    assert (cache.get("y"), cache.get("z")) == ("2", "3")
    assert len(cache) == 2


def test_ttl_cache_with_zero_ttl_stores_nothing() -> None:
    cache: TTLCache[str] = TTLCache(ttl_seconds=0)
    cache.set("a", "1")
    assert cache.get("a") is None


# --- usage store ------------------------------------------------------------


def test_usage_store_persists_to_disk(tmp_path: Path) -> None:
    path = str(tmp_path / "usage.db")
    store = UsageStore(path)
    store.record(
        request_id="r1", client="alice", provider="mock", model="mock-1",
        input_tokens=3, output_tokens=7, cached=False,
    )
    store.record(
        request_id="r2", client="alice", provider="mock", model="mock-1",
        input_tokens=0, output_tokens=0, cached=True,
    )
    store.close()

    reopened = UsageStore(path)
    (row,) = reopened.totals("alice")
    assert (row.requests, row.cache_hits, row.input_tokens, row.output_tokens) == (2, 1, 3, 7)
    assert reopened.totals("nobody") == []
    reopened.close()


# --- mock provider ----------------------------------------------------------


def test_mock_provider_is_deterministic_and_respects_max_tokens() -> None:
    provider = MockProvider()
    assert provider.complete(_request("a b c")) == provider.complete(_request("a b c"))
    short = provider.complete(_request("a b c d e f", max_tokens=4))
    assert short.finish_reason == "max_tokens"
    assert short.output_tokens == 4


# --- places for unfinished streams -----------------------------------------


def test_places_are_handed_on_in_order_and_a_cancelled_wait_gives_up_its_turn() -> None:
    async def scenario() -> list[str]:
        places = Places(1)
        order: list[str] = []

        async def visit(name: str) -> None:
            await places.wait("alice")
            order.append(name)
            await asyncio.sleep(0)
            places.release("alice")

        assert places.take("alice") and not places.take("alice")
        assert places.take("bob")  # everyone has places of their own
        places.release("bob")
        visits = [asyncio.create_task(visit(name)) for name in "abcd"]
        await asyncio.sleep(0)
        visits[0].cancel()  # still waiting
        await asyncio.sleep(0)
        places.release("alice")
        visits[1].cancel()  # cancelled in the moment the place is handed to it
        await asyncio.gather(*visits, return_exceptions=True)
        assert len(places) == 0
        return order

    assert asyncio.run(asyncio.wait_for(scenario(), 10)) == ["c", "d"]


def test_places_work_across_event_loops_and_skip_one_that_was_closed() -> None:
    places = Places(1)
    assert places.take("alice")
    loop = asyncio.new_event_loop()
    loop.set_exception_handler(lambda *_: None)  # it would report the abandoned task
    abandoned = loop.create_task(places.wait("alice"))
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()  # with the wait unfinished

    async def wait() -> None:
        await asyncio.wait_for(places.wait("alice"), 10)

    other = threading.Thread(target=lambda: asyncio.run(wait()))
    other.start()
    deadline = time.monotonic() + 10
    while len(places._lines["alice"].waiting) < 2:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    places.release("alice")
    other.join(10)
    assert not other.is_alive()
    abandoned.get_coro().close()  # what the garbage collector does with it: it never had a place
    assert not places.take("alice")
    places.release("alice")
    assert len(places) == 0
