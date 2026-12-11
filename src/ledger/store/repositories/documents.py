"""Content-addressed documents, their links to items and transactions, and extraction results.

An invoice extraction is validated against one specific open item (InvoiceId against its
document number, InvoiceTotal against its total), so its verdict belongs to that (document,
item) pair, not to the document. The pair is recorded in the extraction's input key
(``ledger.contracts.store.item_document_extraction_key``); evidence for an item is read only
from extractions whose key names that item, so a document linked to several items never lends
one item's verdict to another.
"""

from __future__ import annotations

import re
from typing import Final

from ledger.canonical import sha256_hex
from ledger.codec import decode
from ledger.contracts.store import (
    DocumentRecord,
    EventType,
    ExtractionRecord,
    ExtractionStatus,
)
from ledger.errors import InputError, NotFound
from ledger.store.repositories._base import Row, StoreContext, jsonb, parse_uuid, utc

_SHA256: Final = re.compile(r"^[0-9a-f]{64}$")


def _document(row: Row) -> DocumentRecord:
    return DocumentRecord(
        document_id=row["document_id"],
        workspace_id=str(row["workspace_id"]),
        filename=row["filename"],
        media_type=row["media_type"],
        size_bytes=int(row["size_bytes"]),
        uploaded_by=row["uploaded_by"],
        uploaded_at=utc(row["uploaded_at"]),
    )


def decode_extraction(result: object) -> ExtractionRecord:
    return decode(ExtractionRecord, result)


class PostgresDocumentRepository:
    def __init__(self, ctx: StoreContext) -> None:
        self._ctx = ctx

    def put(self, *, filename: str, media_type: str, content: bytes) -> DocumentRecord:
        ctx = self._ctx
        ctx.lock_workspace()
        document_id = sha256_hex(content)
        inserted = ctx.row(
            """INSERT INTO ledger.documents (workspace_id, document_id, filename, media_type,
                   size_bytes, content, uploaded_by, uploaded_at)
               VALUES (%(ws)s, %(id)s, %(name)s, %(media)s, %(size)s, %(content)s, %(actor)s,
                   %(now)s)
               ON CONFLICT (workspace_id, document_id) DO NOTHING
               RETURNING workspace_id, document_id, filename, media_type, size_bytes,
                   uploaded_by, uploaded_at""",
            {
                "ws": ctx.ws,
                "id": document_id,
                "name": filename,
                "media": media_type,
                "size": len(content),
                "content": content,
                "actor": ctx.actor.subject,
                "now": ctx.now(),
            },
        )
        if inserted is None:
            existing = self.get(document_id)
            if existing is None:
                raise NotFound(f"document {document_id} not found")
            return existing
        record = _document(inserted)
        ctx.emit(
            EventType.DOCUMENT_UPLOADED,
            {
                "document_id": document_id,
                "filename": filename,
                "media_type": media_type,
                "size_bytes": len(content),
            },
            (document_id,),
        )
        return record

    def get(self, document_id: str) -> DocumentRecord | None:
        row = self._ctx.row(
            """SELECT workspace_id, document_id, filename, media_type, size_bytes, uploaded_by,
                      uploaded_at
                 FROM ledger.documents WHERE workspace_id = %(ws)s AND document_id = %(id)s""",
            {"ws": self._ctx.ws, "id": document_id},
        )
        return None if row is None else _document(row)

    def content(self, document_id: str) -> bytes:
        row = self._ctx.row(
            "SELECT content FROM ledger.documents WHERE workspace_id = %(ws)s "
            "AND document_id = %(id)s",
            {"ws": self._ctx.ws, "id": document_id},
        )
        if row is None:
            raise NotFound(f"document {document_id!r} not found")
        return bytes(row["content"])

    def link_item(self, document_id: str, item_id: str) -> None:
        self._link(document_id, "item", item_id)

    def link_transaction(self, document_id: str, txn_id: str) -> None:
        self._link(document_id, "transaction", txn_id)

    def _link(self, document_id: str, target_kind: str, target_id: str) -> None:
        ctx = self._ctx
        ctx.lock_workspace()
        if self.get(document_id) is None:
            raise NotFound(f"document {document_id!r} not found")
        if target_kind == "item":
            target = ctx.row(
                "SELECT 1 FROM ledger.open_items WHERE workspace_id = %(ws)s AND item_id = %(id)s",
                {"ws": ctx.ws, "id": target_id},
            )
        else:
            target = ctx.row(
                "SELECT 1 FROM ledger.bank_transactions WHERE workspace_id = %(ws)s "
                "AND txn_id = %(id)s",
                {"ws": ctx.ws, "id": target_id},
            )
        if target is None:
            raise NotFound(f"{target_kind} {target_id!r} not found")
        added = ctx.execute(
            """INSERT INTO ledger.document_links (workspace_id, document_id, target_kind, target_id,
                   linked_by, linked_at)
               VALUES (%(ws)s, %(doc)s, %(kind)s, %(target)s, %(actor)s, %(now)s)
               ON CONFLICT DO NOTHING""",
            {
                "ws": ctx.ws,
                "doc": document_id,
                "kind": target_kind,
                "target": target_id,
                "actor": ctx.actor.subject,
                "now": ctx.now(),
            },
        )
        if added:
            ctx.emit(
                EventType.DOCUMENT_LINKED,
                {"document_id": document_id, "target_kind": target_kind, "target_id": target_id},
                (document_id, target_id),
            )

    def record_extraction(self, record: ExtractionRecord, *, txn_id: str | None = None) -> None:
        """Store an extraction result (insert-only). ``txn_id`` attaches remittance text that is
        not a stored document to the bank transaction it explains; document extractions reach
        transactions and items through document links instead."""
        ctx = self._ctx
        ctx.lock_workspace()
        extraction_id = parse_uuid(record.extraction_id, "extraction")
        if not _SHA256.match(record.input_sha256):
            raise InputError("input_sha256 must be 64 lowercase hex characters")
        if record.document_id is not None and self.get(record.document_id) is None:
            raise NotFound(f"document {record.document_id!r} not found")
        if txn_id is not None and (
            ctx.row(
                "SELECT 1 FROM ledger.bank_transactions WHERE workspace_id = %(ws)s "
                "AND txn_id = %(id)s",
                {"ws": ctx.ws, "id": txn_id},
            )
            is None
        ):
            raise NotFound(f"transaction {txn_id!r} not found")
        ctx.execute(
            """INSERT INTO ledger.extractions (extraction_id, workspace_id, document_id, txn_id,
                   input_sha256, extractor, extractor_version, status, result, created_at)
               VALUES (%(id)s, %(ws)s, %(doc)s, %(txn)s, %(input)s, %(extractor)s, %(version)s,
                   %(status)s, %(result)s, %(created)s)""",
            {
                "id": extraction_id,
                "ws": ctx.ws,
                "doc": record.document_id,
                "txn": txn_id,
                "input": record.input_sha256,
                "extractor": record.extractor,
                "version": record.extractor_version,
                "status": record.status.value,
                "result": jsonb(record),
                "created": utc(record.created_at),
            },
        )
        ctx.emit(
            EventType.EXTRACTION_RECORDED,
            {
                "extraction_id": str(extraction_id),
                "document_id": record.document_id,
                "txn_id": txn_id,
                "input_sha256": record.input_sha256,
                "extractor": record.extractor,
                "extractor_version": record.extractor_version,
                "status": record.status.value,
                "values": len(record.values),
                "remittance_lines": len(record.remittance_lines),
                "validation_notes": len(record.validation_notes),
            },
            [str(extraction_id)] + [x for x in (record.document_id, txn_id) if x is not None],
        )

    def cached_extraction(
        self, input_sha256: str, extractor: str, extractor_version: str
    ) -> ExtractionRecord | None:
        row = self._ctx.row(
            """SELECT result FROM ledger.extractions
                WHERE workspace_id = %(ws)s AND input_sha256 = %(input)s
                  AND extractor = %(extractor)s AND extractor_version = %(version)s
                  AND status = %(status)s
                ORDER BY created_at DESC, extraction_id DESC
                LIMIT 1""",
            {
                "ws": self._ctx.ws,
                "input": input_sha256,
                "extractor": extractor,
                "version": extractor_version,
                "status": ExtractionStatus.SUCCEEDED.value,
            },
        )
        return None if row is None else decode_extraction(row["result"])
