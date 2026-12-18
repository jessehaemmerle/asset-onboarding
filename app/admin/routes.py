"""Admin pages (SPEC §7): protocols, failed jobs, sync status, person mapping, audit log."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.auth.session import ItUser
from app.context import get_ctx
from app.db.models import AuditLog, Person, Protocol
from app.db.session import session_scope
from app.integrations.persons import PersonInfo, is_valid_upn
from app.logging_setup import log_event
from app.services.audit import write_audit
from app.services.pdf import local_pdf_path
from app.services.people import (
    directory_data_is_stale,
    parse_persons_csv,
    resolve_missing_persons,
    unknown_assignees,
    upsert_person,
)
from app.services.protocols import ProtocolType, Status
from app.web.deps import require_unlocked

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")

User = Annotated[ItUser, Depends(require_unlocked)]
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_MAX_CSV_BYTES = 1024 * 1024
_background: set[asyncio.Task[None]] = set()


@router.get("", include_in_schema=False)
def admin_page(
    request: Request, user: User, status: str = "", type: str = "", number: str = ""
) -> Response:
    ctx = get_ctx(request)
    sync = ctx.sync.status() if ctx.sync else None  # before our own transaction starts
    with session_scope(ctx.sessions) as session:
        query = select(Protocol).where(Protocol.status != Status.DRAFT)
        if status in Status.__members__:
            query = query.where(Protocol.status == status)
        if type in ProtocolType.__members__:
            query = query.where(Protocol.type == type)
        if number.strip():
            query = query.where(Protocol.number == number.strip().upper()[:20])
        protocols = session.scalars(query.order_by(Protocol.signed_at.desc()).limit(100)).all()
        failed = session.scalars(
            select(Protocol)
            .where(
                or_(
                    Protocol.failed_since.is_not(None),
                    Protocol.status.in_((Status.FAILED_UPLOAD, Status.FAILED_MAIL)),
                )
            )
            .order_by(Protocol.failed_since, Protocol.id)
        ).all()
        audit = session.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(50)).all()
        return ctx.render(
            request,
            "admin/index.html",
            protocols=protocols,
            failed=failed,
            audit=audit,
            sync=sync,
            sync_age=sync.age_minutes(ctx.clock.now()) if sync else None,
            sync_config=ctx.config.sync,
            unknown_count=len(unknown_assignees(session)),
            draft_count=session.scalar(
                select(func.count()).select_from(Protocol).where(Protocol.status == Status.DRAFT)
            ),
            filters={"status": status, "type": type, "number": number},
            statuses=[s.value for s in Status if s != Status.DRAFT],
            types=[t.value for t in ProtocolType],
            texts_approved=ctx.texts.hr_approved,
            policy_version=ctx.texts.policy_version,
            pdf_available={p.id for p in protocols if local_pdf_path(ctx.settings.pdf_dir, p)},
            notice=request.query_params.get("notice", ""),
        )


@router.post("/protocols/{protocol_id}/retry", include_in_schema=False)
async def retry(request: Request, user: User, protocol_id: int) -> Response:
    ctx = get_ctx(request)
    await ctx.outbox.retry_now(protocol_id, actor=user.upn)
    return RedirectResponse("/admin?notice=retry", status_code=303)


@router.get("/protocols/{protocol_id}/pdf", include_in_schema=False)
def download_pdf(request: Request, user: User, protocol_id: int) -> Response:
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        protocol = session.get(Protocol, protocol_id)
        path = local_pdf_path(ctx.settings.pdf_dir, protocol) if protocol else None
        if protocol is None or path is None:
            raise HTTPException(404, "Das PDF liegt nicht mehr lokal vor (siehe SharePoint).")
        write_audit(session, ctx.clock, user.upn, "pdf_downloaded", protocol_id)
        return FileResponse(path, media_type="application/pdf", filename=path.name)


@router.post("/sync/full", include_in_schema=False)
async def full_sync(request: Request, user: User) -> Response:
    ctx = get_ctx(request)
    if ctx.sync is None:
        return RedirectResponse("/admin?notice=sync_unconfigured", status_code=303)
    if not ctx.sync.running:
        sync = ctx.sync

        async def run() -> None:
            try:
                await sync.full_sync()
                await resolve_missing_persons(ctx.sessions, ctx.resolver, ctx.clock)
            except Exception as exc:
                log_event(log, "sync.manual_failed", logging.ERROR, error=type(exc).__name__)

        task = asyncio.get_running_loop().create_task(run())
        _background.add(task)
        task.add_done_callback(_background.discard)
        ctx.audit(user.upn, "full_sync_requested")
    return RedirectResponse("/admin?notice=sync_started", status_code=303)


# -- person mapping (SPEC §6.2, variant B) -----------------------------------------------------


def _render_persons(
    request: Request, session: Session, *, edit: str = "", errors: list[str] | None = None
) -> Response:
    ctx = get_ctx(request)
    person = session.get(Person, edit) if edit else None
    persons = session.scalars(select(Person).order_by(func.casefold(Person.display_name))).all()
    upn_counts: dict[str, int] = {}
    for entry in persons:
        if entry.upn:
            upn_counts[entry.upn.casefold()] = upn_counts.get(entry.upn.casefold(), 0) + 1
    return ctx.render(
        request,
        "admin/persons.html",
        status_code=422 if errors else 200,
        unknown=unknown_assignees(session),
        persons=persons,
        shared_upns={upn for upn, count in upn_counts.items() if count > 1},
        errors=errors or [],
        notice=request.query_params.get("notice", ""),
        resolver=ctx.settings.person_resolver,
        entra=ctx.config.persons.entra_enrichment if ctx.directory is not None else "off",
        # Unknown account: prefill just the id so that the name can be added.
        edit=person
        or (
            {
                "account_id": edit[:128],
                "display_name": "",
                "given_name": "",
                "surname": "",
                "email": "",
                "upn": "",
                "department": "",
            }
            if edit
            else None
        ),
    )


@router.get("/persons", include_in_schema=False)
def persons_page(request: Request, user: User, edit: str = "") -> Response:
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        return _render_persons(request, session, edit=edit)


@router.post("/persons", include_in_schema=False)
async def save_person(
    request: Request,
    user: User,
    account_id: Annotated[str, Form(max_length=128)],
    display_name: Annotated[str, Form(max_length=200)] = "",
    email: Annotated[str, Form(max_length=320)] = "",
    upn: Annotated[str, Form(max_length=320)] = "",
    department: Annotated[str, Form(max_length=200)] = "",
    given_name: Annotated[str, Form(max_length=200)] = "",
    surname: Annotated[str, Form(max_length=200)] = "",
) -> Response:
    ctx = get_ctx(request)
    account_id, display_name, email, upn = (
        account_id.strip(),
        display_name.strip(),
        email.strip(),
        upn.strip(),
    )
    # With Entra connected, the UPN is enough: name and department come from the directory.
    from_directory = ctx.directory is not None and bool(upn)
    if not account_id or not (display_name or from_directory):
        message = (
            "Konto-ID und Name (oder UPN) sind erforderlich."
            if ctx.directory is not None
            else "Konto-ID und Name sind erforderlich."
        )
        raise HTTPException(422, message)
    if email and not _EMAIL.match(email):
        raise HTTPException(422, "Die E-Mail-Adresse ist ungültig.")
    if upn and not is_valid_upn(upn):
        raise HTTPException(422, "Der UPN ist ungültig (erwartet: name@domain).")
    info = PersonInfo(
        account_id,
        display_name,
        email or None,
        upn or None,
        department or None,
        "manual",
        given_name.strip() or None,
        surname.strip() or None,
    )
    with session_scope(ctx.sessions) as session:
        refetch = directory_data_is_stale(session.get(Person, account_id), info)
        upsert_person(session, info, ctx.clock)
        write_audit(session, ctx.clock, user.upn, "person_saved", account_id=account_id)
    if upn:
        # One lookup; a slow or failing directory delays the redirect, the entry is saved already.
        # After a corrected UPN the data fetched for the old one is replaced, not kept.
        await ctx.reconcile_persons([account_id], force=refetch)
    return RedirectResponse("/admin/persons?notice=saved", status_code=303)


@router.post("/persons/{account_id}/adopt", include_in_schema=False)
async def adopt_from_directory(request: Request, user: User, account_id: str) -> Response:
    """Replace name, mail and department of one entry by what Entra ID says for its UPN."""
    ctx = get_ctx(request)
    if ctx.directory is None:
        raise HTTPException(404, "Der Abgleich mit Entra ID ist nicht eingerichtet.")
    with session_scope(ctx.sessions) as session:
        person = session.get(Person, account_id)
        if person is None or not person.upn:
            raise HTTPException(404, "Für diese Person ist kein UPN hinterlegt.")
        write_audit(session, ctx.clock, user.upn, "person_adopt_requested", account_id=account_id)
    changed = await ctx.reconcile_persons([account_id], force=True)
    notice = "adopted" if changed else "adopt_failed"
    return RedirectResponse(f"/admin/persons?notice={notice}", status_code=303)


@router.post("/persons/import", include_in_schema=False)
async def import_persons(request: Request, user: User, file: UploadFile) -> Response:
    ctx = get_ctx(request)
    raw = await file.read(_MAX_CSV_BYTES + 1)
    errors: list[str] = []
    people: list[PersonInfo] = []
    if len(raw) > _MAX_CSV_BYTES:
        errors = ["Die Datei ist zu groß (maximal 1 MB)."]
    else:
        try:
            people, errors = parse_persons_csv(
                raw.decode("utf-8-sig"), allow_missing_name=ctx.directory is not None
            )
        except UnicodeDecodeError:
            errors = ["Die Datei ist nicht UTF-8-kodiert."]
    with session_scope(ctx.sessions) as session:
        if errors:
            return _render_persons(request, session, errors=errors[:20])
        stale: list[str] = []
        for info in people:
            if directory_data_is_stale(session.get(Person, info.account_id), info):
                stale.append(info.account_id)
            upsert_person(session, info, ctx.clock)
        write_audit(session, ctx.clock, user.upn, "persons_imported", count=len(people))
    if ctx.directory is not None:
        # Possibly hundreds of lookups: in the background, the page shows the result on reload.
        fresh = [p.account_id for p in people if p.upn and p.account_id not in stale]

        async def complete() -> None:
            await ctx.reconcile_persons(fresh)
            if stale:  # UPN corrected: replace what was fetched for the old one
                await ctx.reconcile_persons(stale, force=True)

        ctx.spawn(complete())
    return RedirectResponse("/admin/persons?notice=imported", status_code=303)
