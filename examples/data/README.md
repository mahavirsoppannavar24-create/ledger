# Example data (SYNTHETIC)

Every file in this directory is **SYNTHETIC**. The businesses, people, account numbers,
invoice numbers and amounts were invented for demonstrations and tests; none describes a real
business or person.

| File | Format | Mapping profile |
|---|---|---|
| `statement-operating.ofx` | OFX 1.02 (SGML), one checking account, March 2026 | detected from content |
| `statement-deposits.csv` | CSV with signed amounts and a running balance | `examples/profiles/bank-signed-us.toml` |
| `ar-invoices.csv` | open receivables (invoices and rent charges) | `examples/profiles/items-ar-invoices.toml` |
| `ap-bills.csv` | open payables, `;` separated with decimal commas | `examples/profiles/items-ap-bills.toml` |

The files are built to exercise the matching patterns:

- a payment that settles three invoices at once, citing one of them with a typo;
- an installment that part-pays an invoice;
- an overpayment held as credit, and an outgoing wire that includes the bank's wire fee;
- a card-processor deposit with the fee netted;
- two tenants paying identical rent, one of whom has two open monthly charges;
- an invoice entered twice;
- transfers and bank charges that match no open item.

Reconcile them without a database:

```sh
ledger reconcile \
  --statement examples/data/statement-operating.ofx \
  --statement examples/data/statement-deposits.csv \
  --bank-profile examples/profiles/bank-signed-us.toml \
  --items examples/data/ar-invoices.csv --items-profile examples/profiles/items-ar-invoices.toml \
  --items examples/data/ap-bills.csv --items-profile examples/profiles/items-ap-bills.toml \
  --out result.json --save-input input.json
ledger explain result.json
ledger rederive --input input.json --result result.json --ruleset examples/rulesets/default.toml
```

The expected outcome is asserted by `tests/e2e/cli/test_examples.py`.
