# Configuration

Ledger has three kinds of configuration:

1. Process settings are environment variables, read once at start-up by every `ledger`
   command that needs them (`serve`, `worker`, `migrate`, `verify-chain`, `check-config`).
2. Rule sets are versioned TOML documents that define matching policy. The CLI takes one with
   `--ruleset`; the service stores them per workspace.
3. CSV mapping profiles are TOML documents that describe the columns of bank-statement and
   open-item CSV exports.

None of them has customer-specific defaults, and the shipped examples use generic values.

## 1. Process settings

The process reads only the environment and does not load `.env` files. `docker-compose.yml`
passes `.env` through `env_file`; elsewhere the process manager must export the variables. `.env.example` lists every variable.

Ledger treats two failure modes differently:

- A variable that is present but malformed (`LEDGER_PLAID_ENVIRONMENT=prod`, a key that is
  not 32 bytes) raises `ConfigurationError` at start-up, naming the variable. The CLI exits
  with code 3.
- An integration that is not configured resolves to `unavailable`, listing the variables to
  set. The process still starts, file-based workflows work, and the affected endpoints answer
  503 `integration_unavailable`.

`ledger check-config` prints every capability with its state and reason. For deployment
checks, `--require <name>` (repeatable) exits 3 when that capability is unavailable. The same
list is served at `GET /api/v1/capabilities`. The capability names are `database`, `oidc`,
`plaid`, `qbo`, `qbo_writeback`, `azure_document_intelligence`, `anthropic_remittance`,
`credential_storage`, `statement_import`, `csv_profiles`.

Secrets are wrapped so that they do not appear in reprs, logs or error messages.

### 1.1 Core

| Variable | Default | Validation / meaning |
|---|---|---|
| `LEDGER_DATABASE_URL` | unset: `database` unavailable | `postgresql://` or `postgres://` URL; secret |
| `LEDGER_DB_POOL_MIN_SIZE` | `1` | 0 to pool max |
| `LEDGER_DB_POOL_MAX_SIZE` | `10` | 1 to 200 |
| `LEDGER_DB_STATEMENT_TIMEOUT_MS` | `30000` | at least 100; applies to every session, lock waits included |
| `LEDGER_HTTP_HOST` | `127.0.0.1` | bind address of `ledger serve` (overridden by `--host`) |
| `LEDGER_HTTP_PORT` | `18400` | 1 to 65535 (overridden by `--port`) |
| `LEDGER_PUBLIC_ORIGIN` | unset | externally visible origin `scheme://host[:port]`, no path; https, or http on localhost. Required for any state-changing request from the review interface (same-origin check); without it every UI POST is refused |
| `LEDGER_MAX_UPLOAD_BYTES` | `20971520` | at least 1024; request bodies above it get 413 before being read |
| `LEDGER_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `LEDGER_LOG_FORMAT` | `json` | `json` (one object per line) or `text` |
| `LEDGER_RULESET_PATH` | unset | rule set registered and activated in every new workspace; parsed at start-up (an invalid file stops the process) |
| `LEDGER_PROFILE_DIR` | unset: `csv_profiles` unavailable | directory of mapping profiles for service-side CSV imports, addressed by file stem (`bank-signed-us` for `bank-signed-us.toml`) |
| `LEDGER_TOKEN_KEYS` | unset: `credential_storage` unavailable | `key_id:base64(32 bytes)[,key_id:base64(32 bytes)...]`; required to connect Plaid or QuickBooks |

To rotate the encryption key, prepend a new key to `LEDGER_TOKEN_KEYS`. The first key
encrypts, and any listed key can decrypt, chosen by the key id stored with each ciphertext.
Credentials are re-encrypted with the first key whenever they are re-saved (QuickBooks tokens on
every refresh). Remove an old key only when no stored credential names it.

To generate a key:

```sh
python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
```

### 1.2 Authentication

| Variable | Default | Validation / meaning |
|---|---|---|
| `LEDGER_OIDC_ISSUER` | unset: `oidc` unavailable | https URL (http only for a loopback issuer); must equal the discovery document's `issuer` |
| `LEDGER_OIDC_AUDIENCE` | unset: `oidc` unavailable | expected `aud` |
| `LEDGER_OIDC_ROLES_CLAIM` | `roles` | dotted path to a list or space-separated string, e.g. `realm_access.roles` |
| `LEDGER_OIDC_ROLE_MAP` | unset: `oidc` unavailable | `idp-role=ledger-role,...`; Ledger roles: `viewer`, `preparer`, `approver`, `poster`, `admin`; unmapped IdP roles are ignored. There is no implicit mapping, so an IdP role that happens to be named `admin` grants nothing unless it is listed |
| `LEDGER_OIDC_ALGORITHMS` | `RS256,ES256,PS256` | subset of RS256, RS384, RS512, ES256, ES384, PS256, PS384, EdDSA |
| `LEDGER_OIDC_LEEWAY_SECONDS` | `60` | 0 to 600 |
| `LEDGER_OIDC_JWKS_CACHE_SECONDS` | `3600` | at least 60 |

If `LEDGER_OIDC_ISSUER`, `LEDGER_OIDC_AUDIENCE` or `LEDGER_OIDC_ROLE_MAP` is missing, every
protected API and UI route answers 503 and names the missing variables. `/api/v1/healthz`,
`/api/v1/readyz` and the two webhook endpoints do not use bearer tokens.

### 1.3 Integrations

| Variable | Default | Meaning |
|---|---|---|
| `LEDGER_PLAID_CLIENT_ID`, `LEDGER_PLAID_SECRET` | unset: `plaid` unavailable | Plaid credentials |
| `LEDGER_PLAID_ENVIRONMENT` | `sandbox` | `sandbox` or `production` |
| `LEDGER_PLAID_CLIENT_NAME` | `Ledger` | shown in Link |
| `LEDGER_PLAID_COUNTRY_CODES` | `US` | comma-separated |
| `LEDGER_PLAID_LANGUAGE` | `en` | Link language |
| `LEDGER_PLAID_DAYS_REQUESTED` | `90` | 1 to 730; days of history Plaid fetches when an Item is first linked (sent as `transactions.days_requested`; it cannot be raised for an existing Item) |
| `LEDGER_PLAID_WEBHOOK_URL` | unset | https URL of `/api/v1/webhooks/plaid` |
| `LEDGER_QBO_CLIENT_ID`, `LEDGER_QBO_CLIENT_SECRET`, `LEDGER_QBO_REDIRECT_URI` | unset: `qbo` unavailable | Intuit app; redirect URI https (http on localhost) |
| `LEDGER_QBO_ENVIRONMENT` | `sandbox` | `sandbox` or `production` |
| `LEDGER_QBO_MINOR_VERSION` | `75` | at least 75 |
| `LEDGER_QBO_WEBHOOK_VERIFIER_TOKEN` | unset | required to accept QuickBooks webhooks |
| `LEDGER_QBO_WRITEBACK_ENABLED` | `false` | `true`/`false`; `qbo_writeback` is unavailable unless `true` |
| `LEDGER_AZURE_DI_ENDPOINT`, `LEDGER_AZURE_DI_KEY` | unset: `azure_document_intelligence` unavailable | resource endpoint (https) and key |
| `LEDGER_AZURE_DI_API_VERSION` | `2024-11-30` | |
| `LEDGER_AZURE_DI_MODEL_ID` | `prebuilt-invoice` | |
| `LEDGER_ANTHROPIC_ENABLED` | `false` | must be `true` to use the remittance interpreter |
| `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` | unset | read by the Anthropic SDK; required when enabled |
| `LEDGER_ANTHROPIC_MODEL` | `claude-opus-5-5` | |
| `LEDGER_ANTHROPIC_MAX_TOKENS` | `4096` | 256 to 64000 |
| `LEDGER_ANTHROPIC_TIMEOUT_SECONDS` | `60` | 5 to 600 |

[integrations.md](integrations.md) describes the behaviour, scopes and failure handling of
each integration.

### 1.4 Deployment-only variables

These are read by `docker-compose.yml` and `deploy/postgres/roles.sql`, not by the `ledger`
process:
`POSTGRES_PASSWORD`, `LEDGER_OWNER_DB_PASSWORD`, `LEDGER_APP_DB_PASSWORD`,
`OAUTH2_PROXY_CLIENT_SECRET`, `OAUTH2_PROXY_COOKIE_SECRET`. See [deployment.md](deployment.md).

### 1.5 Tests

`LEDGER_TEST_PG_ADMIN_DSN` is a PostgreSQL DSN whose role may create and drop databases. Each
PostgreSQL test creates its own `ledger_test_*` database and drops it afterwards. The Makefile
defaults it to `postgresql://postgres@127.0.0.1:5432/postgres`. `HYPOTHESIS_PROFILE=deep`
selects the longer property-test profile.

## 2. Rule sets

A rule set holds matching policy as data: normalisation vocabularies, candidate windows,
Fellegi-Sunter parameters, adjustment rules, classification thresholds, duplicate criteria,
solver budgets and approval rules. `examples/rulesets/default.toml` is a general-purpose
example.

### 2.1 Identity and lifecycle

- Rule sets are parsed strictly. Unknown keys are errors, every evidence level of every
  feature must have m and u, and levels cannot be invented. TOML floats are read as `Decimal`.
- A rule set is identified as `name@version#hash12`, where `hash12` is the first 12 hex
  characters of the SHA-256 of the canonical parsed content (comments and formatting do not
  change it). Every run records it, and every adjustment cites `<ruleset_id>/<rule id>`. Any
  changed value needs a new version.
- In the service, rule sets are registered per workspace and are immutable
  (`POST /api/v1/workspaces/{id}/rulesets {source_text, activate}`; registering the same
  content again returns the existing one). One of them is active
  (`POST .../rulesets/activate`). New runs use the active rule set, and existing runs keep theirs. A new workspace starts with
  `LEDGER_RULESET_PATH` registered and active, if set.
- Weights are computed once, as `round_half_even(1000 * log2(m/u))` millibits in `Decimal`.

### 2.2 Sections

| Section | Contents |
|---|---|
| `[meta]` | `name`, `version`, `description` |
| `extra_currencies` | optional map of additional currency codes to their exponent (0 to 4); transactions in currencies outside the registry are excluded as `unsupported_currency` |
| `[normalization]` | `processor_prefixes`, `stopwords`, `legal_suffixes`, `strip_reference_leading_zeros`, `min_name_token_length`; `[[normalization.noise_patterns]]` (`name`, `regex`); `[[normalization.reference_patterns]]` (`kind`, `regex` with one capture group, `min_length`) |
| `[entities]` | `cluster_link_min_permille`, `cluster_require_shared_rare_token`, `rare_token_max_frequency_permille`, `txn_top_k`, `truncation_min_chars`, `strong_permille`, `good_permille`, `weak_permille` |
| `[candidates]` | `receivable_window` / `payable_window` (`days_before_issue`, `days_after_due`), `default_net_days`, `late_short_days`, `late_long_days`, `max_candidates_per_transaction`, `max_component_transactions`, `max_component_edges`, `sparsify_step_millibits` |
| `[scoring]` | `prior_match_probability`, `max_llm_evidence_millibits`; `[[scoring.features]]` with m/u per level for `reference`, `entity`, `date`, `memo`, `amount` (for amount levels `exact` and `within_rule`, u is a cap; the engine computes u per transaction) |
| `[patterns]` | `max_group_size`, `max_patterns_per_transaction`, `max_search_nodes_per_transaction`, `allow_partial`, `partial_requires` (`reference` or `reference_or_entity`), `max_installments`, `group_size_probabilities` (p_k for k = 1..max_group_size) |
| `[[adjustments]]` | `id`, `kind` (`bank_fee`, `early_payment_discount`, `short_pay_writeoff`, `overpayment`), `label`, `directions`, `max_abs` per currency (major units; a currency absent here means the rule does not apply to it), optional `max_rate`, optional `description_regex`, `penalty_millibits`; discounts also `rounding`, `tolerance_minor`, `grace_days` |
| `[classification]` | `propose_min_millibits`, `margin_min_millibits`, `suggest_min_millibits`, `max_alternatives` |
| `[duplicates]` | `item_amount_tolerance_minor`, `item_amount_tolerance_rate`, `item_date_window_days`, `item_doc_number_max_edit_distance`, `txn_date_window_days`, `quarantine_items` |
| `[solver]` | `random_seed`, `max_deterministic_time_per_component`, `max_deterministic_time_per_margin`, `fast_path_one_to_one` |
| `[approval]` | `four_eyes_threshold` per currency (major units; a currency without one always requires two approvals), `four_eyes_for_writeoffs`, `separate_preparer_and_approver` |

At load time each adjustment cap is checked against the currency's minor unit; a cap finer
than the currency allows is an error.

### 2.3 Tuning notes

- `propose_min_millibits` and `margin_min_millibits` set the risk/coverage trade-off. Raising
  them moves proposals into `low_confidence_match` and `ambiguous_match`. The benchmark command
  `ledger bench run --sweep <values>` measures the effect on synthetic data (precision, recall
  and wrong proposals at each value: a risk-coverage curve).
- The shipped default (rule set 1.3.0) requires 3 bits (3000 mb, 8:1 odds) for both: the score
  is the evidence against leaving the payment unmatched and the margin is the evidence against
  the best other selection, so the same bar applies to each competing explanation. Rule set
  1.2.0 required 6 bits for the score with no stated reason. The value is an empirical choice
  and was not derived. Read as calibrated odds, 8:1 would allow about one wrong
  proposal in nine at the threshold; the measured precision is far higher only because the
  starting m/u values are conservative. The change was chosen on the synthetic benchmark's
  tuning seeds 101-105 (the comment in `examples/rulesets/default.toml` gives the
  measurements) and never on its reporting seed. Re-measure precision on labelled history before relying on it for a real book.
- A pattern's margin can never exceed its score (dropping the pattern and leaving the payment
  unmatched is always one of the other selections). With `propose_min_millibits` at or below
  `margin_min_millibits`, as in 1.3.0, a reading below the bar is therefore reported as
  `ambiguous_match` (its margin fails), and `low_confidence_match` does not occur. Its reasons
  still state the score and the margin.
- Rule set changes are recorded in the changelog comment at the top of the rule set file. Any
  changed value gets a new version, and the content hash in the rule set id changes with it.
- The m/u values make up the evidence model. The shipped values are starting points; calibrate
  them on labelled history before reading scores as probabilities.
- Solver budgets are in CP-SAT deterministic-time units, not seconds. Raising them reduces
  `solver_budget_exhausted` exceptions and lower-bound margins at the cost of run time.
- The adjustment rules express business policy: which fees, discounts and write-offs an
  organisation accepts without an exception. Every applied adjustment is labelled with its rule
  and shown to the approver.

## 3. CSV mapping profiles

Profiles are TOML files and are validated strictly. Examples are in `examples/profiles/`. The CLI takes a
profile path (`--bank-profile`, `--items-profile`, `import-check --profile`); the service takes
a profile name resolved inside `LEDGER_PROFILE_DIR` (names are restricted so a request cannot
address a file outside it).

### 3.1 Bank statement profile

| Key | Meaning |
|---|---|
| `name` | profile name |
| `[dialect]` | `delimiter`, `quotechar`, `encoding` (default `utf-8-sig`), `skip_rows` before the header, `header` |
| `[numbers]` | `decimal_separator` (`.` or `,`), `group_separator` (`,`, `.`, space, `'` or empty) |
| `date_column`, `date_format` | booking date and its `strptime` format; optional `value_date_column` |
| `description_columns` | one or more columns, joined with a space |
| `[amounts]` | `convention = "signed"` with `amount` and `outflow_positive`, or `convention = "debit_credit"` with `debit` (money out) and `credit` (money in) |
| `currency` or `currency_column` | fixed currency, or a column |
| optional | `reference_column`, `counterparty_column`, `check_number_column`, `id_column` (a stable transaction id, if the bank provides one), `balance_column` |

With `balance_column`, the running balance is checked row by row against the amounts, and a
break rejects the file without storing anything. Without it, a warning says integrity was not
checked.
CSV files carry no account number: the service import takes an `account_reference` label, and
without it the account identity is derived from the profile name (reported as a warning).

OFX/QFX and CAMT.053 files need no profile, because the format is detected from content. camt.053
statements with opening and closing balances are checked (`opening + booked = closing`
exactly); OFX carries only a closing balance, so its integrity cannot be checked and a warning
says so. A file holding several statements is imported atomically.

### 3.2 Open-item profile

| Key | Meaning |
|---|---|
| `name`, `[dialect]`, `[numbers]` | as above |
| `direction` | `receivable` or `payable` |
| `kind` or `kind_column` | `invoice`, `bill`, `rent_charge`, `credit_memo`, `vendor_credit`, `other` |
| `id_column`, `doc_number_column` | stable item id; document number used for reference matching |
| `counterparty_id_column`, `counterparty_name_column` | the customer or vendor |
| `issue_date_column`, `due_date_column`, `date_format` | dates |
| `total_column`, `open_amount_column` | total and open balance (open defaults to total) |
| `currency` or `currency_column` | |
| `memo_columns`, `reference_columns` | additional text and references (PO, unit, lease) |
| `terms_net_days_column` | optional net days, stored on the item's payment terms (the matching windows use the due date, or the issue date plus the rule set's `default_net_days` when there is none) |

CSV profiles carry no discount terms, so early-payment discount rules apply only to items with
terms from QuickBooks (standard terms with a discount percentage and discount days).

Item imports are upserts keyed by item id. Rows with a zero open amount are left out (reported
as a warning). An item imported earlier that is absent from a later file, or present with a
zero balance, is not closed by the import. Its source open balance stays as last imported,
reduced only by allocations approved in Ledger (effective open balance). Settlements recorded
outside Ledger therefore need a QuickBooks connection, or the item stays matchable.
