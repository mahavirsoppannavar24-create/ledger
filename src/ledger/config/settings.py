"""Process settings from the environment.

Two kinds of failure are distinguished deliberately:

* A value that is present but malformed (``LEDGER_PLAID_ENVIRONMENT=prod``) raises
  ``ConfigurationError`` at startup: misconfiguration fails fast.
* An integration that is simply not configured resolves to ``Unavailable(reason)``. The process
  starts, the capability reports ``unavailable`` with the exact missing variable, and file-based
  workflows keep working. Nothing substitutes a fake implementation.

Secrets are wrapped in ``Secret`` so they never appear in reprs, logs or error messages.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal
from urllib.parse import urlsplit

from ledger.domain import Role
from ledger.errors import ConfigurationError

PREFIX: Final = "LEDGER_"
DEFAULT_HTTP_PORT: Final = 18400
DEFAULT_ANTHROPIC_MODEL: Final = "claude-opus-5-5"
DEFAULT_AZURE_DI_API_VERSION: Final = "2024-11-30"
DEFAULT_QBO_MINOR_VERSION: Final = 75


@dataclass(frozen=True, slots=True)
class Secret:
    _value: str = field(repr=False)

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(****)"

    def __str__(self) -> str:
        return "****"


@dataclass(frozen=True, slots=True)
class Unavailable:
    reason: str


@dataclass(frozen=True, slots=True)
class DatabaseSettings:
    url: Secret
    pool_min_size: int = 1
    pool_max_size: int = 10
    statement_timeout_ms: int = 30_000


@dataclass(frozen=True, slots=True)
class HttpSettings:
    host: str = "127.0.0.1"
    port: int = DEFAULT_HTTP_PORT
    # Externally visible origin (scheme://host[:port]); used for OAuth redirect validation and
    # the same-origin check on state-changing review-UI requests.
    public_origin: str | None = None
    max_upload_bytes: int = 20 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class OidcSettings:
    issuer: str
    audience: str
    roles_claim: str = "roles"  # dotted path into the token claims, e.g. "realm_access.roles"
    role_map: Mapping[str, Role] = field(default_factory=dict)  # IdP role name -> ledger role
    algorithms: tuple[str, ...] = ("RS256", "ES256", "PS256")
    leeway_seconds: int = 60
    jwks_cache_seconds: int = 3600


@dataclass(frozen=True, slots=True)
class TokenKey:
    key_id: str
    key: Secret  # 32 raw bytes, base64 in the environment

    def material(self) -> bytes:
        return base64.b64decode(self.key.reveal())


@dataclass(frozen=True, slots=True)
class PlaidSettings:
    client_id: str
    secret: Secret
    environment: Literal["sandbox", "production"]
    client_name: str
    country_codes: tuple[str, ...] = ("US",)
    language: str = "en"
    webhook_url: str | None = None
    # Days of history Plaid fetches when an Item is first linked (Plaid: 1 to 730, default 90).
    # It cannot be raised for an existing Item; older history needs a newly linked Item.
    days_requested: int = 90

    @property
    def base_url(self) -> str:
        return f"https://{self.environment}.plaid.com"


@dataclass(frozen=True, slots=True)
class QboSettings:
    client_id: str
    client_secret: Secret
    redirect_uri: str
    environment: Literal["sandbox", "production"]
    minor_version: int = DEFAULT_QBO_MINOR_VERSION
    webhook_verifier_token: Secret | None = None
    # Posting approved matches back to QuickBooks is a separate, explicitly enabled capability.
    writeback_enabled: bool = False

    @property
    def api_base_url(self) -> str:
        if self.environment == "sandbox":
            return "https://sandbox-quickbooks.api.intuit.com"
        return "https://quickbooks.api.intuit.com"


@dataclass(frozen=True, slots=True)
class AzureDocumentIntelligenceSettings:
    endpoint: str
    key: Secret
    api_version: str = DEFAULT_AZURE_DI_API_VERSION
    model_id: str = "prebuilt-invoice"


@dataclass(frozen=True, slots=True)
class AnthropicSettings:
    """Credentials are resolved by the Anthropic SDK from its standard environment variables."""

    model: str = DEFAULT_ANTHROPIC_MODEL
    max_tokens: int = 4096
    timeout_seconds: int = 60


@dataclass(frozen=True, slots=True)
class Capability:
    name: str
    available: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Settings:
    http: HttpSettings
    database: DatabaseSettings | Unavailable
    oidc: OidcSettings | Unavailable
    token_keys: tuple[TokenKey, ...]
    plaid: PlaidSettings | Unavailable
    qbo: QboSettings | Unavailable
    azure_di: AzureDocumentIntelligenceSettings | Unavailable
    anthropic: AnthropicSettings | Unavailable
    ruleset_path: Path | None = None
    profile_dir: Path | None = None
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"

    # -- accessors that fail with a precise message ------------------------------------------

    def require_database(self) -> DatabaseSettings:
        if isinstance(self.database, Unavailable):
            raise ConfigurationError(f"{PREFIX}DATABASE_URL", self.database.reason)
        return self.database

    def require_oidc(self) -> OidcSettings:
        if isinstance(self.oidc, Unavailable):
            raise ConfigurationError(f"{PREFIX}OIDC_ISSUER", self.oidc.reason)
        return self.oidc

    def require_token_keys(self) -> tuple[TokenKey, ...]:
        if not self.token_keys:
            raise ConfigurationError(
                f"{PREFIX}TOKEN_KEYS",
                "required to store provider credentials (format 'key_id:base64-32-bytes,...')",
            )
        return self.token_keys

    def capabilities(self) -> tuple[Capability, ...]:
        def cap(name: str, value: object) -> Capability:
            if isinstance(value, Unavailable):
                return Capability(name, False, value.reason)
            return Capability(name, True)

        caps = [
            cap("database", self.database),
            cap("oidc", self.oidc),
            cap("plaid", self.plaid),
            cap("qbo", self.qbo),
            cap("azure_document_intelligence", self.azure_di),
            cap("anthropic_remittance", self.anthropic),
        ]
        if isinstance(self.qbo, QboSettings) and not self.qbo.writeback_enabled:
            caps.append(
                Capability("qbo_writeback", False, f"{PREFIX}QBO_WRITEBACK_ENABLED is not 'true'")
            )
        else:
            caps.append(cap("qbo_writeback", self.qbo))
        if not self.token_keys:
            caps.append(Capability("credential_storage", False, f"{PREFIX}TOKEN_KEYS is not set"))
        else:
            caps.append(Capability("credential_storage", True))
        return tuple(caps)

    # -- construction ---------------------------------------------------------------------------

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Settings:
        env = _Env(environ)
        return cls(
            http=HttpSettings(
                host=env.text("HTTP_HOST", "127.0.0.1"),
                port=env.integer("HTTP_PORT", DEFAULT_HTTP_PORT, minimum=1, maximum=65535),
                public_origin=env.origin("PUBLIC_ORIGIN"),
                max_upload_bytes=env.integer("MAX_UPLOAD_BYTES", 20 * 1024 * 1024, minimum=1024),
            ),
            database=_database(env),
            oidc=_oidc(env),
            token_keys=_token_keys(env),
            plaid=_plaid(env),
            qbo=_qbo(env),
            azure_di=_azure(env),
            anthropic=_anthropic(env),
            ruleset_path=env.path("RULESET_PATH"),
            profile_dir=env.path("PROFILE_DIR"),
            log_level=env.choice(
                "LOG_LEVEL", ("DEBUG", "INFO", "WARNING", "ERROR"), "INFO", upper=True
            ),
            log_format=env.choice("LOG_FORMAT", ("json", "text"), "json"),  # type: ignore[arg-type]
        )


# ============================================================================================
# Parsing helpers
# ============================================================================================


class _Env:
    def __init__(self, environ: Mapping[str, str]) -> None:
        self._environ = environ

    def raw(self, name: str, *, prefixed: bool = True) -> str | None:
        value = self._environ.get(f"{PREFIX}{name}" if prefixed else name)
        if value is None:
            return None
        value = value.strip()
        return value or None

    def text(self, name: str, default: str) -> str:
        return self.raw(name) or default

    def integer(self, name: str, default: int, *, minimum: int, maximum: int | None = None) -> int:
        value = self.raw(name)
        if value is None:
            return default
        try:
            number = int(value)
        except ValueError:
            raise ConfigurationError(PREFIX + name, f"expected an integer, got {value!r}") from None
        if number < minimum or (maximum is not None and number > maximum):
            raise ConfigurationError(PREFIX + name, f"{number} is out of range")
        return number

    def flag(self, name: str, default: bool) -> bool:
        value = self.raw(name)
        if value is None:
            return default
        lowered = value.lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
        raise ConfigurationError(PREFIX + name, f"expected true/false, got {value!r}")

    def choice(
        self, name: str, options: tuple[str, ...], default: str, *, upper: bool = False
    ) -> str:
        value = self.raw(name)
        if value is None:
            return default
        value = value.upper() if upper else value.lower()
        if value not in options:
            raise ConfigurationError(PREFIX + name, f"expected one of {options}, got {value!r}")
        return value

    def path(self, name: str) -> Path | None:
        value = self.raw(name)
        return Path(value) if value else None

    def https_url(self, name: str, *, allow_http_localhost: bool = False) -> str | None:
        value = self.raw(name)
        if value is None:
            return None
        parts = urlsplit(value)
        local = parts.hostname in ("localhost", "127.0.0.1", "::1")
        if parts.scheme != "https" and not (
            allow_http_localhost and local and parts.scheme == "http"
        ):
            raise ConfigurationError(PREFIX + name, f"must be an https URL, got {value!r}")
        if not parts.netloc:
            raise ConfigurationError(PREFIX + name, f"not an absolute URL: {value!r}")
        return value

    def origin(self, name: str) -> str | None:
        value = self.https_url(name, allow_http_localhost=True)
        if value is None:
            return None
        parts = urlsplit(value)
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ConfigurationError(PREFIX + name, "an origin has no path, query or fragment")
        return f"{parts.scheme}://{parts.netloc}"


def _missing(*names: str) -> Unavailable:
    listed = ", ".join(PREFIX + n for n in names)
    return Unavailable(f"not configured: set {listed}")


def _database(env: _Env) -> DatabaseSettings | Unavailable:
    url = env.raw("DATABASE_URL")
    if url is None:
        return _missing("DATABASE_URL")
    if not url.startswith(("postgresql://", "postgres://")):
        raise ConfigurationError(PREFIX + "DATABASE_URL", "expected a postgresql:// URL")
    pool_max = env.integer("DB_POOL_MAX_SIZE", 10, minimum=1, maximum=200)
    return DatabaseSettings(
        url=Secret(url),
        pool_min_size=env.integer("DB_POOL_MIN_SIZE", 1, minimum=0, maximum=pool_max),
        pool_max_size=pool_max,
        statement_timeout_ms=env.integer("DB_STATEMENT_TIMEOUT_MS", 30_000, minimum=100),
    )


def _oidc(env: _Env) -> OidcSettings | Unavailable:
    issuer = env.https_url("OIDC_ISSUER", allow_http_localhost=True)
    audience = env.raw("OIDC_AUDIENCE")
    # The role map has no default. Mapping Ledger role names to themselves would hand a Ledger
    # role to any IdP role that happens to be called "admin" or "approver" for another
    # application; authorisation must come from an explicit decision of the operator.
    spec = env.raw("OIDC_ROLE_MAP")
    if issuer is None or audience is None or not spec:
        missing = [
            n
            for n, v in (
                ("OIDC_ISSUER", issuer),
                ("OIDC_AUDIENCE", audience),
                ("OIDC_ROLE_MAP", spec),
            )
            if not v
        ]
        return _missing(*missing)
    role_map: dict[str, Role] = {}
    for pair in spec.split(","):
        idp_role, sep, ledger_role = pair.partition("=")
        if not sep or not idp_role.strip():
            raise ConfigurationError(PREFIX + "OIDC_ROLE_MAP", f"malformed entry {pair!r}")
        try:
            role_map[idp_role.strip()] = Role(ledger_role.strip().lower())
        except ValueError:
            raise ConfigurationError(
                PREFIX + "OIDC_ROLE_MAP", f"unknown ledger role {ledger_role.strip()!r}"
            ) from None
    algorithms = tuple(
        a.strip() for a in env.text("OIDC_ALGORITHMS", "RS256,ES256,PS256").split(",")
    )
    for alg in algorithms:
        if alg not in ("RS256", "RS384", "RS512", "ES256", "ES384", "PS256", "PS384", "EdDSA"):
            raise ConfigurationError(
                PREFIX + "OIDC_ALGORITHMS", f"{alg!r} is not an accepted asymmetric algorithm"
            )
    return OidcSettings(
        issuer=issuer.rstrip("/"),
        audience=audience,
        roles_claim=env.text("OIDC_ROLES_CLAIM", "roles"),
        role_map=role_map,
        algorithms=algorithms,
        leeway_seconds=env.integer("OIDC_LEEWAY_SECONDS", 60, minimum=0, maximum=600),
        jwks_cache_seconds=env.integer("OIDC_JWKS_CACHE_SECONDS", 3600, minimum=60),
    )


def _token_keys(env: _Env) -> tuple[TokenKey, ...]:
    spec = env.raw("TOKEN_KEYS")
    if spec is None:
        return ()
    keys: list[TokenKey] = []
    for entry in spec.split(","):
        key_id, sep, material = entry.strip().partition(":")
        if not sep or not key_id.isidentifier():
            raise ConfigurationError(PREFIX + "TOKEN_KEYS", "entries must be 'key_id:base64'")
        try:
            raw = base64.b64decode(material, validate=True)
        except (binascii.Error, ValueError):
            raise ConfigurationError(
                PREFIX + "TOKEN_KEYS", f"key {key_id!r} is not valid base64"
            ) from None
        if len(raw) != 32:
            raise ConfigurationError(PREFIX + "TOKEN_KEYS", f"key {key_id!r} must be 32 bytes")
        keys.append(TokenKey(key_id, Secret(material)))
    if len({k.key_id for k in keys}) != len(keys):
        raise ConfigurationError(PREFIX + "TOKEN_KEYS", "duplicate key ids")
    return tuple(keys)


def _plaid(env: _Env) -> PlaidSettings | Unavailable:
    client_id, secret = env.raw("PLAID_CLIENT_ID"), env.raw("PLAID_SECRET")
    if client_id is None or secret is None:
        return _missing(
            *[n for n, v in (("PLAID_CLIENT_ID", client_id), ("PLAID_SECRET", secret)) if v is None]
        )
    environment = env.choice("PLAID_ENVIRONMENT", ("sandbox", "production"), "sandbox")
    return PlaidSettings(
        client_id=client_id,
        secret=Secret(secret),
        environment=environment,  # type: ignore[arg-type]
        client_name=env.text("PLAID_CLIENT_NAME", "Ledger"),
        country_codes=tuple(
            c.strip().upper() for c in env.text("PLAID_COUNTRY_CODES", "US").split(",")
        ),
        language=env.text("PLAID_LANGUAGE", "en"),
        webhook_url=env.https_url("PLAID_WEBHOOK_URL"),
        days_requested=env.integer("PLAID_DAYS_REQUESTED", 90, minimum=1, maximum=730),
    )


def _qbo(env: _Env) -> QboSettings | Unavailable:
    required = {
        "QBO_CLIENT_ID": env.raw("QBO_CLIENT_ID"),
        "QBO_CLIENT_SECRET": env.raw("QBO_CLIENT_SECRET"),
        "QBO_REDIRECT_URI": env.https_url("QBO_REDIRECT_URI", allow_http_localhost=True),
    }
    missing = [name for name, value in required.items() if value is None]
    if missing:
        return _missing(*missing)
    verifier = env.raw("QBO_WEBHOOK_VERIFIER_TOKEN")
    return QboSettings(
        client_id=required["QBO_CLIENT_ID"] or "",
        client_secret=Secret(required["QBO_CLIENT_SECRET"] or ""),
        redirect_uri=required["QBO_REDIRECT_URI"] or "",
        environment=env.choice("QBO_ENVIRONMENT", ("sandbox", "production"), "sandbox"),  # type: ignore[arg-type]
        minor_version=env.integer("QBO_MINOR_VERSION", DEFAULT_QBO_MINOR_VERSION, minimum=75),
        webhook_verifier_token=Secret(verifier) if verifier else None,
        writeback_enabled=env.flag("QBO_WRITEBACK_ENABLED", False),
    )


def _azure(env: _Env) -> AzureDocumentIntelligenceSettings | Unavailable:
    endpoint = env.https_url("AZURE_DI_ENDPOINT")
    key = env.raw("AZURE_DI_KEY")
    if endpoint is None or key is None:
        return _missing(
            *[n for n, v in (("AZURE_DI_ENDPOINT", endpoint), ("AZURE_DI_KEY", key)) if v is None]
        )
    return AzureDocumentIntelligenceSettings(
        endpoint=endpoint.rstrip("/"),
        key=Secret(key),
        api_version=env.text("AZURE_DI_API_VERSION", DEFAULT_AZURE_DI_API_VERSION),
        model_id=env.text("AZURE_DI_MODEL_ID", "prebuilt-invoice"),
    )


def _anthropic(env: _Env) -> AnthropicSettings | Unavailable:
    if not env.flag("ANTHROPIC_ENABLED", False):
        return Unavailable(f"disabled: set {PREFIX}ANTHROPIC_ENABLED=true to enable")
    has_credentials = any(
        env.raw(name, prefixed=False) for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
    )
    if not has_credentials:
        return Unavailable("no Anthropic credentials: set ANTHROPIC_API_KEY")
    return AnthropicSettings(
        model=env.text("ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL),
        max_tokens=env.integer("ANTHROPIC_MAX_TOKENS", 4096, minimum=256, maximum=64_000),
        timeout_seconds=env.integer("ANTHROPIC_TIMEOUT_SECONDS", 60, minimum=5, maximum=600),
    )
