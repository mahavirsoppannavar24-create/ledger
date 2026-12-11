# Deployment and operations

This document covers running the service, database roles and migrations, the container and
Compose definitions, and what is available for observing a running deployment. Settings are
listed in [configuration.md](configuration.md).

The container image, Compose file, oauth2-proxy example and CI workflow are written for
standard environments and carry a `NOT EXECUTED` header. The PostgreSQL role script was run
with `psql` and the service was exercised under the resulting role split, but not through the
container image's initialisation hook. The status of each is recorded in
[verification.md](verification.md). Review them before first use.

## 1. Processes

| Command | Role | Needs |
|---|---|---|
| `ledger migrate` | applies pending schema migrations, then exits | `LEDGER_DATABASE_URL` as the schema owner |
| `ledger serve [--host] [--port]` | HTTP service: JSON API under `/api/v1`, review interface under `/ui` | database, OIDC; `LEDGER_PUBLIC_ORIGIN` for the review interface's forms |
| `ledger worker [--owner] [--poll-seconds]` | runs queued jobs (reconciliation runs, Plaid and QuickBooks syncs, document extraction, remittance interpretation, QuickBooks write-back) | database; the integrations its jobs use |
| `ledger verify-chain --workspace <id>` | recomputes a workspace's audit hash chain | database |
| `ledger check-config [--require <capability>]` | validates the environment and lists capabilities | nothing |

`serve` and `worker` stop cleanly on SIGINT and SIGTERM; the worker finishes the job it is
running. Any number of workers may run against one database: jobs are leased with
`FOR UPDATE SKIP LOCKED`, leases are extended by a heartbeat, and a worker that loses its lease
cannot write (fencing tokens). `serve` is a single uvicorn process with `proxy_headers` off
(identity comes from the bearer token, never from forwarded headers) and no server header; run
several behind a load balancer for more capacity.

The service does not apply migrations on start-up. Without a reachable database it still
starts: `/api/v1/healthz` answers 200 and `/api/v1/readyz` 503.

CLI exit codes, stable for scripts: 0 success; 1 runtime, provider or input error; 2 usage
error; 3 configuration error; 4 defect (an internal invariant failed, including a broken audit
chain or a determinism failure in `rederive`).

## 2. Database

### 2.1 Roles

`deploy/postgres/roles.sql` (psql 15 or later; passwords from the environment) creates:

- `ledger_owner`: owns the `ledger` database and schema; runs `ledger migrate`; never used by
  the running service.
- `ledger_app`: used by `serve` and `worker`; owns nothing; SELECT, INSERT and UPDATE on tables,
  no DELETE (except `ledger.oauth_states`) and no TRUNCATE; default privileges so tables created
  by later migrations are covered.

Insert-only tables and the audit log are protected by triggers. Running the service as the
owner (or a superuser) would let a compromised process drop those triggers; keep the split.

The script stops before creating anything unless both password variables are set. Run it on
a fresh server:

```sh
LEDGER_OWNER_DB_PASSWORD=... LEDGER_APP_DB_PASSWORD=... psql -U postgres -f deploy/postgres/roles.sql
```

### 2.2 Migrations

Migrations are ordered SQL files (`src/ledger/store/migrations/NNNN_name.sql`) shipped inside
the package. `ledger migrate`:

- takes a session advisory lock, so concurrent start-ups do not race;
- applies each pending file in its own transaction;
- records each file's SHA-256 in `ledger.schema_migrations`; a file whose checksum changed after
  it was applied is a defect (migrations are append-only, like the data);
- prints the applied names, or that the schema is up to date;
- run under a role that may not create schema objects (for example `ledger_app`), exits 3 with
  a `configuration_error` naming `LEDGER_DATABASE_URL` and the schema owner as the remedy.

```sh
LEDGER_DATABASE_URL=postgresql://ledger_owner:...@db.internal:5432/ledger ledger migrate
```

### 2.3 Connections and timeouts

Each unit of work is one READ COMMITTED transaction on a pooled connection
(`LEDGER_DB_POOL_MIN_SIZE`, `LEDGER_DB_POOL_MAX_SIZE`). Every session sets `statement_timeout`
(`LEDGER_DB_STATEMENT_TIMEOUT_MS`, lock waits included) and an idle-in-transaction timeout, so
an abandoned transaction cannot hold a workspace's chain-head lock. Health pings wait at most
five seconds for a pooled connection; other operations thirty. Writers to one workspace
serialise on its audit-chain head; different workspaces do not contend.

### 2.4 Backups

All state is in PostgreSQL. Back it up with standard PostgreSQL tooling. After a restore, run
`ledger verify-chain` for each workspace and compare the reported head hash with one recorded
before the backup, if you keep such records (the chain is not anchored outside the database;
see [matching-and-audit.md, section 8.3](matching-and-audit.md#83-limits)).

## 3. Running without containers

```sh
uv sync --frozen
export LEDGER_DATABASE_URL=postgresql://ledger_owner:...@127.0.0.1:5432/ledger
uv run ledger migrate

export LEDGER_DATABASE_URL=postgresql://ledger_app:...@127.0.0.1:5432/ledger
export LEDGER_OIDC_ISSUER=https://id.example.com/realms/finance LEDGER_OIDC_AUDIENCE=ledger
export LEDGER_OIDC_ROLES_CLAIM=realm_access.roles
export LEDGER_OIDC_ROLE_MAP=ledger-viewer=viewer,ledger-preparer=preparer,ledger-approver=approver,ledger-poster=poster,ledger-admin=admin
export LEDGER_PUBLIC_ORIGIN=https://ledger.example.com
export LEDGER_RULESET_PATH=examples/rulesets/default.toml LEDGER_PROFILE_DIR=examples/profiles
uv run ledger check-config --require database --require oidc
uv run ledger serve &
uv run ledger worker
```

A first workspace is created by an admin with `POST /api/v1/workspaces {name}`; it starts with
the rule set from `LEDGER_RULESET_PATH` registered and active. The OpenAPI document is
`openapi/ledger.openapi.json` (a test keeps it equal to the code).

## 4. Container image

The `Dockerfile` has two stages:

- The build stage runs `uv sync --frozen --no-dev` from `uv.lock` into `/app/.venv` and installs
  the project non-editable.
- The runtime stage is `python:3.12-slim` with only that environment, the example rule set and
  mapping profiles. It runs as UID 10001; `ENTRYPOINT ["ledger"]`, default `CMD ["serve"]`;
  `LEDGER_HTTP_HOST=0.0.0.0`, port 18400, JSON logs, `LEDGER_RULESET_PATH` and
  `LEDGER_PROFILE_DIR` pointing at the bundled examples (override them with your own policy
  and profiles, for example through a mounted volume); a `HEALTHCHECK` on `/api/v1/healthz`
  (liveness only, no database access).

```sh
docker build -t ledger:local .
docker run --env-file .env -p 127.0.0.1:18400:18400 ledger:local serve
docker run --env-file .env ledger:local worker
```

## 5. Docker Compose (single host)

`docker-compose.yml` defines:

| Service | Purpose |
|---|---|
| `postgres` | PostgreSQL 17 with `deploy/postgres/roles.sql` as an init script; host port 127.0.0.1:18432 |
| `migrate` | one-shot `ledger migrate` as `ledger_owner` |
| `api` | `ledger serve` as `ledger_app`; host port 127.0.0.1:18400; starts after `migrate` succeeds |
| `worker` | `ledger worker` as `ledger_app` |
| `oauth2-proxy` | optional (profile `oauth2-proxy`): signs users in with the organisation's OIDC provider and forwards their token to `api`; host port 127.0.0.1:18480 |

Ledger containers run read-only with a tmpfs `/tmp` and `no-new-privileges`. Compose replaces
`LEDGER_DATABASE_URL` per service, so the runtime never holds the owner credentials.

```sh
cp .env.example .env            # fill in LEDGER_* and the deployment-only passwords
cp deploy/oauth2-proxy/oauth2-proxy.cfg.example deploy/oauth2-proxy/oauth2-proxy.cfg  # if used
docker compose up -d postgres && docker compose run --rm migrate
docker compose up -d api worker
docker compose --profile oauth2-proxy up -d oauth2-proxy
```

Required in `.env` besides the `LEDGER_*` settings: `POSTGRES_PASSWORD`,
`LEDGER_OWNER_DB_PASSWORD`, `LEDGER_APP_DB_PASSWORD`; for the proxy,
`OAUTH2_PROXY_CLIENT_SECRET` and `OAUTH2_PROXY_COOKIE_SECRET` (32 random bytes, base64).
`LEDGER_PUBLIC_ORIGIN` must be the origin users reach, i.e. the proxy's.

### 5.1 Reverse proxy and TLS

The Compose file publishes ports on the loopback interface only; terminate TLS in front of it.
For browser use, put an authenticating proxy that forwards `Authorization: Bearer <token>`
between users and `api` (the oauth2-proxy example sets `pass_authorization_header = true`; its
forwarded ID token has the proxy's client id as audience, so `LEDGER_OIDC_AUDIENCE` must equal
it). The service verifies the token on every request regardless of the proxy. API clients can
call the service directly with their own tokens.

Expose the webhook endpoints (`/api/v1/webhooks/plaid`, `/api/v1/webhooks/qbo`) and the
QuickBooks OAuth callback (`/api/v1/connections/qbo/callback`) at the public origin. Webhooks do
not carry bearer tokens and are verified by provider signature; the oauth2-proxy example
exempts exactly `GET /api/v1/healthz` and `POST /api/v1/webhooks/(plaid|qbo)` from sign-in
(`skip_auth_routes`) and nothing else. Without those exemptions provider webhooks receive a
sign-in redirect and never reach Ledger. The OAuth callback is reached by the admin's browser
and goes through the authenticating proxy like any other route.

## 6. Continuous integration

`.github/workflows/ci.yml` runs on pushes to `main` and on pull requests: uv 0.13.14,
`uv sync --frozen`, `make lint`, `make typecheck`, then the full test suite with a PostgreSQL 17
service container (`LEDGER_TEST_PG_ADMIN_DSN` pointing at it). Locally the equivalent is
`make check`.

## 7. Observability

There is no metrics endpoint. A deployment observes Ledger through probes, logs, error bodies
and the business state described below.

Probe endpoints:

| Endpoint | Auth | Meaning |
|---|---|---|
| `GET /api/v1/healthz` | none | the process is up (no dependency checked); returns the version |
| `GET /api/v1/readyz` | none | the database answers a ping within five seconds; 503 `not_ready` otherwise |
| `GET /api/v1/capabilities` | bearer | every capability, available or not, with the reason |
| `GET /api/v1/me` | bearer | the verified subject and mapped roles (for diagnosing role mapping) |

Logs are one JSON object per line on stderr (`LEDGER_LOG_FORMAT=json`), with `ts`, `level`,
`logger`, `message` and structured fields (`job_id`, `kind`, `connection_id`, `incident_id`,
...). Each HTTP request has an id: a well-formed `X-Request-ID` is accepted, otherwise one is
generated; it is echoed in the response, attached to every log line written while handling the
request (including in the thread pool), and included in every error body. Secrets, tokens and
webhook payloads are never logged.

Every error response has the body `{code, message, details, request_id}`; `code`
is the stable error code. Unexpected exceptions and defects are answered with a 500 that carries
only an incident id; the full exception is logged under that id. Failed runs and jobs store the
same incident id in their error.

Business state is visible through these endpoints and commands:

- Runs: `GET /api/v1/workspaces/{id}/runs/{run_id}` reports status, timestamps, engine and
  algorithm version, input and output digests, and statistics (transactions in and excluded,
  possible pairs, candidate edges, components and the largest one, patterns, solver status
  counts, proposals, exceptions by kind, per-stage timings).
- Audit: `GET /api/v1/workspaces/{id}/events` (filter by type or subject, page by sequence)
  shows every state change, including provider syncs (with skipped records and reasons),
  webhook receipts, connection status changes and export outcomes.
- Connections: status `reauthorization_required` with a reason when a provider grant stops
  working; listed in the API and on the review interface's connections page.
- Integrity: `ledger verify-chain` or `GET /api/v1/workspaces/{id}/audit/verify`.
- Reproducibility: `POST /api/v1/workspaces/{id}/runs/{run_id}/rederive` re-runs a stored run
  and reports whether the output digest is reproduced.

## 8. Operational procedures

- To rotate the credential encryption key, prepend a new `key_id:base64` to
  `LEDGER_TOKEN_KEYS` and restart. New and refreshed credentials are encrypted with it; remove
  the old key only when no stored credential still names it.
- To re-authorise QuickBooks when a connection shows `reauthorization_required`, an admin runs
  the OAuth flow again (`POST .../connections/qbo/start`); the callback re-activates the
  existing connection for that company and queues a sync. After a disconnect the same flow
  creates a new connection and moves the account mappings to it.
- To re-authenticate Plaid after `reauthorization_required` or an expiry warning, an admin
  client runs Link in update mode (`POST .../connections/{id}/plaid/update-link-token`, then
  `.../plaid/update-complete`); a `LOGIN_REPAIRED` webhook also restores `active` (see
  [integrations.md](integrations.md)).
- Records a sync could not import are listed by `GET .../connections/{id}/rejections` and the
  connections page, with the provider's ids and the reason.
- To change matching policy, register a new rule set version and activate it. Earlier runs keep
  their rule set and remain re-derivable.
- An admin locks a period with
  `POST /api/v1/workspaces/{id}/period-locks {locked_through, account_id?}`. Transactions
  booked on or before the date are excluded from matching, and open proposals touching them
  become stale at decision time.
- To investigate a defect, find the incident id in the error body, run or job error, and search
  the logs for it. A `ValidationDefect` lists the failing checks per proposal; the run stored
  nothing.
