"""Envelope-free AES-256-GCM encryption of provider credentials at rest.

Design:

* Keys come only from ``LEDGER_TOKEN_KEYS`` (``key_id:base64-32-bytes,...``). The **first** key
  encrypts; any listed key decrypts, selected by the ``key_id`` stored next to the ciphertext.
  Rotation is therefore: prepend a new key, re-save credentials (each ``replace`` re-encrypts
  with the first key), and drop the old key once no row names it.
* Every ciphertext is bound to its row by the associated data
  ``"{workspace_id}|{connection_id}|{kind}"``: a ciphertext copied to another connection,
  workspace or credential kind fails authentication instead of decrypting to a valid token.
* A fresh random 96-bit nonce per encryption (``os.urandom``). With random nonces the GCM bound
  is about 2**32 encryptions per key; credential rotation volumes are many orders of magnitude
  below that.

Plaintext never leaves this module except as the return value of ``decrypt``; nothing here logs.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ledger.config.settings import TokenKey
from ledger.errors import ConfigurationError

TOKEN_KEYS_SETTING: Final = "LEDGER_TOKEN_KEYS"  # noqa: S105 - variable name, not a secret
NONCE_BYTES: Final = 12
KEY_BYTES: Final = 32


@dataclass(frozen=True, slots=True)
class EncryptedValue:
    key_id: str
    nonce: bytes
    ciphertext: bytes = field(repr=False)


def credential_aad(workspace_id: str, connection_id: str, kind: str) -> bytes:
    """Associated data binding a ciphertext to exactly one credential row."""
    return f"{workspace_id}|{connection_id}|{kind}".encode()


class CredentialCipher:
    """AES-256-GCM with a key ring. Constructing it with no keys is allowed (reads of rows that
    do not exist and every non-credential feature keep working); encrypting or decrypting then
    fails with a ``ConfigurationError`` naming ``LEDGER_TOKEN_KEYS``."""

    def __init__(self, keys: Sequence[TokenKey]) -> None:
        ring: dict[str, AESGCM] = {}
        order: list[str] = []
        for key in keys:
            if key.key_id in ring:
                raise ConfigurationError(TOKEN_KEYS_SETTING, f"duplicate key id {key.key_id!r}")
            try:
                material = key.material()
            except ValueError:
                raise ConfigurationError(
                    TOKEN_KEYS_SETTING, f"key {key.key_id!r} is not valid base64"
                ) from None
            if len(material) != KEY_BYTES:
                raise ConfigurationError(
                    TOKEN_KEYS_SETTING, f"key {key.key_id!r} must be {KEY_BYTES} bytes"
                )
            ring[key.key_id] = AESGCM(material)
            order.append(key.key_id)
        self._ring = ring
        self._order = tuple(order)

    def __repr__(self) -> str:
        return f"CredentialCipher(key_ids={self._order!r})"

    @property
    def key_ids(self) -> tuple[str, ...]:
        return self._order

    @property
    def primary_key_id(self) -> str:
        if not self._order:
            raise ConfigurationError(
                TOKEN_KEYS_SETTING,
                "required to store provider credentials (format 'key_id:base64-32-bytes,...')",
            )
        return self._order[0]

    def encrypt(self, plaintext: str, *, aad: bytes) -> EncryptedValue:
        key_id = self.primary_key_id
        nonce = os.urandom(NONCE_BYTES)
        ciphertext = self._ring[key_id].encrypt(nonce, plaintext.encode("utf-8"), aad)
        return EncryptedValue(key_id=key_id, nonce=nonce, ciphertext=ciphertext)

    def decrypt(self, value: EncryptedValue, *, aad: bytes) -> str:
        aead = self._ring.get(value.key_id)
        if aead is None:
            raise ConfigurationError(
                TOKEN_KEYS_SETTING,
                f"stored credential was encrypted with key id {value.key_id!r}, which is not "
                f"configured (configured: {', '.join(self._order) or 'none'}); keep retired keys "
                "listed until every credential has been re-encrypted",
            )
        if len(value.nonce) != NONCE_BYTES:
            raise ConfigurationError(
                TOKEN_KEYS_SETTING, f"stored credential nonce has {len(value.nonce)} bytes"
            )
        try:
            plaintext = aead.decrypt(value.nonce, value.ciphertext, aad)
        except InvalidTag:
            # Either the key material behind this key id changed, or the row (or its binding to
            # workspace/connection/kind) was altered. Both need an operator, not a retry.
            raise ConfigurationError(
                TOKEN_KEYS_SETTING,
                f"stored credential failed authentication under key id {value.key_id!r}: the key "
                "material differs from the one used to encrypt, or the stored row was altered",
            ) from None
        return plaintext.decode("utf-8")
