"""Data model (SPEC §8)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, LargeBinary, String, Text
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator


class UtcDateTime(TypeDecorator[datetime]):
    """Stores naive UTC (SQLite has no timezone type) and always returns aware UTC."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime is not allowed, use timezone-aware UTC")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class Protocol(Base):
    __tablename__ = "protocol"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    number: Mapped[str | None] = mapped_column(String(20), unique=True)  # assigned when signed
    type: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), index=True)
    employee_account_id: Mapped[str] = mapped_column(String(128), index=True)
    employee_name: Mapped[str] = mapped_column(String(200))
    employee_email: Mapped[str | None] = mapped_column(String(320))
    employee_department: Mapped[str | None] = mapped_column(String(200))
    # First and last name as known when the protocol was drafted (file and folder names).
    employee_given_name: Mapped[str | None] = mapped_column(String(200))
    employee_surname: Mapped[str | None] = mapped_column(String(200))
    it_user_upn: Mapped[str] = mapped_column(String(320))
    it_user_name: Mapped[str] = mapped_column(String(200))
    accessories_json: Mapped[str] = mapped_column(Text, default="[]")
    note: Mapped[str] = mapped_column(Text, default="")
    policy_version: Mapped[str] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    signed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    pdf_path: Mapped[str | None] = mapped_column(String(500))
    pdf_sha256: Mapped[str | None] = mapped_column(String(64))
    sharepoint_url: Mapped[str | None] = mapped_column(String(2000))
    mail_sent_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_error: Mapped[str | None] = mapped_column(String(500))
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # Beyond SPEC §8, needed by §7/§9:
    signature_png: Mapped[bytes | None] = mapped_column(LargeBinary)  # deleted once the PDF exists
    uploaded_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    failed_since: Mapped[datetime | None] = mapped_column(UtcDateTime)  # start of the 24 h window
    alert_sent_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # Signature mode: set at "An Mitarbeiter übergeben", cleared with the IT PIN. Server-side on
    # purpose, so that a new login or an expired cookie cannot lift the lock.
    locked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)

    items: Mapped[list[ProtocolItem]] = relationship(
        back_populates="protocol", cascade="all, delete-orphan", order_by="ProtocolItem.id"
    )


class ProtocolItem(Base):
    __tablename__ = "protocol_item"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    protocol_id: Mapped[int] = mapped_column(
        ForeignKey("protocol.id", ondelete="CASCADE"), index=True
    )
    asset_id: Mapped[int] = mapped_column(Integer, index=True)
    asset_tag: Mapped[str] = mapped_column(String(100), default="")
    name: Mapped[str] = mapped_column(String(300), default="")
    model: Mapped[str] = mapped_column(String(300), default="")
    serial: Mapped[str] = mapped_column(String(200), default="")
    category: Mapped[str] = mapped_column(String(200), default="")
    direction: Mapped[str] = mapped_column(String(3))  # OUT | IN
    return_status: Mapped[str | None] = mapped_column(String(10))  # RETURNED | MISSING | null
    condition: Mapped[str | None] = mapped_column(String(10))  # OK | WORN | DAMAGED | null
    note: Mapped[str] = mapped_column(String(500), default="")

    protocol: Mapped[Protocol] = relationship(back_populates="items")


class AssetCache(Base):
    __tablename__ = "asset_cache"

    asset_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    asset_tag: Mapped[str] = mapped_column(String(100), default="", index=True)
    name: Mapped[str] = mapped_column(String(300), default="")
    model_id: Mapped[int | None] = mapped_column(Integer)
    model_name: Mapped[str] = mapped_column(String(300), default="")
    category_name: Mapped[str] = mapped_column(String(200), default="")
    serial: Mapped[str] = mapped_column(String(200), default="", index=True)
    status_name: Mapped[str] = mapped_column(String(100), default="")
    assigned_to: Mapped[str | None] = mapped_column(String(128), index=True)
    updated_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    raw_json: Mapped[str] = mapped_column(Text, default="{}")
    synced_at: Mapped[datetime] = mapped_column(UtcDateTime)


class Person(Base):
    __tablename__ = "person"

    account_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    given_name: Mapped[str | None] = mapped_column(String(200))  # optional; else split the name
    surname: Mapped[str | None] = mapped_column(String(200))
    # What Entra ID last answered for the UPN. The name is only taken from the directory while
    # it is empty or still equal to this value; a differing typed name is shown as a mismatch.
    directory_name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320))
    upn: Mapped[str | None] = mapped_column(String(320))
    department: Mapped[str | None] = mapped_column(String(200))
    source: Mapped[str] = mapped_column(String(16))  # manual | csv | jira
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)


class SyncState(Base):
    __tablename__ = "sync_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(UtcDateTime, index=True)
    actor_upn: Mapped[str] = mapped_column(String(320))
    action: Mapped[str] = mapped_column(String(50))
    protocol_id: Mapped[int | None] = mapped_column(Integer, index=True)
    details_json: Mapped[str] = mapped_column(Text, default="{}")


Index("ix_protocol_employee_signed", Protocol.employee_account_id, Protocol.signed_at)
Index("ix_protocol_retry", Protocol.status, Protocol.next_retry_at)
