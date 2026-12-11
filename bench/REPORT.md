# Ledger matching benchmark on synthetic data

All datasets are labelled **SYNTHETIC** and produced by the seeded generator `ledger.bench.generator`. Each section below is rendered from one results file; the index repeats fields of those files and adds nothing else.

| Results file | Label | Seed | Transactions | Open items | Rule set | Engine | Algorithm | Methods (F1) |
|---|---|---|---|---|---|---|---|---|
| `bench/results/scale-1k-seed-20261.json` | SYNTHETIC | 20261 | 1108 | 1272 | `default@1.3.0#96220fdebfe9` | 0.1.0 | 4 | (a) 0.8228, (b) 0.7914, (c) 0.8765 |
| `bench/results/scale-5k-seed-20261.json` | SYNTHETIC | 20261 | 5465 | 6380 | `default@1.3.0#96220fdebfe9` | 0.1.0 | 4 | (a) 0.8123, (b) 0.7783, (c) 0.9005 |
| `bench/results/scale-20k-seed-20261.json` | SYNTHETIC | 20261 | 22111 | 25496 | `default@1.3.0#96220fdebfe9` | 0.1.0 | 4 | (a) 0.8036, (b) 0.7598, (c) 0.8659 |

Match quality per method (fields of the results files; the recall ceiling is the share of true matches the records can identify, see each file's section):

| Results file | Method | Proposed | Correct | Wrong | Precision | Recall | F1 | Recall ceiling |
|---|---|---|---|---|---|---|---|---|
| `bench/results/scale-1k-seed-20261.json` | (a) | 863 | 778 | 85 | 0.9015 | 0.7568 | 0.8228 | 0.9601 |
| `bench/results/scale-1k-seed-20261.json` | (b) | 688 | 679 | 9 | 0.9869 | 0.6605 | 0.7914 | 0.9601 |
| `bench/results/scale-1k-seed-20261.json` | (c) | 802 | 802 | 0 | 1 | 0.7802 | 0.8765 | 0.9601 |
| `bench/results/scale-5k-seed-20261.json` | (a) | 4252 | 3784 | 468 | 0.8899 | 0.7471 | 0.8123 | 0.9595 |
| `bench/results/scale-5k-seed-20261.json` | (b) | 3338 | 3270 | 68 | 0.9796 | 0.6456 | 0.7783 | 0.9595 |
| `bench/results/scale-5k-seed-20261.json` | (c) | 4150 | 4149 | 1 | 0.9998 | 0.8192 | 0.9005 | 0.9595 |
| `bench/results/scale-20k-seed-20261.json` | (a) | 17076 | 15102 | 1974 | 0.8844 | 0.7363 | 0.8036 | 0.9594 |
| `bench/results/scale-20k-seed-20261.json` | (b) | 12926 | 12702 | 224 | 0.9827 | 0.6193 | 0.7598 | 0.9594 |
| `bench/results/scale-20k-seed-20261.json` | (c) | 15665 | 15663 | 2 | 0.9999 | 0.7636 | 0.8659 | 0.9594 |

Datasets were generated with `ledger bench generate --seed <seed> --scenario <file> --out <dataset>`; the scenario files are in `bench/scenarios/`. Generation is deterministic for a seed, scenario, generator version and NumPy version, and each dataset's digest below identifies it. Dataset files are not kept with the results; regenerate them with that command before re-running a results file's command.

| Results file | Dataset file | Seed | Customers | Vendors | Noise transactions | Dataset digest |
|---|---|---|---|---|---|---|
| `bench/results/scale-1k-seed-20261.json` | `bench/datasets/scale-1k-seed-20261.json` | 20261 | 160 | 48 | 80 | `9bea3241ec6d8b3bba8b7d1361fca592fa92634eaf418f59ad7a890952301400` |
| `bench/results/scale-5k-seed-20261.json` | `bench/datasets/scale-5k-seed-20261.json` | 20261 | 800 | 240 | 400 | `6ebf01c3d79893042799242b46ac94000cd42b9f6569434b3b3c99849480ae17` |
| `bench/results/scale-20k-seed-20261.json` | `bench/datasets/scale-20k-seed-20261.json` | 20261 | 3200 | 960 | 1600 | `2dae93f92553af1b698fd47652e6825867a6ccbce0dc6cf8fc953cd8231d1e0c` |

## Results file `bench/results/scale-1k-seed-20261.json`

Dataset label: **SYNTHETIC**. Every transaction, open item and party in this benchmark was produced by the seeded generator in `ledger.bench.generator`; none describes a real business. All figures below are rendered from the results file written by the command under Provenance; none is entered by hand.

### Provenance

| Field | Value |
|---|---|
| Command | `ledger bench run --dataset bench/datasets/scale-1k-seed-20261.json --ruleset examples/rulesets/default.toml --out bench/results/scale-1k-seed-20261.json --methods a,b,c --sweep 0,1000,2000,3000,4000,6000,9000,12000` |
| Dataset label | SYNTHETIC |
| Seed | 20261 |
| Dataset digest | `9bea3241ec6d8b3bba8b7d1361fca592fa92634eaf418f59ad7a890952301400` |
| Rule set | `default@1.3.0#96220fdebfe9` |
| Engine version | 0.1.0 |
| Algorithm version | 4 |
| Generator version | 1 |
| NumPy version (generator stream) | 2.5.5 |
| Interval confidence (percent) | 95 |

### Dataset

| Transactions | Open items | Counterparties | With a true match | Noise | Duplicate items | Unpaid items |
|---|---|---|---|---|---|---|
| 1108 | 1272 | 208 | 1028 | 80 | 24 | 166 |

Transactions by generated behaviour:

| Behaviour | Transactions |
|---|---|
| early_discount | 70 |
| exact | 575 |
| installment | 186 |
| lumped | 85 |
| noise | 80 |
| overpayment | 26 |
| processor_fee | 43 |
| short_pay | 27 |
| wire_fee | 16 |

Behaviours that fell back to an exact payment (adjustment above a limit):

| Behaviour | Fallbacks |
|---|---|
| lumped | 21 |
| processor_fee | 9 |
| short_pay | 8 |

### Methods

- **(a)** greedy rules: exact reference, then exact amount and name, first come first served by date
- **(b)** engine, optimal one-to-one assignment, no abstention
- **(c)** engine, full pipeline: group and partial patterns, margins, abstention

A proposal is correct only when its allocation set (items and amounts) equals the ground truth exactly. Precision is correct proposals over proposals; recall is correct proposals over transactions with a true match; automation rate is proposals over all transactions. Intervals are Wilson score intervals.

### Match quality

| Method | Proposed | Correct | Wrong | Missed | Precision | Precision interval | Recall | Recall interval | F1 | Automation rate | Automation interval |
|---|---|---|---|---|---|---|---|---|---|---|---|
| (a) | 863 | 778 | 85 | 250 | 0.9015 | [0.8798, 0.9196] | 0.7568 | [0.7297, 0.782] | 0.8228 | 0.7789 | [0.7535, 0.8023] |
| (b) | 688 | 679 | 9 | 349 | 0.9869 | [0.9753, 0.9931] | 0.6605 | [0.631, 0.6888] | 0.7914 | 0.6209 | [0.592, 0.649] |
| (c) | 802 | 802 | 0 | 226 | 1 | [0.9952, 1] | 0.7802 | [0.7538, 0.8044] | 0.8765 | 0.7238 | [0.6968, 0.7493] |

#### Recall ceiling for a method that does not guess

True matches the records cannot identify: any proposal there is a guess between readings no record field distinguishes, so a method that does not guess abstains and its recall is at most the knowable share. Criteria (`ledger.bench.cases`): U1 a true item has a same-day identical copy; U2 a partial payment without a usable reference and another open item of the payer it could part-pay; U3 a one-to-one payment without a reference and another open item of the payer with the same amount; U4 a lumped payment without a reference and another subset of the payer's items with the same total. The criteria are narrow, so the ceiling is an upper bound.

| With a true match | U1 | U2 | U3 | U4 | Knowable | Recall ceiling |
|---|---|---|---|---|---|---|
| 1028 | 2 | 29 | 7 | 3 | 987 | 0.9601 |

#### Results by generated behaviour

| Case | Transactions | With a true match | Unknowable | (a) correct | (a) wrong | (a) recall | (b) correct | (b) wrong | (b) recall | (c) correct | (c) wrong | (c) recall |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| early_discount | 70 | 70 | 1 | 0 | 41 | 0 | 43 | 0 | 0.6143 | 40 | 0 | 0.5714 |
| exact | 575 | 575 | 6 | 571 | 1 | 0.993 | 567 | 0 | 0.9861 | 514 | 0 | 0.8939 |
| installment | 186 | 186 | 29 | 133 | 2 | 0.7151 | 0 | 0 | 0 | 130 | 0 | 0.6989 |
| lumped | 85 | 85 | 4 | 46 | 2 | 0.5412 | 0 | 9 | 0 | 56 | 0 | 0.6588 |
| noise | 80 | 0 | 0 | 0 | 0 | n/a | 0 | 0 | n/a | 0 | 0 | n/a |
| overpayment | 26 | 26 | 0 | 17 | 0 | 0.6538 | 18 | 0 | 0.6923 | 17 | 0 | 0.6538 |
| processor_fee | 43 | 43 | 0 | 0 | 21 | 0 | 20 | 0 | 0.4651 | 18 | 0 | 0.4186 |
| short_pay | 27 | 27 | 1 | 0 | 18 | 0 | 20 | 0 | 0.7407 | 16 | 0 | 0.5926 |
| wire_fee | 16 | 16 | 0 | 11 | 0 | 0.6875 | 11 | 0 | 0.6875 | 11 | 0 | 0.6875 |

#### Results by how the payment shows the reference

| Case | Transactions | With a true match | Unknowable | (a) correct | (a) wrong | (a) recall | (b) correct | (b) wrong | (b) recall | (c) correct | (c) wrong | (c) recall |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| exact | 646 | 646 | 1 | 562 | 79 | 0.87 | 466 | 9 | 0.7214 | 624 | 0 | 0.9659 |
| missing | 340 | 340 | 35 | 197 | 0 | 0.5794 | 195 | 0 | 0.5735 | 161 | 0 | 0.4735 |
| noise | 80 | 0 | 0 | 0 | 0 | n/a | 0 | 0 | n/a | 0 | 0 | n/a |
| typo | 42 | 42 | 5 | 19 | 6 | 0.4524 | 18 | 0 | 0.4286 | 17 | 0 | 0.4048 |

Wrong counts proposals whose allocation set differs from the truth (noise rows: any proposal). Recall is correct proposals over transactions with a true match in the row.

### Exceptions by kind

| Kind | (a) | (b) | (c) |
|---|---|---|---|
| ambiguous_match | n/a | 0 | 124 |
| candidates_pruned | n/a | 35 | 35 |
| combinatorial_ambiguity | n/a | 0 | 2 |
| contested_match | n/a | 0 | 21 |
| duplicate_item_suspected | n/a | 24 | 24 |
| duplicate_transaction_suspected | n/a | 0 | 0 |
| low_confidence_match | n/a | 0 | 0 |
| period_locked | n/a | 0 | 0 |
| solver_budget_exhausted | n/a | 0 | 0 |
| unmatched_transaction | 245 | 385 | 124 |
| unsupported_currency | n/a | 0 | 0 |

Method (a) produces no typed exceptions; its row counts transactions it left unmatched.

### Abstention quality

Transactions on which the full pipeline abstained, and how often the one-to-one method without abstention answered them wrongly.

| Abstained | Wrong without abstention | Share | Interval |
|---|---|---|---|
| 182 | 88 | 0.4835 | [0.412, 0.5557] |

### Risk and coverage

Method (c) re-run with the abstention threshold `propose_min_millibits` varied (`margin_min_millibits` unchanged): precision and recall across the threshold. Coverage is proposals over all transactions; risk is wrong proposals over proposals (1 - precision).

| propose_min_millibits | Rule set | Proposed | Correct | Wrong | Precision | Recall | F1 | Coverage | Coverage interval | Risk | Risk interval |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 0 | `default@1.3.0#326d29a7b976` | 802 | 802 | 0 | 1 | 0.7802 | 0.8765 | 0.7238 | [0.6968, 0.7493] | 0 | [0, 0.0048] |
| 1000 | `default@1.3.0#0e3aabf69d35` | 802 | 802 | 0 | 1 | 0.7802 | 0.8765 | 0.7238 | [0.6968, 0.7493] | 0 | [0, 0.0048] |
| 2000 | `default@1.3.0#46d49995901a` | 802 | 802 | 0 | 1 | 0.7802 | 0.8765 | 0.7238 | [0.6968, 0.7493] | 0 | [0, 0.0048] |
| 3000 | `default@1.3.0#96220fdebfe9` | 802 | 802 | 0 | 1 | 0.7802 | 0.8765 | 0.7238 | [0.6968, 0.7493] | 0 | [0, 0.0048] |
| 4000 | `default@1.3.0#a823c27eb4fe` | 750 | 750 | 0 | 1 | 0.7296 | 0.8436 | 0.6769 | [0.6488, 0.7038] | 0 | [0, 0.0051] |
| 6000 | `default@1.3.0#fd4ea462bd2c` | 690 | 690 | 0 | 1 | 0.6712 | 0.8033 | 0.6227 | [0.5938, 0.6508] | 0 | [0, 0.0055] |
| 9000 | `default@1.3.0#250797a6c77a` | 558 | 558 | 0 | 1 | 0.5428 | 0.7037 | 0.5036 | [0.4742, 0.533] | 0 | [0, 0.0068] |
| 12000 | `default@1.3.0#c14ac5dcc69d` | 461 | 461 | 0 | 1 | 0.4484 | 0.6192 | 0.4161 | [0.3874, 0.4453] | 0 | [0, 0.0083] |

### Runtime

Wall-clock milliseconds on the machine that ran the command; timings are excluded from run digests and vary between machines.

| Method | Wall time (ms) | Stage timings (ms) |
|---|---|---|
| (a) | 7 | n/a |
| (b) | 1436 | candidates 315, classify 0, duplicates 1, entities 41, explain 12, normalize 47, patterns 26, prepare 17, scoring 33, solve 0, validate 222 |
| (c) | 1560 | candidates 303, classify 1, duplicates 1, entities 41, explain 16, normalize 47, patterns 441, prepare 16, scoring 73, solve 220, validate 266 |

Engine statistics (deterministic):

| Method | Statistics |
|---|---|
| (b) | components 76, edges 8116, edges_dropped_sparsify 18527, edges_dropped_top_k 22, edges_dropped_top_k_in_envelope 22, edges_dropped_window 10156, largest_component_items 288, largest_component_transactions 277, margin_lower_bounds 0, overflowed_transactions 0, oversized_components 0, pairs_possible 872832, patterns 688, proposals 688, pruned_transactions 35, sparsify_rounds 9 |
| (c) | components 76, edges 8116, edges_dropped_sparsify 18527, edges_dropped_top_k 22, edges_dropped_top_k_in_envelope 22, edges_dropped_window 10156, largest_component_items 288, largest_component_transactions 277, margin_lower_bounds 0, overflowed_transactions 2, oversized_components 0, pairs_possible 872832, patterns 1247, proposals 802, pruned_transactions 35, sparsify_rounds 9 |

## Results file `bench/results/scale-5k-seed-20261.json`

Dataset label: **SYNTHETIC**. Every transaction, open item and party in this benchmark was produced by the seeded generator in `ledger.bench.generator`; none describes a real business. All figures below are rendered from the results file written by the command under Provenance; none is entered by hand.

### Provenance

| Field | Value |
|---|---|
| Command | `ledger bench run --dataset bench/datasets/scale-5k-seed-20261.json --ruleset examples/rulesets/default.toml --out bench/results/scale-5k-seed-20261.json --methods a,b,c --sweep 0,1000,2000,3000,4000,6000,9000,12000` |
| Dataset label | SYNTHETIC |
| Seed | 20261 |
| Dataset digest | `6ebf01c3d79893042799242b46ac94000cd42b9f6569434b3b3c99849480ae17` |
| Rule set | `default@1.3.0#96220fdebfe9` |
| Engine version | 0.1.0 |
| Algorithm version | 4 |
| Generator version | 1 |
| NumPy version (generator stream) | 2.5.5 |
| Interval confidence (percent) | 95 |

### Dataset

| Transactions | Open items | Counterparties | With a true match | Noise | Duplicate items | Unpaid items |
|---|---|---|---|---|---|---|
| 5465 | 6380 | 1040 | 5065 | 400 | 140 | 789 |

Transactions by generated behaviour:

| Behaviour | Transactions |
|---|---|
| early_discount | 304 |
| exact | 2748 |
| installment | 933 |
| lumped | 497 |
| noise | 400 |
| overpayment | 143 |
| processor_fee | 215 |
| short_pay | 151 |
| wire_fee | 74 |

Behaviours that fell back to an exact payment (adjustment above a limit):

| Behaviour | Fallbacks |
|---|---|
| lumped | 99 |
| overpayment | 6 |
| processor_fee | 49 |
| short_pay | 27 |

### Methods

- **(a)** greedy rules: exact reference, then exact amount and name, first come first served by date
- **(b)** engine, optimal one-to-one assignment, no abstention
- **(c)** engine, full pipeline: group and partial patterns, margins, abstention

A proposal is correct only when its allocation set (items and amounts) equals the ground truth exactly. Precision is correct proposals over proposals; recall is correct proposals over transactions with a true match; automation rate is proposals over all transactions. Intervals are Wilson score intervals.

### Match quality

| Method | Proposed | Correct | Wrong | Missed | Precision | Precision interval | Recall | Recall interval | F1 | Automation rate | Automation interval |
|---|---|---|---|---|---|---|---|---|---|---|---|
| (a) | 4252 | 3784 | 468 | 1281 | 0.8899 | [0.8802, 0.899] | 0.7471 | [0.7349, 0.7589] | 0.8123 | 0.778 | [0.7668, 0.7889] |
| (b) | 3338 | 3270 | 68 | 1795 | 0.9796 | [0.9743, 0.9839] | 0.6456 | [0.6323, 0.6587] | 0.7783 | 0.6108 | [0.5978, 0.6236] |
| (c) | 4150 | 4149 | 1 | 916 | 0.9998 | [0.9986, 1] | 0.8192 | [0.8083, 0.8295] | 0.9005 | 0.7594 | [0.7479, 0.7705] |

#### Recall ceiling for a method that does not guess

True matches the records cannot identify: any proposal there is a guess between readings no record field distinguishes, so a method that does not guess abstains and its recall is at most the knowable share. Criteria (`ledger.bench.cases`): U1 a true item has a same-day identical copy; U2 a partial payment without a usable reference and another open item of the payer it could part-pay; U3 a one-to-one payment without a reference and another open item of the payer with the same amount; U4 a lumped payment without a reference and another subset of the payer's items with the same total. The criteria are narrow, so the ceiling is an upper bound.

| With a true match | U1 | U2 | U3 | U4 | Knowable | Recall ceiling |
|---|---|---|---|---|---|---|
| 5065 | 24 | 144 | 26 | 11 | 4860 | 0.9595 |

#### Results by generated behaviour

| Case | Transactions | With a true match | Unknowable | (a) correct | (a) wrong | (a) recall | (b) correct | (b) wrong | (b) recall | (c) correct | (c) wrong | (c) recall |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| early_discount | 304 | 304 | 5 | 0 | 201 | 0 | 205 | 2 | 0.6743 | 200 | 0 | 0.6579 |
| exact | 2748 | 2748 | 32 | 2703 | 35 | 0.9836 | 2665 | 5 | 0.9698 | 2578 | 0 | 0.9381 |
| installment | 933 | 933 | 150 | 639 | 7 | 0.6849 | 0 | 0 | 0 | 630 | 0 | 0.6752 |
| lumped | 497 | 497 | 16 | 300 | 4 | 0.6036 | 0 | 61 | 0 | 378 | 1 | 0.7606 |
| noise | 400 | 0 | 0 | 0 | 0 | n/a | 0 | 0 | n/a | 0 | 0 | n/a |
| overpayment | 143 | 143 | 0 | 93 | 1 | 0.6503 | 96 | 0 | 0.6713 | 93 | 0 | 0.6503 |
| processor_fee | 215 | 215 | 0 | 0 | 134 | 0 | 140 | 0 | 0.6512 | 135 | 0 | 0.6279 |
| short_pay | 151 | 151 | 1 | 0 | 86 | 0 | 106 | 0 | 0.702 | 86 | 0 | 0.5695 |
| wire_fee | 74 | 74 | 1 | 49 | 0 | 0.6622 | 58 | 0 | 0.7838 | 49 | 0 | 0.6622 |

#### Results by how the payment shows the reference

| Case | Transactions | With a true match | Unknowable | (a) correct | (a) wrong | (a) recall | (b) correct | (b) wrong | (b) recall | (c) correct | (c) wrong | (c) recall |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| exact | 3295 | 3295 | 16 | 2820 | 430 | 0.8558 | 2320 | 65 | 0.7041 | 3217 | 0 | 0.9763 |
| missing | 1553 | 1553 | 173 | 864 | 2 | 0.5563 | 824 | 1 | 0.5306 | 802 | 0 | 0.5164 |
| noise | 400 | 0 | 0 | 0 | 0 | n/a | 0 | 0 | n/a | 0 | 0 | n/a |
| typo | 217 | 217 | 16 | 100 | 36 | 0.4608 | 126 | 2 | 0.5806 | 130 | 1 | 0.5991 |

Wrong counts proposals whose allocation set differs from the truth (noise rows: any proposal). Recall is correct proposals over transactions with a true match in the row.

### Exceptions by kind

| Kind | (a) | (b) | (c) |
|---|---|---|---|
| ambiguous_match | n/a | 0 | 432 |
| candidates_pruned | n/a | 530 | 530 |
| combinatorial_ambiguity | n/a | 0 | 7 |
| contested_match | n/a | 0 | 64 |
| duplicate_item_suspected | n/a | 140 | 140 |
| duplicate_transaction_suspected | n/a | 0 | 0 |
| low_confidence_match | n/a | 0 | 0 |
| period_locked | n/a | 0 | 0 |
| solver_budget_exhausted | n/a | 0 | 0 |
| unmatched_transaction | 1213 | 1597 | 282 |
| unsupported_currency | n/a | 0 | 0 |

Method (a) produces no typed exceptions; its row counts transactions it left unmatched.

### Abstention quality

Transactions on which the full pipeline abstained, and how often the one-to-one method without abstention answered them wrongly.

| Abstained | Wrong without abstention | Share | Interval |
|---|---|---|---|
| 1033 | 510 | 0.4937 | [0.4633, 0.5242] |

### Risk and coverage

Method (c) re-run with the abstention threshold `propose_min_millibits` varied (`margin_min_millibits` unchanged): precision and recall across the threshold. Coverage is proposals over all transactions; risk is wrong proposals over proposals (1 - precision).

| propose_min_millibits | Rule set | Proposed | Correct | Wrong | Precision | Recall | F1 | Coverage | Coverage interval | Risk | Risk interval |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 0 | `default@1.3.0#326d29a7b976` | 4150 | 4149 | 1 | 0.9998 | 0.8192 | 0.9005 | 0.7594 | [0.7479, 0.7705] | 0.0002 | [0, 0.0014] |
| 1000 | `default@1.3.0#0e3aabf69d35` | 4150 | 4149 | 1 | 0.9998 | 0.8192 | 0.9005 | 0.7594 | [0.7479, 0.7705] | 0.0002 | [0, 0.0014] |
| 2000 | `default@1.3.0#46d49995901a` | 4150 | 4149 | 1 | 0.9998 | 0.8192 | 0.9005 | 0.7594 | [0.7479, 0.7705] | 0.0002 | [0, 0.0014] |
| 3000 | `default@1.3.0#96220fdebfe9` | 4150 | 4149 | 1 | 0.9998 | 0.8192 | 0.9005 | 0.7594 | [0.7479, 0.7705] | 0.0002 | [0, 0.0014] |
| 4000 | `default@1.3.0#a823c27eb4fe` | 4044 | 4043 | 1 | 0.9998 | 0.7982 | 0.8877 | 0.74 | [0.7282, 0.7514] | 0.0002 | [0, 0.0014] |
| 6000 | `default@1.3.0#fd4ea462bd2c` | 3722 | 3721 | 1 | 0.9997 | 0.7346 | 0.8469 | 0.6811 | [0.6686, 0.6933] | 0.0003 | [0, 0.0015] |
| 9000 | `default@1.3.0#250797a6c77a` | 2856 | 2855 | 1 | 0.9996 | 0.5637 | 0.7209 | 0.5226 | [0.5093, 0.5358] | 0.0004 | [0.0001, 0.002] |
| 12000 | `default@1.3.0#c14ac5dcc69d` | 2401 | 2400 | 1 | 0.9996 | 0.4738 | 0.6429 | 0.4393 | [0.4262, 0.4525] | 0.0004 | [0.0001, 0.0024] |

### Runtime

Wall-clock milliseconds on the machine that ran the command; timings are excluded from run digests and vary between machines.

| Method | Wall time (ms) | Stage timings (ms) |
|---|---|---|
| (a) | 41 | n/a |
| (b) | 7035 | candidates 3576, classify 0, duplicates 9, entities 622, explain 65, normalize 271, patterns 20, prepare 107, scoring 64, solve 1, validate 1156 |
| (c) | 9880 | candidates 3601, classify 1, duplicates 9, entities 613, explain 82, normalize 285, patterns 1523, prepare 83, scoring 64, solve 1198, validate 1480 |

Engine statistics (deterministic):

| Method | Statistics |
|---|---|
| (b) | components 688, edges 27622, edges_dropped_sparsify 236090, edges_dropped_top_k 166342, edges_dropped_top_k_in_envelope 166342, edges_dropped_window 179288, largest_component_items 438, largest_component_transactions 372, margin_lower_bounds 0, overflowed_transactions 0, oversized_components 0, pairs_possible 21360000, patterns 3342, proposals 3338, pruned_transactions 530, sparsify_rounds 20 |
| (c) | components 688, edges 27622, edges_dropped_sparsify 236090, edges_dropped_top_k 166342, edges_dropped_top_k_in_envelope 166342, edges_dropped_window 179288, largest_component_items 438, largest_component_transactions 372, margin_lower_bounds 0, overflowed_transactions 7, oversized_components 0, pairs_possible 21360000, patterns 5635, proposals 4150, pruned_transactions 530, sparsify_rounds 20 |

## Results file `bench/results/scale-20k-seed-20261.json`

Dataset label: **SYNTHETIC**. Every transaction, open item and party in this benchmark was produced by the seeded generator in `ledger.bench.generator`; none describes a real business. All figures below are rendered from the results file written by the command under Provenance; none is entered by hand.

### Provenance

| Field | Value |
|---|---|
| Command | `ledger bench run --dataset bench/datasets/scale-20k-seed-20261.json --ruleset examples/rulesets/default.toml --out bench/results/scale-20k-seed-20261.json --methods a,b,c --sweep 0,1000,2000,3000,4000,6000,9000,12000` |
| Dataset label | SYNTHETIC |
| Seed | 20261 |
| Dataset digest | `2dae93f92553af1b698fd47652e6825867a6ccbce0dc6cf8fc953cd8231d1e0c` |
| Rule set | `default@1.3.0#96220fdebfe9` |
| Engine version | 0.1.0 |
| Algorithm version | 4 |
| Generator version | 1 |
| NumPy version (generator stream) | 2.5.5 |
| Interval confidence (percent) | 95 |

### Dataset

| Transactions | Open items | Counterparties | With a true match | Noise | Duplicate items | Unpaid items |
|---|---|---|---|---|---|---|
| 22111 | 25496 | 4160 | 20511 | 1600 | 536 | 3218 |

Transactions by generated behaviour:

| Behaviour | Transactions |
|---|---|
| early_discount | 1350 |
| exact | 10942 |
| installment | 3963 |
| lumped | 1966 |
| noise | 1600 |
| overpayment | 580 |
| processor_fee | 834 |
| short_pay | 570 |
| wire_fee | 306 |

Behaviours that fell back to an exact payment (adjustment above a limit):

| Behaviour | Fallbacks |
|---|---|
| lumped | 361 |
| overpayment | 30 |
| processor_fee | 187 |
| short_pay | 154 |

### Methods

- **(a)** greedy rules: exact reference, then exact amount and name, first come first served by date
- **(b)** engine, optimal one-to-one assignment, no abstention
- **(c)** engine, full pipeline: group and partial patterns, margins, abstention

A proposal is correct only when its allocation set (items and amounts) equals the ground truth exactly. Precision is correct proposals over proposals; recall is correct proposals over transactions with a true match; automation rate is proposals over all transactions. Intervals are Wilson score intervals.

### Match quality

| Method | Proposed | Correct | Wrong | Missed | Precision | Precision interval | Recall | Recall interval | F1 | Automation rate | Automation interval |
|---|---|---|---|---|---|---|---|---|---|---|---|
| (a) | 17076 | 15102 | 1974 | 5409 | 0.8844 | [0.8795, 0.8891] | 0.7363 | [0.7302, 0.7423] | 0.8036 | 0.7723 | [0.7667, 0.7778] |
| (b) | 12926 | 12702 | 224 | 7809 | 0.9827 | [0.9803, 0.9848] | 0.6193 | [0.6126, 0.6259] | 0.7598 | 0.5846 | [0.5781, 0.5911] |
| (c) | 15665 | 15663 | 2 | 4848 | 0.9999 | [0.9995, 1] | 0.7636 | [0.7578, 0.7694] | 0.8659 | 0.7085 | [0.7024, 0.7144] |

#### Recall ceiling for a method that does not guess

True matches the records cannot identify: any proposal there is a guess between readings no record field distinguishes, so a method that does not guess abstains and its recall is at most the knowable share. Criteria (`ledger.bench.cases`): U1 a true item has a same-day identical copy; U2 a partial payment without a usable reference and another open item of the payer it could part-pay; U3 a one-to-one payment without a reference and another open item of the payer with the same amount; U4 a lumped payment without a reference and another subset of the payer's items with the same total. The criteria are narrow, so the ceiling is an upper bound.

| With a true match | U1 | U2 | U3 | U4 | Knowable | Recall ceiling |
|---|---|---|---|---|---|---|
| 20511 | 127 | 588 | 85 | 32 | 19679 | 0.9594 |

#### Results by generated behaviour

| Case | Transactions | With a true match | Unknowable | (a) correct | (a) wrong | (a) recall | (b) correct | (b) wrong | (b) recall | (c) correct | (c) wrong | (c) recall |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| early_discount | 1350 | 1350 | 22 | 0 | 855 | 0 | 878 | 4 | 0.6504 | 749 | 1 | 0.5548 |
| exact | 10942 | 10942 | 116 | 10766 | 132 | 0.9839 | 10270 | 24 | 0.9386 | 9962 | 0 | 0.9104 |
| installment | 3963 | 3963 | 611 | 2592 | 29 | 0.654 | 0 | 0 | 0 | 2198 | 0 | 0.5546 |
| lumped | 1966 | 1966 | 60 | 1171 | 30 | 0.5956 | 0 | 191 | 0 | 1460 | 1 | 0.7426 |
| noise | 1600 | 0 | 0 | 0 | 0 | n/a | 0 | 0 | n/a | 0 | 0 | n/a |
| overpayment | 580 | 580 | 3 | 371 | 5 | 0.6397 | 331 | 2 | 0.5707 | 314 | 0 | 0.5414 |
| processor_fee | 834 | 834 | 9 | 0 | 551 | 0 | 545 | 0 | 0.6535 | 440 | 0 | 0.5276 |
| short_pay | 570 | 570 | 5 | 0 | 372 | 0 | 461 | 1 | 0.8088 | 343 | 0 | 0.6018 |
| wire_fee | 306 | 306 | 6 | 202 | 0 | 0.6601 | 217 | 2 | 0.7092 | 197 | 0 | 0.6438 |

#### Results by how the payment shows the reference

| Case | Transactions | With a true match | Unknowable | (a) correct | (a) wrong | (a) recall | (b) correct | (b) wrong | (b) recall | (c) correct | (c) wrong | (c) recall |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| exact | 13466 | 13466 | 85 | 11466 | 1781 | 0.8515 | 9457 | 206 | 0.7023 | 12346 | 0 | 0.9168 |
| missing | 6221 | 6221 | 672 | 3283 | 16 | 0.5277 | 2848 | 10 | 0.4578 | 2881 | 0 | 0.4631 |
| noise | 1600 | 0 | 0 | 0 | 0 | n/a | 0 | 0 | n/a | 0 | 0 | n/a |
| typo | 824 | 824 | 75 | 353 | 177 | 0.4284 | 397 | 8 | 0.4818 | 436 | 2 | 0.5291 |

Wrong counts proposals whose allocation set differs from the truth (noise rows: any proposal). Recall is correct proposals over transactions with a true match in the row.

### Exceptions by kind

| Kind | (a) | (b) | (c) |
|---|---|---|---|
| ambiguous_match | n/a | 0 | 1818 |
| candidates_pruned | n/a | 2670 | 2670 |
| combinatorial_ambiguity | n/a | 0 | 31 |
| contested_match | n/a | 0 | 463 |
| duplicate_item_suspected | n/a | 536 | 536 |
| duplicate_transaction_suspected | n/a | 0 | 0 |
| low_confidence_match | n/a | 0 | 0 |
| period_locked | n/a | 0 | 0 |
| solver_budget_exhausted | n/a | 0 | 0 |
| unmatched_transaction | 5035 | 6515 | 1464 |
| unsupported_currency | n/a | 0 | 0 |

Method (a) produces no typed exceptions; its row counts transactions it left unmatched.

### Abstention quality

Transactions on which the full pipeline abstained, and how often the one-to-one method without abstention answered them wrongly.

| Abstained | Wrong without abstention | Share | Interval |
|---|---|---|---|
| 4982 | 2693 | 0.5405 | [0.5267, 0.5543] |

### Risk and coverage

Method (c) re-run with the abstention threshold `propose_min_millibits` varied (`margin_min_millibits` unchanged): precision and recall across the threshold. Coverage is proposals over all transactions; risk is wrong proposals over proposals (1 - precision).

| propose_min_millibits | Rule set | Proposed | Correct | Wrong | Precision | Recall | F1 | Coverage | Coverage interval | Risk | Risk interval |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 0 | `default@1.3.0#326d29a7b976` | 15665 | 15663 | 2 | 0.9999 | 0.7636 | 0.8659 | 0.7085 | [0.7024, 0.7144] | 0.0001 | [0, 0.0005] |
| 1000 | `default@1.3.0#0e3aabf69d35` | 15665 | 15663 | 2 | 0.9999 | 0.7636 | 0.8659 | 0.7085 | [0.7024, 0.7144] | 0.0001 | [0, 0.0005] |
| 2000 | `default@1.3.0#46d49995901a` | 15665 | 15663 | 2 | 0.9999 | 0.7636 | 0.8659 | 0.7085 | [0.7024, 0.7144] | 0.0001 | [0, 0.0005] |
| 3000 | `default@1.3.0#96220fdebfe9` | 15665 | 15663 | 2 | 0.9999 | 0.7636 | 0.8659 | 0.7085 | [0.7024, 0.7144] | 0.0001 | [0, 0.0005] |
| 4000 | `default@1.3.0#a823c27eb4fe` | 15559 | 15557 | 2 | 0.9999 | 0.7585 | 0.8626 | 0.7037 | [0.6976, 0.7097] | 0.0001 | [0, 0.0005] |
| 6000 | `default@1.3.0#fd4ea462bd2c` | 14968 | 14967 | 1 | 0.9999 | 0.7297 | 0.8437 | 0.6769 | [0.6708, 0.6831] | 0.0001 | [0, 0.0004] |
| 9000 | `default@1.3.0#250797a6c77a` | 12978 | 12977 | 1 | 0.9999 | 0.6327 | 0.775 | 0.5869 | [0.5804, 0.5934] | 0.0001 | [0, 0.0004] |
| 12000 | `default@1.3.0#c14ac5dcc69d` | 9264 | 9264 | 0 | 1 | 0.4517 | 0.6223 | 0.419 | [0.4125, 0.4255] | 0 | [0, 0.0004] |

### Runtime

Wall-clock milliseconds on the machine that ran the command; timings are excluded from run digests and vary between machines.

| Method | Wall time (ms) | Stage timings (ms) |
|---|---|---|
| (a) | 221 | n/a |
| (b) | 39477 | candidates 25396, classify 0, duplicates 68, entities 2803, explain 471, normalize 1132, patterns 255, prepare 387, scoring 495, solve 0, validate 5776 |
| (c) | 63231 | candidates 26118, classify 1, duplicates 71, entities 2776, explain 682, normalize 1132, patterns 19236, prepare 336, scoring 301, solve 1648, validate 6789 |

Engine statistics (deterministic):

| Method | Statistics |
|---|---|
| (b) | components 3268, edges 105476, edges_dropped_sparsify 1139143, edges_dropped_top_k 4503021, edges_dropped_top_k_in_envelope 4503021, edges_dropped_window 2410529, largest_component_items 169, largest_component_transactions 120, margin_lower_bounds 0, overflowed_transactions 0, oversized_components 0, pairs_possible 348071040, patterns 12946, proposals 12926, pruned_transactions 2670, sparsify_rounds 30 |
| (c) | components 3268, edges 105476, edges_dropped_sparsify 1139143, edges_dropped_top_k 4503021, edges_dropped_top_k_in_envelope 4503021, edges_dropped_window 2410529, largest_component_items 169, largest_component_transactions 120, margin_lower_bounds 0, overflowed_transactions 31, oversized_components 0, pairs_possible 348071040, patterns 21201, proposals 15665, pruned_transactions 2670, sparsify_rounds 30 |
