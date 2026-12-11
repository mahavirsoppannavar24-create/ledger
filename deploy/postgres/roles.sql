-- Database, roles and default privileges for the ledger service.
--
-- Written for the official PostgreSQL image's /docker-entrypoint-initdb.d (run by psql as the
-- superuser on first start, see docker-compose.yml) or for a manual
--   LEDGER_OWNER_DB_PASSWORD=... LEDGER_APP_DB_PASSWORD=... psql -U postgres -f roles.sql
-- The manual form was exercised with psql against PostgreSQL 19 (docs/verification.md); the
-- container initdb path was not executed. Requires psql 15 or later (\getenv).
--
-- ledger_owner  owns the database and the ledger schema; runs `ledger migrate`. Never used by
--               the running service.
-- ledger_app    the service and worker. Owns nothing. SELECT, INSERT and UPDATE on tables;
--               no DELETE and no TRUNCATE (migration 0001 additionally grants DELETE on
--               ledger.oauth_states only, the single table the store deletes from).
-- Passwords come from the environment; none is written here.

\set ON_ERROR_STOP on
-- \getenv leaves a variable unchanged when the environment variable is unset, so start empty.
\set owner_password ''
\set app_password ''
\getenv owner_password LEDGER_OWNER_DB_PASSWORD
\getenv app_password LEDGER_APP_DB_PASSWORD

SELECT CASE WHEN :'owner_password' = '' OR :'app_password' = ''
            THEN 1/0 END AS "set LEDGER_OWNER_DB_PASSWORD and LEDGER_APP_DB_PASSWORD";

CREATE ROLE ledger_owner LOGIN PASSWORD :'owner_password' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE ledger_app LOGIN PASSWORD :'app_password' NOSUPERUSER NOCREATEDB NOCREATEROLE;

CREATE DATABASE ledger OWNER ledger_owner ENCODING 'UTF8' TEMPLATE template0;
REVOKE ALL ON DATABASE ledger FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE ledger TO ledger_app;

\connect ledger

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA ledger AUTHORIZATION ledger_owner;
GRANT USAGE ON SCHEMA ledger TO ledger_app;

-- Objects that future migrations create as ledger_owner are usable by ledger_app without
-- DELETE or TRUNCATE. (Migration 0001 also grants on the objects it creates.)
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA ledger
  GRANT SELECT, INSERT, UPDATE ON TABLES TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA ledger
  GRANT USAGE, SELECT ON SEQUENCES TO ledger_app;
ALTER DEFAULT PRIVILEGES FOR ROLE ledger_owner IN SCHEMA ledger
  GRANT EXECUTE ON FUNCTIONS TO ledger_app;

ALTER ROLE ledger_owner IN DATABASE ledger SET search_path = ledger;
ALTER ROLE ledger_app IN DATABASE ledger SET search_path = ledger;
