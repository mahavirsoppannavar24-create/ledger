-- Ledger schema, migration 0001.
--
-- Invariants enforced here, in the database, so that no application bug can violate them:
--   * the audit log is append-only and hash-chained per workspace (verified on every insert);
--   * insert-only tables reject UPDATE, DELETE and TRUNCATE;
--   * a bank transaction is allocated by at most one approved proposal;
--   * approved allocations never exceed an item's open balance;
--   * every proposal satisfies the balance identity
--       sum(allocations) = |transaction amount| + sum(sign(kind, direction) * adjustment);
--   * proposal state changes follow the documented state machine;
--   * one approver cannot approve the same proposal twice (four-eyes).
--
-- Amounts are integer minor units (bigint) with an ISO 4217 currency code. Never numeric/float.
-- The migration runner applies this file inside one transaction with search_path = ledger.

CREATE SCHEMA IF NOT EXISTS ledger;

-- ===========================================================================================
-- Helpers
-- ===========================================================================================

CREATE FUNCTION ledger.reject_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'ledger: % on %.% is not allowed (insert-only table)',
    TG_OP, TG_TABLE_SCHEMA, TG_TABLE_NAME
    USING ERRCODE = 'insufficient_privilege';
END;
$$;

-- Mirrors ledger.domain.adjustment_sign. NULL for combinations that are not allowed.
CREATE FUNCTION ledger.adjustment_sign(kind text, direction text) RETURNS integer
LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT CASE
    WHEN kind = 'bank_fee' AND direction = 'receivable' THEN 1
    WHEN kind = 'bank_fee' AND direction = 'payable' THEN -1
    WHEN kind = 'early_payment_discount' THEN 1
    WHEN kind = 'short_pay_writeoff' AND direction = 'receivable' THEN 1
    WHEN kind = 'overpayment' THEN -1
    ELSE NULL
  END
$$;

-- Mirrors ledger.canonical.genesis_hash.
CREATE FUNCTION ledger.genesis_hash(workspace uuid) RETURNS bytea
LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT sha256(convert_to('ledger-genesis:' || workspace::text, 'UTF8'))
$$;

-- ===========================================================================================
-- Workspaces and the audit chain
-- ===========================================================================================

CREATE TABLE ledger.workspaces (
  workspace_id uuid PRIMARY KEY,
  name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
  created_at timestamptz NOT NULL
);

CREATE TABLE ledger.chain_heads (
  workspace_id uuid PRIMARY KEY REFERENCES ledger.workspaces,
  seq bigint NOT NULL CHECK (seq >= 0),
  hash bytea NOT NULL CHECK (length(hash) = 32)
);

CREATE FUNCTION ledger.init_chain_head() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO ledger.chain_heads (workspace_id, seq, hash)
  VALUES (NEW.workspace_id, 0, ledger.genesis_hash(NEW.workspace_id));
  RETURN NEW;
END;
$$;

CREATE TRIGGER workspaces_chain_head AFTER INSERT ON ledger.workspaces
  FOR EACH ROW EXECUTE FUNCTION ledger.init_chain_head();

CREATE TABLE ledger.events (
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  seq bigint NOT NULL CHECK (seq >= 1),
  event_id uuid NOT NULL UNIQUE,
  event_type text NOT NULL,
  actor_subject text NOT NULL,
  occurred_at timestamptz NOT NULL,
  subject_ids text[] NOT NULL DEFAULT '{}',
  -- Canonical JSON (ledger.canonical) of {event_id, event_type, workspace_id, seq, actor, occurred_at,
  -- subject_ids, payload}. The hash covers exactly these bytes.
  body text NOT NULL,
  payload jsonb NOT NULL,  -- derived from body by the trigger; for querying only
  prev_hash bytea NOT NULL CHECK (length(prev_hash) = 32),
  hash bytea NOT NULL CHECK (length(hash) = 32),
  PRIMARY KEY (workspace_id, seq)
);

CREATE INDEX events_type ON ledger.events (workspace_id, event_type, seq);
CREATE INDEX events_subjects ON ledger.events USING gin (subject_ids);

CREATE FUNCTION ledger.events_verify_link() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  head ledger.chain_heads%ROWTYPE;
  doc jsonb;
BEGIN
  SELECT * INTO head FROM ledger.chain_heads WHERE workspace_id = NEW.workspace_id FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'ledger: no chain head for workspace %', NEW.workspace_id;
  END IF;
  IF NEW.seq <> head.seq + 1 THEN
    RAISE EXCEPTION 'ledger: event seq % does not follow head %', NEW.seq, head.seq
      USING ERRCODE = 'serialization_failure';
  END IF;
  IF NEW.prev_hash <> head.hash THEN
    RAISE EXCEPTION 'ledger: event prev_hash does not match the chain head'
      USING ERRCODE = 'serialization_failure';
  END IF;
  IF NEW.hash <> sha256(NEW.prev_hash || convert_to(NEW.body, 'UTF8')) THEN
    RAISE EXCEPTION 'ledger: event hash does not match sha256(prev_hash || body)';
  END IF;
  doc := NEW.body::jsonb;
  IF doc->>'event_id' IS DISTINCT FROM NEW.event_id::text
     OR doc->>'event_type' IS DISTINCT FROM NEW.event_type
     OR doc->>'workspace_id' IS DISTINCT FROM NEW.workspace_id::text
     OR (doc->>'seq')::bigint IS DISTINCT FROM NEW.seq
     OR doc->'actor'->>'subject' IS DISTINCT FROM NEW.actor_subject THEN
    RAISE EXCEPTION 'ledger: event columns disagree with the hashed body';
  END IF;
  NEW.payload := COALESCE(doc->'payload', '{}'::jsonb);
  UPDATE ledger.chain_heads SET seq = NEW.seq, hash = NEW.hash
   WHERE workspace_id = NEW.workspace_id;
  RETURN NEW;
END;
$$;

CREATE TRIGGER events_link BEFORE INSERT ON ledger.events
  FOR EACH ROW EXECUTE FUNCTION ledger.events_verify_link();
CREATE TRIGGER events_immutable BEFORE UPDATE OR DELETE ON ledger.events
  FOR EACH ROW EXECUTE FUNCTION ledger.reject_mutation();
CREATE TRIGGER events_no_truncate BEFORE TRUNCATE ON ledger.events
  FOR EACH STATEMENT EXECUTE FUNCTION ledger.reject_mutation();

-- ===========================================================================================
-- Connections and credentials
-- ===========================================================================================

CREATE TABLE ledger.connections (
  connection_id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  provider text NOT NULL CHECK (provider IN ('plaid', 'qbo')),
  external_id text NOT NULL,  -- Plaid item_id / QBO realmId; one workspace per external id
  display_name text,
  status text NOT NULL CHECK (status IN ('active', 'reauthorization_required', 'disconnected')),
  status_reason text,
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL,
  UNIQUE (provider, external_id)
);

-- Encrypted with AES-256-GCM; AAD = workspace_id|connection_id|kind. Mutable by design (tokens
-- rotate); every rotation is recorded as an audit event without the secret.
CREATE TABLE ledger.connection_credentials (
  connection_id uuid NOT NULL REFERENCES ledger.connections,
  kind text NOT NULL
    CHECK (kind IN ('plaid_access_token', 'qbo_access_token', 'qbo_refresh_token')),
  key_id text NOT NULL,
  nonce bytea NOT NULL CHECK (length(nonce) = 12),
  ciphertext bytea NOT NULL,
  expires_at timestamptz,
  version integer NOT NULL CHECK (version >= 1),
  updated_at timestamptz NOT NULL,
  PRIMARY KEY (connection_id, kind)
);

CREATE TABLE ledger.sync_cursors (
  connection_id uuid NOT NULL REFERENCES ledger.connections,
  stream text NOT NULL,
  cursor text NOT NULL,
  updated_at timestamptz NOT NULL,
  PRIMARY KEY (connection_id, stream)
);

CREATE TABLE ledger.oauth_states (
  state text PRIMARY KEY CHECK (length(state) >= 32),
  provider text NOT NULL CHECK (provider IN ('plaid', 'qbo')),
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  created_by text NOT NULL,
  expires_at timestamptz NOT NULL,
  return_to text
);

-- ===========================================================================================
-- Source data: bank accounts, transactions, counterparties, open items
-- ===========================================================================================

CREATE TABLE ledger.bank_accounts (
  account_id text PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  display_name text NOT NULL,
  currency char(3) NOT NULL,
  source_system text NOT NULL CHECK (source_system IN ('file', 'plaid', 'qbo', 'manual')),
  external_id text,
  connection_id uuid REFERENCES ledger.connections,
  created_at timestamptz NOT NULL,
  UNIQUE (workspace_id, source_system, external_id)
);

CREATE TABLE ledger.account_mappings (
  account_id text PRIMARY KEY REFERENCES ledger.bank_accounts,
  connection_id uuid NOT NULL REFERENCES ledger.connections,
  external_account_id text NOT NULL,
  external_account_name text NOT NULL,
  created_at timestamptz NOT NULL
);

CREATE TABLE ledger.bank_transactions (
  txn_id text PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  account_id text NOT NULL REFERENCES ledger.bank_accounts,
  source_system text NOT NULL,
  external_id text NOT NULL,
  status text NOT NULL CHECK (status IN ('pending', 'posted', 'removed')),
  booked_date date NOT NULL,
  amount_minor bigint NOT NULL,  -- signed: + inflow, - outflow
  currency char(3) NOT NULL,
  current_version text NOT NULL,
  record jsonb NOT NULL,  -- canonical ledger.domain.BankTransaction
  first_seen_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL,
  UNIQUE (account_id, source_system, external_id)
);

CREATE INDEX bank_transactions_by_date ON ledger.bank_transactions (workspace_id, booked_date);

CREATE TABLE ledger.bank_transaction_versions (
  txn_id text NOT NULL REFERENCES ledger.bank_transactions,
  version_no integer NOT NULL CHECK (version_no >= 1),
  version text NOT NULL,
  record jsonb NOT NULL,
  observed_at timestamptz NOT NULL,
  PRIMARY KEY (txn_id, version_no)
);

CREATE TABLE ledger.counterparties (
  counterparty_id text PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  display_name text NOT NULL,
  role text NOT NULL,
  tax_id_digest text,
  record jsonb NOT NULL,
  updated_at timestamptz NOT NULL
);

CREATE TABLE ledger.aliases (
  alias_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  counterparty_id text NOT NULL REFERENCES ledger.counterparties,
  text text NOT NULL CHECK (length(text) BETWEEN 1 AND 500),
  source text NOT NULL CHECK (source IN ('master', 'learned', 'document', 'manual')),
  provenance text,
  created_by text NOT NULL,
  created_at timestamptz NOT NULL,
  UNIQUE (counterparty_id, text, source)
);

CREATE TABLE ledger.open_items (
  item_id text PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  source_system text NOT NULL,
  source_scope text NOT NULL,
  external_type text NOT NULL,
  external_id text NOT NULL,
  kind text NOT NULL,
  direction text NOT NULL CHECK (direction IN ('receivable', 'payable')),
  counterparty_id text NOT NULL REFERENCES ledger.counterparties,
  currency char(3) NOT NULL,
  total_minor bigint NOT NULL CHECK (total_minor > 0),
  source_open_minor bigint NOT NULL CHECK (source_open_minor >= 0),  -- as the source reports
  status text NOT NULL CHECK (status IN ('open', 'closed', 'deleted')),
  current_version text NOT NULL,
  record jsonb NOT NULL,
  observed_at timestamptz NOT NULL,  -- when the current version was first observed
  updated_at timestamptz NOT NULL,
  UNIQUE (workspace_id, source_system, source_scope, external_type, external_id)
);

CREATE TABLE ledger.open_item_versions (
  item_id text NOT NULL REFERENCES ledger.open_items,
  version_no integer NOT NULL CHECK (version_no >= 1),
  version text NOT NULL,
  source_open_minor bigint NOT NULL,
  record jsonb NOT NULL,
  observed_at timestamptz NOT NULL,
  PRIMARY KEY (item_id, version_no)
);

CREATE TABLE ledger.period_locks (
  lock_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  account_id text REFERENCES ledger.bank_accounts,
  locked_through date NOT NULL,
  locked_by text NOT NULL,
  locked_at timestamptz NOT NULL
);

-- ===========================================================================================
-- Documents and extraction
-- ===========================================================================================

CREATE TABLE ledger.documents (
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  document_id text NOT NULL CHECK (document_id ~ '^[0-9a-f]{64}$'),
  filename text NOT NULL,
  media_type text NOT NULL,
  size_bytes integer NOT NULL CHECK (size_bytes >= 0),
  content bytea NOT NULL,
  uploaded_by text NOT NULL,
  uploaded_at timestamptz NOT NULL,
  PRIMARY KEY (workspace_id, document_id),
  CHECK (encode(sha256(content), 'hex') = document_id)
);

CREATE TABLE ledger.document_links (
  workspace_id uuid NOT NULL,
  document_id text NOT NULL,
  target_kind text NOT NULL CHECK (target_kind IN ('item', 'transaction')),
  target_id text NOT NULL,
  linked_by text NOT NULL,
  linked_at timestamptz NOT NULL,
  PRIMARY KEY (workspace_id, document_id, target_kind, target_id),
  FOREIGN KEY (workspace_id, document_id) REFERENCES ledger.documents
);

CREATE TABLE ledger.extractions (
  extraction_id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  document_id text,
  txn_id text REFERENCES ledger.bank_transactions,  -- remittance text belonging to a transaction
  input_sha256 text NOT NULL CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
  extractor text NOT NULL,
  extractor_version text NOT NULL,
  status text NOT NULL CHECK (status IN ('succeeded', 'refused', 'failed')),
  result jsonb NOT NULL,  -- canonical ExtractionRecord fields
  created_at timestamptz NOT NULL,
  FOREIGN KEY (workspace_id, document_id) REFERENCES ledger.documents
);

CREATE INDEX extractions_cache
  ON ledger.extractions (workspace_id, input_sha256, extractor, extractor_version, created_at);

-- ===========================================================================================
-- Rule sets and runs
-- ===========================================================================================

CREATE TABLE ledger.rulesets (
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  ruleset_id text NOT NULL,
  name text NOT NULL,
  version text NOT NULL,
  content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
  source_text text NOT NULL,
  registered_by text NOT NULL,
  registered_at timestamptz NOT NULL,
  PRIMARY KEY (workspace_id, ruleset_id)
);

CREATE TABLE ledger.workspace_rulesets (
  workspace_id uuid PRIMARY KEY REFERENCES ledger.workspaces,
  ruleset_id text NOT NULL,
  activated_by text NOT NULL,
  activated_at timestamptz NOT NULL,
  FOREIGN KEY (workspace_id, ruleset_id) REFERENCES ledger.rulesets
);

CREATE TABLE ledger.runs (
  run_id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  status text NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
  ruleset_id text NOT NULL,
  scope jsonb NOT NULL,
  mode text NOT NULL,
  requested_by text NOT NULL,
  created_at timestamptz NOT NULL,
  started_at timestamptz,
  finished_at timestamptz,
  engine_version text,
  algorithm_version text,
  input_digest text,
  output_digest text,
  stats jsonb,
  error text,
  FOREIGN KEY (workspace_id, ruleset_id) REFERENCES ledger.rulesets
);

CREATE INDEX runs_recent ON ledger.runs (workspace_id, created_at DESC);

CREATE TABLE ledger.run_inputs (
  run_id uuid PRIMARY KEY REFERENCES ledger.runs,
  input_digest text NOT NULL CHECK (input_digest ~ '^[0-9a-f]{64}$'),
  body text NOT NULL,  -- canonical JSON of ledger.domain.EngineInput
  created_at timestamptz NOT NULL,
  CHECK (encode(sha256(convert_to(body, 'UTF8')), 'hex') = input_digest)
);

-- ===========================================================================================
-- Proposals, decisions, exceptions
-- ===========================================================================================

CREATE TABLE ledger.proposal_transitions (
  from_state text NOT NULL,
  to_state text NOT NULL,
  PRIMARY KEY (from_state, to_state)
);

-- Mirrors ledger.contracts.store.PROPOSAL_TRANSITIONS (a test asserts equality).
INSERT INTO ledger.proposal_transitions (from_state, to_state) VALUES
  ('open', 'partially_approved'),
  ('open', 'approved'),
  ('open', 'rejected'),
  ('open', 'stale'),
  ('open', 'superseded'),
  ('partially_approved', 'approved'),
  ('partially_approved', 'rejected'),
  ('partially_approved', 'stale'),
  ('approved', 'exported'),
  ('approved', 'posted'),
  ('exported', 'posted'),
  ('exported', 'approved');

CREATE TABLE ledger.proposals (
  proposal_uuid uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  run_id uuid REFERENCES ledger.runs,  -- NULL for manual matches
  content_key text NOT NULL,  -- engine proposal_id (content-derived)
  txn_id text NOT NULL REFERENCES ledger.bank_transactions,
  txn_version text NOT NULL,
  txn_amount_minor bigint NOT NULL CHECK (txn_amount_minor <> 0),
  currency char(3) NOT NULL,
  direction text NOT NULL CHECK (direction IN ('receivable', 'payable')),
  state text NOT NULL CHECK (state IN ('open', 'partially_approved', 'approved', 'rejected',
                                       'stale', 'superseded', 'exported', 'posted')),
  requires_two_approvals boolean NOT NULL,
  manual boolean NOT NULL,
  score_millibits integer,
  margin_millibits integer,
  body jsonb NOT NULL,  -- canonical ledger.domain.Proposal
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL,
  CHECK (manual OR run_id IS NOT NULL),
  CHECK ((direction = 'receivable') = (txn_amount_minor > 0))
);

CREATE UNIQUE INDEX proposals_run_key ON ledger.proposals (run_id, content_key)
  WHERE run_id IS NOT NULL;
CREATE INDEX proposals_review ON ledger.proposals (workspace_id, state, created_at);
CREATE INDEX proposals_txn ON ledger.proposals (txn_id);

CREATE TABLE ledger.proposal_lines (
  proposal_uuid uuid NOT NULL REFERENCES ledger.proposals,
  line_no smallint NOT NULL CHECK (line_no >= 1),
  line_kind text NOT NULL CHECK (line_kind IN ('allocation', 'adjustment')),
  item_id text REFERENCES ledger.open_items,
  item_version text,
  adjustment_kind text,
  rule_id text,
  amount_minor bigint NOT NULL CHECK (amount_minor > 0),
  currency char(3) NOT NULL,
  PRIMARY KEY (proposal_uuid, line_no),
  CHECK (line_kind <> 'allocation'
         OR (item_id IS NOT NULL AND item_version IS NOT NULL AND adjustment_kind IS NULL)),
  CHECK (line_kind <> 'adjustment' OR (adjustment_kind IS NOT NULL AND rule_id IS NOT NULL))
);

-- Only state and updated_at may change; transitions must be listed in proposal_transitions.
CREATE FUNCTION ledger.proposals_guard_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF (NEW.proposal_uuid, NEW.workspace_id, NEW.run_id, NEW.content_key, NEW.txn_id,
      NEW.txn_version, NEW.txn_amount_minor, NEW.currency, NEW.direction,
      NEW.requires_two_approvals, NEW.manual, NEW.score_millibits, NEW.margin_millibits,
      NEW.body, NEW.created_at)
     IS DISTINCT FROM
     (OLD.proposal_uuid, OLD.workspace_id, OLD.run_id, OLD.content_key, OLD.txn_id,
      OLD.txn_version, OLD.txn_amount_minor, OLD.currency, OLD.direction,
      OLD.requires_two_approvals, OLD.manual, OLD.score_millibits, OLD.margin_millibits,
      OLD.body, OLD.created_at) THEN
    RAISE EXCEPTION 'ledger: proposals are immutable except for state';
  END IF;
  IF NEW.state <> OLD.state AND NOT EXISTS (
       SELECT 1 FROM ledger.proposal_transitions
        WHERE from_state = OLD.state AND to_state = NEW.state) THEN
    RAISE EXCEPTION 'ledger: proposal cannot move from % to %', OLD.state, NEW.state
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;

CREATE TRIGGER proposals_update BEFORE UPDATE ON ledger.proposals
  FOR EACH ROW EXECUTE FUNCTION ledger.proposals_guard_update();
CREATE TRIGGER proposals_no_delete BEFORE DELETE ON ledger.proposals
  FOR EACH ROW EXECUTE FUNCTION ledger.reject_mutation();

-- Balance identity, checked at commit so lines can be inserted after the proposal row.
CREATE FUNCTION ledger.proposals_check_balance() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  p ledger.proposals%ROWTYPE;
  allocated bigint;
  adjusted bigint;
  bad_sign integer;
  bad_currency integer;
BEGIN
  SELECT * INTO p FROM ledger.proposals
   WHERE proposal_uuid = COALESCE(NEW.proposal_uuid, OLD.proposal_uuid);
  IF NOT FOUND THEN
    RETURN NULL;
  END IF;
  SELECT count(*) INTO bad_currency FROM ledger.proposal_lines
   WHERE proposal_uuid = p.proposal_uuid AND currency <> p.currency;
  IF bad_currency > 0 THEN
    RAISE EXCEPTION 'ledger: proposal % mixes currencies', p.proposal_uuid
      USING ERRCODE = 'check_violation';
  END IF;
  SELECT count(*) INTO bad_sign FROM ledger.proposal_lines
   WHERE proposal_uuid = p.proposal_uuid AND line_kind = 'adjustment'
     AND ledger.adjustment_sign(adjustment_kind, p.direction) IS NULL;
  IF bad_sign > 0 THEN
    RAISE EXCEPTION 'ledger: proposal % has an adjustment not allowed for %',
      p.proposal_uuid, p.direction USING ERRCODE = 'check_violation';
  END IF;
  SELECT COALESCE(sum(amount_minor) FILTER (WHERE line_kind = 'allocation'), 0),
         COALESCE(sum(ledger.adjustment_sign(adjustment_kind, p.direction) * amount_minor)
                    FILTER (WHERE line_kind = 'adjustment'), 0)
    INTO allocated, adjusted
    FROM ledger.proposal_lines WHERE proposal_uuid = p.proposal_uuid;
  IF allocated = 0 THEN
    RAISE EXCEPTION 'ledger: proposal % has no allocation', p.proposal_uuid
      USING ERRCODE = 'check_violation';
  END IF;
  IF allocated <> abs(p.txn_amount_minor) + adjusted THEN
    RAISE EXCEPTION 'ledger: proposal % violates the balance identity (% <> % + %)',
      p.proposal_uuid, allocated, abs(p.txn_amount_minor), adjusted
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER proposals_balance AFTER INSERT ON ledger.proposals
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION ledger.proposals_check_balance();
CREATE CONSTRAINT TRIGGER proposal_lines_balance AFTER INSERT ON ledger.proposal_lines
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION ledger.proposals_check_balance();
CREATE TRIGGER proposal_lines_immutable BEFORE UPDATE OR DELETE ON ledger.proposal_lines
  FOR EACH ROW EXECUTE FUNCTION ledger.reject_mutation();

CREATE TABLE ledger.decisions (
  decision_id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  proposal_uuid uuid NOT NULL REFERENCES ledger.proposals,
  kind text NOT NULL CHECK (kind IN ('approve', 'reject')),
  stage smallint NOT NULL CHECK (stage IN (1, 2)),
  actor_subject text NOT NULL,
  reason text,
  decided_at timestamptz NOT NULL
);

-- Four-eyes: the same person cannot supply two approvals, and each stage is approved once.
CREATE UNIQUE INDEX decisions_one_approval_per_actor ON ledger.decisions (proposal_uuid, actor_subject)
  WHERE kind = 'approve';
CREATE UNIQUE INDEX decisions_one_approval_per_stage ON ledger.decisions (proposal_uuid, stage)
  WHERE kind = 'approve';

CREATE TABLE ledger.exceptions (
  exception_uuid uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  run_id uuid NOT NULL REFERENCES ledger.runs,
  content_key text NOT NULL,
  kind text NOT NULL,
  state text NOT NULL CHECK (state IN ('open', 'resolved', 'superseded')),
  body jsonb NOT NULL,  -- canonical ledger.domain.ExceptionCase
  created_at timestamptz NOT NULL,
  resolution text CHECK (resolution IN ('matched_manually', 'not_a_match', 'duplicate_confirmed',
                                        'duplicate_dismissed', 'deferred')),
  resolved_by text,
  resolution_note text,
  resolved_at timestamptz,
  UNIQUE (run_id, content_key),
  CHECK ((state = 'resolved') = (resolution IS NOT NULL))
);

CREATE INDEX exceptions_review ON ledger.exceptions (workspace_id, state, kind, created_at);

-- ===========================================================================================
-- Applied allocations, exports, posting
-- ===========================================================================================

-- At most one approved proposal per bank transaction.
CREATE TABLE ledger.approved_transactions (
  txn_id text PRIMARY KEY REFERENCES ledger.bank_transactions,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  proposal_uuid uuid NOT NULL UNIQUE REFERENCES ledger.proposals,
  approved_at timestamptz NOT NULL
);

CREATE TABLE ledger.applied_allocations (
  proposal_uuid uuid NOT NULL REFERENCES ledger.proposals,
  item_id text NOT NULL REFERENCES ledger.open_items,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  amount_minor bigint NOT NULL CHECK (amount_minor > 0),
  currency char(3) NOT NULL,
  applied_at timestamptz NOT NULL,
  PRIMARY KEY (proposal_uuid, item_id)
);

CREATE INDEX applied_allocations_item ON ledger.applied_allocations (item_id);

CREATE TABLE ledger.posting_marks (
  proposal_uuid uuid PRIMARY KEY REFERENCES ledger.proposals,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  method text NOT NULL CHECK (method IN ('api', 'manual')),
  external_ref text,
  note text,
  marked_by text NOT NULL,
  marked_at timestamptz NOT NULL
);

-- Effective open balance: the source's open balance minus approved allocations that the source
-- has not yet reflected. An allocation is reflected once it is marked posted at time P and the
-- item's current source version was first observed after P. (ARCHITECTURE section 6.3.)
CREATE VIEW ledger.item_effective_open AS
SELECT i.item_id,
       i.workspace_id,
       i.currency,
       i.source_open_minor,
       COALESCE(u.unreflected_minor, 0) AS unreflected_minor,
       i.source_open_minor - COALESCE(u.unreflected_minor, 0) AS effective_open_minor
  FROM ledger.open_items i
  LEFT JOIN LATERAL (
    SELECT sum(a.amount_minor) AS unreflected_minor
      FROM ledger.applied_allocations a
      LEFT JOIN ledger.posting_marks pm ON pm.proposal_uuid = a.proposal_uuid
     WHERE a.item_id = i.item_id
       AND (pm.proposal_uuid IS NULL OR i.observed_at <= pm.marked_at)
  ) u ON true;

CREATE FUNCTION ledger.applied_allocations_check() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  remaining bigint;
  item_currency char(3);
BEGIN
  SELECT effective_open_minor, currency INTO remaining, item_currency
    FROM ledger.item_effective_open WHERE item_id = NEW.item_id;
  IF item_currency <> NEW.currency THEN
    RAISE EXCEPTION 'ledger: allocation currency % differs from item %', NEW.currency, NEW.item_id
      USING ERRCODE = 'check_violation';
  END IF;
  IF remaining < 0 THEN
    RAISE EXCEPTION 'ledger: allocations exceed the open balance of item % by %',
      NEW.item_id, -remaining USING ERRCODE = 'check_violation';
  END IF;
  RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER applied_allocations_within_open AFTER INSERT ON ledger.applied_allocations
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION ledger.applied_allocations_check();

CREATE TABLE ledger.exports (
  export_id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  kind text NOT NULL CHECK (kind IN ('file', 'qbo_api')),
  created_by text NOT NULL,
  created_at timestamptz NOT NULL
);

CREATE TABLE ledger.export_items (
  export_id uuid NOT NULL REFERENCES ledger.exports,
  proposal_uuid uuid NOT NULL REFERENCES ledger.proposals,
  idempotency_key text NOT NULL UNIQUE CHECK (length(idempotency_key) <= 50),
  status text NOT NULL CHECK (status IN ('pending', 'posted', 'failed', 'stale')),
  external_ref text,
  error text,
  attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  updated_at timestamptz NOT NULL,
  PRIMARY KEY (export_id, proposal_uuid)
);

-- ===========================================================================================
-- Jobs (leased work queue with fencing)
-- ===========================================================================================

CREATE TABLE ledger.jobs (
  job_id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  kind text NOT NULL,
  payload jsonb NOT NULL,
  status text NOT NULL CHECK (status IN ('queued', 'leased', 'succeeded', 'failed')),
  attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  max_attempts integer NOT NULL CHECK (max_attempts >= 1),
  run_after timestamptz NOT NULL,
  dedupe_key text,
  lease_owner text,
  lease_expires_at timestamptz,
  fence bigint NOT NULL DEFAULT 0,
  last_error text,
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL,
  CHECK ((status = 'leased') = (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL))
);

CREATE UNIQUE INDEX jobs_dedupe ON ledger.jobs (workspace_id, kind, dedupe_key)
  WHERE dedupe_key IS NOT NULL AND status IN ('queued', 'leased');
CREATE INDEX jobs_runnable ON ledger.jobs (run_after) WHERE status IN ('queued', 'leased');

-- ===========================================================================================
-- Insert-only enforcement
-- ===========================================================================================

DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'bank_transaction_versions', 'open_item_versions', 'aliases', 'documents', 'document_links',
    'extractions', 'rulesets', 'run_inputs', 'decisions', 'approved_transactions',
    'applied_allocations', 'posting_marks', 'exports', 'period_locks'
  ] LOOP
    EXECUTE format(
      'CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON ledger.%I '
      'FOR EACH ROW EXECUTE FUNCTION ledger.reject_mutation()', t || '_immutable', t);
    EXECUTE format(
      'CREATE TRIGGER %I BEFORE TRUNCATE ON ledger.%I '
      'FOR EACH STATEMENT EXECUTE FUNCTION ledger.reject_mutation()', t || '_no_truncate', t);
  END LOOP;
END;
$$;

-- ===========================================================================================
-- Application role (created by deployment, see deploy/postgres/roles.sql). The application
-- connects as ledger_app, which owns nothing and cannot DELETE or TRUNCATE.
-- ===========================================================================================

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ledger_app') THEN
    GRANT USAGE ON SCHEMA ledger TO ledger_app;
    GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA ledger TO ledger_app;
    GRANT DELETE ON ledger.oauth_states TO ledger_app;
    GRANT USAGE ON ALL SEQUENCES IN SCHEMA ledger TO ledger_app;
    GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA ledger TO ledger_app;
  END IF;
END;
$$;
