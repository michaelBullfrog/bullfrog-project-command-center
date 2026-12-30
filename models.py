from datetime import date, datetime
from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from database import Base

def utcnow() -> datetime:
    return datetime.utcnow()

class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    customer: Mapped[str] = mapped_column(String(160), index=True)
    customer_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    fax_numbers: Mapped[str | None] = mapped_column(Text, nullable=True)
    dids: Mapped[str | None] = mapped_column(Text, nullable=True)
    quote_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    revio_project_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    revio_project_status_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revio_project_priority_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revio_sync_status: Mapped[str] = mapped_column(String(40), default="Not Created")
    revio_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    revio_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    project_name: Mapped[str] = mapped_column(String(200))
    project_type: Mapped[str] = mapped_column(String(60), index=True)
    technical_manager: Mapped[str] = mapped_column(String(100), default="Chad")
    engineer: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    sales_owner: Mapped[str | None] = mapped_column(String(100), nullable=True)
    stage: Mapped[str] = mapped_column(String(60), default="Intake", index=True)
    risk: Mapped[str] = mapped_column(String(20), default="Green", index=True)
    priority: Mapped[str] = mapped_column(String(20), default="Normal")
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    target_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    project_budget: Mapped[float | None] = mapped_column(Float, nullable=True)
    budget_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    original_labor_budget_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    estimated_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_billable: Mapped[bool] = mapped_column(Boolean, default=True)
    project_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_action: Mapped[str | None] = mapped_column(String(300), nullable=True)
    next_action_owner: Mapped[str | None] = mapped_column(String(100), nullable=True)
    next_action_due: Mapped[date | None] = mapped_column(Date, nullable=True)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    blocker: Mapped[str | None] = mapped_column(Text, nullable=True)
    scope: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    @property
    def original_labor_budget(self):
        import json
        try:
            value=json.loads(self.original_labor_budget_json) if self.original_labor_budget_json else None
            return value if isinstance(value,dict) else None
        except (ValueError,TypeError):return None

    milestones: Mapped[list["Milestone"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="Milestone.id"
    )
    notes: Mapped[list["ProjectNote"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="ProjectNote.created_at.desc()"
    )
    contacts: Mapped[list["CustomerContact"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="CustomerContact.is_primary.desc(), CustomerContact.name"
    )
    activities: Mapped[list["ProjectActivity"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="ProjectActivity.created_at.desc()"
    )
    work_items: Mapped[list["ProjectWorkItem"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="ProjectWorkItem.id"
    )

class CustomProjectTemplate(Base):
    __tablename__ = "custom_project_templates"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    phases_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

class Milestone(Base):
    __tablename__ = "milestones"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    phase_name: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(30), default="Not Started")
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    completed_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    revio_milestone_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    revio_phase_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    project: Mapped[Project] = relationship(back_populates="milestones")

class ProjectWorkItem(Base):
    __tablename__ = "project_work_items"
    __table_args__ = (UniqueConstraint("project_id", "template_key", name="uq_project_work_item_template"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    template_key: Mapped[str] = mapped_column(String(180))
    phase_name: Mapped[str] = mapped_column(String(120), index=True)
    name: Mapped[str] = mapped_column(String(240))
    item_type: Mapped[str] = mapped_column(String(20), index=True)
    owner_role: Mapped[str] = mapped_column(String(30), default="engineer")
    assignee_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    estimated_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(40), default="Planned", index=True)
    revio_item_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    revio_work_item_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    revio_phase_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    project: Mapped[Project] = relationship(back_populates="work_items")

class ProjectNote(Base):
    __tablename__ = "project_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    author: Mapped[str] = mapped_column(String(100))
    note: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    project: Mapped[Project] = relationship(back_populates="notes")
    attachments: Mapped[list["NoteAttachment"]] = relationship(
        back_populates="note", cascade="all, delete-orphan", order_by="NoteAttachment.id"
    )

class NoteAttachment(Base):
    __tablename__ = "note_attachments"

    id: Mapped[int] = mapped_column(primary_key=True)
    note_id: Mapped[int] = mapped_column(ForeignKey("project_notes.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(120))
    size_bytes: Mapped[int]
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    note: Mapped[ProjectNote] = relationship(back_populates="attachments")

class CustomerContact(Base):
    __tablename__ = "customer_contacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    role: Mapped[str | None] = mapped_column(String(120), nullable=True)
    email: Mapped[str | None] = mapped_column(String(200), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(60), nullable=True)
    contact_type: Mapped[str] = mapped_column(String(40), default="Technical")
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    project: Mapped[Project] = relationship(back_populates="contacts")

class ProjectActivity(Base):
    __tablename__ = "project_activities"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    actor_name: Mapped[str] = mapped_column(String(160))
    actor_email: Mapped[str | None] = mapped_column(String(200), nullable=True)
    action: Mapped[str] = mapped_column(String(60))
    field_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    old_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    project: Mapped[Project] = relationship(back_populates="activities")


class HardwareOrderWorkflow(Base):
    __tablename__ = "hardware_order_workflows"
    __table_args__ = (UniqueConstraint("project_id", name="uq_hardware_order_workflow_project"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(40), default="Pending", index=True)
    revio_customer_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    revio_customer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_balance: Mapped[str | None] = mapped_column(String(50), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    email_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AutomationEvent(Base):
    __tablename__ = "automation_events"
    __table_args__ = (UniqueConstraint("event_key", name="uq_automation_event_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_key: Mapped[str] = mapped_column(String(255), index=True)
    source: Mapped[str] = mapped_column(String(80), default="Rev.io Billing", index=True)
    event_type: Mapped[str] = mapped_column(String(100), index=True)
    object_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    customer_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(40), default="Received", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload_json: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class IntegrationSyncState(Base):
    __tablename__ = "integration_sync_states"

    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class QuoteApprovalState(Base):
    __tablename__ = "quote_approval_states"

    quote_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    status_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    is_approved: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    imported: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    customer_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    customer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    quote_name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    sales_owner: Mapped[str | None] = mapped_column(String(200), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    intake_id: Mapped[int | None] = mapped_column(
        ForeignKey("intake_emails.id", ondelete="SET NULL"), nullable=True, index=True
    )
    payload_json: Mapped[str] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class OrderFolderNotification(Base):
    __tablename__ = "order_folder_notifications"
    __table_args__ = (
        UniqueConstraint("mailbox", "message_id", name="uq_order_folder_mailbox_message"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox: Mapped[str] = mapped_column(String(320), index=True)
    message_id: Mapped[str] = mapped_column(String(500))
    internet_message_id: Mapped[str | None] = mapped_column(String(500), nullable=True)
    customer_name: Mapped[str] = mapped_column(String(255), index=True)
    subject: Mapped[str] = mapped_column(String(500))
    source_sender_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_sender_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    source_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    has_attachments: Mapped[bool] = mapped_column(Boolean, default=False)
    received_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(40), default="Pending", index=True)
    email_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

class PsaTicketWorkflow(Base):
    __tablename__ = "psa_ticket_workflows"
    __table_args__ = (UniqueConstraint("project_id", "workflow_key", name="uq_psa_ticket_workflow_step"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    workflow_key: Mapped[str] = mapped_column(String(80))
    ticket_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    ticket_description: Mapped[str] = mapped_column(String(300))
    assignee_name: Mapped[str] = mapped_column(String(100))
    associated_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(40), default="Pending", index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

class IntakeEmail(Base):
    __tablename__ = "intake_emails"
    __table_args__ = (UniqueConstraint("message_id", name="uq_intake_email_message_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[str] = mapped_column(String(500), index=True)
    sender_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    sender_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    source_type: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    sales_details_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    submission_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    customer_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    customer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    quote_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    sales_owner: Mapped[str | None] = mapped_column(String(200), nullable=True)
    subject: Mapped[str] = mapped_column(String(500))
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(30), default="Pending", index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    attachments: Mapped[list["IntakeAttachment"]] = relationship(
        back_populates="intake", cascade="all, delete-orphan", order_by="IntakeAttachment.id")

    @property
    def sales_details(self):
        import json
        try:
            value = json.loads(self.sales_details_json) if self.sales_details_json else None
            return value if isinstance(value, dict) else None
        except (ValueError, TypeError):
            return None



class IntakeAttachment(Base):
    __tablename__ = "intake_attachments"
    id: Mapped[int] = mapped_column(primary_key=True)
    intake_id: Mapped[int] = mapped_column(ForeignKey("intake_emails.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(120))
    size_bytes: Mapped[int]
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    intake: Mapped[IntakeEmail] = relationship(back_populates="attachments")


class QuoteHandoffNotice(Base):
    __tablename__ = "quote_handoff_notices"
    quote_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    status: Mapped[str] = mapped_column(String(30), default="Watching", index=True)
    recipient: Mapped[str | None] = mapped_column(String(320), nullable=True)
    customer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    quote_name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(500), nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
