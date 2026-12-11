# Architecture

This document describes how Ledger is built: its components, how data flows through them, the
algorithms at the centre of the matching engine, and the decisions behind them. The precise
statement of what the system guarantees is in [matching-and-audit.md](matching-and-audit.md).

## 1. Scope

Ledger matches bank transactions (statement files, Plaid feeds) against open items: invoices,
bills, rent charges, credit memos and vendor credits (CSV exports, QuickBooks Online). For each
transaction it either proposes one explanation (allocations plus at most one labelled
adjustment) or raises a typed exception for a person. People approve, reject or build matches
by hand; approved matches are exported as files or, when enabled, written back to QuickBooks
as Payment/BillPayment records of a bank movement that already happened.

Out of scope: payments, a general ledger, tax logic, model training, analytics dashboards.

Ledger runs in two modes that share the same engine:

- In library and CLI mode, `ledger.engine` is a pure library with no database, no network
  and no clock. The `ledger` command parses local files, runs the engine and prints or writes
  the result.
- In service mode, PostgreSQL is the system of record. A FastAPI process serves the JSON API
  (`/api/v1`) and a server-rendered review interface (`/ui`); one or more worker processes run
  reconciliations, provider syncs, document extraction and exports from a leased job queue.

## 2. Components

```mermaid
flowchart TB
  subgraph interfaces["Interfaces"]
    CLI["cli<br/>(click)"]
    API["service.api<br/>(FastAPI, OIDC)"]
    UI["service.ui<br/>(Jinja forms)"]
  end
  subgraph app["Use cases: ledger.app"]
    UC["imports, runs, review,<br/>exports, connections,<br/>documents, webhooks"]
    AZ["authz<br/>(role matrix)"]
    WK["worker<br/>(lease, heartbeat, fence)"]
  end
  subgraph core["Core"]
    ENG["engine<br/>(pure library)"]
    CFG["config<br/>(settings, rule sets)"]
    CON["contracts<br/>(protocols)"]
    DOM["money, canonical,<br/>codec, domain, errors"]
  end
  subgraph adapters["Adapters"]
    ING["ingest<br/>(OFX, CAMT.053, CSV)"]
    STO["store<br/>(PostgreSQL)"]
    PL["integrations.plaid"]
    QB["integrations.qbo"]
    DOC["documents<br/>(Azure DI, Anthropic)"]
  end
  CLI --> ENG
  CLI --> ING
  API --> UC
  UI --> UC
  WK --> UC
  UC --> AZ
  UC --> ENG
  UC --> CON
  CON -. implemented by .-> STO & PL & QB & DOC & ING
  ENG --> CFG & DOM
```

| Package | Responsibility |
|---|---|
| `ledger.money`, `canonical`, `codec`, `domain`, `errors` | `Money(minor, currency)` with Decimal only at boundaries; canonical JSON, SHA-256 digests and content ids; typed decoding; frozen domain records; the error taxonomy (each error has a stable `code`) |
| `ledger.config` | environment settings (`Settings.from_env`) with an explicit `Unavailable(reason)` per capability; rule-set parsing, validation and weight arithmetic |
| `ledger.contracts` | protocols for engine stages, the store, statement parsers and provider gateways; shared helpers (`event_body`, `requires_two_approvals`, `export_idempotency_key`, the proposal state table) |
| `ledger.engine` | the matching pipeline (section 3) |
| `ledger.ingest` | OFX 1.x SGML and 2.x XML, QFX, camt.053 (001.02 to 001.08), CSV with mapping profiles; statement balance checks |
| `ledger.documents` | Azure Document Intelligence invoice extraction and deterministic validation; Anthropic remittance interpretation with grounding |
| `ledger.integrations` | Plaid and QuickBooks Online gateways, webhook verification, shared HTTP retry and timeout policy |
| `ledger.store` | PostgreSQL implementation of the store contract; migrations; AES-256-GCM credential encryption; run input snapshots |
| `ledger.app` | use cases, role checks, the worker, failure classification, and `wiring` (the only place implementations are chosen) |
| `ledger.service` | FastAPI application, OIDC authentication, problem responses, structured logging, the review interface |
| `ledger.cli` | the `ledger` command |
| `ledger.bench` | SYNTHETIC benchmark generator, baselines, metrics and report |

Dependency rules, checked in review and partly by tests: `engine` imports only `money`,
`canonical`, `codec`, `errors`, `domain`, `config` and `contracts.engine`; `contracts` import no
implementation; `store`, `integrations`, `documents` and `ingest` never import `app` or
`service`; `engine.validate` imports none of the matching stages (a test inspects its import
graph).

Optional integrations are imported lazily by `app.wiring` only when configured. When a
capability is not configured the container holds `Unavailable(reason)`, and its use cases raise
`IntegrationUnavailable` (HTTP 503 `integration_unavailable`) naming the missing variables;
there is no fallback object.

Errors map to HTTP statuses by type: authentication 401, permission 403, not found 404,
`reauthorization_required` and other conflicts 409, invalid input 422, unavailable capability
503, provider failure 502. Failures another attempt can clear answer 503 with `Retry-After`: a
transaction the database aborted under contention (deadlock, serialisation failure, lock or
statement timeout; code `conflict_retry`, nothing was written), a database that cannot be
reached, and a throttled webhook key lookup. The worker classifies the same errors by type when
deciding whether a job attempt is retried.

## 3. The matching engine

### 3.1 Pipeline

`ledger.engine.reconcile(input, ruleset, options)` runs a fixed sequence of stages. Each stage
is built by a factory from the rule set (`engine.registry`), so baselines and test doubles can
replace stages without changing the pipeline.

```mermaid
flowchart LR
  A["canonicalise +<br/>check input"] --> B["exclusions<br/>(pending, removed, zero,<br/>currency, period lock)"]
  B --> C[normalize] --> D["entity<br/>resolution"] --> E["duplicate<br/>detection"]
  E --> F["candidate graph<br/>+ components"]
  F --> G
  subgraph G["per component, in component_id order"]
    G1[score edges] --> G2[enumerate patterns] --> G3[solve] --> G4[margins + classify]
  end
  G --> H[explain] --> I["independent<br/>validation"] --> J["RunResult<br/>+ digests"]
```

Between stages the pipeline checks structural invariants (one normalised record per input,
exactly one decision per matchable transaction, exactly one proposal per PROPOSE decision);
a violation raises `DefectError`. A validation failure raises `ValidationDefect`. In service
mode either one fails the run and nothing from it is stored.

Input canonicalisation sorts every collection by id before any stage sees it. Every stage
returns collections in documented sorted orders; components are solved in `component_id`
order. Output ids are content ids. As a result the output depends on the input's content, not
on its order.

### 3.2 Normalisation (`engine.normalize`, `engine.text`)

Bank descriptions are Unicode-folded (NFKC, combining marks removed, digits mapped to ASCII,
apostrophes deleted, `&` to `AND`) and upper-cased. Rule-set noise patterns (ACH trace numbers,
company ids, masked card numbers, date stamps) are removed first, then processor prefixes
(`ACH CREDIT`, `ZELLE FROM`, ...), longest first, whole words only, at the start of the text.
Every removal is recorded as a `StrippedSpan` and shown in the explanation.

Reference patterns (each with one capture group) extract invoice, check, PO, unit and generic
references. Canonical references are upper-case alphanumerics with separators removed and,
optionally, leading zeros stripped from digit runs, so `INV-000123`, `INV 000123` and
`INV000123` compare equal. Structured values (the feed's reference, check numbers, remittance
lines, item document numbers) yield the whole value as one token plus any pattern matches
inside it. Every token keeps its evidence source (bank structured field, bank text, validated
document, language-model reading) and its provenance.

The payer name is the structured counterparty name if present, else the remittance payer name
(deterministic sources before language-model readings), else the residual text after removing
references, stopwords, legal suffixes, short tokens and purely numeric tokens. Remaining tokens
are memo tokens.

### 3.3 Entity resolution (`engine.entities`)

Counterparties (with all their aliases) are clustered so that one vendor entered under several
names is one entity. Blocking keeps this sub-quadratic: two counterparties are compared only if
they share a rare token, with a floor for small books and a cap that excludes tokens used by
many counterparties (`PROPERTIES`, `SERVICES`). Similarity is integer permille computed from
`rapidfuzz` Levenshtein and Indel distances (no float similarity API is used), taking the
larger of character similarity of token-sorted names and token-set similarity. One shared word
is not identity: the token-set subset shortcut does not count when the names share a single
token. Equal tax-id digests link unconditionally; different digests never share a cluster.
Links are applied strongest first in a union-find, so the result does not depend on input
order even when the cannot-link constraint forces a choice.

Payers are matched to clusters by exact alias (`alias_exact`, with the alias source recorded),
by truncated prefix (ACH company names are cut at 16 characters, so a long prefix is `strong`
and a shorter one `good`), or by token-set and character similarity through an inverted index.
The top `txn_top_k` clusters per transaction are kept.

### 3.4 Duplicate detection (`engine.duplicates`)

Two open items are suspected duplicates when they share entity cluster, direction and
currency, their amounts are within tolerance, their issue dates within a window, and their
document numbers agree: both absent or equal, equal after removing a letter series prefix, or
within a small edit distance, except that numbers whose digit runs differ are treated as
different documents (sequential invoices `INV1001`/`INV1002` are one edit apart). In each
group the earliest item is kept and the others are quarantined from matching and reported as
`duplicate_item_suspected`. When a quarantined duplicate agrees with the kept item on every
field a payment is matched against, the choice of which to keep is a convention and is not evidence;
the pipeline passes such pairs to the classifier (`MatchContext.twins`), which does not propose
a match that uses the kept item. Duplicate bank transactions (same account, amount and cleaned
description within a date window) are reported but never excluded, because banks do repeat
identical payments.

### 3.5 Candidate graph and components (`engine.candidates`)

The exact methods downstream are only feasible on small problems, so the engine never considers
all pairs. Each transaction looks up items through three blocking keys:

- `REFERENCE`: a transaction reference equals an item reference, or trailing digit runs of at
  least four digits agree;
- `ENTITY`: the item's cluster is among the transaction's entity matches;
- `AMOUNT`: the item's open amount lies in the transaction's adjustment envelope
  `[|A| - W-, |A| + W+]` (two binary searches over sorted amounts per currency and direction).

A keyed pair becomes an edge only if it is eligible: same currency, the item's direction is the
one the bank amount settles (inflows settle receivables, outflows payables), and the booking
date lies in the direction's window around issue and due date. Each transaction keeps its best
`max_candidates_per_transaction` edges, ranked by: reference key first, then entity level, then
items whose open amount lies inside the adjustment envelope (nearest amount first), then date
distance to due, then item id. An exact-amount item of a payer with many open items is
therefore not cut in favour of items that only fit by date. Union-find over the edges yields
connected components that are solved independently. Run statistics report possible pairs, kept
edges and edges dropped by each rule, including the cut edges that could have settled the
payment alone (`edges_dropped_top_k_in_envelope`).

Components larger than `max_component_transactions` or `max_component_edges` are sparsified:
each edge gets an upper bound on the score of any single-item pattern it can support, edges
below a rising threshold are dropped, and the component is re-split. Group patterns are not
bounded per edge, so sparsification can remove a group explanation; this is accepted to make
an oversized component tractable. A component that cannot be brought under the caps is
marked oversized and left to the solver's deterministic budget. A transaction that had edges
and lost all of them to sparsification is classified `PRUNED` (exception `candidates_pruned`)
and not unmatched, because no reading of it was scored. Run statistics count sparsification
rounds, oversized components, pruned and overflowed transactions, restricted solves and margins
that are lower bounds.

### 3.6 Evidence scoring (`engine.scoring`)

Each edge receives item-specific Fellegi-Sunter terms and an entity term, each with weight
`log2(m/u)` in millibits from the rule set:

| Feature | Levels |
|---|---|
| reference | `doc_number_exact`, `remittance_exact`, `remittance_llm`, `partial_suffix`, `conflict` (the payment cites a different open item of the same entity), `absent` |
| entity | `alias_exact`, `strong`, `good`, `weak`, `mismatch`, `unknown` |
| date | `before_issue`, `within_terms`, `late_short`, `late_long`, `late_beyond` |
| memo | `two_or_more`, `one`, `none` shared tokens |

Amount agreement is not an edge property: it depends on which items are settled together and
is scored per pattern.

### 3.7 Pattern enumeration (`engine.patterns`, `engine.subset_sum`, `engine.adjustments`)

A pattern is one complete explanation of one transaction. For a transaction with magnitude
`|A|`:

1. The adjustment envelope `[|A| - W-, |A| + W+]` comes from the rule set's adjustment rules
   that apply to the transaction (direction, currency, optional description regex), each
   capped at `min(max_abs, max_rate * |A|)`.
2. Full settlements use size-1 subsets from any edge; sizes 2 to `max_group_size` only from
   REFERENCE or ENTITY edges (an amount coincidence alone never groups items). Subsets whose
   open balances sum into the envelope are found exactly: meet-in-the-middle for up to 40
   candidate items (half-sums sorted, the window binary-searched), depth-first branch-and-bound
   with exact pruning above that. The search is score-aware: an admissible upper bound on the
   score of any size-`k` group (prior, best possible amount weight for that size, the `k`
   largest item-evidence sums, the best entity weights, the group-size term) decides which
   sizes and which items can belong to a pattern scoring above 0. Only those are searched
   exhaustively, and only subsets that score above 0 count towards
   `max_patterns_per_transaction`; sizes that can only reach `suggest_min_millibits` are
   searched for reviewer suggestions with a result limit that never flags anything. A
   transaction is marked `overflow` only when that exhaustive search runs out of
   `max_search_nodes_per_transaction`, or more than `max_patterns_per_transaction` patterns
   score above 0; the result is then known to be incomplete, and the enumerator records which
   items a missing pattern could use (`claimable_item_ids`). Before algorithm 4 every feasible
   subset counted towards the limit, so payers with many open items overflowed on subsets that
   could never be selected, and their payments were withheld as `CONTESTED`.
3. For `D = sum(open) - |A|`, `adjustments.decompose` picks the canonical adjustment: the
   single rule that explains the difference (an early-payment discount only when every item's
   terms allow it on that date and the recomputed discount matches; a bank fee only when the
   description matches; a short-pay write-off; an overpayment). The adjustment amount is always
   exactly `|D|`; rules decide whether a difference is acceptable, never what it is. Subsets no
   rule explains are dropped.
4. A partial is a single item on a strong edge with `|A|` below its open balance, unless an
   adjustment rule already explains that shortfall on that item (otherwise every netted
   processor fee or in-terms discount would tie with a "part-paid" reading and never be
   proposed). Consolidated-plus-partial patterns (a full subset plus one part-paid item) require
   REFERENCE edges for every item.
5. In `one_to_one` mode only size-1 full settlements are kept.

Credit items take part only in single-item settlements: netting a credit inside a group would
need a negative allocation, which the allocation contract does not express.

The pattern score is the sum of its terms: prior, amount (with look-elsewhere correction),
the item terms of each allocated item, one entity term per distinct cluster, a group-size term
`log2(p_k/p_1)`, one penalty per adjustment, and a clip term when language-model evidence
exceeds its cap. Only patterns with a positive score (better than leaving the transaction
unmatched) are kept. The formulas are in [matching-and-audit.md](matching-and-audit.md#2-the-evidence-model).

### 3.8 Selection (`engine.solver`)

Per component the selection problem is a weighted set packing with item capacities:

```
maximise   sum_pi S(pi) x_pi
subject to sum_{pi in P_t} x_pi <= 1                 for every transaction t
           sum_pi alloc(pi, i) x_pi <= open(i)       for every item i
           x_pi in {0, 1}
```

Bounding each item by its open amount, instead of "each item at most once", admits installments:
several transactions may each part-pay one invoice. `x = 0` is always feasible, so an
infeasible or invalid model is a defect.

- CP-SAT solves the general case with one worker, the rule set's seed and a
  *deterministic-time* budget (`max_deterministic_time_per_component`), never wall-clock time,
  so the same model gives the same answer on any machine running the same OR-Tools build. The
  objective is recomputed from the integer variable values; CP-SAT's floating-point objective
  is never read. Under FEASIBLE status the reported bound is used only after flooring and
  clamping it between the incumbent and the trivial bound (coefficients are kept below 2^53 so
  the bound is an exactly representable integer); under UNKNOWN the trivial bound is used.
- A min-cost flow fast path applies when every pattern in a component is a size-1 full
  settlement whose allocation equals the item's open amount. No item can then host two
  patterns, and the model is exactly maximum-weight bipartite matching with an "unmatched"
  option. It is solved with OR-Tools `SimpleMinCostFlow` (source to transaction, transaction to
  item at cost `-S`, transaction to sink at cost 0, item to sink), with arcs added in sorted
  order.

A component whose main solve is not proven optimal within its budget abstains as a whole
(`solver_budget_exhausted`).

### 3.9 Margins, alternatives and classification (`engine.margins`)

For each chosen pattern `pi*` of transaction `t`, `margin_t = OPT - OPT(pi* forbidden)`. If no
other transaction's patterns touch `t`'s items, the problem separates and the margin is
`S(pi*) - max(0, best other pattern of t)` without a solve. Otherwise the component is
re-solved with `pi*` forbidden, using the same kernel, a separate deterministic budget and the
incumbent as a hint. When that re-solve is not proven optimal the solver's upper bound is used,
so the reported margin is a lower bound and is flagged as such. Alternatives are the
transaction's choices in successive restricted optima (each found choice forbidden in turn), up
to `max_alternatives`; a rank bonus smaller than one millibit of evidence makes the choice among
equal restricted optima canonical.

Classification, first matching rule wins:

1. component budget exhausted: `BUDGET_EXHAUSTED` (the whole component abstains);
2. the transaction's enumeration overflowed: `COMBINATORIAL`;
3. the chosen pattern uses an item that an overflowed transaction could still use in a pattern
   its enumeration never reached (group-window members found by a forced subset-sum query,
   reference items for consolidated partial payments, every candidate when the transaction's
   pattern list may have been cut at its limit), narrowed to the items the enumerator
   recorded as usable by a missing pattern that could score above 0: `CONTESTED`. Only direct
   conflicts are checked;
4. abstention on and the chosen pattern uses an item with an indistinguishable quarantined
   duplicate (same issue date, open amount, document number, due date, terms and references):
   `AMBIGUOUS`, since which of the two records the payment settles is not knowable;
5. abstention disabled (baseline mode): `PROPOSE` if chosen;
6. chosen, score >= `propose_min_millibits` and margin >= `margin_min_millibits`: `PROPOSE`;
7. chosen, margin below threshold: `AMBIGUOUS` (margin 0 is an exact tie);
8. chosen, score below threshold: `LOW_CONFIDENCE`;
9. not chosen, with positive patterns: `UNMATCHED`, with suggestions (positive patterns and near
   misses) scoring at least `suggest_min_millibits`;
10. no positive pattern, abstention on, and the best two near misses within
   `margin_min_millibits` of each other: `AMBIGUOUS` without a chosen pattern (the near misses
   are the alternatives; nothing is proposed);
11. otherwise `UNMATCHED`, listing near misses at or above `suggest_min_millibits`.

Near misses are the best `max(2, max_alternatives)` patterns with a score at or below zero. They
are scored with every term but never offered to the solver; they exist so that a plausible but
under-evidenced reading (a netted fee without a reference, a rent payment naming only the
tenant) reaches a reviewer. The default rule set sets `suggest_min_millibits = -10000` for
this. Isolated transactions are `UNMATCHED`, or `PRUNED` when sparsification cut them off.

### 3.10 Explanation and validation (`engine.explain`, `engine.validate`)

Every PROPOSE decision becomes a `Proposal`; every other outcome, duplicate finding and
reviewable exclusion becomes an `ExceptionCase` (`ambiguous_match`, `low_confidence_match`,
`unmatched_transaction`, `combinatorial_ambiguity`, `contested_match`,
`solver_budget_exhausted`, `duplicate_item_suspected`, `duplicate_transaction_suspected`,
`period_locked`, `unsupported_currency`). Explanations carry a template headline, every score
term with its m, u and weight, the margin, alternatives with scores, notes (stripped spans,
language-model clipping, lower-bound margins, threshold tests) and citations with the
provenance of document and remittance evidence. Text is built from fixed templates with
locale-independent money formatting.

`proposal_id = content_id("prop", input_digest, ruleset_id, ALGORITHM_VERSION, pattern_id)`;
exception ids are content ids over kind and sorted subject ids.

The independent validator then re-checks every proposal from the raw input and the rule set
(section 5 of [matching-and-audit.md](matching-and-audit.md#5-independent-validation)).

## 4. Service

### 4.1 Data model

Schema `ledger` (migrations `0001_initial.sql`, `0002_store.sql`,
`0003_reflection_credentials_rejections.sql`):

| Area | Tables | Notes |
|---|---|---|
| Audit | `workspaces`, `chain_heads`, `events` | one hash chain per workspace, verified by an insert trigger; UPDATE, DELETE and TRUNCATE rejected |
| Sources | `bank_accounts`, `bank_transactions` + `bank_transaction_versions`, `counterparties`, `aliases`, `open_items` + `open_item_versions`, `period_locks` | current rows plus insert-only version history; versions are content hashes (QuickBooks items use the SyncToken) |
| Documents | `documents`, `document_links`, `extractions` | content-addressed (`id = sha256`, checked by a constraint); extractions cached by input digest, extractor and version |
| Connections | `connections`, `connection_credentials`, `sync_cursors`, `oauth_states`, `account_mappings`, `source_rejections` | credentials AES-256-GCM encrypted with row-bound associated data; a purge nulls ciphertext, nonce and key id and is final; a disconnected connection is final and a reconnect creates a new row; records a sync could not import are kept per connection and provider id |
| Runs | `rulesets`, `workspace_rulesets`, `runs`, `run_inputs` | rule sets insert-only per workspace; `run_inputs` holds the canonical engine input, `sha256` checked by a constraint |
| Review | `proposals`, `proposal_transitions`, `proposal_lines`, `decisions`, `exceptions` | proposals immutable except `state`; transitions checked against a table; lines insert-only with a deferred balance-identity trigger; one approval per actor and stage |
| Effects | `approved_transactions`, `applied_allocations`, `posting_marks`, `exports`, `export_items` | one approval per transaction (primary key); a deferred trigger rejects allocations beyond effective open balance; unique export idempotency keys |
| Work | `jobs` | leased queue with fencing tokens; partial unique index for deduplication |

Amounts are `bigint` minor units with an ISO 4217 code; there is no `numeric` or floating
column on a money path.

### 4.2 End-to-end flow

```mermaid
sequenceDiagram
  autonumber
  actor Prep as Preparer
  actor Appr as Approvers
  actor Post as Poster
  participant API as API / UI
  participant DB as PostgreSQL
  participant W as Worker
  participant QBO as QuickBooks Online

  Prep->>API: import statement / items (or provider sync)
  API->>DB: versions + source.* event (one transaction)
  Prep->>API: POST runs (scope, as_of, mode)
  API->>DB: run queued + job + run.requested
  W->>DB: lease job (fence f), mark running, store input snapshot
  W->>W: reconcile (no locks held)
  W->>DB: persist proposals/exceptions with fence f, supersede older open ones, complete job
  Appr->>API: approve proposal
  API->>DB: lock proposal, txn, items (id order); staleness and duty checks
  alt four-eyes required, first approval
    API->>DB: partially_approved + decision
    Appr->>API: second approval (different subject)
  end
  API->>DB: approved + approved_transactions + applied_allocations + learned alias
  Post->>API: POST exports (file | qbo_api)
  alt file export
    API->>DB: export + items (idempotency keys); package downloadable as CSV/JSON
    Post->>API: mark posted after importing it into the books
  else QuickBooks write-back
    API->>DB: export + POST_EXPORT jobs
    W->>QBO: re-read linked items (SyncToken, balance); POST Payment/BillPayment with requestid
    W->>DB: export item posted / stale / failed + posting mark
  end
```

Every state change writes its audit event in the same database transaction.

### 4.3 Job queue, leases and fencing (`store.repositories.jobs`, `app.worker`)

Jobs (`run_reconciliation`, `sync_plaid`, `sync_qbo`, `extract_document`,
`interpret_remittance`, `post_export`) live in PostgreSQL so that enqueueing commits atomically
with the state change that requires it. `lease` takes the oldest runnable job with
`FOR UPDATE SKIP LOCKED`, increments `attempts` and `fence`, and sets a lease expiry from the
store's clock. A heartbeat thread extends the lease while a job runs. A worker that stalls past
its lease loses the job to the next lease with a higher fence; its later writes carry the old
fence and are rejected (`FencingError`) under the job row lock. Handlers write their results and
complete the job in one fenced transaction, so a lost lease means nothing was written.

Failures are classified (`app.failures`): network errors, provider 5xx/429 and database
interruptions are retried with backoff `2^attempts` seconds capped at 15 minutes, up to the
job's `max_attempts`; invalid input, defects, missing configuration and revoked credentials
fail immediately. Defects are logged with an incident id that also appears in the stored error.

### 4.4 Run execution (`app.runs`, `store.repositories.runs`)

1. The request transaction creates the run (`queued`), enqueues its job and writes
   `run.requested`.
2. The worker marks the run `running` and stores the engine input snapshot in one transaction.
   The input is assembled from current source state for the run's scope: posted and pending
   transactions booked on or before `as_of` (pending ones are excluded visibly by the engine)
   with no approved allocation; open items issued on or before `as_of` with positive effective
   open balance, whose `open_amount` is the effective balance; their counterparties and
   aliases; the latest successful remittance and document extractions; all period locks.
3. The engine runs outside any transaction.
4. The result is persisted with the job's fence. `persist_result` refuses a result whose input
   digest differs from the stored snapshot. Earlier runs' OPEN proposals for the same
   transactions become `superseded` and their PARTIALLY_APPROVED ones `stale` (a half-approved
   match must not stay approvable next to a newer proposal); earlier open exceptions become
   `superseded`. If a newer run already succeeded for a transaction, this run's output for it
   is stored as superseded. Run recency is a database identity column, not a timestamp.

A stored run can be re-derived (`POST .../runs/{id}/rederive`, or `ledger rederive` on exported
files): the engine is re-run on the snapshot and the stored rule-set source, and the output
digests are compared.

### 4.5 State machines

```mermaid
stateDiagram-v2
  [*] --> open
  open --> partially_approved: first of two approvals
  open --> approved
  open --> rejected
  open --> stale: staleness found at decision time
  open --> superseded: newer run
  partially_approved --> approved: second approver
  partially_approved --> rejected
  partially_approved --> stale: staleness, or newer run
  approved --> exported
  approved --> posted: manual posting mark
  exported --> posted
  exported --> approved: export item failed or stale
  rejected --> [*]
  stale --> [*]
  superseded --> [*]
  posted --> [*]
```

The table is defined once in `contracts.store.PROPOSAL_TRANSITIONS` and mirrored by the
`proposal_transitions` table and an update trigger. Other machines:

- run: `queued -> running -> succeeded | failed`, all writes fenced;
- exception: `open -> resolved` (`matched_manually`, `not_a_match`, `duplicate_confirmed`,
  `duplicate_dismissed`, `deferred`) or `superseded`;
- job: `queued -> leased -> succeeded | queued (retry) | failed`; an expired lease is
  re-leasable;
- connection: `active <-> reauthorization_required`, `-> disconnected` (terminal; the grant is
  revoked at the provider and stored secrets are erased);
- export item: `pending -> posted | failed | stale`.

### 4.6 Review rules (`app.review`)

Approval takes row locks on the proposal, its transaction and its items in id order
(`lock_for_decision`), so approvals of overlapping proposals serialise. Checks, in order: the
`approver` role; state OPEN or PARTIALLY_APPROVED; segregation of duties (with
`separate_preparer_and_approver`, the run requester or manual-match preparer cannot approve; a
second approval must come from a different subject, also enforced by a unique index);
staleness (the transaction changed or was removed, an item changed, an item's effective open
balance is below its allocation, the transaction is already allocated, or its booking date is
period-locked: the proposal is marked STALE in a committed transaction and the caller gets
409); four-eyes (decided when the proposal is stored: the transaction amount reaches the
currency's threshold, a currency without a threshold always requires two approvals, or a
write-off adjustment is present with `four_eyes_for_writeoffs`).

On APPROVED the allocations are inserted into `approved_transactions` and
`applied_allocations` (deferred constraints fire at commit) and the payer name is learned as an
alias of the item's counterparty, citing the decision event, so later runs match it as
`alias_exact`.

Manual matches are built by a preparer, checked by the same validator (score and threshold
checks are waived because a human match has no evidence score; every structural check,
including the balance identity, caps and period locks, still applies) and enter review as OPEN
proposals.

### 4.7 Effective open balance

An item's effective open balance is its source open balance minus approved allocations the
source has not yet reflected (view `item_effective_open`, function `item_unreflected_minor`).
Allocations without a posting mark always count. Posted allocations are taken in posting order:
for an allocation of `x` posted at `P`, the expected balance is the source balance current at
`P`, minus earlier posted allocations that balance does not show yet, minus `x`. The allocation
is reflected once a source version observed after `P` shows an open balance at or below the
expected one. The source must show the reduction, not merely a newer version: an export taken
before the posting and imported after it, or an edit of an unrelated field, does not release the
allocation, and two posted allocations on one item are released cumulatively, never twice. Runs
see effective balances, and the deferred trigger on `applied_allocations` refuses any approval
that would take an effective balance below zero.
This closes the window between approval in Ledger and the accounting system catching up, in
which a second payment could otherwise be matched to an invoice already settled.

### 4.8 Exports (`app.exports`)

Both paths require the `poster` role and only accept APPROVED proposals.

- The file export is a CSV and a JSON package with one line per allocation and per adjustment,
  with labels, rule ids, references and idempotency keys, for import by an accountant. The
  poster confirms the import with `mark-posted`, which records a posting mark.
- QuickBooks write-back runs only with `LEDGER_QBO_WRITEBACK_ENABLED=true`, the bank account
  mapped to a QuickBooks bank account, every item from that QuickBooks company, the connection
  active, and no adjustments (Ledger does not create journal entries). Each proposal becomes a
  `post_export` job (sequence in section 4.2; provider details in [integrations.md](integrations.md#2-quickbooks-online)).

The export item's idempotency key is `"ldg-" + 40 hex`, a pure function of the proposal and the
export kind plus an attempt counter that only advances after an export item comes back failed
or stale for review. It is unique in the database and is the QuickBooks `requestid`, so a retry
after a crash, even one after QuickBooks accepted the write, cannot create a second payment.

### 4.9 Documents and remittance text (`app.documents`, `ledger.documents`)

Uploaded documents are content-addressed. An invoice or bill document linked to an open item is
analysed by Azure Document Intelligence (`extract_document` job) when configured. The result is
gated by deterministic validation: `InvoiceId` must equal the item's document number after
canonicalisation and `InvoiceTotal` its total exactly, or nothing from the document is kept;
the party name is kept only when its integer similarity to the item's counterparty reaches the
threshold. Free-form remittance text attached to a transaction is interpreted by Anthropic
(`interpret_remittance` job) when enabled; every returned reference, amount and payer name must
occur verbatim in the text, and the spans are computed by Ledger. Both results are cached by
(input digest, extractor, extractor version), which is what keeps runs reproducible over a
non-deterministic extractor.

### 4.10 Security

- For authentication, every API and UI request carries an OIDC bearer token verified by the
  service: discovery document whose `issuer` must equal the configured issuer, JWKS cached by
  `kid` with rate-limited refresh, an asymmetric algorithm allow-list (`none` and HMAC rejected
  before any key lookup), exact `iss` and `aud`, `exp` required, `nbf`/`iat` honoured with
  leeway, `sub` required. Roles come from a dotted claim path mapped to Ledger roles; a valid
  token with no mapped role is authorised for nothing (403). Without OIDC configuration every
  protected route answers 503; there is no anonymous or development bypass.
- Authorisation uses a fixed role matrix (`app.authz`):

  | Role | Permissions |
  |---|---|
  | viewer | read |
  | preparer | read, import, request run, rederive, manual match, reject, resolve exception, upload document, sync |
  | approver | read, rederive, approve, reject, resolve exception |
  | poster | read, export, mark posted |
  | admin | read, rederive, manage rule sets, manage connections, lock periods, manage workspaces, sync |

  The administrator configures but cannot approve or post. One deployment serves one
  organisation; workspaces separate entities or books, and any role holder can access every
  workspace of the deployment.
- The review interface uses server-rendered forms, no JavaScript, a CSP of `default-src 'none'`
  with same-origin styles and form actions, no cookies of its own. It runs behind an
  authenticating reverse proxy that forwards the user's bearer token; the service still
  verifies the token on every request. Every POST must carry `Origin` equal to
  `LEDGER_PUBLIC_ORIGIN` and, when sent, `Sec-Fetch-Site: same-origin`; without a configured
  public origin every POST is refused.
- Secrets are read from the environment only and wrapped so they never appear in reprs or
  logs. Provider tokens are encrypted with AES-256-GCM; the associated data
  `workspace|connection|kind` binds each ciphertext to its row; `LEDGER_TOKEN_KEYS` supports
  rotation (first key encrypts, any listed key decrypts).
- Webhooks are authenticated by provider signature over the raw body before any parsing,
  database access or logging; bodies are capped by `LEDGER_MAX_UPLOAD_BYTES`. A webhook only
  says "something changed"; the resulting sync job fetches the data through the authenticated
  API.

## 5. Decisions and trade-offs

| Decision | Alternative considered | Reason |
|---|---|---|
| Select among pre-scored patterns (set packing) | CP-SAT over per-edge allocation variables | every chosen object has constant allocations and adjustments and a complete explanation; scores stay additive and auditable; the model is small |
| Look-elsewhere-corrected amount evidence | a constant u for "amount matches" | stops rent rolls and subset-sum coincidences from manufacturing confidence |
| Per-decision margins with the tie-break independence property | a single runner-up cut on the whole solution | a per-transaction confidence a reviewer can read; proposals provably independent of solver tie-breaks |
| Deterministic-time budgets; exhaustion means abstention | wall-clock limits | the same input gives the same output regardless of machine load |
| Integer millibits, Decimal logarithms | floating-point scores | exact, reproducible arithmetic on every decision path |
| Adjustment rules decide acceptability; amount is always exactly the difference | tolerance-based rounding | the balance identity holds by construction; nothing is rounded silently |
| Independent validator sharing no code with the stages | trusting the solver's output | a stage bug cannot be mirrored by the code that checks it |
| Invariants and hash chain in the database | application-only checks | a buggy application process cannot silently violate them |
| Effective open balance with posting marks | trusting the source balance | prevents double allocation before the accounting system reflects an approval |
| Language model output is grounded, capped, and never sets amounts | model-proposed matches | keeps a non-deterministic component out of the financial conclusion |
| Min-cost-flow fast path for pure 1:1 components | CP-SAT everywhere | most components are 1:1; same optimum (property-tested against CP-SAT and SciPy) |
| PostgreSQL job queue with leases and fences | a separate broker | one stateful dependency; enqueue commits with the state change |
| Synchronous psycopg in FastAPI's thread pool | an async database stack | explicit transactions and row locks are simpler; throughput is bound by the database |
| QuickBooks write-back only for proposals without adjustments | posting adjustments as journal entries | Ledger does not create general-ledger entries |
| No reversal of approved allocations | a reversal workflow | keeps the insert-only invariants simple; corrections are made in the accounting system |
| Single organisation per deployment | multi-tenant authorisation | scope; workspaces separate books within one organisation |
