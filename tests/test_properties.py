"""Property-based tests for the pure parts: settings, limiter, cache key, validation."""

from __future__ import annotations

import dataclasses
import json
import math
import re
from collections.abc import Iterator
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from llm_gateway.app import create_app
from llm_gateway.cache import request_hash
from llm_gateway.config import (
    VARIABLES,
    ConfigError,
    Settings,
    parse_api_keys,
    parse_key_budgets,
    parse_key_models,
    parse_models,
    parse_prices,
    parse_trusted_proxies,
)
from llm_gateway.middleware import BodyLimitMiddleware, resolve_request_id
from llm_gateway.providers import MockProvider, ProviderMessage, ProviderRequest
from llm_gateway.proxy import client_address
from llm_gateway.ratelimit import TokenBucketLimiter

from .conftest import ALICE, FakeClock

# Any code point at all, lone surrogates included: that is what a non-UTF-8
# byte in the environment looks like from Python.
any_text = st.text(st.characters(), max_size=40)
# Values shaped like the real settings, so the parsers get past their first check.
shaped = st.one_of(
    st.sampled_from(
        [
            "", " ", "0", "1", "-1", "10", "1.5", "1e3", "1e400", "nan", "inf", "-inf", "1_0",
            "true", "no", "mock", "anthropic", "client", "shared", "debug", "medium",
            "a:b", "a:b,c:d", "a:b,a:c", "a:b,c:b", "a:1", "a:m1|m2", "m1:1|2", "m1:1|x",
            "10.0.0.1", "10.0.0.0/8", "::1", "10.0.0.1/8", "9" * 5000, ":memory:",
        ]
    ),
    st.integers(-(10**30), 10**30).map(str),
    st.floats().map(repr),
    st.lists(
        st.text(st.sampled_from("ab1:|,. /-"), max_size=8), max_size=4
    ).map(",".join),
    any_text,
)
environments = st.dictionaries(st.sampled_from(VARIABLES), shaped, max_size=8)


# --- settings ------------------------------------------------------------------------------


@given(environments)
def test_settings_are_built_or_refused_with_a_config_error(env: dict[str, str]) -> None:
    try:
        built = Settings.from_env(env)
    except ConfigError as exc:
        # One line, so the command line can print it as it is.
        assert "\n" not in str(exc)
        return
    assert built.rate_limit_capacity >= 1 and math.isfinite(built.rate_limit_capacity)
    assert built.cache_ttl_seconds >= 0
    assert set(built.key_models) <= set(built.api_keys)
    assert set(built.key_monthly_tokens) <= set(built.api_keys)


@settings(max_examples=60)
@given(environments)
def test_accepted_settings_give_an_app_that_answers(env: dict[str, str]) -> None:
    env = {**env, "GATEWAY_API_KEYS": "alice:alice-secret", "GATEWAY_PROVIDER": "mock"}
    for name in ("GATEWAY_KEY_MODELS", "GATEWAY_KEY_MONTHLY_TOKENS"):
        env.pop(name, None)
    try:
        built = Settings.from_env(env)
    except ConfigError:
        return
    # The database name is the one setting that would touch the disk.
    built = dataclasses.replace(built, db_path=":memory:", log_level="CRITICAL")
    with TestClient(create_app(built), raise_server_exceptions=False) as client:
        assert client.get("/healthz").status_code == 200
        body = {"messages": [{"role": "user", "content": "hi"}]}
        chat = client.post("/v1/chat", json=body, headers=ALICE)
        assert chat.status_code in (200, 413)
        assert client.get("/v1/usage", headers=ALICE).status_code == 200
        assert client.get("/metrics", headers={"Authorization": "Bearer x"}).status_code == 401


@pytest.mark.parametrize(
    "parser",
    [
        parse_api_keys,
        parse_key_models,
        parse_key_budgets,
        parse_models,
        parse_prices,
        parse_trusted_proxies,
    ],
)
@given(raw=shaped)
def test_each_list_parser_returns_or_raises_config_error(parser, raw: str) -> None:  # type: ignore[no-untyped-def]
    try:
        parser(raw)
    except ConfigError:
        pass


names = st.text(st.sampled_from("abcXYZ019-_."), min_size=1, max_size=8)
secrets = st.text(st.characters(codec="utf-8", exclude_characters=",:"), min_size=1, max_size=12)


@given(st.dictionaries(names, secrets.map(str.strip).filter(bool), max_size=6))
def test_api_keys_round_trip(keys: dict[str, str]) -> None:
    assume(len(set(keys.values())) == len(keys))
    raw = ",".join(f"{name}:{secret}" for name, secret in keys.items())
    assert parse_api_keys(raw) == keys


# --- rate limiter --------------------------------------------------------------------------

steps = st.lists(
    st.tuples(
        st.one_of(st.just(0.0), st.floats(0, 5), st.sampled_from([0.1, 0.2, 0.3, 1.0, 1 / 3])),
        st.sampled_from(["a", "b"]),
    ),
    max_size=60,
)


@given(
    capacity=st.one_of(st.integers(1, 6).map(float), st.floats(1, 6)),
    refill=st.one_of(st.just(0.0), st.floats(0, 4), st.sampled_from([0.1, 0.5, 1.0, 3.0])),
    steps=steps,
)
def test_limiter_never_allows_more_than_its_limit_in_any_window(
    capacity: float, refill: float, steps: list[tuple[float, str]]
) -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(capacity, refill, clock=clock)
    allowed: dict[str, list[float]] = {"a": [], "b": []}
    for wait, client in steps:
        clock.advance(wait)
        decision = limiter.check(client)
        assert 0 <= decision.remaining <= capacity
        if decision.allowed:
            assert decision.retry_after == 0.0
            allowed[client].append(clock.now)
        else:
            assert decision.retry_after > 0
    for times in allowed.values():
        for first in range(len(times)):
            for last in range(first, len(times)):
                window = times[last] - times[first]
                assert last - first + 1 <= capacity + refill * window + 1e-6


@given(
    capacity=st.integers(1, 6),
    refill=st.sampled_from([Fraction(0), Fraction(1, 4), Fraction(1, 2), Fraction(1), Fraction(3)]),
    waits=st.lists(st.integers(0, 16).map(lambda n: Fraction(n, 4)), max_size=60),
)
def test_limiter_agrees_with_an_exact_bucket(
    capacity: int, refill: Fraction, waits: list[Fraction]
) -> None:
    # Quarters are exact in binary floating point, so the two must agree exactly.
    clock = FakeClock()
    limiter = TokenBucketLimiter(capacity, float(refill), clock=clock)
    tokens = Fraction(capacity)
    for wait in waits:
        clock.advance(float(wait))
        tokens = min(Fraction(capacity), tokens + wait * refill)
        expected = tokens >= 1
        if expected:
            tokens -= 1
        decision = limiter.check("a")
        assert decision.allowed is expected
        assert decision.remaining == math.floor(tokens)


@given(
    capacity=st.integers(1, 5),
    refill=st.floats(0.01, 10),
    waits=st.lists(st.floats(0, 3), max_size=30),
)
def test_waiting_for_retry_after_is_always_enough(
    capacity: int, refill: float, waits: list[float]
) -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(capacity, refill, clock=clock)
    for wait in waits:
        clock.advance(wait)
        decision = limiter.check("a")
        if not decision.allowed:
            # What the HTTP layer sends: whole seconds, rounded up, at least one.
            clock.advance(max(1, math.ceil(decision.retry_after)))
            assert limiter.check("a").allowed


@given(
    capacity=st.integers(1, 5),
    refill=st.floats(0, 5),
    waits=st.lists(st.floats(0, 3), max_size=20),
)
def test_peek_predicts_check_and_spends_nothing(
    capacity: int, refill: float, waits: list[float]
) -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(capacity, refill, clock=clock)
    for wait in waits:
        clock.advance(wait)
        first, second = limiter.peek("a"), limiter.peek("a")
        assert first == second
        assert limiter.check("a").allowed is first.allowed


# --- cache key -----------------------------------------------------------------------------

text = st.text(st.characters(codec="utf-8"), max_size=20)
messages = st.lists(
    st.tuples(st.sampled_from(["system", "user", "assistant"]), text), min_size=1, max_size=4
)
key_inputs = st.tuples(
    st.sampled_from(["mock", "anthropic"]),
    text,
    messages,
    st.integers(1, 64_000),
    st.one_of(st.none(), text),
)


def _key(inputs: tuple[str, str, list[tuple[str, str]], int, str | None]) -> str:
    provider, model, msgs, max_tokens, client = inputs
    request = ProviderRequest(tuple(ProviderMessage(r, c) for r, c in msgs), max_tokens)
    return request_hash(provider, model, request, client=client)


@given(key_inputs, key_inputs)
def test_cache_keys_are_equal_exactly_when_the_requests_are(first, second) -> None:  # type: ignore[no-untyped-def]
    assert re.fullmatch(r"[0-9a-f]{64}", _key(first))
    assert _key(first) == _key(first)
    assert (_key(first) == _key(second)) is (first == second)


@given(key_inputs, st.data())
def test_changing_any_one_part_changes_the_cache_key(inputs, data) -> None:  # type: ignore[no-untyped-def]
    provider, model, msgs, max_tokens, client = inputs
    variants = [
        ("other", model, msgs, max_tokens, client),
        (provider, model + "x", msgs, max_tokens, client),
        (provider, model, msgs + [("user", "more")], max_tokens, client),
        (provider, model, msgs, max_tokens + 1, client),
        (provider, model, msgs, max_tokens, (client or "") + "x"),
        # Moving text from one message to the next must not collide.
        (provider, model, [(r, c + "|") for r, c in msgs], max_tokens, client),
        (provider, model, [("user" if r != "user" else "system", c) for r, c in msgs],
         max_tokens, client),
    ]
    changed = data.draw(st.sampled_from(variants))
    assert _key(changed) != _key(inputs)


@given(text.filter(bool), text.filter(bool))
def test_message_boundaries_are_part_of_the_cache_key(left: str, right: str) -> None:
    joined = ("mock", "m", [("user", left + right)], 10, None)
    split = ("mock", "m", [("user", left), ("user", right)], 10, None)
    assert _key(joined) != _key(split)


# --- request validation --------------------------------------------------------------------


@pytest.fixture(scope="module")
def gateway() -> Iterator[TestClient]:
    app = create_app(
        Settings(
            api_keys={"alice": "alice-secret"},
            db_path=":memory:",
            log_level="CRITICAL",
            rate_limit_capacity=1e12,
            models=frozenset({"mock-2"}),
            auth_failure_limit=0,
        ),
        provider=MockProvider(),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


json_values = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(-(10**20), 10**20),
        st.floats(allow_nan=False, allow_infinity=False),
        st.text(max_size=10),
        st.sampled_from(["user", "system", "assistant", "mock-1", "mock-2", "messages", "role"]),
    ),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3),
        st.dictionaries(
            st.one_of(
                st.sampled_from(["messages", "role", "content", "max_tokens", "model", "cache"]),
                st.text(max_size=5),
            ),
            inner,
            max_size=4,
        ),
    ),
    max_leaves=12,
)


def _no_echo(response, sent: bytes) -> None:  # type: ignore[no-untyped-def]
    assert response.status_code in (200, 403, 422), response.text
    payload = response.json()
    if response.status_code == 422:
        assert isinstance(payload["detail"], list) and payload["detail"]
        for error in payload["detail"]:
            assert set(error) == {"type", "loc", "msg"}
        # Where and why, but never megabytes of what was sent.
        assert len(response.content) < 4000 + 40 * len(payload["detail"])


@given(st.binary(max_size=200))
def test_any_bytes_are_answered_without_a_server_error(gateway: TestClient, raw: bytes) -> None:
    _no_echo(gateway.post("/v1/chat", content=raw, headers=ALICE), raw)


@given(json_values)
def test_any_json_is_answered_without_a_server_error(gateway: TestClient, value: object) -> None:
    raw = json.dumps(value).encode()
    _no_echo(gateway.post("/v1/chat", content=raw, headers=ALICE), raw)


valid_bodies = st.fixed_dictionaries(
    {
        "messages": st.lists(
            st.fixed_dictionaries(
                {
                    "role": st.sampled_from(["system", "user", "assistant"]),
                    "content": st.text(st.characters(codec="utf-8"), min_size=1, max_size=30),
                }
            ),
            min_size=1,
            max_size=4,
        )
    },
    optional={
        "max_tokens": st.integers(1, 64_000),
        "model": st.sampled_from(["mock-1", "mock-2"]),
        "cache": st.booleans(),
    },
)


@given(valid_bodies)
def test_every_valid_body_is_accepted_and_answered_the_same_way_twice(
    gateway: TestClient, body: dict[str, object]
) -> None:
    first = gateway.post("/v1/chat", json=body, headers=ALICE)
    # The same request, written differently: other key order, other spacing.
    reordered = json.dumps(dict(reversed(list(body.items()))), indent=3).encode()
    second = gateway.post("/v1/chat", content=reordered, headers=ALICE)
    assert first.status_code == second.status_code == 200
    one, two = first.json(), second.json()
    assert one["model"] == body.get("model", "mock-1")
    assert one["content"].startswith("[mock]")
    assert (one["content"], one["usage"]) == (two["content"], two["usage"])
    cacheable = body.get("cache", True) and one["finish_reason"] == "end_turn"
    assert two["cached"] is bool(cacheable)


@given(st.text(st.sampled_from("0123456789-:TZ+. Ww"), max_size=40) | st.text(max_size=20))
def test_any_since_value_is_answered_without_a_server_error(
    gateway: TestClient, since: str
) -> None:
    response = gateway.get("/v1/usage", params={"since": since}, headers=ALICE)
    assert response.status_code in (200, 422), response.text
    if response.status_code == 200:
        assert response.json()["since"].endswith("+00:00")


@given(st.text(st.sampled_from("0123456789"), min_size=1, max_size=40), st.integers(1, 10**12))
def test_declared_length_check_agrees_with_plain_comparison(digits: str, limit: int) -> None:
    middleware = BodyLimitMiddleware(app=None, max_bytes=limit)  # type: ignore[arg-type]
    assert middleware._over_limit(digits) is (int(digits) > limit)


@given(st.one_of(st.none(), st.text(max_size=80)))
def test_request_ids_are_always_safe(incoming: str | None) -> None:
    resolved = resolve_request_id(incoming)
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,64}", resolved)
    if incoming is not None and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", incoming):
        assert resolved == incoming


# --- trusted proxies -----------------------------------------------------------------------

addresses = st.one_of(
    st.ip_addresses().map(str),
    st.sampled_from(["10.0.0.5", "10.0.0.9", "192.168.1.1", "::1", "unknown", "", " "]),
    st.text(max_size=20),
)
trusted_lists = st.lists(
    st.sampled_from(["10.0.0.5", "10.0.0.0/8", "::1", "192.168.0.0/16", "fd00::/8"]),
    max_size=3,
    unique=True,
).map(lambda items: parse_trusted_proxies(",".join(items)))
headers = st.lists(st.lists(addresses, max_size=4).map(", ".join), max_size=3)


@given(st.one_of(st.none(), addresses), headers, trusted_lists)
def test_client_address_never_raises_and_is_bounded(peer, values, trusted) -> None:  # type: ignore[no-untyped-def]
    result = client_address(peer, values, trusted)
    assert 0 < len(result) <= 64
    assert result == result.strip()


@given(st.ip_addresses().map(str), headers, headers, trusted_lists)
def test_header_from_an_untrusted_peer_changes_nothing(peer, one, two, trusted) -> None:  # type: ignore[no-untyped-def]
    assume(client_address(peer, [], trusted) == client_address(peer, ["10.0.0.5"], ()))
    from ipaddress import ip_address

    address = ip_address(peer)
    mapped = getattr(address, "ipv4_mapped", None) or address
    assume(not any(mapped.version == net.version and mapped in net for net in trusted))
    assert client_address(peer, one, trusted) == client_address(peer, two, trusted)


@given(st.ip_addresses(v=4).map(str), headers)
def test_entries_left_of_the_real_caller_are_never_believed(caller: str, forged) -> None:  # type: ignore[no-untyped-def]
    trusted = parse_trusted_proxies("10.0.0.0/8")
    assume(not caller.startswith("10."))
    honest = client_address("10.0.0.5", [caller], trusted)
    assert client_address("10.0.0.5", [*forged, caller], trusted) == honest
    assert client_address("10.0.0.5", [*forged, f"{caller}, 10.0.0.9"], trusted) == honest
