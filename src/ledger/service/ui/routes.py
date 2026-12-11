"""Routes of the review interface (``/ui``): server-rendered HTML forms, no JavaScript.

Every handler calls the application layer (``ledger.app.*``) with the verified actor, so roles,
segregation of duties, four-eyes approval, staleness and period locks are enforced exactly as
for the JSON API. A successful change answers 303 to the page that shows its effect
(post/redirect/get); the confirmation shown there is chosen from a fixed list by key, so no
request text is reflected into the page.
"""

from __future__ import annotations

import functools
import json
import logging
import uuid
from collections.abc import Callable, Coroutine, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.responses import HTMLResponse, RedirectResponse, Response

from ledger.app import audit, connections, exports, imports, review, runs, workspaces
from ledger.app.authz import permissions_of
from ledger.app.container import AppContainer
from ledger.app.manual_preview import AdjustmentRow, AllocationRow, preview_manual_match
from ledger.contracts.engine import MatchMode
from ledger.contracts.store import (
    ExceptionResolution,
    ExceptionState,
    ExportKind,
    ProposalFilter,
    ProposalRecord,
    ProposalState,
)
from ledger.domain import Actor, Direction, OpenItem, adjustment_sign
from ledger.errors import InputError, LedgerError, MoneyError, NotFound
from ledger.money import Money
from ledger.service.api.deps import read_upload
from ledger.service.errors import status_for
from ledger.service.ui.format import FILTERS
from ledger.service.ui.security import apply_security_headers, current_actor, require_same_origin

log = logging.getLogger("ledger.service.ui")

PREFIX: Final = "/ui"
HERE: Final = Path(__file__).parent
STATIC_CSS: Final = HERE / "static" / "ledger.css"
PAGE_SIZE: Final = 50
BUILDER_ROWS: Final = 6
ADJUSTMENT_ROWS: Final = 3

# Confirmation texts, chosen by key from the redirect's ``done`` parameter.
NOTICES: Final = {
    "workspace_created": "Workspace created.",
    "run_requested": "Run requested. It appears as succeeded once a worker has processed it.",
    "approved": "Approved. The allocations are applied and the open balances reduced.",
    "partially_approved": "First approval recorded. A second approver must approve it.",
    "rejected": "Rejected.",
    "posted": "Marked as posted in the accounting system.",
    "resolved": "Exception resolved.",
    "manual_created": "Manual match created. It is open for approval like any proposal.",
    "export_created": "Export created. Download the package and import it, then mark it posted.",
}

ENV: Final = Environment(
    loader=FileSystemLoader(HERE / "templates"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
ENV.filters.update(FILTERS)


# ============================================================================================
# Rendering and errors
# ============================================================================================


def _actor_of(request: Request) -> Actor | None:
    actor = getattr(request.state, "actor", None)
    return actor if isinstance(actor, Actor) else None


def render(request: Request, template: str, *, status: int = 200, **context: Any) -> HTMLResponse:
    actor = _actor_of(request)
    done = request.query_params.get("done")
    html = ENV.get_template(template).render(
        actor=actor,
        can={p.value for p in permissions_of(actor)} if actor else set(),
        notice=NOTICES.get(done) if done else None,
        prefix=PREFIX,
        **context,
    )
    return HTMLResponse(html, status_code=status)


def _error_page(request: Request, status: int, code: str, message: str, details: Any) -> Response:
    hint = {
        401: "Sign in through your organisation's sign-in page, then reload.",
        403: "Your roles do not allow this, or the form was not sent from this site.",
        404: "The record does not exist in this workspace.",
        409: "The record changed since the page was loaded. Reload it to see its current state.",
        422: "Correct the form and submit it again.",
        503: "A required capability is not configured for this deployment.",
    }.get(status, "The request could not be completed.")
    return render(
        request,
        "error.html",
        status=status,
        code=code,
        message=message,
        hint=hint,
        details=details,
        request_id=getattr(request.state, "request_id", None),
        ws=request.path_params.get("ws"),
    )


class UiRoute(APIRoute):
    """Renders ledger errors as HTML pages and adds the security headers to every response."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                response = await original(request)
            except LedgerError as exc:
                details = {k: v for k, v in exc.details.items() if v is not None}
                response = _error_page(request, status_for(exc), exc.code, exc.message, details)
            except RequestValidationError as exc:
                fields = sorted(
                    {".".join(str(p) for p in e.get("loc", ())[1:]) for e in exc.errors()}
                )
                response = _error_page(
                    request,
                    422,
                    "request_invalid",
                    "the form is incomplete or has values of the wrong type",
                    {"fields": fields},
                )
            except Exception:
                log.exception("review interface request failed")
                response = _error_page(
                    request,
                    500,
                    "internal_error",
                    "an unexpected error occurred; it has been logged",
                    {},
                )
            apply_security_headers(response, cacheable=request.url.path.endswith(".css"))
            return response

        return handler


def _container(request: Request) -> AppContainer:
    container: AppContainer = request.app.state.container
    return container


ActorDep = Annotated[Actor, Depends(current_actor)]
SameOrigin = Depends(require_same_origin)


def _ws(ws: uuid.UUID) -> str:
    return str(ws)


def _optional[T](read: Callable[[], T]) -> T | None:
    """A read that may legitimately find nothing (a record removed at the source since)."""
    try:
        return read()
    except NotFound:
        return None


def _see(url: str, done: str | None = None) -> RedirectResponse:
    target = f"{url}?done={done}" if done else url
    return RedirectResponse(target, status_code=303)


def _date(text: str | None, name: str) -> date | None:
    if text is None or not text.strip():
        return None
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise InputError(f"{name} must be a date (YYYY-MM-DD)") from None


def _money(text: str, currency: str, name: str) -> Money:
    raw = text.strip().replace(",", "")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise InputError(f"{name}: {text!r} is not an amount") from None
    try:
        return Money.from_decimal(value, currency)
    except MoneyError as exc:
        raise InputError(f"{name}: {exc.message}") from exc


def _approvals_needed(record: ProposalRecord) -> int:
    return 2 if record.requires_two_approvals else 1


def _identity(record: ProposalRecord) -> dict[str, Any]:
    """The balance identity of a proposal, for the strip on the detail page."""
    p = record.proposal
    currency = p.txn_amount.currency
    direction = Direction.of_amount(p.txn_amount)
    allocated = sum(a.amount.minor for a in p.allocations)
    adjusted = sum(adjustment_sign(a.kind, direction) * a.amount.minor for a in p.adjustments)
    return {
        "allocated": Money(allocated, currency),
        "amount": abs(p.txn_amount),
        "adjusted": Money(adjusted, currency),
        "balanced": allocated == abs(p.txn_amount.minor) + adjusted,
        "direction": direction,
        "adjustments": [(a, adjustment_sign(a.kind, direction)) for a in p.adjustments],
    }


# ============================================================================================
# Router
# ============================================================================================


def build_ui_router(container: AppContainer | None = None) -> APIRouter:
    """The review interface. ``container`` is accepted for symmetry with ``create_app``; the
    routes read the container from ``app.state`` so one router serves the app it is mounted on.
    """
    del container
    router = APIRouter(prefix=PREFIX, route_class=UiRoute, include_in_schema=False)

    # ---------------------------------------------------------------- static and workspaces

    @router.get("/static/ledger.css")
    def stylesheet() -> Response:
        return Response(
            STATIC_CSS.read_bytes(),
            media_type="text/css; charset=utf-8",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @router.get("/", response_class=HTMLResponse)
    def home(request: Request, actor: ActorDep) -> Response:
        c = _container(request)
        return render(
            request, "workspaces.html", workspaces=workspaces.list_workspaces(c, actor), ws=None
        )

    @router.post("/workspaces", dependencies=[SameOrigin])
    def create_workspace(
        request: Request, actor: ActorDep, name: Annotated[str, Form()]
    ) -> Response:
        record = workspaces.create_workspace(_container(request), actor, name=name)
        return _see(f"{PREFIX}/w/{record.workspace_id}/runs", "workspace_created")

    @router.get("/w/{ws}")
    def workspace_home(ws: uuid.UUID, actor: ActorDep) -> Response:
        return _see(f"{PREFIX}/w/{ws}/proposals")

    # ---------------------------------------------------------------- runs

    @router.get("/w/{ws}/runs", response_class=HTMLResponse)
    def runs_page(
        *,
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> Response:
        c = _container(request)
        return render(
            request,
            "runs.html",
            ws=_ws(ws),
            nav="runs",
            runs=runs.list_runs(c, actor, _ws(ws), limit=PAGE_SIZE, offset=offset),
            accounts=imports.list_bank_accounts(c, actor, _ws(ws)),
            modes=[m.value for m in MatchMode],
            offset=offset,
            page_size=PAGE_SIZE,
            today=c.clock.now().date().isoformat(),
        )

    @router.post("/w/{ws}/runs", dependencies=[SameOrigin])
    def request_run(
        *,
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        as_of: Annotated[str, Form()],
        mode: Annotated[str, Form()] = MatchMode.FULL.value,
        account_id: Annotated[list[str] | None, Form()] = None,
        booked_from: Annotated[str | None, Form()] = None,
        booked_to: Annotated[str | None, Form()] = None,
    ) -> Response:
        try:
            match_mode = MatchMode(mode)
        except ValueError:
            raise InputError(f"unknown mode {mode!r}") from None
        run = runs.request_run(
            _container(request),
            actor,
            _ws(ws),
            account_ids=tuple(account_id or ()),
            as_of=_date(as_of, "as of"),
            booked_from=_date(booked_from, "booked from"),
            booked_to=_date(booked_to, "booked to"),
            mode=match_mode,
        )
        return _see(f"{PREFIX}/w/{ws}/runs/{run.run_id}", "run_requested")

    def _run_page(
        request: Request, ws: uuid.UUID, actor: Actor, run_id: str, rederived: Any = None
    ) -> Response:
        view = runs.run_result(_container(request), actor, _ws(ws), run_id, limit=200)
        stats = dict(view.run.stats or {})
        return render(
            request,
            "run.html",
            ws=_ws(ws),
            nav="runs",
            view=view,
            stats=stats,
            stats_json=json.dumps(stats, sort_keys=True, indent=2),
            rederived=rederived,
        )

    @router.get("/w/{ws}/runs/{run_id}", response_class=HTMLResponse)
    def run_page(request: Request, ws: uuid.UUID, run_id: str, actor: ActorDep) -> Response:
        return _run_page(request, ws, actor, run_id)

    @router.post("/w/{ws}/runs/{run_id}/rederive", dependencies=[SameOrigin])
    def rederive(request: Request, ws: uuid.UUID, run_id: str, actor: ActorDep) -> Response:
        outcome = runs.rederive(_container(request), actor, _ws(ws), run_id)
        return _run_page(request, ws, actor, run_id, rederived=outcome)

    # ---------------------------------------------------------------- proposals

    @router.get("/w/{ws}/proposals", response_class=HTMLResponse)
    def proposals_page(
        *,
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        state: Annotated[list[str] | None, Query()] = None,
        run_id: str | None = None,
        account_id: str | None = None,
        min_score_bits: str | None = None,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> Response:
        c = _container(request)
        try:
            states = tuple(ProposalState(s) for s in state) if state else None
        except ValueError:
            raise InputError("unknown proposal state in the filter") from None
        min_score: int | None = None
        if min_score_bits and min_score_bits.strip():
            try:
                min_score = int(Decimal(min_score_bits.strip()) * 1000)
            except InvalidOperation:
                raise InputError("minimum score must be a number of bits") from None
        flt = ProposalFilter(
            run_id=run_id or None,
            states=states or ProposalFilter().states,
            account_id=account_id or None,
            min_score_millibits=min_score,
            limit=PAGE_SIZE,
            offset=offset,
        )
        return render(
            request,
            "proposals.html",
            ws=_ws(ws),
            nav="proposals",
            proposals=review.list_proposals(c, actor, _ws(ws), flt),
            accounts=imports.list_bank_accounts(c, actor, _ws(ws)),
            all_states=[s.value for s in ProposalState],
            chosen_states=[s.value for s in flt.states],
            run_id=run_id or "",
            account_id=account_id or "",
            min_score_bits=min_score_bits or "",
            offset=offset,
            page_size=PAGE_SIZE,
            needed=_approvals_needed,
        )

    @router.get("/w/{ws}/proposals/{proposal_uuid}", response_class=HTMLResponse)
    def proposal_page(
        request: Request, ws: uuid.UUID, proposal_uuid: uuid.UUID, actor: ActorDep
    ) -> Response:
        c = _container(request)
        record = review.get_proposal(c, actor, _ws(ws), str(proposal_uuid))
        approvals = [d for d in record.decisions if d.kind.value == "approve"]
        txn = _optional(
            functools.partial(imports.get_transaction, c, actor, _ws(ws), record.proposal.txn_id)
        )
        items: dict[str, OpenItem] = {}
        for allocation in record.proposal.allocations:
            found = _optional(
                functools.partial(imports.get_item, c, actor, _ws(ws), allocation.item_id)
            )
            if found is not None:
                items[allocation.item_id] = found
        return render(
            request,
            "proposal.html",
            ws=_ws(ws),
            nav="proposals",
            record=record,
            p=record.proposal,
            txn=txn,
            current_items=items,
            identity=_identity(record),
            approvals=approvals,
            needed=_approvals_needed(record),
            decidable=record.state in (ProposalState.OPEN, ProposalState.PARTIALLY_APPROVED),
            postable=record.state in (ProposalState.APPROVED, ProposalState.EXPORTED),
            already_approved=any(d.actor_subject == actor.subject for d in approvals),
        )

    @router.post("/w/{ws}/proposals/{proposal_uuid}/approve", dependencies=[SameOrigin])
    def approve(
        *,
        request: Request,
        ws: uuid.UUID,
        proposal_uuid: uuid.UUID,
        actor: ActorDep,
        reason: Annotated[str | None, Form()] = None,
    ) -> Response:
        outcome = review.approve(
            _container(request), actor, _ws(ws), str(proposal_uuid), reason=reason
        )
        done = "approved" if outcome.final else "partially_approved"
        return _see(f"{PREFIX}/w/{ws}/proposals/{proposal_uuid}", done)

    @router.post("/w/{ws}/proposals/{proposal_uuid}/reject", dependencies=[SameOrigin])
    def reject(
        *,
        request: Request,
        ws: uuid.UUID,
        proposal_uuid: uuid.UUID,
        actor: ActorDep,
        reason: Annotated[str, Form()],
    ) -> Response:
        review.reject(_container(request), actor, _ws(ws), str(proposal_uuid), reason=reason)
        return _see(f"{PREFIX}/w/{ws}/proposals/{proposal_uuid}", "rejected")

    @router.post("/w/{ws}/proposals/{proposal_uuid}/mark-posted", dependencies=[SameOrigin])
    def mark_posted(
        *,
        request: Request,
        ws: uuid.UUID,
        proposal_uuid: uuid.UUID,
        actor: ActorDep,
        note: Annotated[str | None, Form()] = None,
    ) -> Response:
        exports.mark_posted(_container(request), actor, _ws(ws), str(proposal_uuid), note=note)
        return _see(f"{PREFIX}/w/{ws}/proposals/{proposal_uuid}", "posted")

    # ---------------------------------------------------------------- exceptions

    @router.get("/w/{ws}/exceptions", response_class=HTMLResponse)
    def exceptions_page(
        *,
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        state: str = ExceptionState.OPEN.value,
        run_id: str | None = None,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> Response:
        try:
            chosen = None if state == "all" else ExceptionState(state)
        except ValueError:
            raise InputError(f"unknown exception state {state!r}") from None
        records = review.list_exceptions(
            _container(request),
            actor,
            _ws(ws),
            run_id=run_id or None,
            state=chosen,
            limit=PAGE_SIZE,
            offset=offset,
        )
        return render(
            request,
            "exceptions.html",
            ws=_ws(ws),
            nav="exceptions",
            exceptions=records,
            states=[s.value for s in ExceptionState],
            state=state,
            run_id=run_id or "",
            offset=offset,
            page_size=PAGE_SIZE,
        )

    @router.get("/w/{ws}/exceptions/{exception_uuid}", response_class=HTMLResponse)
    def exception_page(
        request: Request, ws: uuid.UUID, exception_uuid: uuid.UUID, actor: ActorDep
    ) -> Response:
        record = review.get_exception(_container(request), actor, _ws(ws), str(exception_uuid))
        return render(
            request,
            "exception.html",
            ws=_ws(ws),
            nav="exceptions",
            record=record,
            case=record.case,
            resolutions=[r.value for r in ExceptionResolution if r.value != "matched_manually"],
        )

    @router.post("/w/{ws}/exceptions/{exception_uuid}/resolve", dependencies=[SameOrigin])
    def resolve(
        *,
        request: Request,
        ws: uuid.UUID,
        exception_uuid: uuid.UUID,
        actor: ActorDep,
        resolution: Annotated[str, Form()],
        note: Annotated[str | None, Form()] = None,
    ) -> Response:
        try:
            chosen = ExceptionResolution(resolution)
        except ValueError:
            raise InputError(f"unknown resolution {resolution!r}") from None
        review.resolve_exception(
            _container(request), actor, _ws(ws), str(exception_uuid), resolution=chosen, note=note
        )
        return _see(f"{PREFIX}/w/{ws}/exceptions/{exception_uuid}", "resolved")

    # ---------------------------------------------------------------- manual match

    def _rows(values: Sequence[str] | None, size: int) -> list[str]:
        rows = list(values or ())
        return rows + [""] * max(size - len(rows), 0)

    @router.get("/w/{ws}/manual-match", response_class=HTMLResponse)
    def manual_match_page(
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        txn_id: str = "",
        exception_uuid: str = "",
    ) -> Response:
        c = _container(request)
        candidates: list[str] = []
        if exception_uuid:
            record = review.get_exception(c, actor, _ws(ws), exception_uuid)
            if not txn_id and record.case.txn_ids:
                txn_id = record.case.txn_ids[0]
            candidates = list(record.case.item_ids)
            for alt in record.case.alternatives:
                candidates.extend(a.item_id for a in alt.allocations)
            candidates = list(dict.fromkeys(candidates))
        return render(
            request,
            "manual_match.html",
            ws=_ws(ws),
            nav="manual",
            txn_id=txn_id,
            exception_uuid=exception_uuid,
            item_ids=_rows(candidates, BUILDER_ROWS),
            amounts=_rows([], max(len(candidates), BUILDER_ROWS)),
            adj_rules=_rows([], ADJUSTMENT_ROWS),
            adj_amounts=_rows([], ADJUSTMENT_ROWS),
            adj_items=_rows([], ADJUSTMENT_ROWS),
            note="",
            preview=None,
        )

    def _builder_rows(
        item_id: list[str] | None,
        amount: list[str] | None,
        adj_rule: list[str] | None,
        adj_amount: list[str] | None,
        adj_item: list[str] | None,
    ) -> tuple[list[AllocationRow], list[AdjustmentRow]]:
        items, amounts = list(item_id or ()), list(amount or ())
        if len(items) != len(amounts):
            raise InputError("each allocation row needs an item and an amount field")
        rules, adj_amounts, adj_items = (
            list(adj_rule or ()),
            list(adj_amount or ()),
            list(adj_item or ()),
        )
        if not len(rules) == len(adj_amounts) == len(adj_items):
            raise InputError("each adjustment row needs a rule, an amount and an item field")
        allocations = [
            AllocationRow(i.strip(), a) for i, a in zip(items, amounts, strict=True) if i.strip()
        ]
        adjustments = [
            AdjustmentRow(r.strip(), a, it)
            for r, a, it in zip(rules, adj_amounts, adj_items, strict=True)
            if r.strip()
        ]
        return allocations, adjustments

    @router.post("/w/{ws}/manual-match/check", dependencies=[SameOrigin])
    def manual_match_check(
        *,
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        txn_id: Annotated[str, Form()],
        exception_uuid: Annotated[str, Form()] = "",
        note: Annotated[str, Form()] = "",
        item_id: Annotated[list[str] | None, Form()] = None,
        amount: Annotated[list[str] | None, Form()] = None,
        adj_rule: Annotated[list[str] | None, Form()] = None,
        adj_amount: Annotated[list[str] | None, Form()] = None,
        adj_item: Annotated[list[str] | None, Form()] = None,
    ) -> Response:
        allocations, adjustments = _builder_rows(item_id, amount, adj_rule, adj_amount, adj_item)
        preview = preview_manual_match(
            _container(request),
            actor,
            _ws(ws),
            txn_id=txn_id.strip(),
            allocations=allocations,
            adjustments=adjustments,
        )
        return render(
            request,
            "manual_match.html",
            status=200 if preview.balanced else 422,
            ws=_ws(ws),
            nav="manual",
            txn_id=txn_id.strip(),
            exception_uuid=exception_uuid,
            item_ids=_rows([a.item_id for a in allocations], BUILDER_ROWS),
            amounts=_rows([a.amount_text for a in allocations], BUILDER_ROWS),
            adj_rules=_rows([a.rule_id for a in adjustments], ADJUSTMENT_ROWS),
            adj_amounts=_rows([a.amount_text for a in adjustments], ADJUSTMENT_ROWS),
            adj_items=_rows([a.item_id for a in adjustments], ADJUSTMENT_ROWS),
            note=note,
            preview=preview,
        )

    @router.post("/w/{ws}/manual-match", dependencies=[SameOrigin])
    def manual_match_create(
        *,
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        txn_id: Annotated[str, Form()],
        exception_uuid: Annotated[str, Form()] = "",
        note: Annotated[str, Form()] = "",
        item_id: Annotated[list[str] | None, Form()] = None,
        amount: Annotated[list[str] | None, Form()] = None,
        adj_rule: Annotated[list[str] | None, Form()] = None,
        adj_amount: Annotated[list[str] | None, Form()] = None,
        adj_item: Annotated[list[str] | None, Form()] = None,
    ) -> Response:
        c = _container(request)
        allocations, adjustments = _builder_rows(item_id, amount, adj_rule, adj_amount, adj_item)
        preview = preview_manual_match(
            c,
            actor,
            _ws(ws),
            txn_id=txn_id.strip(),
            allocations=allocations,
            adjustments=adjustments,
        )
        if not preview.balanced:
            raise InputError(
                "the match does not balance; check it again and correct the rows",
                details={"problems": list(preview.problems)},
            )
        currency = preview.txn.amount.currency
        record = review.create_manual_match(
            c,
            actor,
            _ws(ws),
            txn_id=txn_id.strip(),
            allocations=[
                review.ManualAllocation(a.item_id, _money(a.amount_text, currency, a.item_id))
                for a in allocations
            ],
            adjustments=[
                review.ManualAdjustment(
                    a.rule_id,
                    _money(a.amount_text, currency, a.rule_id),
                    a.item_id.strip() or None,
                )
                for a in adjustments
            ],
            note=note or None,
            exception_uuid=exception_uuid.strip() or None,
        )
        return _see(f"{PREFIX}/w/{ws}/proposals/{record.proposal_uuid}", "manual_created")

    # ---------------------------------------------------------------- imports

    @router.get("/w/{ws}/imports", response_class=HTMLResponse)
    def imports_page(request: Request, ws: uuid.UUID, actor: ActorDep) -> Response:
        return render(
            request,
            "imports.html",
            ws=_ws(ws),
            nav="imports",
            accounts=imports.list_bank_accounts(_container(request), actor, _ws(ws)),
            result=None,
            kind=None,
        )

    @router.post("/w/{ws}/imports/statement", dependencies=[SameOrigin])
    def import_statement(
        *,
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        file: Annotated[UploadFile, File()],
        profile: Annotated[str | None, Form()] = None,
        account_reference: Annotated[str | None, Form()] = None,
    ) -> Response:
        c = _container(request)
        result = imports.import_statement(
            c,
            actor,
            _ws(ws),
            filename=file.filename or "statement",
            content=read_upload(request, file),
            profile_name=(profile or "").strip() or None,
            account_reference=account_reference,
        )
        return render(
            request,
            "imports.html",
            ws=_ws(ws),
            nav="imports",
            accounts=imports.list_bank_accounts(c, actor, _ws(ws)),
            result=result,
            kind="statement",
        )

    @router.post("/w/{ws}/imports/items", dependencies=[SameOrigin])
    def import_items(
        *,
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        file: Annotated[UploadFile, File()],
        profile: Annotated[str, Form()],
    ) -> Response:
        c = _container(request)
        result = imports.import_items(
            c,
            actor,
            _ws(ws),
            filename=file.filename or "items.csv",
            content=read_upload(request, file),
            profile_name=profile.strip(),
        )
        return render(
            request,
            "imports.html",
            ws=_ws(ws),
            nav="imports",
            accounts=imports.list_bank_accounts(c, actor, _ws(ws)),
            result=result,
            kind="items",
        )

    # ---------------------------------------------------------------- exports

    @router.get("/w/{ws}/exports", response_class=HTMLResponse)
    def exports_page(request: Request, ws: uuid.UUID, actor: ActorDep) -> Response:
        c = _container(request)
        created = [
            {
                "export_id": e.export_id,
                "kind": e.kind.value,
                "count": len(e.items),
                "by": e.created_by,
                "at": e.created_at,
            }
            for e in exports.list_exports(c, actor, _ws(ws), limit=200)
        ]
        approved = review.list_proposals(
            c,
            actor,
            _ws(ws),
            ProposalFilter(states=(ProposalState.APPROVED,), limit=200),
        )
        return render(
            request,
            "exports.html",
            ws=_ws(ws),
            nav="exports",
            created=created,
            approved=approved,
            kinds=[k.value for k in ExportKind],
        )

    @router.post("/w/{ws}/exports", dependencies=[SameOrigin])
    def create_export(
        *,
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        kind: Annotated[str, Form()] = ExportKind.FILE.value,
        proposal_uuid: Annotated[list[str] | None, Form()] = None,
    ) -> Response:
        if not proposal_uuid:
            raise InputError("select at least one approved proposal to export")
        try:
            export_kind = ExportKind(kind)
        except ValueError:
            raise InputError(f"unknown export kind {kind!r}") from None
        record = exports.create_export(
            _container(request), actor, _ws(ws), kind=export_kind, proposal_uuids=proposal_uuid
        )
        return _see(f"{PREFIX}/w/{ws}/exports/{record.export_id}", "export_created")

    @router.get("/w/{ws}/exports/{export_id}", response_class=HTMLResponse)
    def export_page(
        request: Request, ws: uuid.UUID, export_id: uuid.UUID, actor: ActorDep
    ) -> Response:
        c = _container(request)
        record = exports.get_export(c, actor, _ws(ws), str(export_id))
        proposals = {
            item.proposal_uuid: review.get_proposal(c, actor, _ws(ws), item.proposal_uuid)
            for item in record.items
        }
        return render(
            request,
            "export.html",
            ws=_ws(ws),
            nav="exports",
            record=record,
            proposals=proposals,
        )

    @router.get("/w/{ws}/exports/{export_id}/package.{fmt}")
    def export_download(
        *, request: Request, ws: uuid.UUID, export_id: uuid.UUID, fmt: str, actor: ActorDep
    ) -> Response:
        if fmt not in ("csv", "json"):
            raise InputError("the package is available as csv or json")
        package = exports.export_package(_container(request), actor, _ws(ws), str(export_id))
        body = package.csv if fmt == "csv" else package.json
        media = "text/csv; charset=utf-8" if fmt == "csv" else "application/json"
        return Response(
            body,
            media_type=media,
            headers={"Content-Disposition": f'attachment; filename="export-{export_id}.{fmt}"'},
        )

    # ---------------------------------------------------------------- connections and audit

    @router.get("/w/{ws}/connections", response_class=HTMLResponse)
    def connections_page(request: Request, ws: uuid.UUID, actor: ActorDep) -> Response:
        c = _container(request)
        return render(
            request,
            "connections.html",
            ws=_ws(ws),
            nav="connections",
            connections=connections.list_connections(c, actor, _ws(ws)),
            capabilities=sorted(audit.capabilities(c, actor), key=lambda cap: cap.name),
        )

    @router.get("/w/{ws}/connections/{connection_id}/rejections", response_class=HTMLResponse)
    def rejections_page(
        request: Request, ws: uuid.UUID, connection_id: uuid.UUID, actor: ActorDep
    ) -> Response:
        c = _container(request)
        listed = {
            conn.connection_id: conn for conn in connections.list_connections(c, actor, _ws(ws))
        }
        connection = listed.get(str(connection_id))
        if connection is None:
            raise NotFound(f"connection {connection_id} not found")
        return render(
            request,
            "rejections.html",
            ws=_ws(ws),
            nav="connections",
            connection=connection,
            rejections=connections.list_rejections(c, actor, _ws(ws), str(connection_id)),
        )

    @router.get("/w/{ws}/audit", response_class=HTMLResponse)
    def audit_page(
        *,
        request: Request,
        ws: uuid.UUID,
        actor: ActorDep,
        verify: bool = False,
        after: Annotated[int, Query(ge=0)] = 0,
    ) -> Response:
        c = _container(request)
        events = audit.list_events(c, actor, _ws(ws), after_seq=after, limit=PAGE_SIZE)
        return render(
            request,
            "audit.html",
            ws=_ws(ws),
            nav="audit",
            events=events,
            after=after,
            page_size=PAGE_SIZE,
            verification=audit.verify_chain(c, actor, _ws(ws)) if verify else None,
        )

    return router
