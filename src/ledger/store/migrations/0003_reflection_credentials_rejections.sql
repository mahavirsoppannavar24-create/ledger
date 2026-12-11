-- Ledger schema, migration 0003.
--
-- 1. Effective open balance: an approved allocation counts as reflected by the source only when
--    a source version observed after its posting mark shows the balance reduced by it, not when
--    any new version appears. A file exported before the posting and imported after it, or an
--    unrelated edit (memo, due date), no longer releases the allocation. This replaces the rule
--    described above the view in migration 0001, whose text is kept unchanged because applied
--    migrations are checksummed.
-- 2. Credential purge: the secret columns of a credential row become nullable so a purge can
--    remove ciphertext, nonce and key id (ledger_app has no DELETE), with purged_at recording
--    when.
-- 3. Source rejections: provider records a sync could not map (unofficial currency, unmapped
--    account, ...) are kept as rows a reviewer can list, one per (connection, external id).
-- 4. Reconnecting a provider account after a disconnect: the uniqueness of (provider,
--    external_id) now holds among connections that are not disconnected, so connecting the same
--    QuickBooks company again creates a new connection row.

-- ===========================================================================================
-- 1. Effective open balance
-- ===========================================================================================

-- Unreflected amount of one item: allocations without a posting mark, plus posted allocations
-- the source has not yet shown.
--
-- Posted allocations are taken in posting order (marked_at, proposal). For allocation k, posted
-- at P_k with amount x_k:
--   baseline_k = source open balance of the version current at P_k (latest observed_at <= P_k);
--   pending_k  = sum of earlier posted allocations that no version observed up to that baseline
--                version shows as reflected (the baseline does not include them yet);
--   expected_k = baseline_k - pending_k - x_k, the balance the source shows once it records k.
-- Allocation k is reflected once some version observed after P_k has source open <= expected_k.
--
-- Conservative by construction: a source change that is not a reduction by the allocated
-- amount (an edit, a re-export of older data, a balance increase) never releases an allocation,
-- so the failure mode is a lower effective balance (the item is held back for review), never a
-- second allocation. The rule is monotone: once a version showed the reduction, a later
-- increase in the source (an edit, a payment deleted in the accounting system) is the source's
-- own correction and is not re-attributed to ledger. A reduction that some other payment
-- recorded directly in the accounting system causes cannot be told apart from ledger's own;
-- balances are the only evidence a CSV export carries.
CREATE FUNCTION ledger.item_unreflected_minor(p_item_id text) RETURNS numeric
LANGUAGE plpgsql STABLE AS $$
DECLARE
  a record;
  n integer := 0;
  j integer;
  total numeric := 0;
  pending bigint;
  base_open bigint;
  base_seen timestamptz;
  marks timestamptz[] := '{}';
  amounts bigint[] := '{}';
  expected bigint[] := '{}';
BEGIN
  SELECT COALESCE(sum(al.amount_minor), 0) INTO total
    FROM ledger.applied_allocations al
    LEFT JOIN ledger.posting_marks pm ON pm.proposal_uuid = al.proposal_uuid
   WHERE al.item_id = p_item_id AND pm.proposal_uuid IS NULL;

  FOR a IN
    SELECT al.amount_minor, pm.marked_at
      FROM ledger.applied_allocations al
      JOIN ledger.posting_marks pm ON pm.proposal_uuid = al.proposal_uuid
     WHERE al.item_id = p_item_id
     ORDER BY pm.marked_at, al.proposal_uuid
  LOOP
    base_open := NULL;
    base_seen := NULL;
    SELECT v.source_open_minor, v.observed_at INTO base_open, base_seen
      FROM ledger.open_item_versions v
     WHERE v.item_id = p_item_id AND v.observed_at <= a.marked_at
     ORDER BY v.observed_at DESC, v.version_no DESC
     LIMIT 1;
    pending := 0;
    FOR j IN 1 .. n LOOP
      IF expected[j] IS NULL OR NOT EXISTS (
           SELECT 1 FROM ledger.open_item_versions v
            WHERE v.item_id = p_item_id
              AND v.observed_at > marks[j]
              AND v.observed_at <= base_seen
              AND v.source_open_minor <= expected[j]) THEN
        pending := pending + amounts[j];
      END IF;
    END LOOP;
    n := n + 1;
    marks[n] := a.marked_at;
    amounts[n] := a.amount_minor;
    -- No version at or before the mark (impossible for an approved item; kept safe): never
    -- reflected.
    expected[n] := base_open - pending - a.amount_minor;
  END LOOP;

  FOR j IN 1 .. n LOOP
    IF expected[j] IS NULL OR NOT EXISTS (
         SELECT 1 FROM ledger.open_item_versions v
          WHERE v.item_id = p_item_id
            AND v.observed_at > marks[j]
            AND v.source_open_minor <= expected[j]) THEN
      total := total + amounts[j];
    END IF;
  END LOOP;
  RETURN total;
END;
$$;

-- Same columns and types as in 0001 (CREATE OR REPLACE keeps grants and dependants).
CREATE OR REPLACE VIEW ledger.item_effective_open AS
SELECT i.item_id,
       i.workspace_id,
       i.currency,
       i.source_open_minor,
       u.unreflected_minor,
       i.source_open_minor - u.unreflected_minor AS effective_open_minor
  FROM ledger.open_items i
  CROSS JOIN LATERAL (
    SELECT CASE
             WHEN EXISTS (SELECT 1 FROM ledger.applied_allocations al
                           WHERE al.item_id = i.item_id)
             THEN ledger.item_unreflected_minor(i.item_id)
             ELSE 0::numeric
           END AS unreflected_minor
  ) u;

CREATE INDEX open_item_versions_observed ON ledger.open_item_versions (item_id, observed_at);

-- ===========================================================================================
-- 2. Credential purge
-- ===========================================================================================

ALTER TABLE ledger.connection_credentials
  ALTER COLUMN key_id DROP NOT NULL,
  ALTER COLUMN nonce DROP NOT NULL,
  ALTER COLUMN ciphertext DROP NOT NULL,
  ADD COLUMN purged_at timestamptz,
  ADD CONSTRAINT connection_credentials_purged CHECK (
    (purged_at IS NULL AND key_id IS NOT NULL AND nonce IS NOT NULL AND ciphertext IS NOT NULL)
    OR (purged_at IS NOT NULL AND key_id IS NULL AND nonce IS NULL AND ciphertext IS NULL
        AND expires_at IS NULL)
  );

-- ===========================================================================================
-- 3. Source rejections
-- ===========================================================================================

CREATE TABLE ledger.source_rejections (
  workspace_id uuid NOT NULL REFERENCES ledger.workspaces,
  connection_id uuid NOT NULL REFERENCES ledger.connections,
  provider text NOT NULL CHECK (provider IN ('plaid', 'qbo')),
  external_id text NOT NULL,
  reason text NOT NULL,
  details jsonb NOT NULL,
  first_seen_at timestamptz NOT NULL,
  last_seen_at timestamptz NOT NULL,
  PRIMARY KEY (connection_id, external_id)
);

CREATE INDEX source_rejections_by_workspace
  ON ledger.source_rejections (workspace_id, connection_id, first_seen_at);

-- ===========================================================================================
-- 4. Reconnecting after a disconnect
-- ===========================================================================================

ALTER TABLE ledger.connections DROP CONSTRAINT connections_provider_external_id_key;
CREATE UNIQUE INDEX connections_live_external
  ON ledger.connections (provider, external_id)
  WHERE status <> 'disconnected';
CREATE INDEX connections_by_external ON ledger.connections (provider, external_id, created_at);

-- A disconnected connection never becomes usable again: reconnecting creates a new row.
CREATE FUNCTION ledger.connections_disconnected_final() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.status = 'disconnected' AND NEW.status <> 'disconnected' THEN
    RAISE EXCEPTION 'ledger: connection % is disconnected; connect again', OLD.connection_id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;

CREATE TRIGGER connections_disconnected_final BEFORE UPDATE ON ledger.connections
  FOR EACH ROW EXECUTE FUNCTION ledger.connections_disconnected_final();

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ledger_app') THEN
    GRANT SELECT, INSERT, UPDATE ON ledger.source_rejections TO ledger_app;
    GRANT EXECUTE ON FUNCTION ledger.item_unreflected_minor(text) TO ledger_app;
    GRANT EXECUTE ON FUNCTION ledger.connections_disconnected_final() TO ledger_app;
  END IF;
END;
$$;
