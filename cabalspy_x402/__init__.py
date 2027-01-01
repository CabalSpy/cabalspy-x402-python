"""cabalspy-x402 — pay-per-call access to the CabalSpy API.

Lets an AI agent query labeled wallets, token deployers and curated calls on Solana,
BNB Chain, Base, Ethereum, Robinhood Chain and Elysium by paying in USDC per request.
No account, no signup, no API key — the agent's wallet is the credential.

    from cabalspy_x402 import create_client

    cabalspy = create_client(svm_signer=signer, max_spend_total="$5.00")
    wallet = cabalspy.wallets.lookup("As7HjL7dzzv...")
    print(cabalspy.x402.summary())

The returned object is a full ``cabalspy`` client: every endpoint, every type,
every error class. Only the payment differs.

── WHY THE SPEND LIMITS EXIST ────────────────────────────────────────────────
A funded wallet handed to an autonomous agent is a standing authorisation to
spend. An agent in a retry loop against a paid endpoint will drain it, and the
x402 client libraries do not cap this on their own. Both limits are on by
default for that reason: unbounded spending has to be asked for, not discovered
afterwards.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from cabalspy import AsyncCabalSpy, CabalSpy

__version__ = "0.2.2"

__all__ = [
    "__version__",
    "create_client",
    "create_async_client",
    "create_payment_client",
    "SpendTracker",
    "SpendLimitError",
    "PaymentRecord",
    "parse_usd",
    "price_of",
    "read_price",
    "NETWORKS",
    "CabalSpy",
    "AsyncCabalSpy",
]

#: Networks CabalSpy accepts payment on, as CAIP-2.
#:
#: Solana's identifier is the chain's genesis hash, not the word "mainnet".
#: Registering ``solana:mainnet`` looks right and silently never matches,
#: because the server offers the genesis-hash form.
NETWORKS: dict[str, str] = {
    "solana": "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp",
    "solana-devnet": "solana:EtWTRABZaYq6iMfeYKouRu166VU2xqa1",
    "base": "eip155:8453",
    "polygon": "eip155:137",
    "arbitrum": "eip155:42161",
}

_EVM_NETWORKS = {"base", "polygon", "arbitrum"}
_DEFAULT_NETWORKS = ["solana", "base", "polygon", "arbitrum"]

#: USDC has six decimals everywhere x402 settles.
_USDC_DECIMALS = 1_000_000


class SpendLimitError(RuntimeError):
    """Raised before signing when a payment would breach a configured limit."""

    def __init__(self, kind: str, amount_usd: float, limit_usd: float, message: str) -> None:
        super().__init__(message)
        #: ``"per-call"``, ``"total"``, or ``"unpriced"`` when the server asked
        #: for payment without a readable price.
        self.kind = kind
        self.amount_usd = amount_usd
        self.limit_usd = limit_usd


@dataclass
class PaymentRecord:
    """One payment this process made."""

    at: str
    amount_usd: float | None
    transaction: str | None
    network: str | None
    url: str


def parse_usd(value: str | float | int) -> float:
    """Parses ``"$0.01"``, ``"0.01"`` or ``0.01`` into dollars."""
    if isinstance(value, (int, float)):
        parsed = float(value)
    else:
        cleaned = str(value).strip().lstrip("$").replace(",", "")
        try:
            parsed = float(cleaned)
        except ValueError as exc:
            raise TypeError(f"Not a usable amount: {value!r}") from exc
    if parsed < 0 or parsed != parsed:  # NaN
        raise TypeError(f"Not a usable amount: {value!r}")
    return parsed


@dataclass
class SpendTracker:
    """Tracks spending and refuses to go over budget.

    Kept separate from the transport so it can be inspected and tested on its
    own, and so a caller can read ``spent_usd`` at any time.
    """

    max_per_call_usd: float = 0.10
    max_total_usd: float = 10.00
    spent_usd: float = 0.0
    payments: list[PaymentRecord] = field(default_factory=list)

    def authorise(self, price_usd: float | None, url: str) -> None:
        """Raises when a proposed payment would breach either limit."""
        if price_usd is None:
            # A price that cannot be read is a price that cannot be checked.
            # Signing anyway would let any server take any amount, so refuse,
            # unless the caller has deliberately switched both limits off.
            if self.max_per_call_usd == float("inf") and self.max_total_usd == float("inf"):
                return
            raise SpendLimitError(
                "unpriced", self.spent_usd, self.max_per_call_usd,
                f"{url} asks for payment, but its price could not be read, so the "
                f"spend limits cannot be checked. Nothing was signed.",
            )
        if price_usd > self.max_per_call_usd:
            raise SpendLimitError(
                "per-call", price_usd, self.max_per_call_usd,
                f"{url} asks for ${price_usd:.4f}, above the per-call limit of "
                f"${self.max_per_call_usd:.4f}. Raise max_spend_per_call if that is expected.",
            )
        if self.spent_usd + price_usd > self.max_total_usd:
            raise SpendLimitError(
                "total", self.spent_usd, self.max_total_usd,
                f"Paying ${price_usd:.4f} would take total spend to "
                f"${self.spent_usd + price_usd:.4f}, past the limit of "
                f"${self.max_total_usd:.2f}. Raise max_spend_total or start a new client.",
            )

    def record(self, payment: PaymentRecord) -> None:
        self.payments.append(payment)
        if payment.amount_usd is not None:
            self.spent_usd += payment.amount_usd

    def summary(self) -> dict[str, Any]:
        """What has been spent, and what is left."""
        return {
            "calls": len(self.payments),
            "spent_usd": round(self.spent_usd, 6),
            "remaining_usd": round(max(0.0, self.max_total_usd - self.spent_usd), 6),
        }


def price_of(body: Any) -> float | None:
    """Reads the price out of a 402 terms object, or None when it cannot be read.

    Takes the highest amount across the offered networks, not the first: the
    payment layer picks the network, and the limit has to hold whichever one it
    picks. v2 calls the field ``amount``, v1 ``maxAmountRequired``.
    """
    try:
        accepts = body.get("accepts") if isinstance(body, dict) else None
        if not accepts:
            return None
        highest: float | None = None
        for option in accepts:
            raw = option.get("amount") or option.get("maxAmountRequired")
            if raw is None:
                continue
            usd = float(raw) / _USDC_DECIMALS
            if usd == usd and (highest is None or usd > highest):  # skip NaN
                highest = usd
        return highest
    except Exception:
        return None


def _decode_header(value: str | None) -> dict | None:
    """Decodes a base64 JSON header, or returns None."""
    if not value:
        return None
    try:
        decoded = json.loads(base64.b64decode(value.strip()))
        return decoded if isinstance(decoded, dict) else None
    except Exception:
        return None


def read_price(response: Any) -> float | None:
    """Reads the price out of a 402 response, or None when it cannot be read.

    x402 v2 puts the terms in the base64 ``PAYMENT-REQUIRED`` header; v1
    servers put them in the body. The header is checked first, the body second.
    Only reading the body made every v2 price unreadable, and an unreadable
    price used to mean no limit at all.
    """
    price = price_of(_decode_header(response.headers.get("payment-required")))
    if price is not None:
        return price
    try:
        return price_of(response.json())
    except Exception:
        return None


def _register_schemes(
    client: Any,
    networks: list[str],
    svm_signer: Any,
    evm_signer: Any,
    rpc_url: str | None,
) -> list[str]:
    """Registers one payment scheme per network that has a matching signer."""
    registered: list[str] = []
    for network in networks:
        caip2 = NETWORKS.get(network, network)
        is_evm = network in _EVM_NETWORKS or caip2.startswith("eip155")
        signer = evm_signer if is_evm else svm_signer
        if signer is None:
            continue  # no signer for that family, so do not offer it
        try:
            if is_evm:
                from x402.mechanisms.evm.exact import ExactEvmClientScheme

                client.register(caip2, ExactEvmClientScheme(signer))
            else:
                from x402.mechanisms.svm.exact import ExactSvmClientScheme

                kwargs = {"rpc_url": rpc_url} if rpc_url else {}
                client.register(caip2, ExactSvmClientScheme(signer, **kwargs))
            registered.append(network)
        except ImportError as exc:
            raise ImportError(
                f"{network} needs an extra package: "
                f'pip install "x402[svm]" or "x402[evm]" ({exc})'
            ) from exc
    return registered


def create_payment_client(
    *,
    svm_signer: Any = None,
    evm_signer: Any = None,
    networks: list[str] | None = None,
    rpc_url: str | None = None,
) -> tuple[Any, list[str]]:
    """Builds a configured x402 client and reports which networks it can pay on.

    Use this when you want the payment behaviour but not the CabalSpy client —
    for any other x402 endpoint, or to wire it into your own HTTP layer.
    """
    from x402.client import x402Client

    wanted = networks or _DEFAULT_NETWORKS
    payer = x402Client()
    registered = _register_schemes(payer, wanted, svm_signer, evm_signer, rpc_url)
    if not registered:
        raise TypeError(
            "No signer supplied. Pass svm_signer= for Solana, evm_signer= for Base, "
            "Polygon and Arbitrum, or both."
        )
    return payer, registered


def _wrap_httpx(payer: Any, tracker: SpendTracker, on_payment: Callable | None) -> Any:
    """An httpx client that pays for 402 responses, within the given limits."""
    import httpx
    from x402.http.clients.httpx import x402HttpxClient

    paying = x402HttpxClient(payer)
    plain = httpx.AsyncClient(timeout=45.0)

    class GuardedClient:
        """Asks first, without paying, so the price can be checked against the
        limits before the wallet is ever asked to sign."""

        async def request(self, method: str, url: str, **kwargs: Any) -> Any:
            probe = await plain.request(method, url, **kwargs)
            if probe.status_code != 402:
                return probe
            price = read_price(probe)
            tracker.authorise(price, str(url))
            paid = await paying.request(method, url, **kwargs)
            if paid.status_code < 400:
                record = _read_receipt(paid, str(url), price)
                tracker.record(record)
                if on_payment:
                    on_payment(record)
            return paid

        async def get(self, url: str, **kwargs: Any) -> Any:
            return await self.request("GET", url, **kwargs)

        async def post(self, url: str, **kwargs: Any) -> Any:
            return await self.request("POST", url, **kwargs)

        async def aclose(self) -> None:
            await plain.aclose()
            close = getattr(paying, "aclose", None)
            if close:
                await close()

    return GuardedClient()


def _read_receipt(response: Any, url: str, price_usd: float | None = None) -> PaymentRecord:
    """Reads the settlement receipt, tolerating one that cannot be decoded.

    A receipt that fails to parse must not fail the request: the data was
    delivered and the payment settled. It only means this record is thinner.

    v2 receipts (``PAYMENT-RESPONSE``) carry no amount. The price checked before
    signing is what was paid, so it fills the gap; without it no v2 payment was
    ever counted and ``max_spend_total`` could not hold.
    """
    amount_usd = transaction = network = None
    try:
        header = response.headers.get("payment-response") or response.headers.get(
            "x-payment-response"
        )
        if header:
            from x402.http.utils import decode_payment_response_header

            decoded = decode_payment_response_header(header)
            if isinstance(decoded, dict):
                data = decoded
            elif hasattr(decoded, "model_dump"):
                data = decoded.model_dump()
            else:
                data = decoded.__dict__
            transaction = data.get("transaction")
            network = data.get("network")
            raw = data.get("amount") or data.get("value")
            if raw is not None:
                amount_usd = float(raw) / _USDC_DECIMALS
    except Exception:
        pass
    return PaymentRecord(
        at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        amount_usd=amount_usd if amount_usd is not None else price_usd,
        transaction=transaction,
        network=network,
        url=url,
    )


def create_async_client(
    *,
    svm_signer: Any = None,
    evm_signer: Any = None,
    networks: list[str] | None = None,
    max_spend_per_call: str | float = "$0.10",
    max_spend_total: str | float = "$10.00",
    on_payment: Callable[[PaymentRecord], None] | None = None,
    rpc_url: str | None = None,
    **cabalspy_options: Any,
) -> AsyncCabalSpy:
    """An async CabalSpy client that pays per call.

    Everything the ``cabalspy`` package offers, with an agent's wallet in place
    of an API key. Read ``client.x402.summary()`` to see what has been spent.
    """
    payer, _registered = create_payment_client(
        svm_signer=svm_signer, evm_signer=evm_signer, networks=networks, rpc_url=rpc_url
    )
    tracker = SpendTracker(parse_usd(max_spend_per_call), parse_usd(max_spend_total))
    http = _wrap_httpx(payer, tracker, on_payment)

    client = AsyncCabalSpy(http_client=http, **cabalspy_options)
    client.x402 = tracker  # type: ignore[attr-defined]
    return client


def create_client(
    *,
    svm_signer: Any = None,
    evm_signer: Any = None,
    networks: list[str] | None = None,
    max_spend_per_call: str | float = "$0.10",
    max_spend_total: str | float = "$10.00",
    on_payment: Callable[[PaymentRecord], None] | None = None,
    rpc_url: str | None = None,
    **cabalspy_options: Any,
) -> CabalSpy:
    """A synchronous CabalSpy client that pays per call.

    For scripts and notebooks. Agents that already run an event loop should use
    :func:`create_async_client`.
    """
    from x402.client import x402ClientSync
    from x402.http.clients.requests import x402_requests

    wanted = networks or _DEFAULT_NETWORKS
    payer = x402ClientSync()
    registered = _register_schemes(payer, wanted, svm_signer, evm_signer, rpc_url)
    if not registered:
        raise TypeError(
            "No signer supplied. Pass svm_signer= for Solana, evm_signer= for Base, "
            "Polygon and Arbitrum, or both."
        )

    tracker = SpendTracker(parse_usd(max_spend_per_call), parse_usd(max_spend_total))
    session = x402_requests(payer)

    import requests as _requests

    plain = _requests.Session()

    class GuardedSession:
        """Mirrors the httpx surface the SDK uses, over a requests session."""

        def request(self, method: str, url: str, params=None, json=None, headers=None):
            probe = plain.request(method, url, params=params, json=json, headers=headers)
            if probe.status_code != 402:
                return _Adapted(probe)
            price = read_price(probe)
            tracker.authorise(price, url)
            paid = session.request(method, url, params=params, json=json, headers=headers)
            if paid.status_code < 400:
                record = _read_receipt(paid, url, price)
                tracker.record(record)
                if on_payment:
                    on_payment(record)
            return _Adapted(paid)

        def close(self) -> None:
            plain.close()
            session.close()

    client = CabalSpy(http_client=GuardedSession(), **cabalspy_options)
    client.x402 = tracker  # type: ignore[attr-defined]
    return client


class _Adapted:
    """Presents a requests response with the few attributes the SDK reads.

    The SDK speaks httpx; requests names two things differently. Adapting here
    keeps that difference out of the SDK, which should not know how it is being
    driven.
    """

    def __init__(self, response: Any) -> None:
        self._r = response
        self.status_code = response.status_code
        self.headers = response.headers
        self.content = response.content

    def json(self) -> Any:
        return self._r.json()
