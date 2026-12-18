"""PDF protocol (SPEC §5): HTML template rendered with WeasyPrint, stored locally, hashed."""

from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
import re
import tempfile
import unicodedata
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

from jinja2 import Environment
from sqlalchemy.orm import Session
from weasyprint import HTML
from weasyprint.urls import FatalURLFetchingError, URLFetcher

from app.db.models import Protocol
from app.db.session import SessionFactory, session_scope
from app.services.people import protocol_name_parts
from app.services.protocols import (
    FILE_LABELS,
    Direction,
    InvalidTransition,
    ProtocolType,
    ReturnStatus,
    Status,
    accessories_of,
    transition,
)
from app.settings import AppConfig, Texts
from app.templating import STATIC_DIR, build_environment

_MAX_NAME_PART = 60  # keeps the file name far below the 255 character limit
_UMLAUTS = str.maketrans(
    {"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss", "ẞ": "SS"}
)


def transliterate(text: str) -> str:
    """Reduce to ``A-Z a-z 0-9 -`` (SPEC §5); umlauts become ae/oe/ue/ss."""
    text = unicodedata.normalize("NFKD", text.translate(_UMLAUTS))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"\s+", "-", text.strip())
    text = re.sub(r"[^A-Za-z0-9-]", "", text)
    return re.sub(r"-{2,}", "-", text).strip("-")


def pdf_filename(protocol: Protocol, timezone: str = "Europe/Vienna") -> str:
    """``{YYYY-MM-DD}_{Vorgang}_{Nachname}_{Vorname}_{Protokollnr}.pdf``"""
    if protocol.signed_at is None or protocol.number is None:
        raise ValueError("protocol is not signed")
    first, last = protocol_name_parts(protocol)
    parts = [
        protocol.signed_at.astimezone(ZoneInfo(timezone)).strftime("%Y-%m-%d"),
        FILE_LABELS[ProtocolType(protocol.type)],
        transliterate(last)[:_MAX_NAME_PART] or "Person",
        transliterate(first)[:_MAX_NAME_PART],
        transliterate(protocol.number),
    ]
    return "_".join(part for part in parts if part) + ".pdf"


class _LocalOnlyFetcher(URLFetcher):  # type: ignore[misc]
    """Rendering never touches the network: only bundled static files and data: URIs."""

    def __init__(self, root: Path) -> None:
        super().__init__(allowed_protocols=("file", "data"), allow_redirects=False)
        self._root = root.resolve()

    def fetch(self, url: str, headers: dict[str, str] | None = None):  # type: ignore[no-untyped-def]
        if url.lower().startswith("file:"):
            path = Path(unquote(urlparse(url).path)).resolve()
            if not path.is_relative_to(self._root):
                raise FatalURLFetchingError("resource outside the static directory")
        elif not url.lower().startswith("data:"):
            raise FatalURLFetchingError("network access is disabled for PDF rendering")
        return super().fetch(url, headers)


@lru_cache(maxsize=4)
def _environment(timezone: str) -> Environment:
    return build_environment(timezone)


def _data_uri(content: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}"


def _logo_uri(config: AppConfig, config_dir: Path | None) -> str | None:
    if not config.branding.logo_path or config_dir is None:
        return None
    path = (config_dir / config.branding.logo_path).resolve()
    if not path.is_relative_to(config_dir.resolve()) or not path.is_file():
        return None
    mime = mimetypes.guess_type(path.name)[0]
    if mime not in ("image/png", "image/svg+xml", "image/jpeg"):
        return None
    return _data_uri(path.read_bytes(), mime)


def render_pdf(
    protocol: Protocol,
    *,
    config: AppConfig,
    texts: Texts,
    signature: bytes | None,
    config_dir: Path | None = None,
) -> bytes:
    if not signature:
        raise ValueError("signature is missing")
    ptype = ProtocolType(protocol.type)
    items = list(protocol.items)
    html = (
        _environment(config.timezone)
        .get_template("pdf/protocol.html")
        .render(
            protocol=protocol,
            ptype=ptype.value,
            issued=[i for i in items if i.direction == Direction.OUT],
            taken_back=[i for i in items if i.direction == Direction.IN],
            missing=[i for i in items if i.return_status == ReturnStatus.MISSING],
            accessories=accessories_of(protocol),
            confirmation=texts.confirmation_for(ptype.value, protocol.policy_version),
            organization=config.organization,
            location=config.signing_location,
            signature_uri=_data_uri(signature, "image/png"),
            logo_uri=_logo_uri(config, config_dir),
        )
    )
    document = HTML(
        string=html,
        base_url=STATIC_DIR.resolve().as_uri() + "/",
        url_fetcher=_LocalOnlyFetcher(STATIC_DIR),
    )
    pdf: bytes = document.write_pdf()
    return pdf


def store_pdf(
    session: Session, protocol: Protocol, pdf: bytes, pdf_dir: Path, timezone: str
) -> Path:
    """SIGNED -> PDF_CREATED: write the file, store its SHA-256, drop the signature from the DB."""
    if protocol.status != Status.SIGNED:
        raise InvalidTransition(f"{protocol.status} -> {Status.PDF_CREATED} is not allowed")
    pdf_dir.mkdir(parents=True, exist_ok=True)
    target = pdf_dir / pdf_filename(protocol, timezone)
    descriptor, temp_name = tempfile.mkstemp(dir=pdf_dir, suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as handle:  # mkstemp creates the file with mode 0600
            handle.write(pdf)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise

    transition(protocol, Status.PDF_CREATED)
    protocol.pdf_path = target.name
    protocol.pdf_sha256 = hashlib.sha256(pdf).hexdigest()
    protocol.signature_png = None  # data minimisation: the signature lives on in the PDF only
    session.flush()
    return target


def create_pdf(
    session: Session,
    protocol: Protocol,
    *,
    pdf_dir: Path,
    config: AppConfig,
    texts: Texts,
    config_dir: Path | None = None,
) -> Path:
    """Render and store inside the caller's transaction (simple, but holds the database)."""
    if protocol.status != Status.SIGNED:
        raise InvalidTransition(f"{protocol.status} -> {Status.PDF_CREATED} is not allowed")
    pdf = render_pdf(
        protocol,
        config=config,
        texts=texts,
        signature=protocol.signature_png,
        config_dir=config_dir,
    )
    return store_pdf(session, protocol, pdf, pdf_dir, config.timezone)


def render_and_store_pdf(
    session_factory: SessionFactory,
    protocol_id: int,
    *,
    pdf_dir: Path,
    config: AppConfig,
    texts: Texts,
    config_dir: Path | None = None,
    on_stored: Callable[[Session, Protocol], None] | None = None,
) -> Path | None:
    """Like ``create_pdf``, but rendering (the slow part) happens outside any transaction.

    Returns ``None`` if the protocol is not waiting for its PDF (any more).
    """
    with session_scope(session_factory) as session:
        protocol = session.get(Protocol, protocol_id)
        if protocol is None or protocol.status != Status.SIGNED:
            return None
        _ = list(protocol.items)  # load before detaching
        signature = protocol.signature_png
        session.expunge(protocol)
    pdf = render_pdf(
        protocol, config=config, texts=texts, signature=signature, config_dir=config_dir
    )
    with session_scope(session_factory) as session:
        current = session.get(Protocol, protocol_id)
        if current is None or current.status != Status.SIGNED:
            return None
        path = store_pdf(session, current, pdf, pdf_dir, config.timezone)
        if on_stored is not None:
            on_stored(session, current)
        return path


def local_pdf_path(pdf_dir: Path, protocol: Protocol) -> Path | None:
    """Resolved path of the stored PDF, or ``None`` if it is gone or outside ``pdf_dir``."""
    if not protocol.pdf_path:
        return None
    path = (pdf_dir / protocol.pdf_path).resolve()
    if not path.is_relative_to(pdf_dir.resolve()) or not path.is_file():
        return None
    return path
