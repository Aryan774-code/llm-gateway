"""``GATEWAY_TRUSTED_PROXIES``: whose ``X-Forwarded-For`` the failed-login limit believes."""

from __future__ import annotations

import logging
from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_gateway.config import ConfigError, Settings, parse_trusted_proxies
from llm_gateway.proxy import client_address

from .conftest import ALICE

PROXY = "10.0.0.5"
WRONG = {"Authorization": "Bearer not-a-key"}


nets = parse_trusted_proxies


# --- parsing ------------------------------------------------------------------------------


def test_default_is_empty() -> None:
    assert Settings.from_env({}).trusted_proxies == ()
    assert parse_trusted_proxies("") == ()
    assert parse_trusted_proxies(" , ") == ()


def test_addresses_and_networks_are_accepted() -> None:
    parsed = parse_trusted_proxies("10.0.0.5, 192.168.0.0/24 ,::1,fd00::/8")
    assert [str(net) for net in parsed] == [
        "10.0.0.5/32",
        "192.168.0.0/24",
        "::1/128",
        "fd00::/8",
    ]


def test_an_ipv4_address_written_as_ipv6_is_the_ipv4_address() -> None:
    parsed = parse_trusted_proxies(
        "::ffff:10.0.0.5,::ffff:192.168.0.0/120,::ffff:a00:0/104,::/0,::fffe:0:0/96"
    )
    assert [str(net) for net in parsed] == [
        "10.0.0.5/32",
        "192.168.0.0/24",
        "10.0.0.0/8",
        "::/0",
        "::fffe:0:0/96",
    ]
    for peer in ("10.0.0.5", "::ffff:10.0.0.5"):  # a server on :: reports the second form
        assert client_address(peer, ["198.51.100.7"], nets("::ffff:10.0.0.5")) == "198.51.100.7"
    assert client_address("10.0.0.6", ["198.51.100.7"], nets("::ffff:10.0.0.5")) == "10.0.0.6"


@pytest.mark.parametrize("raw", ["proxy.internal", "10.0.0.5/40", "10.0.0.5/24", "*", "1.2.3"])
def test_anything_else_is_a_configuration_error(raw: str) -> None:
    with pytest.raises(ConfigError, match="GATEWAY_TRUSTED_PROXIES"):
        parse_trusted_proxies(raw)


def test_from_env_reads_the_variable() -> None:
    settings = Settings.from_env({"GATEWAY_TRUSTED_PROXIES": "10.0.0.5"})
    assert [str(net) for net in settings.trusted_proxies] == ["10.0.0.5/32"]


# --- the pure function --------------------------------------------------------------------


def test_header_is_ignored_when_nothing_is_trusted() -> None:
    assert client_address("203.0.113.9", ["1.2.3.4"], ()) == "203.0.113.9"


def test_header_from_an_untrusted_peer_is_ignored() -> None:
    assert client_address("203.0.113.9", ["1.2.3.4"], nets(PROXY)) == "203.0.113.9"


def test_trusted_peer_gives_the_address_it_added() -> None:
    assert client_address(PROXY, ["198.51.100.7"], nets(PROXY)) == "198.51.100.7"


def test_only_the_entry_added_by_the_trusted_proxy_is_believed() -> None:
    # The caller wrote "1.1.1.1" itself; the proxy appended the caller's real address.
    assert client_address(PROXY, ["1.1.1.1, 198.51.100.7"], nets(PROXY)) == "198.51.100.7"


def test_a_chain_of_trusted_proxies_is_walked_from_the_right() -> None:
    trusted = nets("10.0.0.0/8")
    assert client_address("10.0.0.5", ["6.6.6.6, 198.51.100.7, 10.0.0.9"], trusted) == (
        "198.51.100.7"
    )


def test_repeated_headers_are_read_as_one_list() -> None:
    assert client_address(PROXY, ["1.1.1.1", "198.51.100.7"], nets(PROXY)) == "198.51.100.7"


def test_all_trusted_or_empty_falls_back_to_the_peer() -> None:
    trusted = nets("10.0.0.0/8")
    assert client_address("10.0.0.5", [], trusted) == "10.0.0.5"
    assert client_address("10.0.0.5", [" , "], trusted) == "10.0.0.5"
    assert client_address("10.0.0.5", ["10.0.0.7, 10.0.0.9"], trusted) == "10.0.0.7"


def test_ports_brackets_and_case_are_normalised() -> None:
    trusted = nets(f"{PROXY},::1")
    assert client_address(PROXY, ["198.51.100.7:4711"], trusted) == "198.51.100.7"
    assert client_address(PROXY, ["[2001:DB8::1]:4711"], trusted) == "2001:db8::1"
    assert client_address("::1", ["2001:DB8:0::1"], trusted) == "2001:db8::1"
    # An IPv4 peer reported in its IPv6-mapped form is still the same proxy.
    assert client_address(f"::ffff:{PROXY}", ["198.51.100.7"], trusted) == "198.51.100.7"


def test_garbage_from_a_trusted_proxy_is_kept_short_and_never_raises() -> None:
    address = client_address(PROXY, ["x" * 5000], nets(PROXY))
    assert len(address) <= 64
    assert client_address(PROXY, ["unknown"], nets(PROXY)) == "unknown"
    assert client_address("not-an-address", ["1.2.3.4"], nets(PROXY)) == "not-an-address"
    assert client_address(None, ["1.2.3.4"], nets(PROXY)) == "unknown"


# --- through the HTTP API -----------------------------------------------------------------


def exhaust(client: TestClient, forwarded_for: str | None, limit: int = 2) -> None:
    headers = dict(WRONG)
    if forwarded_for is not None:
        headers["X-Forwarded-For"] = forwarded_for
    for _ in range(limit):
        assert client.get("/v1/usage", headers=headers).status_code == 401
    assert client.get("/v1/usage", headers=headers).status_code == 429


def test_forged_header_from_an_untrusted_address_is_not_believed(
    make_app: Callable[..., FastAPI],
) -> None:
    app = make_app(auth_failure_limit=2, trusted_proxies=parse_trusted_proxies(PROXY))
    with TestClient(app, client=("203.0.113.9", 50000)) as client:
        exhaust(client, "1.1.1.1")
        # A new made-up address each time does not open a new allowance...
        for forged in ("2.2.2.2", "3.3.3.3", PROXY):
            response = client.get("/v1/usage", headers={**WRONG, "X-Forwarded-For": forged})
            assert response.status_code == 429
        # ...and the lock-out sticks to the connecting address, header or no header.
        assert client.get("/v1/usage", headers=ALICE).status_code == 429


def test_header_is_ignored_by_default(make_app: Callable[..., FastAPI]) -> None:
    with TestClient(make_app(auth_failure_limit=2), client=(PROXY, 50000)) as client:
        exhaust(client, "1.1.1.1")
        response = client.get("/v1/usage", headers={**ALICE, "X-Forwarded-For": "2.2.2.2"})
        assert response.status_code == 429


def test_callers_behind_a_trusted_proxy_get_separate_allowances(
    make_app: Callable[..., FastAPI],
) -> None:
    app = make_app(auth_failure_limit=2, trusted_proxies=parse_trusted_proxies(PROXY))
    with TestClient(app, client=(PROXY, 50000)) as client:
        exhaust(client, "198.51.100.7")
        # Another caller through the same proxy is not affected.
        other = {**ALICE, "X-Forwarded-For": "198.51.100.8"}
        assert client.get("/v1/usage", headers=other).status_code == 200
        # The noisy caller cannot escape by prepending addresses of its own.
        forged = {**ALICE, "X-Forwarded-For": "9.9.9.9, 198.51.100.7"}
        assert client.get("/v1/usage", headers=forged).status_code == 429


def test_lock_out_log_names_the_resolved_source(
    make_app: Callable[..., FastAPI], caplog: pytest.LogCaptureFixture
) -> None:
    app = make_app(auth_failure_limit=1, trusted_proxies=parse_trusted_proxies(PROXY))
    logger = logging.getLogger("llm_gateway")
    logger.addHandler(caplog.handler)  # the gateway logger does not propagate
    try:
        with TestClient(app, client=(PROXY, 50000)) as client:
            exhaust(client, "198.51.100.7", limit=1)
    finally:
        logger.removeHandler(caplog.handler)
    locked = [r for r in caplog.records if r.getMessage() == "auth.locked_out"]
    assert [r.source for r in locked] == ["198.51.100.7"]  # type: ignore[attr-defined]
