"""Checks that need no funded wallet and no chain.

    pip install -e ".[all,dev]"
    pytest
"""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

import cabalspy_x402 as m
from cabalspy_x402 import SpendLimitError, SpendTracker, parse_usd, price_of, read_price


def b64(obj: dict) -> str:
    return base64.b64encode(json.dumps(obj).encode()).decode()


def priced_v2(*base_units: int) -> httpx.Response:
    """What a v2 server sends: the terms only in the PAYMENT-REQUIRED header."""
    terms = {"x402Version": 2, "accepts": [{"scheme": "exact", "amount": str(a)} for a in base_units]}
    return httpx.Response(402, headers={"payment-required": b64(terms)}, json={})


def priced_v1(base_units: int) -> httpx.Response:
    return httpx.Response(402, json={"accepts": [{"maxAmountRequired": str(base_units)}]})


# ── price parsing ────────────────────────────────────────────────────────────


def test_parse_usd_reads_the_usual_forms():
    assert parse_usd("$0.01") == 0.01
    assert parse_usd(" $1,250.50 ") == 1250.5
    assert parse_usd(0.01) == 0.01


def test_parse_usd_rejects_text_and_negatives():
    with pytest.raises(TypeError):
        parse_usd("free")
    with pytest.raises(TypeError):
        parse_usd("-1")


# ── spend limits ─────────────────────────────────────────────────────────────


def test_per_call_limit_refuses_a_call_priced_above_it():
    with pytest.raises(SpendLimitError) as err:
        SpendTracker(0.10, 10).authorise(0.50, "u")
    assert err.value.kind == "per-call"


def test_total_limit_refuses_once_the_budget_would_be_exceeded():
    tracker = SpendTracker(0.10, 0.02)
    tracker.record(m.PaymentRecord("", 0.015, None, None, "u"))
    with pytest.raises(SpendLimitError) as err:
        tracker.authorise(0.01, "u")
    assert err.value.kind == "total"


def test_an_unreadable_price_is_refused_rather_than_paid_blind():
    with pytest.raises(SpendLimitError) as err:
        SpendTracker(0.10, 10).authorise(None, "u")
    assert err.value.kind == "unpriced"


def test_an_unreadable_price_is_allowed_only_with_both_limits_off():
    SpendTracker(float("inf"), float("inf")).authorise(None, "u")


# ── reading x402 v2 ──────────────────────────────────────────────────────────


def test_read_price_reads_the_v2_header():
    assert read_price(priced_v2(10_000)) == 0.01


def test_read_price_takes_the_highest_offered_amount():
    assert read_price(priced_v2(10_000, 250_000, 20_000)) == 0.25


def test_read_price_falls_back_to_a_v1_body():
    assert read_price(priced_v1(50_000)) == 0.05


def test_read_price_returns_none_without_a_price():
    assert read_price(httpx.Response(402, json={})) is None
    assert read_price(httpx.Response(402, content=b"not json")) is None


def test_price_of_still_reads_a_plain_body():
    assert price_of({"accepts": [{"amount": "10000"}]}) == 0.01


def test_receipt_reads_the_v2_header_and_counts_the_checked_price():
    receipt = b64({"success": True, "transaction": "0xabc", "network": "eip155:8453"})
    record = m._read_receipt(httpx.Response(200, headers={"payment-response": receipt}), "u", 0.01)
    assert record.transaction == "0xabc"
    assert record.network == "eip155:8453"
    assert record.amount_usd == 0.01  # v2 receipts carry no amount


def test_a_v2_payment_counts_toward_the_total_limit():
    tracker = SpendTracker(0.10, 0.015)
    tracker.record(m._read_receipt(httpx.Response(200), "u", 0.01))
    with pytest.raises(SpendLimitError) as err:
        tracker.authorise(0.01, "u")
    assert err.value.kind == "total"


# ── the guarded client against a v2 server ───────────────────────────────────


@pytest.fixture
def evm_signer():
    from eth_account import Account
    from x402.mechanisms.evm.signers import EthAccountSigner

    return EthAccountSigner(Account.create())  # unfunded; must never be needed


def _guarded(monkeypatch, handler, signer, **limits):
    """The real guarded async client, with the probe answered by `handler`."""
    # Import before patching: x402HttpxClient subclasses httpx.AsyncClient.
    import x402.http.clients.httpx  # noqa: F401

    original = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        return original(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", fake_client)
    payer, _ = m.create_payment_client(evm_signer=signer, networks=["base"])
    tracker = SpendTracker(**limits)
    return m._wrap_httpx(payer, tracker, None), tracker


def test_a_v2_402_above_the_limit_is_refused_before_signing(monkeypatch, evm_signer):
    calls = []

    def handler(request):
        calls.append(request)
        return priced_v2(500_000)

    client, tracker = _guarded(monkeypatch, handler, evm_signer, max_per_call_usd=0.10)
    with pytest.raises(SpendLimitError) as err:
        asyncio.run(client.get("https://api.example/v1/paid"))
    assert err.value.kind == "per-call"
    assert len(calls) == 1, "only the price probe went out"
    assert tracker.spent_usd == 0


def test_non_402_responses_pass_through_and_cost_nothing(monkeypatch, evm_signer):
    client, tracker = _guarded(
        monkeypatch, lambda r: httpx.Response(200, json={"ok": True}), evm_signer
    )
    res = asyncio.run(client.get("https://api.example/v1/free"))
    assert res.status_code == 200 and res.json() == {"ok": True}
    assert tracker.summary()["calls"] == 0


def test_version_is_semver():
    parts = m.__version__.split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts)


def test_the_async_quick_start_works_as_written(evm_signer):
    """create_async_client is not a coroutine: ``async with``, without ``await``."""

    async def run():
        async with m.create_async_client(evm_signer=evm_signer, networks=["base"]) as cabalspy:
            return cabalspy.x402.summary()["calls"]

    assert asyncio.run(run()) == 0


def test_deployers_and_calls_are_there(evm_signer):
    client = m.create_client(evm_signer=evm_signer, networks=["base"])
    assert client.tokens.deployer and client.deployers.profile and client.deployers.feed
    assert client.calls.list
