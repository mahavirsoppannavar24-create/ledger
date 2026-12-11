-- Ledger schema, migration 0002: the store's run ordering and indexes for its access paths.
--
-- No new tables or invariants. One column: runs.request_seq, a database-assigned creation order
-- that decides which of two runs is newer when superseding (timestamps from an injected clock can
-- tie). Every other statement only makes a query of ledger.store.repositories use an index
-- instead of a scan. Plain CREATE INDEX (not
-- CONCURRENTLY) because the runner applies each migration in one transaction; on a large existing
-- deployment, apply during a maintenance window.

-- Run order: assigned at insert while the workspace chain head is locked, so within a workspace
-- it is also commit order. Existing rows are numbered in physical order when this is applied.
ALTER TABLE ledger.runs ADD COLUMN request_seq bigint GENERATED ALWAYS AS IDENTITY;
CREATE UNIQUE INDEX runs_request_seq ON ledger.runs (workspace_id, request_seq);

-- Fencing: persist_result / mark_running / mark_failed find the reconciliation job of a run.
CREATE INDEX jobs_run_reconciliation
  ON ledger.jobs ((payload->>'run_id'))
  WHERE kind = 'run_reconciliation';

-- Superseding: open exceptions of earlier runs that concern the same transactions or items.
CREATE INDEX exceptions_open_txn_ids
  ON ledger.exceptions USING gin ((body->'txn_ids'))
  WHERE state = 'open';
CREATE INDEX exceptions_open_item_ids
  ON ledger.exceptions USING gin ((body->'item_ids'))
  WHERE state = 'open';

-- Proposal review and superseding by transaction and state.
CREATE INDEX proposals_txn_state ON ledger.proposals (txn_id, state);

-- Decisions are always read per proposal.
CREATE INDEX decisions_by_proposal ON ledger.decisions (proposal_uuid, decided_at);

-- Engine input: evidence attached to transactions and items.
CREATE INDEX document_links_target
  ON ledger.document_links (workspace_id, target_kind, target_id);
CREATE INDEX extractions_by_txn
  ON ledger.extractions (txn_id) WHERE txn_id IS NOT NULL;
CREATE INDEX extractions_by_document
  ON ledger.extractions (workspace_id, document_id) WHERE document_id IS NOT NULL;

-- Engine input: open items of a workspace; transactions by account and date.
CREATE INDEX open_items_open ON ledger.open_items (workspace_id, item_id) WHERE status = 'open';
CREATE INDEX bank_transactions_by_account
  ON ledger.bank_transactions (account_id, booked_date);

-- Export items by proposal (manual posting fulfils pending file exports).
CREATE INDEX export_items_by_proposal ON ledger.export_items (proposal_uuid);

-- Aliases of a set of counterparties.
CREATE INDEX aliases_by_counterparty ON ledger.aliases (workspace_id, counterparty_id);
