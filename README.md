# CabalSpy x402 client for Python: pay-per-request crypto wallet data for AI agents

**AI agents pay $0.01 in USDC per request and get on-chain wallet data. No account, no API key: the wallet is the credential.** This is the official x402 client for [CabalSpy](https://www.cabalspy.xyz/), the labeled wallet API: KOLs, smart money, whales, token deployers (devs), snipers and insiders on **Solana, BNB Chain, Base, Ethereum, Robinhood Chain and Elysium**.

```bash
pip install "cabalspy-x402[all]"
```

## Quick start

```python
from cabalspy_x402 import create_client

cabalspy = create_client(
    svm_signer=signer,             # Solana
    max_spend_total="$5.00",       # hard cap for this process
)

wallet = cabalspy.wallets.lookup("As7HjL7dzzvbRbaD3WCun47robib2kmAKRXMvjHkSMB5")
print(wallet["name"], wallet["type"])          # Otta kol

print(cabalspy.x402.summary())
# {'calls': 1, 'spent_usd': 0.01, 'remaining_usd': 4.99}
```

The returned object is a full [`cabalspy`](https://pypi.org/project/cabalspy/) client: every endpoint, every type, every error class. Only the payment differs.

For agents that already run an event loop:

```python
from cabalspy_x402 import create_async_client

async with create_async_client(svm_signer=signer) as cabalspy:
    signals = await cabalspy.signals.list(blockchain="solana", type="kol", mode="cluster")
```

## Spend limits are on by default

A funded wallet handed to an autonomous agent is a standing authorisation to spend. An agent in a retry loop against a paid endpoint will drain it, and the generic x402 client libraries do not cap this.

So both limits are on unless you turn them off:

| Option | Default | Effect |
|---|---|---|
| `max_spend_per_call` | `$0.10` | refuses any single call priced above it |
| `max_spend_total` | `$10.00` | refuses further calls once reached |

The price is read from the 402 response (the x402 v2 `PAYMENT-REQUIRED` header, or a v1 body) and checked **before the wallet signs anything**. When several networks are offered, the highest price counts. A server asking for more than expected is refused without spending a cent, and so is one whose price cannot be read at all (`err.kind == "unpriced"`, allowed only when both limits are `float("inf")`).

```python
from cabalspy_x402 import SpendLimitError

try:
    cabalspy.signals.list(blockchain="solana", type="kol", mode="cluster")
except SpendLimitError as err:
    print(err.kind, err.amount_usd, err.limit_usd)   # 'total' 9.99 10.0
```

## Which chains you can pay on

CabalSpy accepts payment on **Solana, Base, Polygon and Arbitrum**, and offers all of them in the same response. Register whichever you hold USDC on:

```python
create_client(svm_signer=solana_signer)                  # Solana only
create_client(evm_signer=evm_signer)                     # Base, Polygon, Arbitrum
create_client(svm_signer=..., evm_signer=...)            # all four, recommended
create_client(svm_signer=..., networks=["solana"])       # restrict deliberately
```

Registering more than one is worth it. The server offers every chain at once, and a client that can only pay on one is turned away whenever that chain has a problem.

The payment chain has nothing to do with the data: a question about a Base wallet can be paid for in Solana USDC.

## Testnet

`api.cabalspy.xyz` takes mainnet payments only, so a client restricted to `solana-devnet` finds no matching offer there. The option exists for testing `create_payment_client` against your own x402 endpoint.

Against CabalSpy, start with a small `max_spend_total` instead — at $0.01 a call, `"$0.10"` buys ten requests.

## Installing the payment schemes

The chain packages are optional extras, so you only pull in what you use:

```bash
pip install "cabalspy-x402[solana]"   # Solana
pip install "cabalspy-x402[evm]"      # Base, Polygon, Arbitrum
pip install "cabalspy-x402[all]"      # both
```

The Solana extra pins `solana<0.40`. That release removed `solana/rpc/api.py`, which the x402 SVM mechanism imports; 0.38 and 0.39 still have it and allow the `solders 0.27` that x402 needs. Without the pin the install resolves to something that imports but cannot register a Solana scheme.

## Your own ledger

Every settled payment is reported, so you can record it alongside whatever else your agent does:

```python
create_client(
    svm_signer=signer,
    on_payment=lambda p: log.info("paid %s on %s for %s", p.amount_usd, p.network, p.url),
)
```

`PaymentRecord` carries the timestamp, the amount, the onchain transaction, the network and the URL that was paid for.

## What you get for the money

| Ask | Call |
|---|---|
| Who is this wallet? | `wallets.lookup` |
| How has this KOL performed? | `wallets.tracker` |
| What are KOLs buying right now? | `transactions.latest` |
| Was this launch bundled? | `bundle.get` — Solana only |
| Who still holds this token? | `tokens.holders` |
| Which wallets moved together? | `signals.list` |
| Who created this token, and how did their other tokens go? | `tokens.deployer` |
| Can I trust this dev? | `deployers.profile` |
| Who sniped this token, and do they still hold? | `tokens.snipers` |
| Which snipers make the most money? | `snipers.leaderboard` |
| How many insiders hold this token? | `tokens.stats` |
| Which good devs are launching right now? | `deployers.feed` |
| What did CabalSpy call today? | `calls.list` |

Deployer data covers 3.3M+ tracked launches on Solana, BNB Chain, Base, Ethereum and Robinhood Chain (not Elysium). Calls cover Solana, BNB Chain, Ethereum and Robinhood Chain.

Webhooks belong to an account, so they need an API key and cannot be paid per call. Full reference at [docs.cabalspy.xyz](https://docs.cabalspy.xyz).

## Prefer an API key?

Then you do not need this package. Use [`cabalspy`](https://pypi.org/project/cabalspy/) directly with a key from [apidashboard.cabalspy.xyz](https://apidashboard.cabalspy.xyz/) — 1,000 requests free per month. Pay-per-call exists for agents that cannot sign up for anything.

## Tests

```bash
pip install -e ".[all,dev]"
pytest
```

Eighteen checks covering price parsing, both spend limits, refusal of unpriced requests, x402 v2 headers (`PAYMENT-REQUIRED`, `PAYMENT-RESPONSE`) and v1 bodies, the guarded client against a simulated v2 server, and the async client from the quick start. No funded wallet, no chain. They run in the publish workflow, so nothing reaches PyPI without them.

## Related

- [x402 for AI agents](https://www.cabalspy.xyz/x402/) on cabalspy.xyz · [KOL API](https://www.cabalspy.xyz/kol-api/) · [Smart Money API](https://www.cabalspy.xyz/smart-money-api/) · [Deployer API](https://docs.cabalspy.xyz/deployer-profile) · [use cases](https://www.cabalspy.xyz/use-cases/)
- SDKs: [TypeScript](https://www.npmjs.com/package/cabalspy) · [Python](https://pypi.org/project/cabalspy/) · [Rust](https://crates.io/crates/cabalspy)
- x402 clients (pay per request, no API key): [TypeScript](https://www.npmjs.com/package/cabalspy-x402) · [Python](https://pypi.org/project/cabalspy-x402/)
- [CabalSpy ID](https://docs.cabalspy.xyz/cabalspy-id) — sign in with X and social trading features for your app
- [MCP server](https://www.cabalspy.xyz/mcp/) — for Claude, Cursor and VS Code
- [CabalSpy Terminal](https://app.cabalspy.xyz/) — trade with the same wallet data

## License

MIT
