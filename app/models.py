"""SQLAlchemy 2.x ORM models matching docs/DATA_MODEL.md."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(20), default="user", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    sessions: Mapped[list[UserSession]] = relationship(back_populates="user", cascade="all, delete-orphan")


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)

    user: Mapped[User] = relationship(back_populates="sessions")


class Location(Base):
    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    full_path: Mapped[str] = mapped_column(String(500), unique=True, index=True, nullable=False)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id", ondelete="RESTRICT"), index=True, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class LocationHistory(Base):
    __tablename__ = "location_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    object_id: Mapped[int] = mapped_column(ForeignKey("objects.id", ondelete="CASCADE"), index=True, nullable=False)
    from_location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id", ondelete="SET NULL"), nullable=True)
    to_location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id", ondelete="SET NULL"), nullable=True)
    from_location_text: Mapped[str | None] = mapped_column(String(500), nullable=True)
    to_location_text: Mapped[str] = mapped_column(String(500), nullable=False)
    moved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    moved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)


class CollectionObject(Base):
    __tablename__ = "objects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    accession_number: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    accession_date: Mapped[date | None] = mapped_column(Date, index=True, nullable=True)
    title: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    object_type: Mapped[str | None] = mapped_column(String(120), index=True, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    maker: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    date_display: Mapped[str | None] = mapped_column(String(120), nullable=True)
    date_start: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    date_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    medium: Mapped[str | None] = mapped_column(String(500), nullable=True)
    dimensions: Mapped[str | None] = mapped_column(String(255), nullable=True)
    condition: Mapped[str | None] = mapped_column(String(120), nullable=True)
    condition_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    needs_conservation: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    provenance: Mapped[str | None] = mapped_column(Text, nullable=True)
    credit_line: Mapped[str | None] = mapped_column(String(255), nullable=True)
    keywords: Mapped[str | None] = mapped_column(String(500), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(60), default="Intake / Pending", index=True, nullable=False)
    current_location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id", ondelete="SET NULL"), index=True, nullable=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True, nullable=True)
    client_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    parent_object_id: Mapped[int | None] = mapped_column(ForeignKey("objects.id", ondelete="SET NULL"), index=True, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, index=True, nullable=False)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    current_location: Mapped[Location | None] = relationship()
    client: Mapped[Client | None] = relationship(back_populates="objects")
    parent_object: Mapped[CollectionObject | None] = relationship(
        remote_side=[id], foreign_keys=[parent_object_id], back_populates="parts"
    )
    parts: Mapped[list[CollectionObject]] = relationship(
        foreign_keys=[parent_object_id], back_populates="parent_object"
    )
    images: Mapped[list[ObjectImage]] = relationship(back_populates="obj", cascade="all, delete-orphan")
    documents: Mapped[list[ObjectDocument]] = relationship(back_populates="obj", cascade="all, delete-orphan")
    custom_values: Mapped[list[CustomFieldValue]] = relationship(back_populates="obj", cascade="all, delete-orphan")
    condition_reports: Mapped[list[ConditionReport]] = relationship(back_populates="obj", cascade="all, delete-orphan")
    custody_receipts: Mapped[list[CustodyReceipt]] = relationship(back_populates="obj", cascade="all, delete-orphan")
    treatment_records: Mapped[list[TreatmentRecord]] = relationship(back_populates="obj", cascade="all, delete-orphan")


class CustomFieldDefinition(Base):
    __tablename__ = "custom_field_definitions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    field_key: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    field_type: Mapped[str] = mapped_column(String(20), nullable=False)
    choices_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    show_in_table: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CustomFieldValue(Base):
    __tablename__ = "custom_field_values"
    __table_args__ = (
        UniqueConstraint("object_id", "field_id", name="uq_custom_field_object_field"),
        Index("ix_cfv_field_text", "field_id", "value_text"),
        Index("ix_cfv_field_number", "field_id", "value_number"),
        Index("ix_cfv_field_date", "field_id", "value_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    object_id: Mapped[int] = mapped_column(ForeignKey("objects.id", ondelete="CASCADE"), nullable=False)
    field_id: Mapped[int] = mapped_column(ForeignKey("custom_field_definitions.id", ondelete="CASCADE"), nullable=False)
    value_text: Mapped[str | None] = mapped_column(String(1000), index=True, nullable=True)
    value_number: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), index=True, nullable=True)
    value_date: Mapped[date | None] = mapped_column(Date, index=True, nullable=True)

    obj: Mapped[CollectionObject] = relationship(back_populates="custom_values")
    definition: Mapped[CustomFieldDefinition] = relationship()


class ObjectImage(Base):
    __tablename__ = "object_images"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    object_id: Mapped[int] = mapped_column(ForeignKey("objects.id", ondelete="CASCADE"), index=True, nullable=False)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    thumb_path: Mapped[str] = mapped_column(String(500), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    caption: Mapped[str | None] = mapped_column(String(500), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    uploaded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    obj: Mapped[CollectionObject] = relationship(back_populates="images")


class ObjectDocument(Base):
    __tablename__ = "object_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    object_id: Mapped[int] = mapped_column(ForeignKey("objects.id", ondelete="CASCADE"), index=True, nullable=False)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    doc_type: Mapped[str | None] = mapped_column(String(60), nullable=True)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    condition_report_id: Mapped[int | None] = mapped_column(
        ForeignKey("condition_reports.id", ondelete="SET NULL"), index=True, nullable=True
    )
    custody_receipt_id: Mapped[int | None] = mapped_column(
        ForeignKey("custody_receipts.id", ondelete="SET NULL"), index=True, nullable=True
    )
    treatment_record_id: Mapped[int | None] = mapped_column(
        ForeignKey("treatment_records.id", ondelete="SET NULL"), index=True, nullable=True
    )
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    uploaded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    obj: Mapped[CollectionObject] = relationship(back_populates="documents")
    condition_report: Mapped[ConditionReport | None] = relationship(back_populates="documents")
    custody_receipt: Mapped[CustodyReceipt | None] = relationship(back_populates="documents")
    treatment_record: Mapped[TreatmentRecord | None] = relationship(back_populates="documents")


class ObjectList(Base):
    __tablename__ = "lists"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    list_type: Mapped[str] = mapped_column(String(30), default="general", index=True, nullable=False)
    filter_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class ListItem(Base):
    __tablename__ = "list_items"
    __table_args__ = (UniqueConstraint("list_id", "object_id", name="uq_list_item_list_object"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    list_id: Mapped[int] = mapped_column(ForeignKey("lists.id", ondelete="CASCADE"), index=True, nullable=False)
    object_id: Mapped[int] = mapped_column(ForeignKey("objects.id", ondelete="CASCADE"), index=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class RecentObjectView(Base):
    __tablename__ = "recent_object_views"
    __table_args__ = (Index("ix_recent_user_occurred", "user_id", "occurred_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    object_id: Mapped[int] = mapped_column(ForeignKey("objects.id", ondelete="CASCADE"), nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True)
    username_snapshot: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    changes_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=False)


class ImportMapping(Base):
    __tablename__ = "import_mappings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    mapping_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ImportJob(Base):
    __tablename__ = "import_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mode: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    created_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ImportJobRow(Base):
    __tablename__ = "import_job_rows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("import_jobs.id", ondelete="CASCADE"), index=True, nullable=False)
    object_id: Mapped[int | None] = mapped_column(ForeignKey("objects.id", ondelete="SET NULL"), nullable=True)
    operation: Mapped[str] = mapped_column(String(20), nullable=False)
    previous_state_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    contact_person: Mapped[str | None] = mapped_column(String(160), nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(80), nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    objects: Mapped[list[CollectionObject]] = relationship(back_populates="client")


class ConditionReport(Base):
    __tablename__ = "condition_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    object_id: Mapped[int] = mapped_column(ForeignKey("objects.id", ondelete="CASCADE"), index=True, nullable=False)
    report_number: Mapped[str | None] = mapped_column(String(80), nullable=True)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="final", nullable=False)
    checked_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    overall_condition: Mapped[str] = mapped_column(String(80), nullable=False)
    examiner: Mapped[str | None] = mapped_column(String(160), nullable=True)
    summary_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    recommended_actions: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[str] = mapped_column(String(40), default="Low", nullable=False)
    next_check_date: Mapped[date | None] = mapped_column(Date, index=True, nullable=True)
    report_data_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    search_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    obj: Mapped[CollectionObject] = relationship(back_populates="condition_reports")
    documents: Mapped[list[ObjectDocument]] = relationship(back_populates="condition_report")


class CustodyReceipt(Base):
    __tablename__ = "custody_receipts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    object_id: Mapped[int] = mapped_column(ForeignKey("objects.id", ondelete="CASCADE"), index=True, nullable=False)
    receipt_type: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    receipt_number: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(255), default="Object Drop-Off Receipt", nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="final", nullable=False)
    receipt_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    receipt_time: Mapped[str | None] = mapped_column(String(40), nullable=True)
    location_text: Mapped[str | None] = mapped_column(String(255), nullable=True)
    condition_report_id: Mapped[int | None] = mapped_column(
        ForeignKey("condition_reports.id", ondelete="SET NULL"), index=True, nullable=True
    )
    accompanying_items: Mapped[str | None] = mapped_column(Text, nullable=True)
    condition_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    terms_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    exceptions_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_printed_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    client_title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    conservator_printed_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    conservator_title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    receipt_data_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    search_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    obj: Mapped[CollectionObject] = relationship(back_populates="custody_receipts")
    condition_report: Mapped[ConditionReport | None] = relationship()
    documents: Mapped[list[ObjectDocument]] = relationship(back_populates="custody_receipt")


class TreatmentRecord(Base):
    __tablename__ = "treatment_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    object_id: Mapped[int] = mapped_column(ForeignKey("objects.id", ondelete="CASCADE"), index=True, nullable=False)
    record_type: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    record_number: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(255), default="Treatment Proposal", nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="final", nullable=False)
    authorization_status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False)
    record_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    conservator: Mapped[str | None] = mapped_column(String(160), nullable=True)
    condition_report_id: Mapped[int | None] = mapped_column(
        ForeignKey("condition_reports.id", ondelete="SET NULL"), index=True, nullable=True
    )
    source_proposal_id: Mapped[int | None] = mapped_column(
        ForeignKey("treatment_records.id", ondelete="SET NULL"), index=True, nullable=True
    )
    fee_estimate: Mapped[str | None] = mapped_column(String(120), nullable=True)
    estimated_timeline: Mapped[str | None] = mapped_column(String(160), nullable=True)
    treatment_hours: Mapped[str | None] = mapped_column(String(80), nullable=True)
    post_treatment_condition: Mapped[str | None] = mapped_column(String(80), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(160), nullable=True)
    approved_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    include_signatures: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    terms_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    record_data_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    search_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    obj: Mapped[CollectionObject] = relationship(back_populates="treatment_records")
    condition_report: Mapped[ConditionReport | None] = relationship()
    source_proposal: Mapped[TreatmentRecord | None] = relationship(remote_side=[id], foreign_keys=[source_proposal_id])
    documents: Mapped[list[ObjectDocument]] = relationship(back_populates="treatment_record")


class Vocabulary(Base):
    __tablename__ = "vocabularies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vocab_key: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    target_field: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    mode: Mapped[str] = mapped_column(String(20), default="suggested", nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    terms: Mapped[list[VocabularyTerm]] = relationship(
        back_populates="vocabulary", cascade="all, delete-orphan"
    )


class VocabularyTerm(Base):
    __tablename__ = "vocabulary_terms"
    __table_args__ = (
        UniqueConstraint("vocabulary_id", "term", name="uq_vocabulary_term"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vocabulary_id: Mapped[int] = mapped_column(
        ForeignKey("vocabularies.id", ondelete="CASCADE"), index=True, nullable=False
    )
    term: Mapped[str] = mapped_column(String(200), index=True, nullable=False)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("vocabulary_terms.id", ondelete="SET NULL"), index=True, nullable=True
    )
    code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    synonyms: Mapped[str | None] = mapped_column(String(500), nullable=True)
    scope_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    vocabulary: Mapped[Vocabulary] = relationship(back_populates="terms")
    parent: Mapped[VocabularyTerm | None] = relationship(remote_side=[id], foreign_keys=[parent_id])
