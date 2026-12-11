# Verification

This page records what has been verified about Ledger, by what method, and what has not been
verified. The evidence is of three kinds, so there are three parts:

- (a) behaviour verified by automated tests and local runs, with no external service other than
  PostgreSQL;
- (b) behaviour implemented against provider documentation but not exercised against a live
  provider, because that needs credentials or infrastructure;
- (c) artefacts that were written but not executed (container builds, deployment).

Every number below comes from a command named next to it, run on the source tree this document
ships with. Commands are run from the repository root after `uv sync --frozen`.

## (a) Verified by automated tests and local runs

### Static checks and build

| Check | Command | Result |
|---|---|---|
| Lock file | `uv lock --check` | consistent, 65 packages |
| Lint | `make lint` (`ruff check`, `ruff format --check` on `src` and `tests`) | all checks passed; 233 files formatted |
| Types | `make typecheck` (mypy, strict) | no issues in 131 source files |
| Build | `uv build` | sdist and wheel built; the wheel contains migrations 0001 to 0003 and the review interface templates |
| Wheel install | wheel installed into a new virtual environment; `ledger reconcile` on `examples/data` with `--ruleset examples/rulesets/default.toml` | output digest `81121caf95f8...e80ee`, identical to the source tree |

### Test suite

`make test` (pytest with 4 workers; PostgreSQL tests use `LEDGER_TEST_PG_ADMIN_DSN`, and each
creates and drops its own `ledger_test_*` database) reports 1158 passed, 0 failed, 0 skipped
and 0 expected failures.

| Area | Tests | What they establish |
|---|---|---|
| `tests/engine` | 305 | normalisation, entity resolution, duplicates, candidate ranking and pruning, Fellegi-Sunter scoring, pattern enumeration (including near misses), CP-SAT and min-cost-flow selection, margins and classification, explanations, the independent validator, re-derivation and diff. Property tests (Hypothesis) check the balance identity, that terms sum to the score, solver agreement between CP-SAT, min-cost flow and `scipy.optimize.linear_sum_assignment`, and tie-break independence of proposals |
| `tests/e2e/engine` | 27 | golden scenarios end to end: consolidated payments, installments, netted processor fees, early-payment discounts, short and over payments, duplicates, rent rolls, the rent payment that names only the tenant (`ambiguous_match`), a netted fee without a reference (`unmatched_transaction` with the fee reading as a suggestion) |
| `tests/ingest` | 122 | OFX/QFX, camt.053 and CSV parsing, mapping profiles, malformed input, property tests on amounts and dates |
| `tests/documents` | 107 | Azure Document Intelligence and Anthropic adapters against constructed HTTP exchanges built from the documented formats; deterministic validation of extracted fields |
| `tests/integrations` | 123 | Plaid `/transactions/sync` drains, mapping, rejections, Link and update mode, webhook verification and key-lookup throttling; QuickBooks OAuth with rotating refresh tokens, query paging under concurrent change, CDC, write-back with lost-response recovery, webhook signatures. All against recorded and constructed HTTP exchanges |
| `tests/store` | 98 | PostgreSQL store: hash-chained events, fenced job leases, expiry of the final attempt, proposals and decisions, effective open balance, exports and idempotency keys, connections, credential purge, reconnect, rejections |
| `tests/contracts` | 73 | money, canonical encoding, HTTP retry policy, rule sets, settings, schema constraints on PostgreSQL, store contract |
| `tests/app` | 119 | use cases and worker with fakes, plus a parity suite that runs the same store rules against the in-memory fake and PostgreSQL |
| `tests/service`, `tests/ui` | 55, 28 | JSON API, OIDC verification, cross-site request refusal, error mapping, the checked-in OpenAPI document matching the code, review interface pages and forms |
| `tests/e2e/service` | 1 | on PostgreSQL: import, run through the worker, four-eyes approval, export, mark posted, re-import after posting, audit chain verified |
| `tests/cli`, `tests/e2e/cli`, `tests/bench` | 25, 8, 51 | CLI commands and exit codes; the example data; the benchmark generator, baselines, metrics and report; the committed benchmark results reproduced (below) |
| `tests/e2e/deploy` | 16 | the oauth2-proxy example exempts exactly the two webhook routes from sign-in |

The store, application, integration, service and contract suites (469 tests) were run three
more times in a row: 469 passed each time.

### Example data

`ledger reconcile` on the files in `examples/data` (commands in the README quick start):
10 proposals and 5 exceptions (`ambiguous_match` 1, `duplicate_item_suspected` 1,
`unmatched_transaction` 3), output digest `81121caf95f8...e80ee`. `ledger rederive` on the saved
input and result exits 0 (reproduced). `ledger explain`, `ledger diff`, `ledger import-check`
and `ledger check-config` run as documented. The benchmark commands in the README write into
`bench-out/` and reproduce the 1k figures.

### Benchmark

All benchmark data is SYNTHETIC, produced by the seeded generator. The three committed results
files were produced by regenerating each dataset with
`ledger bench generate --seed 20261 --scenario bench/scenarios/scale-<n>.toml` and running
`ledger bench run ... --ruleset examples/rulesets/default.toml --methods a,b,c --sweep 0,1000,2000,3000,4000,6000,9000,12000`
with rule set `default@1.3.0#96220fdebfe9` and algorithm 4. Seed 20261 is the reporting seed:
the algorithm 4 changes and the 1.3.0 threshold were chosen on seeds 101-105 and confirmed on
seeds 301-303 before this run.

| Size (transactions) | Method | Proposed | Wrong | Precision | Recall | F1 | Recall ceiling (no guessing) |
|---|---|---|---|---|---|---|---|
| 1108 | (a) greedy | 863 | 85 | 0.9015 | 0.7568 | 0.8228 | 0.9601 |
| 1108 | (b) optimal 1:1 | 688 | 9 | 0.9869 | 0.6605 | 0.7914 | 0.9601 |
| 1108 | (c) full pipeline | 802 | 0 | 1 | 0.7802 | 0.8765 | 0.9601 |
| 5465 | (a) greedy | 4252 | 468 | 0.8899 | 0.7471 | 0.8123 | 0.9595 |
| 5465 | (b) optimal 1:1 | 3338 | 68 | 0.9796 | 0.6456 | 0.7783 | 0.9595 |
| 5465 | (c) full pipeline | 4150 | 1 | 0.9998 | 0.8192 | 0.9005 | 0.9595 |
| 22111 | (a) greedy | 17076 | 1974 | 0.8844 | 0.7363 | 0.8036 | 0.9594 |
| 22111 | (b) optimal 1:1 | 12926 | 224 | 0.9827 | 0.6193 | 0.7598 | 0.9594 |
| 22111 | (c) full pipeline | 15665 | 2 | 0.9999 | 0.7636 | 0.8659 | 0.9594 |

Method (c) has the highest precision, recall and F1 of the three methods at every size, and
the fewest wrong proposals. It is still behind in places:

- Its recall is below the ceiling by 0.18, 0.14 and 0.20. The ceiling is the share of true
  matches the records can identify at all; above it, a proposal would be a guess.
- On full one-to-one payments ("exact" behaviour), (c) finds fewer true matches than (a) and
  (b): recall 0.8939, 0.9381 and 0.9104 against (a) 0.993, 0.9836 and 0.9839.
- On payments without a reference, (c) also finds fewer than (a): recall 0.4735, 0.5164 and
  0.4631 against (a) 0.5794, 0.5563 and 0.5277. At 1k and 5k it finds fewer than (b) as well
  (0.5735 and 0.5306).
- On installments, (c) finds fewer than (a) at every size: 0.6989, 0.6752 and 0.5546 against
  0.7151, 0.6849 and 0.654.
- On early-discount, processor-fee, short-pay and overpayment payments, (c) finds fewer than (b)
  at every size, and (a) on overpayments at 20k. On wire-fee payments it trails (b) at 5k and
  20k, and (a) at 20k.
- With a mistyped reference at 1k, (c) trails both (a) and (b): 0.4048 against 0.4524 and 0.4286.

At the three sizes, (c) abstains on 182, 1033 and 4982 transactions. On those transactions the
one-to-one method without abstention answers 48.35%, 49.37% and 54.05% wrongly.

Before algorithm 4 and rule set 1.3.0 (`default@1.2.0#d1ee343a180c`, algorithm 3, same seed),
the committed (c) figures were:

| Size | Proposed | Wrong | Precision | Recall | F1 |
|---|---|---|---|---|---|
| 1108 | 528 | 0 | 1 | 0.5136 | 0.6787 |
| 5465 | 3051 | 7 | 0.9977 | 0.601 | 0.7501 |
| 22111 | 12855 | 45 | 0.9965 | 0.6245 | 0.7678 |

The full report is [bench/REPORT.md](../bench/REPORT.md). It includes the risk-coverage curve
(precision, recall and wrong proposals across `propose_min_millibits`), the recall ceiling with
its criteria, and results by case type. `tests/e2e/cli/test_bench_results.py` regenerates the
1k case on every test run and fails if the committed results or report drift from the shipped
engine.

### Service processes against PostgreSQL

Run with the shipped entry points (`ledger migrate`, `ledger serve`, `ledger worker`):

- For the role split, `deploy/postgres/roles.sql` was run with `psql` against PostgreSQL 19 (with
  the database name changed for the test). Without the password variables it stops before creating
  anything. `ledger migrate` as `ledger_owner` applied 0001 to 0003, and a second run reported
  the schema up to date. As `ledger_app`, `ledger migrate` exits 3 with a configuration error
  naming `LEDGER_DATABASE_URL`. As `ledger_app`, `DELETE` and `TRUNCATE` on `ledger.events` are
  refused for lack of privilege, `UPDATE` is refused by the insert-only trigger, and
  `CREATE TABLE` in the schema is refused.
- `ledger serve` and `ledger worker` started and ran as `ledger_app`. On the health checks,
  `/api/v1/healthz` answered 200 and `/api/v1/readyz` 200 with `database: ok`. With an
  unreachable database URL, `/api/v1/readyz` answered 503 `not_ready`. SIGINT stops both
  processes with exit status 0. On SIGTERM the worker exits 0; the HTTP server shuts down and
  then re-raises the signal, so its exit status is 143.
- For unconfigured integrations, `ledger check-config` lists every capability with the
  variables it still needs. Without OIDC settings it reports `oidc` unavailable, naming
  `LEDGER_OIDC_ISSUER, LEDGER_OIDC_AUDIENCE, LEDGER_OIDC_ROLE_MAP`. With Plaid and QuickBooks
  unconfigured, `POST /api/v1/webhooks/plaid` and `POST /api/v1/webhooks/qbo` answer 503
  `integration_unavailable`, naming the missing variables. Azure Document Intelligence and
  Anthropic are reported unavailable in the same way.
- To test the review flow over HTTP, the service used a local OpenID provider on a loopback
  address (discovery and JWKS only, with a generated RSA key) and the example profiles and rule
  set. Through the JSON API, a request without a token got 401. An administrator created a
  workspace. A preparer imported the two statements and two open-item files and requested a run,
  which the worker completed (10 proposals, 5 exceptions). The 12,400.00 USD proposal required
  two approvals. A second approval by the same approver got 403, and an approval by a viewer
  got 403. Two approvers approved it, and a partial payment was approved. A poster created and
  downloaded a file export (2 rows) and marked both proposals posted. `GET .../audit/verify`
  and `ledger verify-chain` reported the chain intact (26 events), and
  `POST .../runs/{id}/rederive` reported the run reproduced. The review interface's proposals
  page rendered.

## (b) Implemented against documentation, not exercised against live providers

These adapters are tested against recorded and constructed HTTP exchanges built from each
provider's documentation. They have not been run against the live service, which needs
credentials. When unconfigured, each reports `unavailable` with the variables to set. Details
that could not be confirmed from documentation are marked "unconfirmed" in
[integrations.md](integrations.md).

| Integration | Not exercised live |
|---|---|
| Plaid | Link and update mode in a browser; `/transactions/sync` against real Items; webhook delivery and verification-key lookup; `/item/remove` |
| QuickBooks Online | the OAuth consent flow and token rotation against Intuit; query, CDC and paging behaviour on a real company (including `ORDERBY Id` with paging); Payment and BillPayment write-back and `requestid` deduplication; webhook delivery |
| Azure AI Document Intelligence | the prebuilt invoice model on real documents |
| Anthropic | remittance interpretation with the configured model |
| OpenID Connect | a production identity provider. Verification was exercised with generated keys and a loopback provider only |
| oauth2-proxy | sign-in, token forwarding and the webhook exemption in a running proxy. The route rules are checked only by `tests/e2e/deploy` |

## (c) Not executed

| Artefact | Status |
|---|---|
| `Dockerfile`, `.dockerignore` | not built |
| `docker-compose.yml` (PostgreSQL image with `roles.sql` as init script, migrate, serve, worker, optional oauth2-proxy) | not run. The YAML parses; `roles.sql` itself was run with `psql` (above) but not through the image's initialisation hook |
| `deploy/oauth2-proxy/oauth2-proxy.cfg.example` | not run with oauth2-proxy |
| `.github/workflows/ci.yml` | not run on GitHub Actions. The YAML parses, and its steps (`make lint`, `make typecheck`, pytest with PostgreSQL) were run locally as above |
| Cloud or multi-host deployment | none |

## Known limitations found during verification

- Content ids of bank accounts, transactions, items and counterparties are global, not per
  workspace. Importing the same statement file into a second workspace is refused with 409
  `conflict` ("belongs to another workspace").
- Running the CLI from an installed wheel outside the repository needs an explicit `--ruleset`
  (the default path `examples/rulesets/default.toml` is relative to the repository).
