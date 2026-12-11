# External integrations

Ledger works without any external service for file-based reconciliation. Each integration
below is optional, is configured only through environment variables, and is reported by
`ledger check-config` and `GET /api/v1/capabilities`. An integration that is not configured is
`unavailable` with the variables to set, and its endpoints answer 503 `integration_unavailable`.
No integration is ever replaced by a stand-in.

Every adapter shares these properties:

- Every HTTP client has explicit connect, read, write and pool timeouts.
- Transient failures (connection errors, 408, 425, 429, 5xx) are retried with bounded
  exponential backoff and full jitter, honouring `Retry-After`. Requests that are unsafe to
  repeat (OAuth token refresh and code exchange, Plaid public-token exchange, Azure analysis
  submission after a transport failure) are not re-sent when the outcome is unknown.
- JSON numbers are decoded as `Decimal`; no provider amount exists as a binary float.
- Provider credentials are stored only in `connection_credentials`, encrypted with AES-256-GCM
  (`LEDGER_TOKEN_KEYS`). The API never returns them, and they are never written to logs or events.
- Errors are typed: `IntegrationUnavailable` (not configured), `ProviderError` with a
  `retryable` flag and the provider's error code, `ReauthorizationRequired` (the grant is no
  longer valid), and `WebhookVerificationError`.
- In the worker, a retryable failure re-queues the job with backoff and a non-retryable one fails
  it with a message. `ReauthorizationRequired` moves the connection to
  `reauthorization_required` and stops its jobs until it is re-authorised.

Provider details that could not be confirmed against a live provider account are marked
unconfirmed below. The adapters are tested against recorded and constructed HTTP exchanges
written from the providers' documentation; [verification.md](verification.md) lists what was
and was not exercised.

## 1. Plaid (bank feeds)

The Plaid adapter reads bank transactions through Plaid `/transactions/sync`, including
pending-to-posted transitions and removals.

Configuration:

| Variable | Required | Meaning |
|---|---|---|
| `LEDGER_PLAID_CLIENT_ID` | yes | Plaid client id |
| `LEDGER_PLAID_SECRET` | yes | Plaid secret for the chosen environment |
| `LEDGER_PLAID_ENVIRONMENT` | no (`sandbox`) | `sandbox` or `production` (base URL `https://<environment>.plaid.com`) |
| `LEDGER_PLAID_CLIENT_NAME` | no (`Ledger`) | name shown in Link |
| `LEDGER_PLAID_COUNTRY_CODES` | no (`US`) | comma-separated country codes for Link |
| `LEDGER_PLAID_LANGUAGE` | no (`en`) | Link language |
| `LEDGER_PLAID_DAYS_REQUESTED` | no (`90`) | 1 to 730; sent as `transactions.days_requested` when a new Item is linked; Plaid does not let it be raised for an existing Item |
| `LEDGER_PLAID_WEBHOOK_URL` | no | https URL of `POST /api/v1/webhooks/plaid`; sent with the link token |
| `LEDGER_TOKEN_KEYS` | yes, to connect | encryption keys for the stored access token |

For authentication, requests carry `PLAID-CLIENT-ID` and `PLAID-SECRET` headers (never in
bodies) and pin `Plaid-Version: 2020-09-14` so response shapes do not follow the dashboard
default. Each connected item's access token is stored encrypted and locked while in use.

Ledger does not ship a Plaid Link front end, because the review interface runs no JavaScript.
To connect a bank, an admin client calls:

1. `POST /api/v1/workspaces/{id}/connections/plaid/link-token`: Ledger calls
   `/link/token/create` with `products=["transactions"]`, an opaque `client_user_id` and the
   webhook URL, and returns the short-lived link token.
2. The client runs Plaid Link with it and obtains a public token.
3. `POST .../connections/plaid/exchange {public_token, display_name}`: Ledger calls
   `/item/public_token/exchange`, stores the access token encrypted, creates the connection
   (one per Plaid item in the deployment) and queues the first sync. The public token is
   single-use, and the exchange is not re-sent after an ambiguous transport failure.

A `sync_plaid` job drains `/transactions/sync` from the stored cursor in pages of 500 while
`has_more`, with `include_original_description`:

- `TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION` restarts the whole drain from the cursor it
  began with (Plaid's documented recovery), a bounded number of times, then fails retryably.
- An empty `next_cursor` means nothing is ready yet; the cursor is left unchanged.
- Within a drain, changes are coalesced per Plaid transaction id in page order. Added then
  modified becomes one addition with the final content, added then removed is dropped, and
  modified then removed becomes a removal.
- The drain runs with no database transaction open. Accounts seen for the first time become
  ledger bank accounts in their own short transaction, and the drain is repeated from the same
  cursor so their transactions are stored. Transactions of accounts without an ISO currency
  code cannot be stored and are rejected (see below).
- The pages, removals and new cursor are then stored in one short transaction that locks the
  access-token row and re-reads the cursor. If another sync of the connection has advanced the
  cursor in the meantime, the drain is discarded and repeated from the stored cursor (a bounded
  number of times, then a retryable error). As a result, a crash never advances the cursor past
  unstored data.
- Amounts are negated exactly, since Plaid reports outflows as positive. Transactions in an
  unofficial currency, an unknown currency, or with more decimals than the currency allows
  cannot be represented. Every rejected transaction is kept as a rejection record (Plaid ids,
  date, amount text, currency, description, reason), counted on the connection, and listed by
  `GET .../connections/{id}/rejections` and on the review interface's connections page. The
  cursor still moves past them: Plaid's cursor covers the whole Item and cannot skip single
  transactions, and none of these conditions can be repaired by configuration.
- `ITEM_NOT_FOUND` or `INVALID_ACCESS_TOKEN` during a sync means Plaid no longer knows the Item.
  The token is purged and the connection becomes `disconnected`, which is final; linking the
  bank again creates a new connection.
- A posted transaction that replaces a pending one carries a link to it. Pending transactions
  are excluded from matching, and the exclusion is visible. Removed ones are marked removed and
  can no longer be approved.
- The counterparty name depends on direction: for inflows `payment_meta.payer`, then
  `by_order_of`; for outflows `payment_meta.payee`; then the first `counterparties[]` entry that
  is not a financial institution, payment app or terminal; then `merchant_name`. Plaid does not
  document which side each field describes per direction, so this order is inferred from the
  field definitions.

Webhooks arrive at `POST /api/v1/webhooks/plaid` with no bearer token, and are verified before
anything else is done. The `Plaid-Verification` header is a JWT whose `alg` must be ES256,
checked before a key is looked up. The JWK is fetched by `kid` from
`/webhook_verification_key/get` and cached per `kid` for 24 hours; unknown kids are negatively
cached for 60 seconds. Because the endpoint is unauthenticated, lookups of uncached kids draw on
a process-wide token bucket (a burst of 3, then one per 10 seconds). When the bucket is empty
the request is answered 503 with `Retry-After` at once, without calling Plaid, and Plaid
redelivers. Concurrent requests for the same new kid share one lookup, which is a single
attempt with short timeouts. `iat` must be at most five minutes old and not more than five
minutes in the future. A key whose `expired_at` is at or before `iat` is refused, which is
stricter than Plaid's examples. `request_body_sha256` must equal the SHA-256 of the raw body
(constant-time compare). Webhooks are routed by `item_id`:

| Webhook | Effect |
|---|---|
| `TRANSACTIONS` / `SYNC_UPDATES_AVAILABLE` | deduplicated `sync_plaid` job (one per connection and minute) |
| `ITEM` / `ERROR` with `ITEM_LOGIN_REQUIRED` | connection `reauthorization_required` |
| `ITEM` / `USER_PERMISSION_REVOKED` | connection `reauthorization_required` |
| `ITEM` / `LOGIN_REPAIRED` | connection `active` and a sync |
| `ITEM` / `PENDING_EXPIRATION`, `PENDING_DISCONNECT` | connection stays `active` with a warning reason until consent is renewed through update mode |
| others (`NEW_ACCOUNTS_AVAILABLE`, ...) | audit event only |

If Plaid is down while a verification key is fetched, the webhook is answered with a 5xx so
Plaid redelivers it.

On failure, these errors are retryable: `INTERNAL_SERVER_ERROR`, `PLANNED_MAINTENANCE`,
`INSTITUTION_DOWN`, `INSTITUTION_NOT_RESPONDING`, `INSTITUTION_NOT_AVAILABLE`, and
`RATE_LIMIT_EXCEEDED` errors other than `CREDITS_EXHAUSTED` and `TRIAL_CONNECTION_LIMIT`.
`ITEM_LOGIN_REQUIRED` maps to `ReauthorizationRequired`. Other item errors are non-retryable.

Re-authentication uses Link update mode. For `ITEM_LOGIN_REQUIRED`, a revoked permission or an
expiry warning, an admin client calls `POST .../connections/{id}/plaid/update-link-token`
(Ledger calls `/link/token/create` with the Item's access token and no products), runs Plaid
Link with it, then calls `POST .../connections/{id}/plaid/update-complete`. Ledger checks with
`/item/get` that Plaid no longer reports an Item error, sets the connection `active` (clearing
any warning) and queues a sync. If Plaid still reports an error, nothing changes and the error
is returned. The Item keeps its item id, account ids and access token, so the bank history
stays one set of records. A `LOGIN_REPAIRED` webhook also returns the connection to `active`.

To disconnect, `POST .../connections/{id}/disconnect` first commits the connection as
`disconnected`, after which no sync, webhook or posting uses it. It then calls `/item/remove`
outside any transaction (an Item Plaid no longer knows counts as removed) and purges the stored
token. If removal fails, the encrypted token is kept because it is the only means to revoke the
grant, the status reason says so, and repeating the request completes it.

Limitations:

- A second Plaid Item for the same institution, linked through a new Link session instead of
  update mode, has new account ids, and these become new ledger bank accounts.
- Unconfirmed: the exact error code Plaid returns for an unknown verification `key_id`. Any
  non-retryable 400/404 other than an authentication error is treated as an unknown key.
- Unconfirmed: that a `Plaid-Version` later than the pinned one changes no field used here.

## 2. QuickBooks Online

The QuickBooks adapter reads open invoices and bills (with customers, vendors, terms and bank
accounts) as open items through the Accounting API and keeps them current with change data
capture. It can optionally write approved matches back as Payment and BillPayment records.

Configuration:

| Variable | Required | Meaning |
|---|---|---|
| `LEDGER_QBO_CLIENT_ID` | yes | Intuit app client id |
| `LEDGER_QBO_CLIENT_SECRET` | yes | Intuit app client secret |
| `LEDGER_QBO_REDIRECT_URI` | yes | registered redirect URI; must route to `GET /api/v1/connections/qbo/callback` (https; http only on localhost) |
| `LEDGER_QBO_ENVIRONMENT` | no (`sandbox`) | `sandbox` or `production` (API base `sandbox-quickbooks.api.intuit.com` / `quickbooks.api.intuit.com`) |
| `LEDGER_QBO_MINOR_VERSION` | no (`75`) | `minorversion` sent on every call; values below 75 are refused |
| `LEDGER_QBO_WEBHOOK_VERIFIER_TOKEN` | for webhooks | verifier token from the Intuit developer portal |
| `LEDGER_QBO_WRITEBACK_ENABLED` | no (`false`) | enables the `qbo_api` export path |
| `LEDGER_TOKEN_KEYS` | yes, to connect | encryption keys for stored tokens |

The required scope is `com.intuit.quickbooks.accounting`.

Authentication uses the OAuth 2.0 authorization code flow. Token requests authenticate the app
with HTTP Basic (`client_secret_basic`) and a form body.

1. `POST /api/v1/workspaces/{id}/connections/qbo/start {return_to?}` (admin) creates a
   single-use state (workspace id plus 32 random bytes, valid 10 minutes) and returns the
   Intuit authorization URL.
2. The admin's browser completes consent and is redirected to
   `GET /api/v1/connections/qbo/callback?code&state&realmId`. The callback is authenticated
   like every API route (the browser reaches it through the authenticating proxy), and only the
   admin who started the flow can complete it. The state is consumed in its own transaction
   before the code exchange.
3. Ledger exchanges the code, stores access and refresh tokens encrypted and queues a full
   sync. A connection of that `realmId` in `reauthorization_required` is re-activated. After a
   disconnect, a new connection is created and the account mappings of the newest disconnected
   predecessor are moved to it. With `return_to` (a relative path), the callback answers 303
   to it.

Access tokens are refreshed five minutes before expiry. Intuit refresh tokens rotate and a used
one stops working, so a refresh runs in its own short transaction holding both credential rows
(access first, then refresh, everywhere), and the newly returned refresh token is stored before
anything else. Expiry times are computed from the clock reading taken before the request was
sent. A refresh is re-sent only when the request provably never left the process or Intuit
answered 429; any other transport failure is a retryable error with unknown outcome.

A `sync_qbo` job works as follows:

- It does a full fetch on first sync, when the last sync is older than 29 days, or when CDC
  reports its window exceeded. The fetch reads open Invoices and Bills
  (`WHERE Balance > '0'`, re-checked locally), all Customers and Vendors (active and inactive),
  bank Accounts, Terms and Preferences, paged with `ORDERBY Id` and
  `STARTPOSITION`/`MAXRESULTS`. Pages overlap by 50 rows and every page after the first must
  contain a row already read, which proves no row was skipped while the filtered set changed
  between pages. A page that fails the check is re-read from further back, and after 20 such
  re-reads the fetch fails retryably instead of returning an incomplete set. `as_of` is the
  server time of the first response, so the next CDC covers edits made while pages were read.
  A snapshot whose `as_of` is not newer than the applied cursor (a concurrent sync already
  applied a newer one) is discarded and recorded, and is never applied. Items of this company
  that are no longer open are closed, except those listed as unrepresentable.
- Otherwise it reads changes with `GET /cdc` from the last `as_of` minus five minutes. A
  response at the 1000-object cap is re-read per entity, and an entity still at the cap is read
  with queries on `MetaData.LastUpdatedTime`. Deleted objects (`status: "Deleted"`) close their
  items.
- An Invoice maps to a receivable open item and a Bill to a payable. `version = "st" + SyncToken`,
  so a version change is exactly an edit in QuickBooks. Amounts are `TotalAmt` and `Balance` in
  `CurrencyRef` or the home currency from Preferences. Only `STANDARD` terms are mapped
  (discount percent, discount days, due days).
- Records that cannot be represented (currency outside the ISO table, excess precision,
  `Balance > TotalAmt`) are left out and listed in the `source.synced` event.
- Client-side pacing per realm (10 requests per second, 500 per minute, first come first
  served) keeps full syncs from spending their retry budget on 429s. A 429 without
  `Retry-After` waits 60 seconds.

Write-back requires `LEDGER_QBO_WRITEBACK_ENABLED=true` and the `poster` role, and runs through
`POST .../exports` with `kind: "qbo_api"`. A proposal is eligible when it is approved, has no
adjustments, its bank account is mapped to a QuickBooks bank account
(`GET .../connections/{id}/qbo-accounts`, then `PUT .../connections/{id}/account-mappings`),
every item comes from that QuickBooks company, and the connection is active. For each proposal
a `post_export` job:

1. re-reads every linked Invoice or Bill and compares SyncToken, party, currency and open
   balance with the approved versions. A difference has two possible causes: an earlier attempt
   of this request posted and its response was lost, or someone changed the record. Ledger
   searches the Payments or BillPayments dated `TxnDate` for the request marker
   `(ledger requestid <key>)` it writes into `PrivateNote`. A match is recorded as `posted` with
   that payment's id (the detail names any later edit of it in QuickBooks) and nothing is
   written. No match marks the export item `stale` and writes nothing. A failed search is a
   retryable error and is never read as "not found";
2. posts a Payment (`CustomerRef`, `TotalAmt`, `TxnDate`, `PrivateNote`,
   `DepositToAccountRef`, `Line[{Amount, LinkedTxn[{TxnId, TxnType: "Invoice"}]}]`) or a
   BillPayment (`VendorRef`, `PayType: "Check"`, `CheckPayment.BankAccountRef`,
   `Line[].LinkedTxn{TxnType: "Bill"}`), with `CurrencyRef` when Preferences report
   multi-currency, and `requestid` = the export item's idempotency key;
3. records the QuickBooks id and a posting mark, or `stale` on fault 5010 (stale object).

Retries reuse the same `requestid`, so QuickBooks deduplicates them. A stale or failed export
item returns the proposal to `approved` for review, and a new export of it receives a new key.

Webhooks arrive at `POST /api/v1/webhooks/qbo` with no bearer token. `intuit-signature` must
equal base64(HMAC-SHA256(verifier token, raw body)), compared in constant time before parsing.
Both the legacy `eventNotifications` format and CloudEvents arrays
(`type: "qbo.<entity>.<event>.v1"`) are accepted and normalised. Notifications are routed by
realm id, recorded as an audit event and turned into a deduplicated `sync_qbo` job. Unknown
realms are ignored and logged.

On failure, an API call answered with HTTP 401 is retried once after a forced token refresh. A
second 401 with the fresh token moves the connection to `reauthorization_required`, because the
grant does not reach this company. Every `invalid_grant` from the token endpoint maps to
`ReauthorizationRequired` and moves the connection to `reauthorization_required`; running the
OAuth flow again for the same company re-activates it. Fault bodies are parsed in either key
casing, and the first error's `code` becomes the provider code (`5010` stale object, `610` not
found, `6000` business validation). Disconnecting commits the connection as `disconnected`,
revokes the refresh token (which revokes the grant) and then purges both tokens. If revocation
fails, the tokens are kept and repeating the request completes it.

Limitations:

- If the process dies after Intuit returns a rotated refresh token but before it is committed,
  the token is lost. The next refresh fails with `invalid_grant` and the connection requires
  re-authorisation. Intuit documents that outages can also answer `invalid_grant`, and that
  case also marks the connection for re-authorisation.
- When CDC falls back to `LastUpdatedTime` queries, deletions of that entity in the window are
  not reported. A full fetch (forced after 29 days, or by a new connection) recovers them.
- If a user changes a posted payment's `TxnDate` or removes the request marker from its
  `PrivateNote` before Ledger retries a lost response, the earlier payment is not found and the
  item is reported `stale` for review.
- Pacing is per process. Several workers do not share a limiter, so 429 handling remains
  necessary.
- Write-back never posts adjustments, so proposals with a fee, discount, write-off or
  overpayment must be exported as files. An invoice changed between the pre-write re-read and
  the POST is not detected (one-request window).
- Unconfirmed: that `ORDERBY Id` is accepted together with `WHERE` and
  `STARTPOSITION`/`MAXRESULTS` on every entity queried (the completeness check needs only some
  stable order on `Id`); that `TxnDate` is filterable on Payment and BillPayment queries; that
  `PrivateNote` is stored verbatim; that a repeated `requestid` returns the original object
  rather than an error; whether QuickBooks always sends `Retry-After` with 429; the exact 401
  body for revoked or expired access tokens (the adapter keys on the status code only); that
  the legacy webhook format is still sent (current documentation shows CloudEvents only); and
  whether inactive bank accounts are needed for mapping (only active ones are read).

## 3. Azure AI Document Intelligence

This adapter extracts structured data from invoice and bill documents with the prebuilt invoice
model, so that a document linked to an open item can contribute validated references and payer
names.

Configuration:

| Variable | Required | Meaning |
|---|---|---|
| `LEDGER_AZURE_DI_ENDPOINT` | yes | resource endpoint (https) |
| `LEDGER_AZURE_DI_KEY` | yes | resource key |
| `LEDGER_AZURE_DI_API_VERSION` | no (`2024-11-30`) | REST API version |
| `LEDGER_AZURE_DI_MODEL_ID` | no (`prebuilt-invoice`) | model id |

Authentication uses the `Ocp-Apim-Subscription-Key` header, sent only to the configured
endpoint's origin.

Documents (PDF, JPEG, PNG, BMP, TIFF, HEIF) are uploaded with
`POST /api/v1/workspaces/{id}/documents`, stored by SHA-256, and linked to an item with
`POST .../documents/{document_id}/links`. An `extract_document` job submits
`POST {endpoint}/documentintelligence/documentModels/{model}:analyze?api-version=...` with
`base64Source` and `stringIndexType=unicodeCodePoint`, then polls the `Operation-Location` URL
until `succeeded`, `failed` or `canceled`. Polling honours `Retry-After` (at least one second;
one to five seconds of backoff without it) under an overall deadline. An `Operation-Location`
on another origin, or one without `/analyzeResults/`, is refused and the key is not sent to it.

Validation is described in [matching-and-audit.md, section 2.4](matching-and-audit.md#24-document-evidence).
A document that does not match its item on both `InvoiceId` and `InvoiceTotal` is stored with no
values and the reasons. A currency amount whose structured value disagrees with its printed text
is flagged and never validated. Zero or several invoices in one file are refused. Results are
cached by (document digest, extractor, version).

On failure, an analysis `failed` with `InternalServerError`, `ServiceUnavailable` or
`ServerBusy` is retryable, and other error codes are permanent. A transport failure on the
submission `POST` is not retried, because a second submission could be a second billed
analysis. A 429 on submission is retried.

Limitations and unconfirmed details: the 2024-11-30 result carries no model version, so the
recorded extractor version is `<api_version>/unreported` unless a later API version reports
one. Unconfirmed: the `_overload=analyzeDocument` parameter from the documentation sample is
not sent (it is absent from the OpenAPI definition); that the prebuilt invoice model honours
`stringIndexType` on every deployment; whether `Retry-After` is present on poll responses;
whether a 429 on submission always means the document was not accepted.

## 4. Anthropic (remittance text)

This adapter reads free-form remittance text (an email body, a remittance advice pasted by a
user) for the document references, amounts and payer name it states. The model only reads; it
has no authority over the result. Its output is grounded in the text and capped as evidence
(see [matching-and-audit.md, section 2.3](matching-and-audit.md#23-language-model-evidence)).

Configuration:

| Variable | Required | Meaning |
|---|---|---|
| `LEDGER_ANTHROPIC_ENABLED` | yes (`false` by default) | explicit opt-in |
| `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` | yes | read by the Anthropic SDK; Ledger never reads or stores it |
| `LEDGER_ANTHROPIC_MODEL` | no (`claude-opus-5-5`) | model id |
| `LEDGER_ANTHROPIC_MAX_TOKENS` | no (`4096`) | 256 to 64000 |
| `LEDGER_ANTHROPIC_TIMEOUT_SECONDS` | no (`60`) | 5 to 600 |

`POST /api/v1/workspaces/{id}/remittances {txn_id, text}` (up to 20 000 characters) stores the
text as a document linked to the transaction. An `interpret_remittance` job then calls
`client.beta.messages.parse` (Anthropic Python SDK, pinned) with a Pydantic output schema,
`output_config={"effort": "low"}`, the beta `server-side-fallback-2026-07-01` with
`fallbacks="default"`, an explicit timeout and two SDK retries. The text is delimited by a tag
whose name contains the text's own digest, so the text cannot close it early. A
`stop_reason` of `refusal` is recorded as a non-result. The model that actually answered
(`response.model`) is recorded in provenance.

Grounding rules: references must occur in the text as whole tokens (case-insensitive,
whitespace differences ignored); amounts must occur and parse exactly in the transaction's
currency; the payer name must occur. Ledger computes the spans. Everything else is stored as
rejected and never becomes evidence. At worst, an injected instruction in the text can make the
model return fewer or different true references.

On failure, missing credentials are reported as `IntegrationUnavailable` on first use. Provider
errors follow the common retry rules. Results are cached by (text digest, extractor, version).

Unconfirmed: that server-side fallbacks combine with structured output on the beta endpoint,
and that the default model accepts `effort: "low"` together with an output format in one
request. If either is rejected, the call fails with a non-retryable provider error (HTTP 400).

## 5. OpenID Connect identity provider

The identity provider authenticates every API and review-interface request.

Configuration: `LEDGER_OIDC_ISSUER` (https; http only for a loopback issuer),
`LEDGER_OIDC_AUDIENCE`, `LEDGER_OIDC_ROLES_CLAIM` (dotted path, default `roles`),
`LEDGER_OIDC_ROLE_MAP` (`idp-role=ledger-role,...`; required, with no implicit mapping of
Ledger role names to themselves), `LEDGER_OIDC_ALGORITHMS` (subset of RS256, RS384, RS512,
ES256, ES384, PS256, PS384, EdDSA), `LEDGER_OIDC_LEEWAY_SECONDS`,
`LEDGER_OIDC_JWKS_CACHE_SECONDS`.

The provider must offer OpenID Connect Discovery at
`<issuer>/.well-known/openid-configuration` with an `issuer` equal to the configured value and
an https `jwks_uri`. It must issue asymmetrically signed JWTs with `iss`, `aud`, `exp` and
`sub`, and Ledger roles (`viewer`, `preparer`, `approver`, `poster`, `admin`) must be
expressible through a claim that is a list or a space-separated string.

Tokens are verified on every request (section 4.10 of
[architecture.md](architecture.md#410-security)). An unknown `kid` triggers at most one JWKS
refresh every 30 seconds. Time claims are checked against the service clock with the configured
leeway. Unconfirmed: behaviour against specific identity providers. The example configuration
assumes a Keycloak-style `realm_access.roles` claim, but any dotted path works.

For browser access, the review interface expects an authenticating reverse proxy that forwards
the user's token as `Authorization: Bearer`. `deploy/oauth2-proxy/oauth2-proxy.cfg.example`
configures oauth2-proxy v7 with `pass_authorization_header = true` (it forwards the ID token,
whose `aud` is the proxy's client id, so `LEDGER_OIDC_AUDIENCE` must equal that client id) and
`skip_jwt_bearer_tokens = true` so API clients holding a token pass through.
