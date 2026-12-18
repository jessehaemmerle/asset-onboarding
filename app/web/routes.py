"""Tablet flow (SPEC §4): person -> operation -> assets -> summary -> signature -> done."""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.auth.session import ItUser
from app.context import DEV_PIN, AppContext, get_ctx
from app.db.models import AssetCache, Person, Protocol
from app.db.session import session_scope
from app.integrations.assetit import AssetITError
from app.logging_setup import log_event
from app.services.audit import write_audit
from app.services.pdf import render_and_store_pdf
from app.services.people import resolve_missing_persons, search_people
from app.services.protocols import (
    Candidate,
    ProtocolError,
    ProtocolType,
    Status,
    accessories_of,
    asset_ref,
    create_draft,
    load_assigned,
    lock_for_signature,
    locked_protocol,
    proposal_for,
    sign_protocol,
    unlock,
)
from app.services.signature import SignatureError, validate_signature
from app.web.deps import require_unlocked, require_user
from app.web.forms import ReviewState, parse_review_form

log = logging.getLogger(__name__)
router = APIRouter()

User = Annotated[ItUser, Depends(require_unlocked)]
LockedUser = Annotated[ItUser, Depends(require_user)]

_background: set[asyncio.Task[None]] = set()


def _ptype(value: str) -> ProtocolType:
    try:
        return ProtocolType(value.upper())
    except ValueError as exc:
        raise HTTPException(404, "Diesen Vorgang gibt es nicht.") from exc


def _person(session: Session, account_id: str) -> Person:
    person = session.get(Person, account_id)
    if person is None or not person.display_name.strip():
        raise HTTPException(404, "Für diese Person ist noch kein Name hinterlegt.")
    return person


def _own_draft(session: Session, protocol_id: int, user: ItUser) -> Protocol:
    """Drafts belong to the IT user who started them; ownership is part of the lookup."""
    protocol = session.scalar(
        select(Protocol).where(
            Protocol.id == protocol_id,
            Protocol.status == Status.DRAFT,
            Protocol.it_user_upn == user.upn,
        )
    )
    if protocol is None:
        raise HTTPException(404, "Diesen Entwurf gibt es nicht (mehr).")
    return protocol


def _sync_view(ctx: AppContext) -> dict[str, object]:
    if ctx.sync is None:
        return {"configured": False, "running": False, "age": None, "error": None, "count": 0}
    status = ctx.sync.status()
    return {
        "configured": True,
        "running": status.running,
        "age": status.age_minutes(ctx.clock.now()),
        "error": status.last_error,
        "count": status.asset_count,
    }


# -- screen 2: choose the employee ------------------------------------------------------------


@router.get("/", include_in_schema=False)
def people_page(request: Request, user: User) -> Response:
    ctx = get_ctx(request)
    sync = _sync_view(ctx)  # opens its own transaction, so before ours
    with session_scope(ctx.sessions) as session:
        return ctx.render(
            request, "people.html", step=1, hits=search_people(session, ""), query="", sync=sync
        )


@router.post("/people/search", include_in_schema=False)
def people_search(request: Request, user: User, q: Annotated[str, Form()] = "") -> Response:
    # POST on purpose: a name in the query string would end up in access logs.
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        return ctx.render(request, "_people_results.html", hits=search_people(session, q), query=q)


# -- screen 3: choose the operation -----------------------------------------------------------


@router.get("/people/{account_id}", include_in_schema=False)
def operation_page(request: Request, user: User, account_id: str) -> Response:
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        person = _person(session, account_id)
        history = session.scalars(
            select(Protocol)
            .where(Protocol.employee_account_id == account_id, Protocol.status != Status.DRAFT)
            .order_by(Protocol.signed_at.desc())
            .limit(20)
        ).all()
        return ctx.render(
            request,
            "operation.html",
            step=2,
            person=person,
            assigned_count=len(load_assigned(session, account_id)),
            history=history,
        )


# -- screen 4: review the assets --------------------------------------------------------------


def _render_review(
    request: Request,
    session: Session,
    person: Person,
    ptype: ProtocolType,
    sync: dict[str, object],
    state: ReviewState | None = None,
    error: str = "",
) -> Response:
    ctx = get_ctx(request)
    proposal = proposal_for(session, ptype, person.account_id)
    state = state or ReviewState.from_proposal(proposal)
    listed = {c.asset.asset_id for c in proposal.take_back}
    extra_rows = session.scalars(
        select(AssetCache).where(AssetCache.asset_id.in_(state.in_checked - listed))
    ).all()
    extra = [Candidate(asset_ref(row), True, False, False) for row in extra_rows]
    return ctx.render(
        request,
        "review.html",
        status_code=422 if error else 200,
        step=3,
        person=person,
        ptype=ptype.value,
        proposal=proposal,
        extra=extra,
        state=state,
        accessories=ctx.config.accessories,
        sync=sync,
        error=error,
    )


@router.get("/people/{account_id}/{ptype}", include_in_schema=False)
def review_page(
    request: Request, user: User, account_id: str, ptype: str, draft: int | None = None
) -> Response:
    ctx = get_ctx(request)
    kind = _ptype(ptype)
    sync = _sync_view(ctx)
    with session_scope(ctx.sessions) as session:
        person = _person(session, account_id)
        state: ReviewState | None = None
        if draft is not None:
            protocol = _own_draft(session, draft, user)
            if protocol.employee_account_id == account_id and protocol.type == kind:
                state = ReviewState.from_draft(protocol)
        return _render_review(request, session, person, kind, sync, state)


@router.post("/people/{account_id}/{ptype}", include_in_schema=False)
async def create_draft_route(request: Request, user: User, account_id: str, ptype: str) -> Response:
    ctx = get_ctx(request)
    kind = _ptype(ptype)
    form = await request.form()
    sync = _sync_view(ctx)
    with session_scope(ctx.sessions) as session:
        person = _person(session, account_id)
        state: ReviewState | None = None
        try:
            data, state = parse_review_form(kind, form, proposal_for(session, kind, account_id))
            protocol = create_draft(
                session,
                ptype=kind,
                employee=person,
                it_user_upn=user.upn,
                it_user_name=user.name,
                data=data,
                config=ctx.config,
                texts=ctx.texts,
                clock=ctx.clock,
            )
        except ProtocolError as exc:
            return _render_review(request, session, person, kind, sync, state, str(exc))
        write_audit(session, ctx.clock, user.upn, "draft_created", protocol.id, type=kind.value)
        protocol_id = protocol.id
    return RedirectResponse(f"/protocols/{protocol_id}", status_code=303)


@router.post("/assets/search", include_in_schema=False)
async def asset_search(request: Request, user: User, q: Annotated[str, Form()] = "") -> Response:
    """Swap screen: find an asset to take back by tag or serial number (cache, then AssetIT)."""
    ctx = get_ctx(request)
    term = q.strip()[:100]
    if len(term) < 2:
        return ctx.render(request, "_asset_search_results.html", rows=[], message="")

    def cached() -> list[AssetCache]:
        pattern = (
            "%"
            + term.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            + "%"
        )
        with session_scope(ctx.sessions) as session:
            return list(
                session.scalars(
                    select(AssetCache)
                    .where(
                        or_(
                            func.casefold(AssetCache.asset_tag).like(pattern, escape="\\"),
                            func.casefold(AssetCache.serial).like(pattern, escape="\\"),
                            func.casefold(AssetCache.name).like(pattern, escape="\\"),
                        )
                    )
                    .order_by(AssetCache.asset_tag)
                    .limit(10)
                )
            )

    rows = cached()
    message = ""
    if not rows and ctx.sync is not None:
        try:
            await asyncio.wait_for(ctx.sync.lookup(term), timeout=15)
            rows = cached()
        except TimeoutError:
            message = "AssetIT ist gerade beschäftigt. Bitte in einer Minute noch einmal suchen."
        except AssetITError:
            message = "AssetIT ist nicht erreichbar. Es wurde nur im lokalen Stand gesucht."
    if not rows and not message:
        message = "Kein Gerät gefunden."
    candidates = [Candidate(asset_ref(row), False, False, False) for row in rows]
    return ctx.render(request, "_asset_search_results.html", rows=candidates, message=message)


# -- sync button -------------------------------------------------------------------------------


@router.post("/sync/refresh", include_in_schema=False)
async def sync_refresh(request: Request, user: User) -> Response:
    ctx = get_ctx(request)
    if ctx.sync is not None and not ctx.sync.running:
        sync = ctx.sync

        async def run() -> None:
            try:
                await sync.refresh()
                await resolve_missing_persons(ctx.sessions, ctx.resolver, ctx.clock)
            except Exception as exc:
                log_event(log, "sync.refresh_failed", logging.ERROR, error=type(exc).__name__)

        task = asyncio.get_running_loop().create_task(run())
        _background.add(task)
        task.add_done_callback(_background.discard)
        await asyncio.sleep(0)  # let the sync take its lock so the fragment shows "running"
    view = _sync_view(ctx)
    return ctx.render(
        request, "_sync_status.html", sync=view, reload_when_done=bool(view["running"])
    )


@router.get("/sync/status", include_in_schema=False)
def sync_status(request: Request, user: User, reload: int = 0) -> Response:
    ctx = get_ctx(request)
    view = _sync_view(ctx)
    if reload and not view["running"]:
        return Response(status_code=200, headers={"HX-Refresh": "true"})
    return ctx.render(request, "_sync_status.html", sync=view, reload_when_done=bool(reload))


# -- screen 5: summary -------------------------------------------------------------------------


@router.get("/protocols/{protocol_id}", include_in_schema=False)
def summary_page(request: Request, user: User, protocol_id: int) -> Response:
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        protocol = session.get(Protocol, protocol_id)
        if protocol is not None and protocol.status != Status.DRAFT:
            return RedirectResponse(f"/protocols/{protocol_id}/done", status_code=303)
        protocol = _own_draft(session, protocol_id, user)
        return ctx.render(
            request,
            "summary.html",
            step=4,
            protocol=protocol,
            accessories=accessories_of(protocol),
            confirmation=ctx.texts.confirmation_for(protocol.type, protocol.policy_version),
        )


@router.post("/protocols/{protocol_id}/handover", include_in_schema=False)
def handover(request: Request, user: User, protocol_id: int) -> Response:
    """ "An Mitarbeiter übergeben": from here on only the signing pages are reachable.

    The lock is stored with the protocol, not in the cookie: logging in again or an expired
    session does not lift it. Only the IT PIN does.
    """
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        protocol = _own_draft(session, protocol_id, user)
        lock_for_signature(protocol, ctx.clock)
        write_audit(session, ctx.clock, user.upn, "handover", protocol.id)
    return RedirectResponse("/sign", status_code=303)


@router.post("/protocols/{protocol_id}/discard", include_in_schema=False)
def discard(request: Request, user: User, protocol_id: int) -> Response:
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        protocol = _own_draft(session, protocol_id, user)
        account_id = protocol.employee_account_id
        session.delete(protocol)
        write_audit(session, ctx.clock, user.upn, "draft_discarded", protocol_id)
    return RedirectResponse(f"/people/{account_id}", status_code=303)


# -- screen 6: signature mode ------------------------------------------------------------------


def _render_sign(
    request: Request,
    protocol: Protocol,
    error: str = "",
    pin_error: str = "",
    status_code: int = 200,
) -> Response:
    ctx = get_ctx(request)
    return ctx.render(
        request,
        "sign.html",
        status_code=status_code,
        protocol=protocol,
        signed=protocol.status != Status.DRAFT,
        accessories=accessories_of(protocol),
        confirmation=ctx.texts.confirmation_for(protocol.type, protocol.policy_version),
        min_points=ctx.config.signature.min_points,
        error=error,
        pin_error=pin_error,
        dev_pin_hint=DEV_PIN if ctx.settings.is_dev and ctx.settings.it_pin_hash is None else "",
    )


@router.get("/sign", include_in_schema=False)
def sign_page(request: Request, user: LockedUser) -> Response:
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        protocol = locked_protocol(session, user.upn)
        if protocol is None:
            return RedirectResponse("/", status_code=303)
        return _render_sign(request, protocol)


@router.post("/sign", include_in_schema=False)
async def sign_submit(
    request: Request,
    user: LockedUser,
    signature: Annotated[str, Form()] = "",
    strokes: Annotated[str, Form()] = "",
    confirm: Annotated[str, Form()] = "",
) -> Response:
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        # Only the one protocol that was handed over can be signed; the id never comes from
        # the request.
        protocol = locked_protocol(session, user.upn)
        if protocol is None:
            return RedirectResponse("/", status_code=303)
        if protocol.status != Status.DRAFT:
            raise HTTPException(404, "Dieses Protokoll ist bereits unterschrieben.")
        error = ""
        png = b""
        if confirm != "yes":
            error = "Bitte die Bestätigung ankreuzen."
        else:
            try:
                png = validate_signature(signature, strokes, ctx.config.signature)
            except SignatureError as exc:
                error = str(exc)
        if error:
            return _render_sign(request, protocol, error=error, status_code=422)
        # Committed on its own: from here on the signature is durable.
        sign_protocol(session, protocol, png, ctx.clock, ctx.config.timezone)
        write_audit(session, ctx.clock, user.upn, "signed", protocol.id, number=protocol.number)
        protocol_id, number = protocol.id, protocol.number
    log_event(log, "protocol.signed", protocol_id=protocol_id, number=number)

    def make_pdf() -> None:
        render_and_store_pdf(
            ctx.sessions,
            protocol_id,
            pdf_dir=ctx.settings.pdf_dir,
            config=ctx.config,
            texts=ctx.texts,
            config_dir=ctx.settings.config_dir,
            on_stored=lambda session, _protocol: write_audit(
                session, ctx.clock, "system", "pdf_created", protocol_id
            ),
        )

    try:
        await asyncio.to_thread(make_pdf)  # stored locally right away (SPEC §7)
    except Exception as exc:
        # The signature is safe in the database; the outbox creates the PDF on its next run.
        log_event(
            log,
            "protocol.pdf_failed",
            logging.ERROR,
            protocol_id=protocol_id,
            error=type(exc).__name__,
        )
    ctx.outbox.kick(protocol_id)
    return RedirectResponse("/sign", status_code=303)


@router.post("/sign/unlock", include_in_schema=False)
def sign_unlock(request: Request, user: LockedUser, pin: Annotated[str, Form()] = "") -> Response:
    """Only the IT can leave signature mode (IT PIN)."""
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        protocol = locked_protocol(session, user.upn)
        if protocol is None:
            return RedirectResponse("/", status_code=303)
        result = ctx.pin_guard.check(user.upn, pin[:64], ctx.pin_hash)
        if not result.ok:
            write_audit(session, ctx.clock, user.upn, "unlock_failed", protocol.id)
            log_event(log, "sign.unlock_failed", logging.WARNING, protocol_id=protocol.id)
            if result.locked_seconds:
                minutes = max(1, round(result.locked_seconds / 60))
                message = f"Zu viele Fehlversuche. Bitte in {minutes} Minuten erneut versuchen."
            else:
                message = "Die PIN stimmt nicht."
            return _render_sign(request, protocol, pin_error=message, status_code=403)
        unlock(protocol)
        write_audit(session, ctx.clock, user.upn, "unlocked", protocol.id)
        signed = protocol.status != Status.DRAFT
        protocol_id = protocol.id
    target = f"/protocols/{protocol_id}/done" if signed else f"/protocols/{protocol_id}"
    return RedirectResponse(target, status_code=303)


# -- screen 7: done ----------------------------------------------------------------------------


def _progress(protocol: Protocol) -> dict[str, object]:
    status = Status(protocol.status)
    gave_up = protocol.failed_since is not None and protocol.next_retry_at is None
    failed = (
        status in (Status.FAILED_UPLOAD, Status.FAILED_MAIL) or protocol.failed_since is not None
    )

    def step(done: bool, failing: bool) -> str:
        return "done" if done else ("failed" if failing else "pending")

    pdf_done = protocol.pdf_sha256 is not None
    uploaded = protocol.sharepoint_url is not None
    mailed = protocol.mail_sent_at is not None
    return {
        "pdf": step(pdf_done, failed and not pdf_done),
        "upload": step(uploaded, status == Status.FAILED_UPLOAD),
        "mail": step(mailed, status == Status.FAILED_MAIL),
        "settled": status == Status.DONE or failed,
        "gave_up": gave_up,
    }


@router.get("/protocols/{protocol_id}/done", include_in_schema=False)
def done_page(request: Request, user: User, protocol_id: int) -> Response:
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        protocol = session.get(Protocol, protocol_id)
        if protocol is None or protocol.status == Status.DRAFT:
            raise HTTPException(404, "Dieses Protokoll gibt es nicht.")
        return ctx.render(
            request, "done.html", step=6, protocol=protocol, progress=_progress(protocol)
        )


@router.get("/protocols/{protocol_id}/status", include_in_schema=False)
def protocol_status(request: Request, user: User, protocol_id: int) -> Response:
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        protocol = session.get(Protocol, protocol_id)
        if protocol is None or protocol.status == Status.DRAFT:
            raise HTTPException(404, "Dieses Protokoll gibt es nicht.")
        return ctx.render(
            request, "_protocol_status.html", protocol=protocol, progress=_progress(protocol)
        )
