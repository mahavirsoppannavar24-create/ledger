# Ledger

Ledger reconciles bank activity against open receivables and payables. It proposes
allocations with labelled adjustments, explains the evidence behind each one, abstains when the
evidence does not single out one answer, and routes everything else to people as typed
exceptions. Approvals, exports and posting back to the accounting system are separate,
role-checked steps, and every one is recorded in a hash-chained, append-only audit log. Ledger
never moves money or authorises a payment.

It is for teams that match bank lines to invoices, bills and rent charges as routine work:
bookkeeping and accounting firms, property managers, construction and other project
businesses.

## The problem

The easy matches are easy. The work is in the rest: payers who appear under several names or
truncated ACH names, payments without references or with mistyped ones, one payment that
settles several invoices, one invoice paid in installments, processor fees netted from
deposits, early-payment discounts, short payments and overpayments, invoices entered twice, and
rent rolls where many tenants owe the same amount. Rule cascades and greedy matchers handle
these by first-come-first-served guesses that fail silently. Ledger treats them as a global
optimisation over explicitly scored explanations, and refuses to guess when two explanations
are about equally good.

## Architecture at a glance

```mermaid
flowchart LR
  subgraph Sources
    F[Statement files<br/>OFX/QFX, CAMT.053, CSV]
    I[Open-item CSV exports]
    P[Plaid<br/>transactions/sync]
    Q[QuickBooks Online<br/>query + CDC]
    D[Documents and<br/>remittance text]
  end
  subgraph Engine["ledger.engine (pure library)"]
    N[normalize] --> E[entities] --> DU[duplicates] --> C[candidates<br/>+ components]
    C --> S[score] --> PA[patterns] --> SO[CP-SAT /<br/>min-cost flow] --> CL[margins +<br/>classify] --> X[explain]
    X --> V[independent<br/>validator]
  end
  F & I --> CLI[ledger CLI<br/>offline]
  CLI --> Engine
  F & I & P & Q --> ST[(PostgreSQL<br/>append-only events,<br/>proposals, decisions)]
  D -->|Azure DI / Anthropic,<br/>grounded + validated| ST
  ST -->|snapshot| W[worker] --> Engine
  Engine -->|proposals,<br/>exceptions| ST
  ST --> API[FastAPI /api/v1<br/>OIDC bearer]
  ST --> UI[review UI /ui<br/>server-rendered]
  API -->|approved, separately<br/>authorised| EX[file export /<br/>QBO write-back]
```

The engine is a library with no database or network dependency; the CLI runs it on local files.
The service adds PostgreSQL as the system of record, a leased job queue with fencing tokens, a
JSON API, a review interface without JavaScript, and adapters for Plaid, QuickBooks Online,
Azure AI Document Intelligence and Anthropic. See [docs/architecture.md](docs/architecture.md).

## What is technically interesting

- **Evidence model.** Every candidate explanation (a *pattern*: the items a payment settles, in
  full or in part, plus at most one labelled adjustment) has a Fellegi-Sunter log-likelihood
  score in integer millibits. Every term is visible in the explanation and the terms sum to the
  score exactly.
- **Look-elsewhere correction for amounts.** "Some invoice has this amount" is weak evidence in
  a rent roll, and "some subset of eight invoices sums to this amount" is weak evidence when
  many subsets could. The amount term's u-probability is estimated per transaction from the
  open-item population and the number of subsets searched.
- **Global selection.** Patterns are chosen jointly per connected component of a pruned
  candidate graph: CP-SAT for set packing with item capacities (consolidated payments,
  installments), and a min-cost-flow fast path when the component is pure 1:1. Exact subset
  enumeration (meet-in-the-middle or branch-and-bound) runs under explicit node budgets.
- **Margins and abstention.** For each chosen pattern the margin is the objective lost when that
  pattern is forbidden. A positive margin proves every optimal solution makes the same choice,
  so proposals do not depend on solver tie-breaking. Small margins become `ambiguous_match`
  exceptions listing the alternatives.
- **Independent validator.** Every proposal is re-checked against the raw input and the rule
  set by code that imports none of the matching stages. A failure aborts the run as a defect.
- **Exactness and reproducibility.** No binary float on any decision path. Runs are
  canonicalised and content-addressed. A stored run is re-derived and compared byte for byte
  with `ledger rederive`.
- **Database-enforced invariants.** The balance identity, single allocation per transaction,
  no allocation beyond an item's effective open balance, the proposal state machine,
  four-eyes uniqueness, and the append-only, hash-chained audit log are enforced by
  PostgreSQL constraints and triggers, not only by application code.

## Quick start (no credentials, no database)

Requires Python 3.12 or 3.13 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync --frozen

# Reconcile the SYNTHETIC example files (see examples/data/README.md)
uv run ledger reconcile \
  --statement examples/data/statement-operating.ofx \
  --statement examples/data/statement-deposits.csv \
  --bank-profile examples/profiles/bank-signed-us.toml \
  --items examples/data/ar-invoices.csv --items-profile examples/profiles/items-ar-invoices.toml \
  --items examples/data/ap-bills.csv --items-profile examples/profiles/items-ap-bills.toml \
  --out var/result.json --save-input var/input.json

uv run ledger explain var/result.json             # score terms, margins, alternatives
uv run ledger rederive --input var/input.json --result var/result.json \
  --ruleset examples/rulesets/default.toml        # exit 0 when reproduced bit for bit
uv run ledger reconcile --input var/input.json --mode one_to_one --no-abstention \
  --out var/one-to-one.json
uv run ledger diff var/one-to-one.json var/result.json   # compare two runs
uv run ledger import-check examples/data/ap-bills.csv --profile examples/profiles/items-ap-bills.toml
uv run ledger check-config                        # every capability and what it still needs
```

Synthetic benchmark (methods: (a) greedy rules, (b) optimal 1:1, (c) full pipeline). The
committed results and the exact commands that produced them are in `bench/REPORT.md`; to
reproduce one size into an ignored directory:

```sh
uv run ledger bench generate --seed 20261 --scenario bench/scenarios/scale-1k.toml \
  --out bench-out/scale-1k.json
uv run ledger bench run --dataset bench-out/scale-1k.json \
  --ruleset examples/rulesets/default.toml --out bench-out/scale-1k-results.json
uv run ledger bench report --results bench-out/scale-1k-results.json --out bench-out/REPORT.md
```

Checks: `make lint`, `make typecheck`, `make test-fast` (no database), `make check` (lint,
types and the full suite; PostgreSQL tests need `LEDGER_TEST_PG_ADMIN_DSN`, a DSN whose role
may create and drop `ledger_test_*` databases).

The service (`ledger migrate`, `ledger serve`, `ledger worker`) needs PostgreSQL and an OIDC
identity provider; see [docs/deployment.md](docs/deployment.md).

## Configuration

- **Process settings**: environment variables `LEDGER_*` only (no `.env` loading by the
  process; `.env.example` lists every one). Malformed values stop start-up naming the variable;
  an integration that is not configured is reported `unavailable` with the variables to set,
  and its endpoints answer 503. No stand-ins are substituted.
- **Matching policy**: a versioned TOML rule set (`examples/rulesets/default.toml`) identified
  as `name@version#hash`. Every run, proposal and adjustment cites it.
- **CSV mapping profiles**: TOML files describing bank and open-item exports
  (`examples/profiles/`).

Details: [docs/configuration.md](docs/configuration.md).

## External requirements

| Requirement | Needed for |
|---|---|
| Python 3.12/3.13, uv | everything |
| PostgreSQL | service mode, PostgreSQL tests |
| OIDC identity provider (asymmetric JWT signatures, role claim) | API and review interface |
| Authenticating reverse proxy forwarding the bearer token (oauth2-proxy example) | review interface in a browser |
| Plaid (client id, secret) | bank feeds (optional) |
| Intuit developer app (client id, secret, redirect URI) | QuickBooks Online sync and write-back (optional) |
| Azure AI Document Intelligence resource | invoice extraction (optional) |
| Anthropic API key | remittance text interpretation (optional, off by default) |

Integration details, scopes and failure behaviour: [docs/integrations.md](docs/integrations.md).

## Guarantees and limitations (brief)

Guaranteed by construction and re-checked independently: every proposal satisfies
`sum(allocations) = |bank amount| + sum(sign * adjustment)` in exact minor units; no transaction
receives two proposals in a run or two approved allocations ever; no item is allocated beyond
its effective open balance; proposals are independent of solver tie-breaking; the same input
and rule set produce the same output digest on the same engine build; every state change is in
the per-workspace hash chain.

Not guaranteed: that a proposal is correct (the evidence model's m/u parameters are starting
values to calibrate on labelled history); that every grouping is considered (enumeration and
solver budgets are finite, and exhaustion is reported as abstention); that the audit chain
resists a database superuser who rewrites it end to end (it is not externally anchored).
Approved allocations cannot be reversed inside Ledger. QuickBooks write-back is limited to
proposals without adjustments. On the synthetic benchmark (reporting seed 20261, rule set
`default@1.3.0`), the full pipeline has precision 1, 0.9998 and 0.9999 at the 1k, 5k and 20k
sizes. Its recall is 0.7802, 0.8192 and 0.7636 and its F1 is 0.8765, 0.9005 and 0.8659. The
greedy baseline's F1 is 0.8228, 0.8123 and 0.8036, with 85, 468 and 1974 wrong proposals
against 0, 1 and 2.

The full pipeline still abstains on true matches that the records do identify: the recall
ceiling for a method that does not guess is about 0.96. On full one-to-one payments, on
payments without a reference and on installments, it finds fewer true matches than the greedy
baseline; on early-discount, processor-fee, short-pay and overpayment payments it finds fewer
than the optimal one-to-one method. These are results on synthetic data, not a measurement of
accuracy on any real book. See [bench/REPORT.md](bench/REPORT.md) and
[docs/verification.md](docs/verification.md).

The full statement is in [docs/matching-and-audit.md](docs/matching-and-audit.md). What has
been verified, and how, is in [docs/verification.md](docs/verification.md).

## Repository map

```
src/ledger/
  money.py, canonical.py, codec.py   exact money, canonical JSON, content ids, typed decoding
  domain.py, errors.py               domain records, typed error taxonomy
  config/                            environment settings, rule-set loading and weight maths
  contracts/                         stage protocols, store/provider/ingest interfaces
  engine/                            matching pipeline, solver, validator, diff/rederive
  ingest/                            OFX/QFX, CAMT.053, CSV statement and open-item parsers
  documents/                         Azure DI extraction + validation, Anthropic remittance reader
  integrations/                      Plaid and QuickBooks Online adapters, shared HTTP retry
  store/                             PostgreSQL store, migrations, credential encryption
  app/                               use cases, authorisation, worker, wiring
  service/                           FastAPI JSON API, OIDC auth, review interface (ui/)
  cli/                               the `ledger` command
  bench/                             SYNTHETIC benchmark generator, baselines, metrics, report
tests/                               unit, property, contract, PostgreSQL and end-to-end tests
examples/                            rule set, CSV mapping profiles, SYNTHETIC example data
bench/                               scenarios, results files, REPORT.md
openapi/ledger.openapi.json          OpenAPI document (a test checks it against the code)
deploy/                              PostgreSQL roles script, oauth2-proxy example
Dockerfile, docker-compose.yml       container image and single-host deployment
```

## Documentation

- [docs/architecture.md](docs/architecture.md): components, data flow, algorithms, decisions
- [docs/matching-and-audit.md](docs/matching-and-audit.md): matching model, guarantees, audit
- [docs/integrations.md](docs/integrations.md): Plaid, QuickBooks Online, Azure DI, Anthropic, OIDC
- [docs/configuration.md](docs/configuration.md): settings, rule sets, mapping profiles
- [docs/deployment.md](docs/deployment.md): running, migrations, containers, observability
- [docs/verification.md](docs/verification.md): what was verified and how
- [bench/REPORT.md](bench/REPORT.md): synthetic benchmark results
