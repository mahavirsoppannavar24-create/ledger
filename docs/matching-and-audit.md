# Matching model, guarantees and audit

Ledger makes guarantees about its proposals, its review workflow and its audit log. This page
states each one, how it is enforced, and where it stops. Component descriptions are in
[architecture.md](architecture.md). Evidence that the checks run and pass is recorded in
[verification.md](verification.md).

Enforcement comes in three kinds:

- *engine*: established by the matching algorithm and re-checked for every proposal by the
  independent validator before a run can produce output;
- *database*: enforced by PostgreSQL constraints and triggers, so an application bug cannot
  violate it;
- *process*: enforced by the application's use cases under row locks.

## 1. Money

- Amounts are `Money(minor: int, currency: str)`: integer minor units with an ISO 4217 code and
  the currency's exponent from a registry (extendable per rule set with `extra_currencies`).
- `Decimal` appears only at boundaries. `Money.from_decimal` does not round: it refuses values
  with more precision than the currency allows.
- Binary floats are rejected everywhere money is parsed: file parsers, canonical JSON, the
  codec, provider responses (JSON numbers are decoded as `Decimal`), and CLI JSON input.
- Scores are integers (millibits). Logarithms are computed with `Decimal` at precision 50 and
  rounded half-even. Text similarities are integer permille from integer edit distances.
- In the database, amounts are `bigint` minor units with a currency code.

The only floating-point values in the engine are CP-SAT parameters (the deterministic-time
budget) and the bound CP-SAT reports, which is read only under the conditions in section 3.2.

## 2. The evidence model

### 2.1 Pattern score

A pattern `pi` is one complete explanation of one bank transaction `t`: a set of allocations to
open items (each settling the item or part-paying it) and at most one labelled adjustment. Its
score is the log-odds, in millibits (1000 x log2), that `pi` is the right explanation rather than
leaving `t` unmatched:

```
S(pi) = prior
      + amount term
      + sum over allocated items (reference term + date term + memo term)
      + sum over distinct entity clusters (entity term)
      + group-size term log2(p_k / p_1)
      - sum over adjustments (rule penalty)
      - language-model clip (when applicable)
```

`prior = log2(lambda / (1 - lambda))` with `lambda = prior_match_probability`. Every other term
with fixed m and u weighs `log2(m/u)` from the rule set. Every term is a `ScoreTerm` (feature,
level, weight, m, u, item, detail) stored in the explanation, and the stored score equals the
sum of the stored terms exactly. Only patterns with `S > 0` are offered to the solver.

Maximising the sum of chosen scores subject to the packing constraints is maximum a posteriori
selection under this model, with independence between features as its stated assumption. The
m/u values shipped in `examples/rulesets/default.toml` are starting values; they are not fitted
to any data set and should be calibrated on labelled history before the scores are read as
calibrated probabilities.

### 2.2 Amount evidence with look-elsewhere correction

For full settlements the amount level is `exact` (no adjustment) or `within_rule` (an
adjustment rule bridges the difference, with band `W` equal to that rule's cap; `W = 0` for
`exact`). The u-probability is estimated per transaction instead of being a constant:

- size 1: `u = (c + 1) / (n + 1)`, where `n` is the number of matchable open amounts in the
  transaction's currency and direction and `c` is how many of them lie in `[|A| - W, |A| + W]`;
- size `k >= 2`: `p_k = min(1, (W + 1) / R_k)` with
  `R_k = (sum of the k largest - sum of the k smallest candidate amounts) + 1`, and
  `u_k = 1 - (1 - p_k)^C(n_t, k)`, where `n_t` is the number of candidate items searched for
  this transaction. The power is computed in `Decimal` as `exp(C * ln(1 - p))`.

In both cases `u_eff = min(u, u_cap)` with `u_cap` the rule set's u for that level, and the
weight is `log2(m / u_eff)`. Consequences: in a rent roll where many tenants owe the same
amount, an exact amount match earns little evidence; a lumped payment whose total many
k-subsets could reach earns little credit for the fact that one of them does. Partial payments
use fixed levels: `partial_equal_installment` when the open balance is `j` times the payment
for some `2 <= j <= max_installments`, else `partial_other`.

### 2.3 Language-model evidence

- A reference read by the language model from remittance text can raise the reference level
  only to `remittance_llm`, which has its own (weaker) m/u.
- Within one pattern the total positive weight resting on language-model evidence is clipped
  to `max_llm_evidence_millibits`; the clip is a visible negative term.
- Language-model output never sets an allocation amount
  (`EvidenceSource.LLM_INTERPRETED.prescribes_allocations` is false). Allocations always come
  from open balances and bank amounts.
- Every reference, amount and payer name the model returns must occur verbatim in the input
  text, and the spans are computed by Ledger, not taken from the model. Ungrounded values and
  refusals are recorded and never become evidence.

### 2.4 Document evidence

Fields extracted by Azure Document Intelligence contribute only after deterministic validation
against the item they are linked to: `InvoiceId` must equal the item's document number after
canonicalisation and `InvoiceTotal` must equal the item's total exactly (same currency, same
minor units), or nothing from the document is used. The payer name is used only when its
similarity to the item's counterparty reaches a fixed threshold. A field whose structured value
disagrees with its printed text is flagged by the extractor and never validated. Each field
keeps its provenance: document id, page, polygon, span, extractor identity and version,
confidence.

## 3. Selection and abstention

### 3.1 What is optimal

Per connected component of the candidate graph, the solver selects at most one pattern per
transaction such that no item is allocated beyond its open amount, maximising total score.
When a component's status is `optimal` or `optimal_fast_path`, the selection is optimal
among the patterns that were enumerated. A pattern is not enumerated when:

- the pair was not keyed by reference, entity or amount, or fell outside the date window;
- the edge was cut by `max_candidates_per_transaction` or by sparsification of an oversized
  component;
- a group would contain more than `max_group_size` items, or an item reachable only through the
  AMOUNT key (an amount coincidence alone never groups items);
- the difference to the bank amount is not explained by an adjustment rule within its caps;
- enumeration of readings that could score above 0 hit `max_search_nodes_per_transaction`, or
  more than `max_patterns_per_transaction` such readings exist; the transaction is then flagged
  and cannot be proposed (section 3.4). Readings that provably cannot score above 0 could not
  be selected anyway, so they are not counted and never flag a transaction.

### 3.2 Solver status

- The min-cost-flow fast path always proves optimality or raises a defect.
- CP-SAT runs with one worker, a fixed seed and a deterministic-time budget. OPTIMAL is used as
  proven. FEASIBLE or UNKNOWN on the main solve means the budget was exhausted: the whole
  component abstains (`solver_budget_exhausted`), and the incumbent is shown to reviewers with
  margin 0 and no alternatives.
- INFEASIBLE or MODEL_INVALID cannot occur for a well-formed model (selecting nothing is always
  feasible) and raises `SolverModelError`, a defect.
- CP-SAT's floating objective value is never read; objectives are recomputed from integer
  variable values. Its bound is read only under FEASIBLE, floored and clamped between the
  incumbent and the sum of positive coefficients (all coefficients are below 2^53, so the bound
  is an exactly representable integer). Under UNKNOWN the trivial bound is used, because
  CP-SAT can report a bound of 0 before presolve completes.

### 3.3 Margins and the tie-break independence property

For a transaction `t` whose optimal choice is `pi*`:

```
margin_t = OPT - OPT(pi* forbidden)
```

*Property.* If `margin_t > 0`, every optimal solution of the component chooses `pi*` for `t`.
*Proof:* an optimal solution not choosing `pi*` is feasible for the restricted problem, so
`OPT(pi* forbidden) >= OPT`, i.e. `margin_t <= 0`.

Because a proposal requires `margin_t >= margin_min_millibits > 0`, the set of proposals does
not depend on which optimum the solver returns, nor on its seed, nor on the order in which
equal-scored patterns are presented. An exact tie (two identical invoices, one payment) has
margin 0 and is always `ambiguous_match`.

When the restricted re-solve is not proven optimal within `max_deterministic_time_per_margin`,
the margin is computed from the solver's upper bound on the restricted optimum. The result is a
lower bound on the true margin; it is flagged on the decision and noted in the explanation. A
lower bound can only make the classifier abstain more often. It never leads to a proposal that
the exact margin would not have made.

For transactions whose items no other transaction can touch, the margin is computed exactly
without a solve: `S(pi*) - max(0, best other pattern of t)`.

### 3.4 Classification

A transaction is proposed only if all of the following hold: its component was solved to proven
optimality; its own enumeration did not overflow; its chosen pattern does not use an item that
an overflowed transaction could also claim in a reading that could score above 0; it does not
use an item with an indistinguishable quarantined duplicate (same issue date, amount, document
number, due date, terms and references: the records cannot tell which one the payment settles);
its score is at least `propose_min_millibits`; its margin is at least `margin_min_millibits`.
The shipped rule set (1.3.0) sets both to 3000 mb. The score is the evidence against leaving the
payment unmatched, the margin is the evidence against the best other selection, and each must
reach the same 3 bits. A transaction that fails any of these becomes, in this order of
precedence, `solver_budget_exhausted`, `combinatorial_ambiguity`, `contested_match`,
`ambiguous_match`, `low_confidence_match` or `unmatched_transaction`; a transaction whose every
candidate edge was removed by sparsification is `candidates_pruned`. A transaction with no
positive reading whose best two non-positive readings ("near misses") are within the margin
threshold of each other is `ambiguous_match` with no chosen pattern. Exceptions list the chosen
pattern (if any), its alternatives with scores, and suggestions (including near misses at or
above `suggest_min_millibits`).

The thresholds set the risk/coverage trade-off. `ledger bench run --sweep` re-runs the full
pipeline over a range of `propose_min_millibits` values and records precision, recall and wrong
proposals at each; the resulting risk-coverage curve for the synthetic benchmark is in
[bench/REPORT.md](../bench/REPORT.md), next to the recall ceiling of a method that does not
guess (the share of true matches the records can identify at all).

`--no-abstention` (and benchmark method (b)) proposes every chosen pattern regardless of
thresholds. It exists for comparison and is not available through the service API.

## 4. Adjustments and the balance identity

Every proposal satisfies, in exact minor units:

```
sum(allocations) = |transaction amount| + sum(adjustment_sign(kind, direction) * amount)
```

| Adjustment kind | Receivable | Payable |
|---|---|---|
| `bank_fee` | +1 (fee netted from the receipt) | -1 (fee on top of the payment) |
| `early_payment_discount` | +1 | +1 |
| `short_pay_writeoff` | +1 | not allowed |
| `overpayment` | -1 | -1 |

Adjustments are not tolerances. A rule decides whether a difference is acceptable (kind,
direction, currency cap `max_abs`, rate cap `max_rate`, optional description regex, discount
terms and dates), and the adjustment amount is always exactly the difference. Each adjustment
records its rule as `<ruleset_id>/<rule id>`, its label and its amount. At most one adjustment
is generated per pattern. Nothing is rounded silently.

Enforcement: engine (by construction), validator (re-derived), database (a deferred constraint
trigger on `proposals` and `proposal_lines` re-computes the identity with
`ledger.adjustment_sign`, which mirrors the table above).

## 5. Independent validation

`engine.validate.IndependentValidator` re-checks every proposal against the raw `EngineInput`
and the rule set. It imports none of the matching stages (a test enforces this) and re-implements
what it needs from the specification, so a defect in a stage cannot be mirrored by the check.
A failure raises `ValidationDefect` and the run produces nothing. Such a failure is treated as
a bug and never as a business exception.

Checked per proposal:

- the transaction exists, is posted, non-zero, in a registered currency, not period-locked, and
  its version and signed amount equal the input; at most one proposal per transaction;
- every allocation, adjustment and allocated item is in the transaction's currency;
- allocations are positive, reference existing matchable items at their input version, match
  the transaction's direction, do not repeat an item, agree with `settles_item`, never use a
  quarantined item, and in total across the whole run never exceed any item's open amount;
- pattern kind agrees with the allocations; group size within the rule set; the mode is
  respected;
- the balance identity;
- adjustments: at most one; the rule exists in this rule set and applies to the kind,
  direction, currency and description; the amount is positive and within
  `min(max_abs, max_rate * |A|)`; discounts are recomputed from item terms, rounding mode,
  tolerance and date eligibility;
- score integrity: terms sum to the score; only known features and levels; fixed-u terms carry
  exactly the rule-set weight; one reference, date and memo term per allocated item and at most
  one entity term per cluster; date levels re-derived from the dates; prior, group-size and
  adjustment penalty terms equal the rule set's; the language-model clip keeps that evidence
  within its cap;
- amount evidence: recomputed exactly from the input population for single items; for groups,
  the claimed weight must lie between the most favourable value the formula allows for any
  candidate set drawn from the input population and the configured cap (the validator cannot
  reproduce candidate generation without re-implementing it, so this check is a sound bound,
  not an equality);
- thresholds (when abstention is on): score and margin at least their minimums.

Manual matches pass through the same validator with the score and threshold checks waived (a
human match has no evidence score); every structural check applies.

## 6. Determinism and reproducibility

Ledger guarantees the following. For a given engine build (Ledger version, `ALGORITHM_VERSION`,
pinned dependency versions including OR-Tools), the same canonical input, the same rule set and
the same options produce byte-identical canonical proposals, exceptions and statistics, and
therefore the same `output_digest`. Stage timings are excluded from the digest.

The guarantee rests on input canonicalisation (every collection sorted by id; input order is
irrelevant); content ids for every output; documented sort orders; integer arithmetic;
deterministic solver parameters (one worker, fixed seed, deterministic-time budgets, never
wall-clock time); canonical model construction order; no clocks, locale or iteration-order
dependence in explanation text.

- Run identity: `input_digest` is the SHA-256 of the canonical input; the rule set id is
  `name@version#<first 12 hex of the content hash>`; proposal ids are content ids over the input
  digest, rule set id, algorithm version and pattern id.
- Stored runs: the service stores the canonical input snapshot of every run
  (`run_inputs`; the database checks `sha256(body) = input_digest`, and the snapshot is checked
  again on read) and refuses to persist a result whose input digest differs from it.
- Re-derivation: `ledger rederive` and `POST .../runs/{id}/rederive` re-run the engine on the
  snapshot and the stored rule-set source and compare digests. Exit 0 means reproduced; exit 1
  means the files are not that run's input or rule set; exit 4 means the same input and rule set
  produced a different output, a determinism defect.
- Non-deterministic extractors: document and remittance extraction results are cached by
  (input digest, extractor, version) and the run snapshot contains the extracted evidence, so a
  run never depends on calling a model again.

The guarantee has a limit. OR-Tools documents determinism for one worker with fixed parameters
on the same binary. Bit-identical behaviour of deterministic-time limits across OR-Tools builds
or platforms is not established. When optimality is proven, proposals do not depend on this (the
property in section 3.3). Which components exhaust their budget, and margins that are lower
bounds, could differ under a different build.

## 7. Review and posting guarantees

| Guarantee | Enforcement |
|---|---|
| A bank transaction is allocated by at most one approved proposal | database (`approved_transactions` primary key), process (staleness check under row locks) |
| Approved allocations never exceed an item's effective open balance | database (deferred trigger over `item_effective_open`), process (staleness check) |
| A proposal is approved only against the transaction and item versions it was computed from | process (staleness: any version change marks it `stale`; 409) |
| Proposal states follow the state machine | database (`proposal_transitions` table and update trigger), process (`check_transition`) |
| One approver cannot provide both approvals of a four-eyes proposal | database (partial unique indexes per actor and stage), process |
| The preparer of a run or manual match cannot approve it, when the rule set separates duties | process |
| A currency without a configured four-eyes threshold always needs two approvals | process (`requires_two_approvals`, decided when the proposal is stored) |
| Booking dates on or before a period lock are never matched or approved | engine (exclusion), validator, process (staleness) |
| Proposals, proposal lines, decisions and version histories are never updated or deleted (proposals: only `state` changes) | database (triggers reject UPDATE/DELETE/TRUNCATE; the service role has no DELETE or TRUNCATE privilege except on OAuth states) |
| A proposal is posted to QuickBooks at most once per export attempt | database (unique idempotency key), provider (`requestid` deduplication) |
| QuickBooks write-back never posts against an item that changed since approval | process (re-read of SyncToken, party, currency and balance immediately before the POST; any difference marks the export item `stale` and writes nothing) |

Residual window: an invoice can change in QuickBooks between that re-read and the POST,
because QuickBooks does not check linked transactions' SyncTokens when a payment is created.
The window is one request.

Approved allocations cannot be reversed inside Ledger. Corrections are made in the accounting
system; the next sync brings the changed balances back, and the effective open balance
accounts for allocations until the source reflects them (section 4.7 of
[architecture.md](architecture.md#47-effective-open-balance)).

## 8. Audit log

### 8.1 Structure

Every state change (imports, syncs, rule-set registration and activation, run lifecycle,
decisions, manual matches, exception resolutions, period locks, exports, posting marks,
connection status changes, credential rotations, verified webhooks) appends an event in the
same database transaction as the change. Events form one hash chain per workspace:

```
body    = canonical JSON {event_id, event_type, workspace_id, seq, actor{subject, roles},
                          occurred_at, subject_ids, payload}
hash    = sha256(prev_hash || body)
genesis = sha256("ledger-genesis:" || workspace_id)
```

An insert trigger locks the workspace's chain head, checks that `seq` follows it, that
`prev_hash` equals the head hash, that `hash` is the SHA-256 of `prev_hash || body`, and that
the row's columns agree with the hashed body; it then advances the head. Triggers reject
UPDATE, DELETE and TRUNCATE on `events`. Credential events never contain secrets.

Decision events record who (OIDC subject and roles), when, what (proposal, decision kind,
stage, state transition) and why (the reason given). Proposals carry the rule set id, the
algorithm and engine version, the score terms and the margin; run events carry the input digest
and output digest.

### 8.2 Verification

`ledger verify-chain --workspace <id>` and `GET /api/v1/workspaces/{id}/audit/verify` recompute
the chain in Python from the stored bodies, independently of the database trigger, and report
the first broken sequence number. The CLI exits 4 on a broken chain.

### 8.3 Limits

- The chain detects modification, deletion or insertion of individual events by anyone who does
  not also recompute every later hash. It does not protect against an actor with schema-owner
  or superuser rights who disables the triggers and rewrites a workspace's chain end to end:
  the chain head is not anchored outside the database. To detect that, the head hash reported
  by `verify-chain` must be recorded somewhere the database's administrators cannot alter.
- The service role (`ledger_app`) has UPDATE privilege on tables in general; insert-only tables
  are protected by triggers, not by privileges. The role split in `deploy/postgres/roles.sql`
  keeps the running service off the schema owner, which can drop triggers.
- Job rows are operational state and are not in the chain; the business effects of jobs are.

## 9. What is not guaranteed

- The correctness of a proposal. A proposal is the best explanation under the evidence model
  with a margin over the alternatives. It is not proof. The default m/u values are not
  calibrated on real data. Under the default parameters a payment with an exact name and
  amount match but no reference scores below zero (the `absent` reference weight and the prior
  outweigh it), so it is never proposed; it reaches a reviewer only as a near miss
  (`ambiguous_match` or a suggestion on `unmatched_transaction`).
- The completeness of the search. Enumeration limits, candidate caps and sparsification can
  omit the true explanation. Overflow and budget exhaustion are reported as abstention, and a
  transaction that lost every edge to sparsification as `candidates_pruned`. Edges removed by
  the per-transaction cap from a transaction that keeps other edges are counted in run
  statistics but not reported per transaction.
- Group amount evidence is conservative. For small lumped payments the computed `u_k` often
  reaches the cap, so the amount term contributes little and such payments depend on reference
  and entity evidence to be proposed.
- Cross-build determinism of budget-limited solves (section 6).
- External anchoring of the audit chain (section 8.3).
- Provider data. Plaid and QuickBooks data are taken as reported, after validation of
  currency and precision. Known provider-side gaps are listed in
  [integrations.md](integrations.md).

On the synthetic benchmark the full pipeline is tuned toward precision. It abstains where the
records cannot single out a reading, and also on some of the true matches they do identify, so
its recall stays below the recall ceiling of a method that does not guess. The current figures,
the commands and seeds that produced them, the risk-coverage curve and results by case type are
in [bench/REPORT.md](../bench/REPORT.md).
