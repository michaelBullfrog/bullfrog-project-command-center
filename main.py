import asyncio
import hashlib
import html
import json
import httpx
import logging
import re
import os
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote, unquote, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy import inspect, or_, select, text, update
from sqlalchemy.orm import Session, selectinload

from database import Base, SessionLocal, engine, get_db
import project_webex
import did_assignment as did
from models import AutomationEvent, CustomProjectTemplate, CustomerContact, HardwareOrderWorkflow, IntegrationSyncState, IntakeEmail, IntakeAttachment, Milestone, NoteAttachment, OrderFolderNotification, Project, ProjectActivity, ProjectNote, ProjectWorkItem, PsaTicketWorkflow, QuoteApprovalState, QuoteHandoffNotice
from labor_tracking import ProjectLabor, record_completion, export_labor, project_inventory
from schemas import (
    ContactCreate, ContactOut, ContactUpdate, IntakeConvert, IntakeEmailCreate, IntakeEmailOut,
    MilestoneCreate, MilestoneOut, MilestoneUpdate, NoteOut, ProjectCreate, ProjectOut, ProjectUpdate,
    ProjectTemplateCreate, ProjectTemplateOut, WorkItemLink,
)

STAGES = ["Intake", "Technical Review", "Ready to Schedule", "Implementation", "Testing",
          "Customer Acceptance", "Waiting on Customer", "On Hold", "Complete"]
RISKS = ["Green", "Yellow", "Red"]
PRIORITIES = ["Normal", "High", "Critical"]
PROJECT_TYPES = ["Webex Calling", "Webex Calling + E-Fax", "Webex Contact Center", "Meraki", "Network", "Other"]
ENGINEERS = ["Gabriel", "Zach", "Michael"]
SALES_OWNERS = ["Jack", "Matt", "Ryan Harris"]
CUSTOMER_SUCCESS_MANAGERS = ["Chad", "Ryan"]
NEXT_ACTION_OWNERS = ENGINEERS + SALES_OWNERS + CUSTOMER_SUCCESS_MANAGERS
PSA_USERS = {
    "Chad": "01KKF7PVMWVPZR94AEQS16Y006",
    "Michael": "01KKF7TPZ18APSA2PF4JNX7PAS",
    "Gabriel": "01KKXX54ZETXXFPXSHNR06HA94",
    "Zach": "01KKVPJEXD1PW9D0X1VF8S8598",
    "Ryan": "01KKXT22MVQRM5R0TZV8X1922E",
    "Jack": "01KKF79JYR6K8B333BPSKCBNEP",
    "Matt": "01KPXEWW7F6CVFGFMC11QTSS3D",
    "Ryan Harris": "01M90YCS7ZFGKV1BA96TCVHZNM",
}
PSA_TICKET_TYPE_ID = 3
PSA_NEW_STATUS_ID = 1
PSA_COMPLETE_STATUS_ID = 4
PSA_PRIORITY_ID = 2

def psa_ticket_automation_enabled() -> bool:
    return os.getenv("REVIO_PSA_TICKET_AUTOMATION_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")

def revio_project_ticket_board() -> str:
    return os.getenv("REVIO_PSA_PROJECT_TICKET_BOARD", "Onboarding").strip() or "Onboarding"
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_PER_NOTE = 5
ALLOWED_ATTACHMENT_EXTENSIONS = {".png", ".jpg", ".jpeg", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".txt"}
INLINE_ATTACHMENT_TYPES = {"image/png", "image/jpeg", "application/pdf"}
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
GRAPH_API = "https://graph.microsoft.com/v1.0"
SIGNED_PROPOSAL_SUBJECT = re.compile(
    r'^[\"“](?P<customer>.+?)[\"”]\s+document has been completed by all participants\s*$',
    re.IGNORECASE,
)
logger = logging.getLogger("bullfrog.graph")
REVIO_PAYMENT_WEBHOOK_EVENTS = {
    "PAYMENT_CREATED", "PAYMENT_REAPPLIED", "PAYMENT_REVERSED",
    "PAYMENT_VOID", "PAYMENT_BOUNCED",
}
REVIO_PAYMENT_PROBLEM_EVENTS = {
    "PAYMENT_REVERSED", "PAYMENT_VOID", "PAYMENT_BOUNCED",
}

TEMPLATES = {
    "Webex Calling": [
        "Signed Proposal", "Internal Handoff", "Kickoff Call", "Call Flow", "User Spreadsheet",
        "LOA Document", "Customer CNAM Obtained", "Port Submitted", "Hardware Payment Check", "Hardware Ordered", "FOC Received", "Port Complete",
        "Hardware Delivered", "Devices Registered", "Users Added", "Go Live Follow Up", "Go Live", "Closeout",
    ],
    "Webex Calling + E-Fax": [
        "Signed Proposal", "Internal Handoff", "Kickoff Call", "Call Flow", "User Spreadsheet",
        "LOA Document", "Customer CNAM Obtained", "Port Submitted", "Hardware Payment Check", "Hardware Ordered", "FOC Received", "Port Complete",
        "Hardware Delivered", "Devices Registered", "Users Added", "E-Fax Requirements Confirmed",
        "E-Fax Number Inventory Complete", "E-Fax Port Submitted", "E-Fax Provisioned",
        "E-Fax Testing Complete", "E-Fax Training Complete", "Go Live Follow Up", "Go Live", "Closeout",
    ],
    "Webex Contact Center": [
        "Signed Proposal", "Internal Handoff", "Kickoff Call", "Call Flow", "User Spreadsheet",
        "Users Added", "Agent Setup", "Integrations", "Flow Build", "Testing", "Supervisor Training",
        "Go Live Follow Up", "Go Live", "Closeout",
    ],
    "Meraki": ["Signed Proposal", "Internal Handoff", "Kickoff Call", "Hardware Payment Check", "Hardware Ordered", "Hardware Delivered",
        "Devices Registered", "Network Design", "Configuration", "Staging", "Installation", "Validation",
        "Documentation", "Go Live Follow Up", "Closeout"],
    "Network": ["Signed Proposal", "Internal Handoff", "Kickoff Call", "Hardware Payment Check", "Hardware Ordered", "Hardware Delivered",
        "Devices Registered", "Network Design", "Configuration", "Installation", "Validation",
        "Documentation", "Go Live Follow Up", "Closeout"],
    "Other": ["Signed Proposal", "Internal Handoff", "Kickoff Call", "Planning", "Implementation",
        "Testing", "Customer Acceptance", "Go Live Follow Up", "Closeout"],
}

PHASE_TEMPLATES = {
    "Webex Calling": [
        {"name": "Planning & Handoff", "owner": "csm", "milestones": ["Signed Proposal", "Internal Handoff", "Kickoff Call"]},
        {"name": "Design & Discovery", "owner": "engineer", "milestones": ["Call Flow", "User Spreadsheet", "LOA Document"]},
        {"name": "Hardware & Provisioning", "owner": "engineer", "milestone_owners": {"Hardware Payment Check": "csm", "Hardware Ordered": "csm"}, "milestones": ["Hardware Payment Check", "Hardware Ordered", "Hardware Delivered", "Devices Registered", "Users Added"]},
        {"name": "Number Porting", "owner": "engineer", "milestones": ["Customer CNAM Obtained", "Port Submitted", "FOC Received", "Port Complete"]},
        {"name": "Go Live & Closeout", "owner": "csm", "milestones": ["Go Live Follow Up", "Go Live", "Closeout"]},
    ],
    "Webex Calling + E-Fax": [
        {"name": "Planning & Handoff", "owner": "csm", "milestones": ["Signed Proposal", "Internal Handoff", "Kickoff Call"]},
        {"name": "Design & Discovery", "owner": "engineer", "milestones": ["Call Flow", "User Spreadsheet", "LOA Document"]},
        {"name": "Hardware & Provisioning", "owner": "engineer", "milestone_owners": {"Hardware Payment Check": "csm", "Hardware Ordered": "csm"}, "milestones": ["Hardware Payment Check", "Hardware Ordered", "Hardware Delivered", "Devices Registered", "Users Added"]},
        {"name": "Number Porting", "owner": "engineer", "milestones": ["Customer CNAM Obtained", "Port Submitted", "FOC Received", "Port Complete"]},
        {"name": "E-Fax", "owner": "engineer", "milestones": ["E-Fax Requirements Confirmed", "E-Fax Number Inventory Complete", "E-Fax Port Submitted", "E-Fax Provisioned", "E-Fax Testing Complete", "E-Fax Training Complete"]},
        {"name": "Go Live & Closeout", "owner": "csm", "milestones": ["Go Live Follow Up", "Go Live", "Closeout"]},
    ],
    "Webex Contact Center": [
        {"name": "Planning & Handoff", "owner": "csm", "milestones": ["Signed Proposal", "Internal Handoff", "Kickoff Call"]},
        {"name": "Design", "owner": "engineer", "milestones": ["Call Flow", "User Spreadsheet"]},
        {"name": "Build & Integration", "owner": "engineer", "milestones": ["Users Added", "Agent Setup", "Integrations", "Flow Build"]},
        {"name": "Testing & Training", "owner": "engineer", "milestones": ["Testing", "Supervisor Training"]},
        {"name": "Go Live & Closeout", "owner": "csm", "milestones": ["Go Live Follow Up", "Go Live", "Closeout"]},
    ],
    "Meraki": [
        {"name": "Planning & Handoff", "owner": "csm", "milestones": ["Signed Proposal", "Internal Handoff", "Kickoff Call"]},
        {"name": "Hardware", "owner": "sales", "milestones": ["Hardware Payment Check", "Hardware Ordered", "Hardware Delivered"]},
        {"name": "Design & Configuration", "owner": "engineer", "milestones": ["Devices Registered", "Network Design", "Configuration", "Staging"]},
        {"name": "Deployment", "owner": "engineer", "milestones": ["Installation", "Validation", "Documentation"]},
        {"name": "Closeout", "owner": "csm", "milestones": ["Go Live Follow Up", "Closeout"]},
    ],
    "Network": [
        {"name": "Planning & Handoff", "owner": "csm", "milestones": ["Signed Proposal", "Internal Handoff", "Kickoff Call"]},
        {"name": "Hardware", "owner": "sales", "milestones": ["Hardware Payment Check", "Hardware Ordered", "Hardware Delivered"]},
        {"name": "Design & Configuration", "owner": "engineer", "milestones": ["Devices Registered", "Network Design", "Configuration"]},
        {"name": "Deployment", "owner": "engineer", "milestones": ["Installation", "Validation", "Documentation"]},
        {"name": "Closeout", "owner": "csm", "milestones": ["Go Live Follow Up", "Closeout"]},
    ],
    "Other": [
        {"name": "Planning & Handoff", "owner": "csm", "milestones": ["Signed Proposal", "Internal Handoff", "Kickoff Call", "Planning"]},
        {"name": "Delivery", "owner": "engineer", "milestones": ["Implementation", "Testing", "Customer Acceptance"]},
        {"name": "Closeout", "owner": "csm", "milestones": ["Go Live Follow Up", "Closeout"]},
    ],
}

WORK_ITEM_TEMPLATES = {
    "Webex Calling": [
        {"phase": "Planning & Handoff", "name": "Internal Handoff Meeting", "item_type": "Ticket", "owner": "sales", "hours": 1.0, "description": "Review signed scope, ownership, dependencies, and target dates with the Bullfrog delivery team."},
        {"phase": "Planning & Handoff", "name": "Customer Kickoff Call", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Hold the customer kickoff and confirm contacts, scope, schedule, and required inputs."},
        {"phase": "Planning & Handoff", "name": "Submit to FD", "item_type": "Ticket", "owner": "engineer", "description": "Submit the Calling project to FD and record the submission reference and any required follow-up."},
        {"phase": "Design & Discovery", "name": "Calling Design and Call Flow", "item_type": "Ticket", "owner": "engineer", "hours": 3.0, "description": "Document dial plan, calling features, auto attendants, queues, hours, caller ID, and emergency calling requirements."},
        {"phase": "Design & Discovery", "name": "Collect User and Porting Documents", "item_type": "Ticket", "owner": "csm", "hours": 1.5, "description": "Collect and validate the user spreadsheet, number inventory, LOA, CSR, and customer approvals."},
        {"phase": "Hardware & Provisioning", "name": "Order Hardware", "item_type": "Ticket", "owner": "sales", "hours": 1.0, "description": "Order the approved customer hardware after payment clearance and record the order confirmation."},
        {"phase": "Hardware & Provisioning", "name": "Track Hardware Shipment", "item_type": "Ticket", "owner": "csm", "hours": 0.5, "description": "Monitor the hardware shipment, record the tracking information, and keep the customer updated through delivery."},
        {"phase": "Hardware & Provisioning", "name": "Configure Users and Devices", "item_type": "Ticket", "owner": "engineer", "hours": 4.0, "description": "Provision users, workspaces, licenses, calling features, and device assignments."},
        {"phase": "Number Porting", "name": "Submit and Manage Number Port", "item_type": "Ticket", "owner": "engineer", "hours": 2.0, "description": "Submit number ports, manage rejects, record FOC, and validate port completion."},
        {"phase": "Go Live & Closeout", "name": "Customer Training", "item_type": "Task", "owner": "engineer", "hours": 1.0, "description": "Provide administrator and end-user training before go-live."},
        {"phase": "Go Live & Closeout", "name": "Go-Live Appointment", "item_type": "Task", "owner": "engineer", "hours": 2.0, "description": "Complete the scheduled cutover, testing, and customer validation."},
        {"phase": "Go Live & Closeout", "name": "Post-Go-Live Review", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Review service after go-live and capture outstanding items."},
        {"phase": "Go Live & Closeout", "name": "Documentation and Closeout", "item_type": "Ticket", "owner": "csm", "hours": 1.0, "description": "Complete documentation, acceptance, handoff, and project closeout."},
    ],
    "Webex Calling + E-Fax": [
        {"phase": "Planning & Handoff", "name": "Internal Handoff Meeting", "item_type": "Ticket", "owner": "sales", "hours": 1.0, "description": "Review signed scope, ownership, dependencies, and target dates with the Bullfrog delivery team."},
        {"phase": "Planning & Handoff", "name": "Customer Kickoff Call", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Hold the customer kickoff and confirm contacts, scope, schedule, and required inputs."},
        {"phase": "Planning & Handoff", "name": "Submit to FD", "item_type": "Ticket", "owner": "engineer", "description": "Submit the Calling project to FD and record the submission reference and any required follow-up."},
        {"phase": "Design & Discovery", "name": "Calling Design and Call Flow", "item_type": "Ticket", "owner": "engineer", "hours": 3.0, "description": "Document dial plan, calling features, auto attendants, queues, hours, caller ID, and emergency calling requirements."},
        {"phase": "Design & Discovery", "name": "Collect User and Porting Documents", "item_type": "Ticket", "owner": "csm", "hours": 1.5, "description": "Collect and validate the user spreadsheet, number inventory, LOA, CSR, and customer approvals."},
        {"phase": "Hardware & Provisioning", "name": "Order Hardware", "item_type": "Ticket", "owner": "sales", "hours": 1.0, "description": "Order the approved customer hardware after payment clearance and record the order confirmation."},
        {"phase": "Hardware & Provisioning", "name": "Track Hardware Shipment", "item_type": "Ticket", "owner": "csm", "hours": 0.5, "description": "Monitor the hardware shipment, record the tracking information, and keep the customer updated through delivery."},
        {"phase": "Hardware & Provisioning", "name": "Configure Users and Devices", "item_type": "Ticket", "owner": "engineer", "hours": 4.0, "description": "Provision users, workspaces, licenses, calling features, and device assignments."},
        {"phase": "Number Porting", "name": "Submit and Manage Number Port", "item_type": "Ticket", "owner": "engineer", "hours": 2.0, "description": "Submit number ports, manage rejects, record FOC, and validate port completion."},
        {"phase": "E-Fax", "name": "E-Fax Discovery and Design", "item_type": "Ticket", "owner": "engineer", "hours": 1.5, "description": "Confirm fax numbers, users, inbound delivery destinations, outbound permissions, retention, and porting requirements."},
        {"phase": "E-Fax", "name": "Configure E-Fax Users and Routing", "item_type": "Ticket", "owner": "engineer", "hours": 2.0, "description": "Provision E-Fax users, assign fax numbers, configure inbound routing, and validate outbound sender settings."},
        {"phase": "E-Fax", "name": "Submit and Manage E-Fax Number Port", "item_type": "Ticket", "owner": "engineer", "hours": 1.5, "description": "Submit E-Fax number ports, manage rejects and FOC, and confirm number activation."},
        {"phase": "E-Fax", "name": "E-Fax Testing and Customer Training", "item_type": "Task", "owner": "engineer", "hours": 1.0, "description": "Test inbound and outbound faxing with the customer and provide user training."},
        {"phase": "Go Live & Closeout", "name": "Customer Training", "item_type": "Task", "owner": "engineer", "hours": 1.0, "description": "Provide administrator and end-user training before go-live."},
        {"phase": "Go Live & Closeout", "name": "Go-Live Appointment", "item_type": "Task", "owner": "engineer", "hours": 2.0, "description": "Complete the scheduled cutover, testing, and customer validation."},
        {"phase": "Go Live & Closeout", "name": "Post-Go-Live Review", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Review service after go-live and capture outstanding items."},
        {"phase": "Go Live & Closeout", "name": "Documentation and Closeout", "item_type": "Ticket", "owner": "csm", "hours": 1.0, "description": "Complete documentation, acceptance, handoff, and project closeout."},
    ],
    "Webex Contact Center": [
        {"phase": "Planning & Handoff", "name": "Internal Handoff Meeting", "item_type": "Ticket", "owner": "sales", "hours": 1.0, "description": "Review scope, ownership, integrations, dependencies, and target dates."},
        {"phase": "Planning & Handoff", "name": "Customer Kickoff Call", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Confirm project scope, contacts, schedule, and required discovery inputs."},
        {"phase": "Design", "name": "Contact Center Discovery and Call Flow", "item_type": "Ticket", "owner": "engineer", "hours": 4.0, "description": "Document entry points, queues, teams, routing, IVR, hours, recording, and reporting requirements."},
        {"phase": "Build & Integration", "name": "Build Contact Center Configuration", "item_type": "Ticket", "owner": "engineer", "hours": 8.0, "description": "Configure users, agents, teams, queues, routing flows, desktop profiles, and required integrations."},
        {"phase": "Testing & Training", "name": "Customer Acceptance Testing", "item_type": "Ticket", "owner": "engineer", "hours": 3.0, "description": "Execute test cases and resolve issues before customer acceptance."},
        {"phase": "Testing & Training", "name": "Supervisor and Agent Training", "item_type": "Task", "owner": "engineer", "hours": 2.0, "description": "Deliver scheduled supervisor and agent training."},
        {"phase": "Go Live & Closeout", "name": "Go-Live Appointment", "item_type": "Task", "owner": "engineer", "hours": 2.0, "description": "Complete the scheduled production cutover and validation."},
        {"phase": "Go Live & Closeout", "name": "Post-Go-Live Review", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Review production results and outstanding issues."},
        {"phase": "Go Live & Closeout", "name": "Documentation and Closeout", "item_type": "Ticket", "owner": "csm", "hours": 1.0, "description": "Complete documentation, acceptance, handoff, and closeout."},
    ],
    "Meraki": [
        {"phase": "Planning & Handoff", "name": "Internal Handoff Meeting", "item_type": "Ticket", "owner": "sales", "hours": 1.0, "description": "Review scope, hardware, dependencies, and installation targets."},
        {"phase": "Planning & Handoff", "name": "Customer Kickoff Call", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Confirm contacts, topology, schedule, access, and required inputs."},
        {"phase": "Hardware", "name": "Order Hardware", "item_type": "Ticket", "owner": "sales", "hours": 1.0, "description": "Order the approved customer hardware after payment clearance and record the order confirmation."},
        {"phase": "Hardware", "name": "Track Hardware Shipment", "item_type": "Ticket", "owner": "csm", "hours": 0.5, "description": "Monitor the hardware shipment, record the tracking information, and keep the customer updated through delivery."},
        {"phase": "Design & Configuration", "name": "Network Design and Configuration", "item_type": "Ticket", "owner": "engineer", "hours": 5.0, "description": "Complete topology, VLAN, addressing, firewall, VPN, switching, and wireless configuration."},
        {"phase": "Design & Configuration", "name": "Register and Stage Devices", "item_type": "Ticket", "owner": "engineer", "hours": 3.0, "description": "Claim, register, update, configure, and stage Meraki equipment."},
        {"phase": "Deployment", "name": "Installation Appointment", "item_type": "Task", "owner": "engineer", "hours": 4.0, "description": "Perform the scheduled onsite or remote deployment."},
        {"phase": "Deployment", "name": "Validation and Documentation", "item_type": "Ticket", "owner": "engineer", "hours": 2.0, "description": "Validate connectivity and services, resolve issues, and complete documentation."},
        {"phase": "Closeout", "name": "Customer Follow-Up", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Review the completed deployment with the customer."},
        {"phase": "Closeout", "name": "Project Closeout", "item_type": "Ticket", "owner": "csm", "hours": 1.0, "description": "Complete acceptance, internal handoff, and closeout."},
    ],
    "Network": [
        {"phase": "Planning & Handoff", "name": "Internal Handoff Meeting", "item_type": "Ticket", "owner": "sales", "hours": 1.0, "description": "Review scope, hardware, dependencies, and installation targets."},
        {"phase": "Planning & Handoff", "name": "Customer Kickoff Call", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Confirm contacts, topology, schedule, access, and required inputs."},
        {"phase": "Hardware", "name": "Order Hardware", "item_type": "Ticket", "owner": "sales", "hours": 1.0, "description": "Order the approved customer hardware after payment clearance and record the order confirmation."},
        {"phase": "Hardware", "name": "Track Hardware Shipment", "item_type": "Ticket", "owner": "csm", "hours": 0.5, "description": "Monitor the hardware shipment, record the tracking information, and keep the customer updated through delivery."},
        {"phase": "Design & Configuration", "name": "Network Design and Configuration", "item_type": "Ticket", "owner": "engineer", "hours": 5.0, "description": "Complete network design, addressing, security, switching, wireless, and configuration work."},
        {"phase": "Deployment", "name": "Installation Appointment", "item_type": "Task", "owner": "engineer", "hours": 4.0, "description": "Perform the scheduled onsite or remote deployment."},
        {"phase": "Deployment", "name": "Validation and Documentation", "item_type": "Ticket", "owner": "engineer", "hours": 2.0, "description": "Validate the deployment, resolve issues, and complete documentation."},
        {"phase": "Closeout", "name": "Customer Follow-Up", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Review the completed deployment with the customer."},
        {"phase": "Closeout", "name": "Project Closeout", "item_type": "Ticket", "owner": "csm", "hours": 1.0, "description": "Complete acceptance, internal handoff, and closeout."},
    ],
    "Other": [
        {"phase": "Planning & Handoff", "name": "Internal Handoff Meeting", "item_type": "Ticket", "owner": "sales", "hours": 1.0, "description": "Review scope, ownership, dependencies, and target dates."},
        {"phase": "Planning & Handoff", "name": "Customer Kickoff Call", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Confirm customer contacts, scope, schedule, and inputs."},
        {"phase": "Delivery", "name": "Project Delivery Work", "item_type": "Ticket", "owner": "engineer", "hours": 4.0, "description": "Complete the technical implementation and testing work."},
        {"phase": "Closeout", "name": "Customer Follow-Up", "item_type": "Task", "owner": "csm", "hours": 1.0, "description": "Review the completed work with the customer."},
        {"phase": "Closeout", "name": "Project Closeout", "item_type": "Ticket", "owner": "csm", "hours": 1.0, "description": "Complete documentation, acceptance, and closeout."},
    ],
}

def custom_template_phases(db: Session, project_type: str) -> list[dict] | None:
    template = db.scalar(
        select(CustomProjectTemplate).where(CustomProjectTemplate.name == project_type)
    )
    if not template:
        return None
    try:
        phases = json.loads(template.phases_json)
    except (TypeError, ValueError):
        return None
    return [
        {
            "name": str(phase.get("name") or "").strip(),
            "owner": str(phase.get("owner_role") or phase.get("owner") or "engineer").strip(),
            "milestones": [str(name).strip() for name in phase.get("milestones", []) if str(name).strip()],
            "work_items": [
                {
                    "name": str(work.get("name") or "").strip(),
                    "item_type": str(work.get("item_type") or "Ticket").strip().title(),
                    "owner": str(work.get("owner_role") or work.get("owner") or "engineer").strip().lower(),
                    "hours": work.get("estimated_hours"),
                    "description": str(work.get("description") or "").strip() or None,
                }
                for work in phase.get("work_items", [])
                if str(work.get("name") or "").strip()
            ],
        }
        for phase in phases
        if str(phase.get("name") or "").strip()
    ]

def project_phase_definitions(project_type: str, db: Session | None = None) -> list[dict]:
    if project_type in PHASE_TEMPLATES:
        return PHASE_TEMPLATES[project_type]
    custom = custom_template_phases(db, project_type) if db else None
    return custom or PHASE_TEMPLATES["Other"]

def project_template_milestones(project_type: str, db: Session) -> list[tuple[str, str]]:
    return [
        (milestone, phase["name"])
        for phase in project_phase_definitions(project_type, db)
        for milestone in phase["milestones"]
    ]

def project_work_definitions(project_type: str, db: Session) -> list[dict]:
    if project_type in WORK_ITEM_TEMPLATES:
        return WORK_ITEM_TEMPLATES[project_type]
    definitions = []
    for phase in project_phase_definitions(project_type, db):
        for work in phase.get("work_items", []):
            definitions.append({
                "phase": phase["name"],
                "name": work["name"],
                "item_type": work.get("item_type", "Ticket"),
                "owner": work.get("owner", phase.get("owner", "engineer")),
                "hours": work.get("hours"),
                "description": work.get("description"),
            })
    return definitions

def work_item_assignee(project: Project, owner_role: str) -> str | None:
    if owner_role == "csm":
        return project.technical_manager
    if owner_role == "sales":
        return project.sales_owner or project.technical_manager
    return project.engineer or project.technical_manager

def project_work_owner_role(phase_name: str, item_name: str = "") -> str:
    normalized_phase = (phase_name or "").strip().casefold()
    normalized_item = (item_name or "").strip().casefold()
    if "internal handoff" in normalized_item:
        return "sales"
    engineer_phase = any(
        keyword in normalized_phase
        for keyword in ("design", "discover", "number port", "e-fax")
    )
    engineer_item = "configure users and devices" in normalized_item or normalized_item == "submit to fd"
    return "engineer" if engineer_phase or engineer_item else "csm"

def project_work_template_key(definition: dict) -> str:
    raw = f"{definition['phase']}::{definition['item_type']}::{definition['name']}"
    return re.sub(r"[^a-z0-9]+", "-", raw.casefold()).strip("-")[:180]

def add_project_work_items(db: Session, project: Project):
    existing_items = list(db.scalars(
        select(ProjectWorkItem).where(ProjectWorkItem.project_id == project.id)
    ).all())
    existing = {item.template_key: item for item in existing_items}
    existing_by_name = {
        (item.phase_name.strip().casefold(), item.name.strip().casefold()): item
        for item in existing_items
    }
    for definition in project_work_definitions(project.project_type, db):
        template_key = project_work_template_key(definition)
        owner_role = project_work_owner_role(definition["phase"], definition["name"])
        assignee = project.engineer if definition["name"] == "Submit to FD" else work_item_assignee(project, owner_role)
        identity = (definition["phase"].strip().casefold(), definition["name"].strip().casefold())
        current = existing.get(template_key) or existing_by_name.get(identity)
        if current:
            if current.item_type != definition["item_type"]:
                # Tasks and tickets are separate Rev PSA objects. Reset the old
                # linkage so the next work sync creates the newly requested type.
                current.revio_item_id = None
                current.revio_work_item_id = None
                current.revio_phase_id = None
                current.status = "Planned"
                current.sync_error = None
                current.synced_at = None
            current.template_key = template_key
            current.phase_name = definition["phase"]
            current.name = definition["name"]
            current.item_type = definition["item_type"]
            current.owner_role = owner_role
            current.assignee_name = assignee
            current.description = definition.get("description")
            current.estimated_hours = definition.get("hours")
            existing[template_key] = current
            existing_by_name[identity] = current
            continue
        item = ProjectWorkItem(
            project_id=project.id,
            template_key=template_key,
            phase_name=definition["phase"],
            name=definition["name"],
            item_type=definition["item_type"],
            owner_role=owner_role,
            assignee_name=assignee,
            description=definition.get("description"),
            estimated_hours=definition.get("hours"),
        )
        db.add(item)
        existing[template_key] = item
        existing_by_name[identity] = item

def ensure_project_work_items():
    db = SessionLocal()
    try:
        projects = list(db.scalars(select(Project).where(Project.stage != "Complete")).all())
        for project in projects:
            add_project_work_items(db, project)
        db.commit()
    finally:
        db.close()

def milestone_phase_info(
    project_type: str, milestone_name: str, db: Session | None = None
) -> tuple[str, str]:
    for phase in project_phase_definitions(project_type, db):
        if milestone_name in phase["milestones"]:
            return phase["name"], phase["owner"]
    return "Additional", "engineer"

def ensure_project_phase_names():
    db = SessionLocal()
    try:
        projects = list(db.scalars(project_query()).unique().all())
        changed = False
        for project in projects:
            for milestone in project.milestones:
                if not milestone.phase_name:
                    milestone.phase_name = milestone_phase_info(project.project_type, milestone.name, db)[0]
                    changed = True
        if changed:
            db.commit()
    finally:
        db.close()

WORKFLOW_MILESTONES = {
    "Webex Calling": ["Signed Proposal", "Kickoff Call", "LOA Document", "Customer CNAM Obtained", "FOC Received", "Port Complete",
                      "Hardware Payment Check", "Hardware Ordered", "Hardware Delivered", "User Spreadsheet"],
    "Webex Calling + E-Fax": ["Signed Proposal", "Kickoff Call", "LOA Document", "Customer CNAM Obtained", "FOC Received", "Port Complete",
                             "Hardware Payment Check", "Hardware Ordered", "Hardware Delivered", "User Spreadsheet"],
    "Webex Contact Center": ["Signed Proposal", "Kickoff Call", "User Spreadsheet"],
    "Meraki": ["Signed Proposal", "Kickoff Call", "Hardware Payment Check", "Hardware Ordered", "Hardware Delivered"],
    "Network": ["Signed Proposal", "Kickoff Call", "Hardware Payment Check", "Hardware Ordered", "Hardware Delivered"],
    "Other": ["Signed Proposal", "Kickoff Call"],
}

def project_query():
    return select(Project).options(
        selectinload(Project.milestones),
        selectinload(Project.work_items),
        selectinload(Project.notes).selectinload(ProjectNote.attachments),
        selectinload(Project.contacts),
        selectinload(Project.activities),
    )

FIELD_LABELS = {
    "customer": "Customer", "customer_id": "Rev PSA Customer ID", "quote_id": "Rev.io Quote ID", "revio_project_id": "Rev PSA Project ID", "project_name": "Project name", "project_type": "Project type",
    "technical_manager": "Customer Success Manager", "engineer": "Assigned Engineer",
    "sales_owner": "Sales Owner", "stage": "Stage", "risk": "Risk", "priority": "Priority",
    "start_date": "Start date", "target_date": "Target go-live", "project_budget": "Project budget",
    "budget_hours": "Budget hours", "estimated_hours": "Estimated hours", "is_billable": "Billable",
    "project_notes": "Rev PSA notes", "revio_project_status_id": "Rev PSA status",
    "revio_project_priority_id": "Rev PSA priority", "next_action": "Next action",
    "next_action_owner": "Next action owner", "next_action_due": "Next action due",
    "blocked": "Blocked", "blocker": "Blocker", "scope": "Scope",
}

def activity_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)

def current_actor(request: Request) -> tuple[str, str | None]:
    user = request.session.get("user") or {}
    return user.get("name", "Unknown user"), user.get("email")

def record_activity(
    db: Session, project_id: int, request: Request, action: str, description: str,
    field_name: str | None = None, old_value=None, new_value=None,
):
    actor_name, actor_email = current_actor(request)
    db.add(ProjectActivity(
        project_id=project_id, actor_name=actor_name, actor_email=actor_email,
        action=action, field_name=field_name,
        old_value=activity_value(old_value) if old_value is not None else None,
        new_value=activity_value(new_value) if new_value is not None else None,
        description=description,
    ))

def seed_database():
    db = SessionLocal()
    try:
        # One-time compatibility cleanup for projects created before the
        # Technical Manager field became Customer Success Manager.
        for project in db.scalars(select(Project).where(Project.technical_manager == "Mike")):
            project.technical_manager = "Chad"
        db.commit()
        if db.scalar(select(Project.id).limit(1)):
            return
        today = date.today()
        examples = [
            Project(customer="ABC Manufacturing", project_name="Webex Calling Deployment",
                project_type="Webex Calling", engineer="Chris", sales_owner="John",
                stage="Implementation", risk="Yellow", priority="High", target_date=today + timedelta(days=12),
                next_action="Resolve porting issue and confirm FOC", next_action_owner="Mike",
                next_action_due=today + timedelta(days=1), blocked=True, blocker="Waiting for carrier FOC",
                scope="Deploy Webex Calling for 62 users across two locations."),
            Project(customer="Smith Dental", project_name="Contact Center Launch",
                project_type="Webex Contact Center", engineer="Dan", sales_owner="Sarah",
                stage="Waiting on Customer", risk="Red", priority="Critical", target_date=today + timedelta(days=6),
                next_action="Receive approved call flow", next_action_owner="Customer",
                next_action_due=today - timedelta(days=1), blocked=True, blocker="Call flow approval outstanding",
                scope="New contact center with voice queues, recording, and supervisor reporting."),
            Project(customer="Acme Corporation", project_name="Meraki Network Refresh",
                project_type="Meraki", engineer="Chris", sales_owner="John",
                stage="Ready to Schedule", risk="Green", target_date=today + timedelta(days=24),
                next_action="Confirm installation date", next_action_owner="Customer",
                next_action_due=today + timedelta(days=4), scope="MX, MS, and MR refresh at headquarters."),
        ]
        for project in examples:
            db.add(project)
            db.flush()
            for name in TEMPLATES[project.project_type]:
                db.add(Milestone(project_id=project.id, name=name, phase_name=milestone_phase_info(project.project_type, name)[0]))
        db.commit()
    finally:
        db.close()

def graph_configured() -> bool:
    return all(os.getenv(key) for key in ("MS_TENANT_ID", "MS_CLIENT_ID", "MS_CLIENT_SECRET", "MS_INTAKE_MAILBOX"))

def graph_notification_url() -> str | None:
    base_url = (os.getenv("APP_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
    return f"{base_url}/api/graph/notifications" if base_url else None

async def graph_access_token(client: httpx.AsyncClient) -> str:
    tenant = quote(os.environ["MS_TENANT_ID"], safe="")
    response = await client.post(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data={
            "client_id": os.environ["MS_CLIENT_ID"],
            "client_secret": os.environ["MS_CLIENT_SECRET"],
            "scope": GRAPH_SCOPE,
            "grant_type": "client_credentials",
        },
    )
    response.raise_for_status()
    return response.json()["access_token"]


def order_graph_credentials() -> tuple[str | None, str | None, str | None]:
    """Return dedicated Orders-monitor credentials, falling back to the shared Graph app."""
    return (
        os.getenv("ORDER_GRAPH_TENANT_ID") or os.getenv("MS_TENANT_ID"),
        os.getenv("ORDER_GRAPH_CLIENT_ID") or os.getenv("MS_CLIENT_ID"),
        os.getenv("ORDER_GRAPH_CLIENT_SECRET") or os.getenv("MS_CLIENT_SECRET"),
    )


def order_graph_configured() -> bool:
    return all(order_graph_credentials())


async def order_graph_access_token(client: httpx.AsyncClient) -> str:
    tenant_id, client_id, client_secret = order_graph_credentials()
    if not all((tenant_id, client_id, client_secret)):
        raise RuntimeError("Microsoft Graph credentials for the Orders monitor are not configured")
    tenant = quote(str(tenant_id), safe="")
    response = await client.post(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": GRAPH_SCOPE,
            "grant_type": "client_credentials",
        },
    )
    response.raise_for_status()
    return response.json()["access_token"]

def graph_received_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    except ValueError:
        return None

def is_project_intake_subject(subject: str | None) -> bool:
    """Only explicit new-project emails enter intake; replies and forwards stay out."""
    return isinstance(subject, str) and subject.strip().casefold() == "new project"


def store_graph_message(db: Session, message: dict) -> bool:
    if not is_project_intake_subject(message.get("subject")):
        return False
    graph_id = str(message.get("id") or "").strip()
    internet_id = str(message.get("internetMessageId") or "").strip()
    unique_id = internet_id or graph_id
    if not unique_id or db.scalar(select(IntakeEmail.id).where(IntakeEmail.message_id == unique_id)):
        return False
    sender = ((message.get("from") or {}).get("emailAddress") or {})
    body = message.get("body") or {}
    db.add(IntakeEmail(
        message_id=unique_id,
        sender_name=sender.get("name"),
        sender_email=sender.get("address"),
        subject=str(message.get("subject") or "(No subject)")[:500],
        body=body.get("content") or message.get("bodyPreview"),
        received_at=graph_received_datetime(message.get("receivedDateTime")),
    ))
    return True

async def graph_sync_recent_messages(limit: int = 50) -> int:
    if not graph_configured():
        raise RuntimeError("Microsoft Graph is not configured")
    mailbox = quote(os.environ["MS_INTAKE_MAILBOX"], safe="")
    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await graph_access_token(client)
        response = await client.get(
            f"{GRAPH_API}/users/{mailbox}/mailFolders/inbox/messages",
            headers={"Authorization": f"Bearer {token}"},
            params={
                "$select": "id,internetMessageId,subject,from,body,bodyPreview,receivedDateTime",
                "$orderby": "receivedDateTime desc",
                "$top": str(max(1, min(limit, 100))),
            },
        )
        response.raise_for_status()
        messages = response.json().get("value", [])
    db = SessionLocal()
    try:
        added = sum(1 for message in messages if store_graph_message(db, message))
        db.commit()
        return added
    finally:
        db.close()

async def graph_fetch_messages(message_ids: list[str]):
    if not graph_configured() or not message_ids:
        return
    mailbox = quote(os.environ["MS_INTAKE_MAILBOX"], safe="")
    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await graph_access_token(client)
        messages = []
        for message_id in dict.fromkeys(message_ids):
            response = await client.get(
                f"{GRAPH_API}/users/{mailbox}/messages/{quote(message_id, safe='')}",
                headers={"Authorization": f"Bearer {token}"},
                params={"$select": "id,internetMessageId,subject,from,body,bodyPreview,receivedDateTime"},
            )
            if response.status_code == 404:
                continue
            response.raise_for_status()
            messages.append(response.json())
    db = SessionLocal()
    try:
        for message in messages:
            store_graph_message(db, message)
        db.commit()
    finally:
        db.close()

async def ensure_graph_subscription():
    notification_url = graph_notification_url()
    if not graph_configured() or not notification_url or not os.getenv("INTAKE_WEBHOOK_SECRET"):
        return
    mailbox = quote(os.environ["MS_INTAKE_MAILBOX"], safe="")
    resource = f"/users/{mailbox}/mailFolders('Inbox')/messages"
    now = datetime.now(timezone.utc)
    expiration = now + timedelta(days=3)
    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await graph_access_token(client)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        current = await client.get(f"{GRAPH_API}/subscriptions", headers=headers)
        current.raise_for_status()
        matches = [item for item in current.json().get("value", [])
                   if item.get("notificationUrl") == notification_url and item.get("resource", "").lower() == resource.lower()]
        if matches:
            item = matches[0]
            expires = datetime.fromisoformat(item["expirationDateTime"].replace("Z", "+00:00"))
            if expires > now + timedelta(hours=36):
                return
            response = await client.patch(
                f"{GRAPH_API}/subscriptions/{quote(item['id'], safe='')}",
                headers=headers, json={"expirationDateTime": expiration.isoformat().replace("+00:00", "Z")},
            )
        else:
            response = await client.post(
                f"{GRAPH_API}/subscriptions", headers=headers,
                json={
                    "changeType": "created", "notificationUrl": notification_url,
                    "resource": resource,
                    "expirationDateTime": expiration.isoformat().replace("+00:00", "Z"),
                    "clientState": os.environ["INTAKE_WEBHOOK_SECRET"],
                },
            )
        response.raise_for_status()

async def graph_subscription_maintenance():
    while True:
        try:
            await ensure_graph_subscription()
        except Exception:
            logger.exception("Unable to create or renew Microsoft Graph subscription")
        await asyncio.sleep(12 * 60 * 60)


def order_monitor_mailboxes() -> list[str]:
    raw = os.getenv(
        "ORDER_MONITOR_MAILBOXES", "jack@bullfrog.net,matthew@bullfrog.net"
    )
    return list(dict.fromkeys(
        value.strip().lower() for value in raw.split(",") if value.strip()
    ))


def signed_proposal_customer(subject: str | None) -> str | None:
    match = SIGNED_PROPOSAL_SUBJECT.match(str(subject or "").strip())
    if not match:
        return None
    customer = " ".join(match.group("customer").split()).strip()
    return customer[:255] or None


def order_monitor_baseline_key(mailbox: str) -> str:
    digest = hashlib.sha256(mailbox.lower().encode("utf-8")).hexdigest()[:20]
    return f"order_folder_baseline:{digest}"


def order_sales_owner(mailbox: str) -> str:
    owners = {
        "jack@bullfrog.net": "Jack Harris",
        "matthew@bullfrog.net": "Matthew Petrusha",
    }
    normalized = mailbox.strip().lower()
    return owners.get(normalized, normalized.split("@", 1)[0].replace(".", " ").title())


def readable_file_size(value) -> str:
    try:
        size = max(0, int(value or 0))
    except (TypeError, ValueError):
        size = 0
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def signed_proposal_notification_body(
    notification: OrderFolderNotification, attachments: list[dict]
) -> str:
    if notification.received_at:
        timezone_name = os.getenv("ORDER_NOTIFICATION_TIMEZONE", "America/New_York")
        received_at = notification.received_at.replace(tzinfo=timezone.utc).astimezone(
            ZoneInfo(timezone_name)
        )
        received = received_at.strftime("%B %d, %Y at %I:%M %p %Z")
    else:
        received = "Unknown"
    sender = html.escape(notification.source_sender_name or "Unknown sender")
    if notification.source_sender_email:
        sender = f"{sender} &lt;{html.escape(notification.source_sender_email)}&gt;"
    attachment_items = [
        f"<li><strong>{html.escape(str(item.get('name') or 'Unnamed attachment'))}</strong> "
        f"({html.escape(str(item.get('contentType') or 'unknown type'))}, "
        f"{readable_file_size(item.get('size'))})</li>"
        for item in attachments
        if not item.get("isInline")
    ]
    attachments_html = (
        f"<ul>{''.join(attachment_items)}</ul>"
        if attachment_items
        else ("Attachment(s) were reported, but their details were unavailable."
              if notification.has_attachments else "None reported")
    )
    source_details = (notification.source_body or "No completion-email details were available.").strip()
    source_details = source_details[:12000]
    return (
        "<h2 style=\"margin-bottom:8px\">Signed Proposal Received</h2>"
        f"<p><strong>{html.escape(notification.customer_name)}</strong> has completed a proposal.</p>"
        "<table style=\"border-collapse:collapse;max-width:760px\">"
        f"<tr><td style=\"padding:5px 14px 5px 0\"><strong>Proposal / customer</strong></td>"
        f"<td>{html.escape(notification.customer_name)}</td></tr>"
        f"<tr><td style=\"padding:5px 14px 5px 0\"><strong>Sales owner</strong></td>"
        f"<td>{html.escape(order_sales_owner(notification.mailbox))}</td></tr>"
        f"<tr><td style=\"padding:5px 14px 5px 0\"><strong>Signed email received</strong></td>"
        f"<td>{html.escape(received)}</td></tr>"
        f"<tr><td style=\"padding:5px 14px 5px 0\"><strong>Original sender</strong></td>"
        f"<td>{sender}</td></tr>"
        f"<tr><td style=\"padding:5px 14px 5px 0\"><strong>Original subject</strong></td>"
        f"<td>{html.escape(notification.subject)}</td></tr>"
        f"<tr><td style=\"padding:5px 14px 5px 0\"><strong>Source mailbox</strong></td>"
        f"<td>{html.escape(notification.mailbox)}</td></tr>"
        "</table>"
        "<h3 style=\"margin-bottom:6px\">Attachments</h3>"
        f"{attachments_html}"
        "<h3 style=\"margin-bottom:6px\">Completion email details</h3>"
        f"<div style=\"white-space:pre-wrap;border-left:3px solid #8bc53f;padding:10px 14px;\">"
        f"{html.escape(source_details)}</div>"
        "<p><strong>Next step:</strong> Review the signed proposal and start Rev PSA project intake.</p>"
    )


async def graph_order_folder_messages(
    client: httpx.AsyncClient, token: str, mailbox: str, limit: int = 50
) -> list[dict]:
    headers = {"Authorization": f"Bearer {token}"}
    folder_name = os.getenv("ORDER_MONITOR_FOLDER", "Orders").strip() or "Orders"
    escaped_folder_name = folder_name.replace("'", "''")
    folder = None
    folder_params = {
        "$select": "id,displayName",
        "$filter": f"displayName eq '{escaped_folder_name}'",
        "$top": "10",
    }
    folder_paths = (
        "mailFolders",
        "mailFolders/inbox/childFolders",
    )
    for folder_path in folder_paths:
        response = await client.get(
            f"{GRAPH_API}/users/{quote(mailbox, safe='')}/{folder_path}",
            headers=headers,
            params=folder_params,
        )
        response.raise_for_status()
        folders = response.json().get("value", [])
        folder = next(
            (
                item for item in folders
                if str(item.get("displayName") or "").casefold() == folder_name.casefold()
            ),
            None,
        )
        if folder:
            break
    if not folder or not folder.get("id"):
        raise RuntimeError(
            f'{mailbox} does not have a top-level or Inbox child folder named "{folder_name}"'
        )
    response = await client.get(
        f"{GRAPH_API}/users/{quote(mailbox, safe='')}/mailFolders/{quote(str(folder['id']), safe='')}/messages",
        headers={**headers, "Prefer": 'outlook.body-content-type="text"'},
        params={
            "$select": "id,internetMessageId,subject,receivedDateTime,from,body,bodyPreview,hasAttachments",
            "$orderby": "receivedDateTime desc",
            "$top": str(max(1, min(limit, 100))),
        },
    )
    response.raise_for_status()
    return [item for item in response.json().get("value", []) if isinstance(item, dict)]


async def graph_order_message_attachments(mailbox: str, message_id: str) -> list[dict]:
    if not message_id:
        return []
    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await order_graph_access_token(client)
        response = await client.get(
            f"{GRAPH_API}/users/{quote(mailbox, safe='')}/messages/"
            f"{quote(message_id, safe='')}/attachments",
            headers={"Authorization": f"Bearer {token}"},
            params={"$select": "id,name,contentType,size,isInline", "$top": "50"},
        )
        response.raise_for_status()
        return [item for item in response.json().get("value", []) if isinstance(item, dict)]


async def sync_order_folder_notifications() -> dict:
    if not order_graph_configured():
        raise RuntimeError("Microsoft Graph credentials for the Orders monitor are not configured")
    mailboxes = order_monitor_mailboxes()
    fetched: dict[str, list[dict]] = {}
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await order_graph_access_token(client)
        for mailbox in mailboxes:
            try:
                fetched[mailbox] = await graph_order_folder_messages(client, token, mailbox)
            except (httpx.HTTPError, RuntimeError) as exc:
                errors.append(f"{mailbox}: {exc}")

    discovered = 0
    baselined = 0
    sent = 0
    db = SessionLocal()
    try:
        for mailbox, messages in fetched.items():
            baseline_key = order_monitor_baseline_key(mailbox)
            first_run = db.get(IntegrationSyncState, baseline_key) is None
            for message in reversed(messages):
                customer = signed_proposal_customer(message.get("subject"))
                message_id = str(message.get("id") or "").strip()
                if not customer or not message_id:
                    continue
                existing = db.scalar(select(OrderFolderNotification).where(
                    OrderFolderNotification.mailbox == mailbox,
                    OrderFolderNotification.message_id == message_id,
                ))
                if existing:
                    continue
                source_sender = ((message.get("from") or {}).get("emailAddress") or {})
                source_body = (message.get("body") or {}).get("content") or message.get("bodyPreview")
                db.add(OrderFolderNotification(
                    mailbox=mailbox,
                    message_id=message_id,
                    internet_message_id=str(message.get("internetMessageId") or "") or None,
                    customer_name=customer,
                    subject=str(message.get("subject") or "")[:500],
                    source_sender_name=str(source_sender.get("name") or "")[:200] or None,
                    source_sender_email=str(source_sender.get("address") or "")[:320] or None,
                    source_body=str(source_body or "")[:12000] or None,
                    has_attachments=bool(message.get("hasAttachments")),
                    received_at=graph_received_datetime(message.get("receivedDateTime")),
                    status="Baselined" if first_run else "Pending",
                ))
                if first_run:
                    baselined += 1
                else:
                    discovered += 1
            if first_run:
                db.add(IntegrationSyncState(
                    key=baseline_key,
                    value=json.dumps({"created_at": datetime.utcnow().isoformat(), "mailbox": mailbox}),
                ))
        db.commit()

        pending = list(db.scalars(select(OrderFolderNotification).where(
            OrderFolderNotification.status.in_(("Pending", "Retry"))
        ).order_by(OrderFolderNotification.received_at.asc().nullsfirst())).all())
        recipient = os.getenv("ORDER_NOTIFICATION_RECIPIENT", "chad@bullfrog.net").strip()
        sender = os.getenv("ORDER_NOTIFICATION_SENDER", "projectintake@bullfrog.net").strip()
        if not recipient or not sender:
            raise RuntimeError("The signed-proposal notification sender or recipient is not configured")
        for notification in pending:
            try:
                attachments = []
                if notification.has_attachments:
                    try:
                        attachments = await graph_order_message_attachments(
                            notification.mailbox, notification.message_id
                        )
                    except (httpx.HTTPError, RuntimeError) as exc:
                        logger.warning(
                            "Unable to load signed-proposal attachment metadata for %s: %s",
                            notification.id,
                            exc,
                        )
                body = signed_proposal_notification_body(notification, attachments)
                await graph_send_project_notification(
                    recipient,
                    f"Proposal Signed — {notification.customer_name}",
                    body,
                    sender=sender,
                    use_order_credentials=True,
                )
                notification.status = "Sent"
                notification.email_sent_at = datetime.utcnow()
                notification.last_error = None
                sent += 1
            except (httpx.HTTPError, RuntimeError) as exc:
                notification.status = "Retry"
                notification.last_error = str(exc)[:2000]
            db.commit()
        return {
            "mailboxes": mailboxes,
            "discovered": discovered,
            "baselined": baselined,
            "sent": sent,
            "errors": errors,
        }
    finally:
        db.close()


async def order_folder_notification_maintenance():
    interval = max(60, int(os.getenv("ORDER_MONITOR_SECONDS", "300")))
    while True:
        try:
            result = await sync_order_folder_notifications()
            if result.get("sent"):
                logger.info("Sent %s signed-proposal notification(s) to Chad", result["sent"])
            if result.get("errors"):
                logger.warning("Order folder monitor warnings: %s", " | ".join(result["errors"]))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unable to monitor signed-proposal Orders folders")
        await asyncio.sleep(interval)

def ensure_database_schema():
    # create_all handles fresh databases; this small compatibility migration
    # adds Customer ID to existing Render PostgreSQL databases.
    columns = {column["name"] for column in inspect(engine).get_columns("projects")}
    if "customer_id" not in columns:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE projects ADD COLUMN customer_id VARCHAR(50)"))
    if "quote_id" not in columns:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE projects ADD COLUMN quote_id VARCHAR(50)"))
    project_additions = {
        "dids": "TEXT",
        "fax_numbers": "TEXT",
        "revio_project_id": "VARCHAR(50)",
        "revio_project_status_id": "INTEGER",
        "revio_project_priority_id": "INTEGER",
        "revio_sync_status": "VARCHAR(40) DEFAULT 'Not Created'",
        "revio_sync_error": "TEXT",
        "revio_synced_at": "TIMESTAMP",
        "start_date": "DATE",
        "project_budget": "DOUBLE PRECISION",
        "budget_hours": "DOUBLE PRECISION",
        "original_labor_budget_json": "TEXT",
        "estimated_hours": "DOUBLE PRECISION",
        "is_billable": "BOOLEAN DEFAULT TRUE",
        "project_notes": "TEXT",
    }
    for column_name, column_type in project_additions.items():
        if column_name not in columns:
            with engine.begin() as connection:
                connection.execute(text(f"ALTER TABLE projects ADD COLUMN {column_name} {column_type}"))
    milestone_columns = {column["name"] for column in inspect(engine).get_columns("milestones")}
    milestone_additions = {
        "revio_milestone_id": "VARCHAR(50)",
        "revio_phase_id": "VARCHAR(50)",
        "phase_name": "VARCHAR(120)",
        "start_date": "DATE",
        "end_date": "DATE",
    }
    for column_name, column_type in milestone_additions.items():
        if column_name not in milestone_columns:
            with engine.begin() as connection:
                connection.execute(text(f"ALTER TABLE milestones ADD COLUMN {column_name} {column_type}"))
    intake_columns = {column["name"] for column in inspect(engine).get_columns("intake_emails")}
    intake_additions = {
        "sales_details_json": "TEXT",
        "submission_hash": "VARCHAR(64)",
        "source_type": "VARCHAR(40)",
        "customer_id": "VARCHAR(50)",
        "customer_name": "VARCHAR(255)",
        "quote_id": "VARCHAR(100)",
        "sales_owner": "VARCHAR(200)",
    }
    for column_name, column_type in intake_additions.items():
        if column_name not in intake_columns:
            with engine.begin() as connection:
                connection.execute(text(f"ALTER TABLE intake_emails ADD COLUMN {column_name} {column_type}"))
    order_notification_columns = {
        column["name"] for column in inspect(engine).get_columns("order_folder_notifications")
    }
    order_notification_additions = {
        "source_sender_name": "VARCHAR(200)",
        "source_sender_email": "VARCHAR(320)",
        "source_body": "TEXT",
        "has_attachments": "BOOLEAN DEFAULT FALSE",
    }
    for column_name, column_type in order_notification_additions.items():
        if column_name not in order_notification_columns:
            with engine.begin() as connection:
                connection.execute(text(
                    f"ALTER TABLE order_folder_notifications ADD COLUMN {column_name} {column_type}"
                ))

def revio_configured() -> bool:
    return bool(os.getenv("REVIO_API_KEY", "").strip())

def revio_records(payload) -> list[dict]:
    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("items", "customers", "quotes", "records", "results", "milestones", "data"):
            items = data.get(key)
            if isinstance(items, list):
                return [item for item in items if isinstance(item, dict)]
    return []

def revio_value(item: dict, *keys):
    lowered = {str(key).lower(): value for key, value in item.items()}
    for key in keys:
        value = item.get(key)
        if value not in (None, ""):
            return value
        value = lowered.get(key.lower())
        if value not in (None, ""):
            return value
    return None

async def revio_lookup_customer(customer_id: str) -> dict | None:
    base_url = os.getenv("REVIO_BASE_URL", "https://api.psarev.io").rstrip("/")
    host = os.getenv("REVIO_HOST", "bullfrog.psarev.io").strip()
    exchange_path = os.getenv("REVIO_TOKEN_EXCHANGE_PATH", "/api/v1/auth/api-key/exchange")
    customer_path = os.getenv("REVIO_CUSTOMER_PATH", "/billing/api/v1/customers/{customer_id}")
    api_key = os.getenv("REVIO_API_KEY", "").strip()
    async with httpx.AsyncClient(timeout=30.0) as client:
        exchange = await client.post(
            f"{base_url}/{exchange_path.lstrip('/')}",
            json={"apiKey": api_key}, headers={"Accept": "application/json"},
        )
        exchange.raise_for_status()
        token = ((exchange.json().get("data") or {}).get("token"))
        if not token:
            raise RuntimeError("Rev PSA did not return an access token")
        headers = {"Authorization": f"Bearer {token}", "X-Revio-Host": host, "Accept": "application/json"}
        path = customer_path.format(customer_id=quote(customer_id, safe=""))
        response = await client.get(f"{base_url}/{path.lstrip('/')}", headers=headers)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        payload = response.json()
        customer = payload.get("data", payload) if isinstance(payload, dict) else payload
        if not isinstance(customer, dict):
            raise RuntimeError("Rev PSA returned an unexpected customer response")
        name = revio_value(customer, "name", "customerName", "companyName", "businessName", "displayName")
        if not name:
            raise RuntimeError("Rev PSA returned the customer without a name")
        resolved_id = revio_value(customer, "customerId", "customer_id", "id") or customer_id
        return {"customer_id": str(resolved_id), "customer_name": str(name), "revio_record": customer}



async def revio_psa_access_token(client: httpx.AsyncClient) -> str:
    base_url = os.getenv("REVIO_BASE_URL", "https://api.psarev.io").rstrip("/")
    exchange_path = os.getenv("REVIO_TOKEN_EXCHANGE_PATH", "/api/v1/auth/api-key/exchange")
    response = await client.post(
        f"{base_url}/{exchange_path.lstrip('/')}",
        json={"apiKey": os.getenv("REVIO_API_KEY", "").strip()},
        headers={"Accept": "application/json"},
    )
    response.raise_for_status()
    token = ((response.json().get("data") or {}).get("token"))
    if not token:
        raise RuntimeError("Rev PSA did not return an access token")
    return token

async def revio_psa_api_request(method: str, path: str, *, json_body: dict | None = None, params: dict | None = None):
    if not revio_configured():
        raise RuntimeError("Rev PSA is not configured")
    base_url = os.getenv("REVIO_BASE_URL", "https://api.psarev.io").rstrip("/")
    host = os.getenv("REVIO_HOST", "bullfrog.psarev.io").strip()
    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await revio_psa_access_token(client)
        response = await client.request(
            method,
            f"{base_url}/{path.lstrip('/')}",
            headers={"Authorization": f"Bearer {token}", "X-Revio-Host": host, "Accept": "application/json"},
            json=json_body,
            params=params,
        )
        response.raise_for_status()
        if not response.content:
            return {}
        payload = response.json()
        return payload if isinstance(payload, dict) else {"data": payload}


REVIO_QUOTE_BASELINE_KEY = "revio_psa_quote_approval_baseline"
REVIO_QUOTE_LAST_PAGE_KEY = "revio_psa_quote_last_page"


def revio_quote_nested_value(item: dict, *keys):
    value = revio_value(item, *keys)
    if value not in (None, "") and not isinstance(value, dict):
        return value
    for container_name in ("status", "customer", "assignee", "owner", "salesRep", "sales_rep"):
        container = item.get(container_name)
        if not isinstance(container, dict):
            continue
        value = revio_value(container, *keys)
        if value not in (None, ""):
            return value
    return None


def normalize_revio_quote(item: dict) -> dict | None:
    quote_id = revio_quote_nested_value(item, "quoteId", "quote_id", "id")
    if quote_id in (None, ""):
        return None
    status_name = revio_value(
        item, "statusName", "status_name", "status", "approvalStatus", "approval_status",
        "quoteStatus", "quote_status",
    )
    status_container = item.get("status")
    if isinstance(status_name, dict):
        status_container = status_name
        status_name = None
    if not status_name and isinstance(status_container, dict):
        status_name = revio_value(status_container, "name", "statusName", "status_name", "displayName")
    approved_flag = revio_value(
        item, "isApproved", "is_approved", "approved", "isAccepted", "is_accepted"
    )
    normalized_status = normalize_customer_name(str(status_name or ""))
    approved_statuses = {
        "approved", "accepted", "complete", "completed", "won", "converted",
        "quoteapproved", "quoteaccepted", "quotecomplete", "quotecompleted",
    }
    is_approved = approved_flag is True or str(approved_flag).strip().lower() == "true"
    if not is_approved:
        is_approved = normalized_status in approved_statuses
    is_complete = normalized_status in {"complete", "completed"}

    approved_value = revio_quote_nested_value(
        item,
        "approvedAt", "approved_at", "approvedDate", "approved_date",
        "acceptedAt", "accepted_at", "statusDate", "status_date",
        "updatedAt", "updated_at", "modifiedDate", "modified_date",
    )
    approved_at = graph_received_datetime(str(approved_value)) if approved_value else None
    customer_id = revio_quote_nested_value(item, "customerId", "customer_id", "accountId", "account_id")
    customer_name = revio_value(
        item, "customerName", "customer_name", "companyName", "company_name", "businessName"
    )
    customer_container = item.get("customer")
    if not customer_id and isinstance(customer_container, dict):
        customer_id = revio_value(customer_container, "customerId", "customer_id", "id", "accountId")
    if not customer_name and isinstance(customer_container, dict):
        customer_name = revio_value(
            customer_container, "name", "customerName", "companyName", "businessName", "displayName"
        )
    quote_name = revio_quote_nested_value(
        item, "quoteName", "quote_name", "description", "title", "subject"
    )
    sales_owner = revio_value(
        item, "salesOwnerName", "sales_owner_name", "salesRepName", "sales_rep_name",
        "assigneeName", "assignee_name", "ownerName", "owner_name",
    )
    if not sales_owner:
        for owner_key in ("salesRep", "sales_rep", "assignee", "owner"):
            owner_container = item.get(owner_key)
            if isinstance(owner_container, dict):
                sales_owner = revio_value(owner_container, "name", "displayName", "fullName")
                if sales_owner:
                    break
    if sales_owner:
        normalized_owner = normalize_customer_name(str(sales_owner))
        if "jack" in normalized_owner:
            sales_owner = "Jack"
        elif "matt" in normalized_owner:
            sales_owner = "Matt"
        elif normalized_owner == normalize_customer_name("Ryan Harris"):
            sales_owner = "Ryan Harris"
    from quote_assignees import billing_id
    assigned_to = billing_id(item.get("assignedTo"))
    amount = revio_quote_nested_value(item, "total", "totalAmount", "total_amount", "amount")
    return {
        "quote_id": str(quote_id),
        "assigned_to": assigned_to,
        "status_name": str(status_name or "Unknown"),
        "is_approved": is_approved,
        "is_complete": is_complete,
        "approved_at": approved_at,
        "customer_id": str(customer_id) if customer_id not in (None, "") else None,
        "customer_name": str(customer_name).strip() if customer_name not in (None, "") else None,
        "quote_name": str(quote_name).strip() if quote_name not in (None, "") else None,
        "sales_owner": str(sales_owner).strip() if sales_owner not in (None, "") else None,
        "amount": amount,
        "raw": item,
    }


def revio_quote_page_count(payload: dict, page_size: int) -> int | None:
    containers = [payload]
    for key in ("data", "pagination", "paging", "meta", "metadata"):
        value = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        pages = revio_value(container, "totalPages", "total_pages", "pageCount", "page_count", "lastPage", "last_page")
        if pages not in (None, ""):
            try:
                return max(1, int(pages))
            except (TypeError, ValueError):
                pass
        total = revio_value(container, "totalCount", "total_count", "recordCount", "record_count", "totalRecords")
        if total not in (None, ""):
            try:
                return max(1, (int(total) + page_size - 1) // page_size)
            except (TypeError, ValueError):
                pass
    return None


def revio_quote_page_signature(records: list[dict]) -> tuple[str, ...]:
    return tuple(
        str(quote_id)
        for quote_id in (
            revio_quote_nested_value(item, "quoteId", "quote_id", "id")
            for item in records
        )
        if quote_id not in (None, "")
    )


def revio_quote_observed_at(quote_record: dict) -> datetime | None:
    if quote_record.get("approved_at"):
        return quote_record["approved_at"]
    raw = quote_record.get("raw") or {}
    value = revio_value(
        raw, "modifiedDate", "modified_date", "updatedAt", "updated_at",
        "createdDate", "created_date", "createdAt", "created_at",
    )
    return graph_received_datetime(str(value)) if value else None


def revio_quote_baseline_at(baseline: IntegrationSyncState | None) -> datetime | None:
    if not baseline or not baseline.value:
        return None
    try:
        value = json.loads(baseline.value).get("created_at")
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return graph_received_datetime(str(value)) if value else None


def revio_quote_min_id() -> int:
    return max(0, int(os.getenv("REVIO_QUOTE_MIN_ID", "1379")))


def revio_quote_meets_minimum(quote_id: str | None, minimum_quote_id: int) -> bool:
    try:
        return int(str(quote_id or "").strip()) >= minimum_quote_id
    except (TypeError, ValueError):
        return False


def revio_recent_quote_summaries(
    quote_records: list[dict], limit: int = 5, minimum_quote_id: int = 0
) -> list[dict]:
    def sort_key(item: dict):
        quote_id = str(item.get("quote_id") or "")
        try:
            numeric_id = int(quote_id)
        except (TypeError, ValueError):
            numeric_id = -1
        observed_at = revio_quote_observed_at(item)
        return (numeric_id, observed_at or datetime.min, quote_id)

    completed = [
        item for item in quote_records
        if normalize_customer_name(str(item.get("status_name") or "")) in {"complete", "completed"}
        and revio_quote_meets_minimum(item.get("quote_id"), minimum_quote_id)
    ]
    summaries = []
    for item in sorted(completed, key=sort_key, reverse=True)[:max(1, limit)]:
        observed_at = revio_quote_observed_at(item)
        summaries.append({
            "quote_id": item.get("quote_id"),
            "customer_id": item.get("customer_id"),
            "customer_name": item.get("customer_name"),
            "quote_name": item.get("quote_name"),
            "sales_owner": item.get("sales_owner"),
            "assigned_to": item.get("assigned_to"),
            "assignee_name": (item.get("assigned_user") or {}).get("name"),
            "assignee_email": (item.get("assigned_user") or {}).get("email"),
            "assignee_error": item.get("assignee_error"),
            "status": item.get("status_name") or "Unknown",
            "amount": item.get("amount"),
            "updated_at": observed_at.isoformat() + "Z" if observed_at else None,
        })
    return summaries


async def fetch_revio_quotes() -> tuple[list[dict], int, int]:
    path = os.getenv("REVIO_QUOTE_PATH", "/billing/api/v1/quotes")
    page_size = max(10, min(int(os.getenv("REVIO_QUOTE_PAGE_SIZE", "10")), 100))
    recent_pages = max(1, min(int(os.getenv("REVIO_QUOTE_RECENT_PAGES", "5")), 20))
    max_probe_page = max(32, min(int(os.getenv("REVIO_QUOTE_MAX_PAGE", "16384")), 100000))
    page_cache: dict[int, tuple[dict, list[dict]]] = {}

    async def get_page(page: int) -> tuple[dict, list[dict]]:
        if page not in page_cache:
            payload = await revio_psa_api_request(
                "GET", path, params={"page": page, "pageSize": page_size}
            )
            page_cache[page] = (payload, revio_records(payload))
        return page_cache[page]

    first_payload, first_records = await get_page(1)
    first_signature = revio_quote_page_signature(first_records)
    last_page = revio_quote_page_count(first_payload, page_size)

    cached_last_page = None
    db = SessionLocal()
    try:
        cached = db.get(IntegrationSyncState, REVIO_QUOTE_LAST_PAGE_KEY)
        if cached and cached.value:
            try:
                cached_last_page = max(1, int(cached.value))
            except (TypeError, ValueError):
                cached_last_page = None
    finally:
        db.close()

    def page_is_distinct(records: list[dict]) -> bool:
        signature = revio_quote_page_signature(records)
        return bool(signature) and signature != first_signature

    if last_page is None and cached_last_page and cached_last_page > 1:
        _, cached_records = await get_page(cached_last_page)
        if page_is_distinct(cached_records):
            last_page = cached_last_page
            for candidate in range(cached_last_page + 1, cached_last_page + 11):
                _, records = await get_page(candidate)
                if not page_is_distinct(records):
                    break
                last_page = candidate

    if last_page is None:
        _, second_records = await get_page(2)
        if not page_is_distinct(second_records):
            last_page = 1
        else:
            low = 2
            high = 4
            seen_signatures = {first_signature, revio_quote_page_signature(second_records)}
            while high <= max_probe_page:
                _, records = await get_page(high)
                signature = revio_quote_page_signature(records)
                if not signature or signature in seen_signatures:
                    break
                seen_signatures.add(signature)
                low = high
                high *= 2
            high = min(high, max_probe_page)
            while low + 1 < high:
                middle = (low + high) // 2
                _, records = await get_page(middle)
                signature = revio_quote_page_signature(records)
                if signature and signature != first_signature:
                    low = middle
                else:
                    high = middle
            last_page = low

    db = SessionLocal()
    try:
        cached = db.get(IntegrationSyncState, REVIO_QUOTE_LAST_PAGE_KEY)
        if cached:
            cached.value = str(last_page)
        else:
            db.add(IntegrationSyncState(key=REVIO_QUOTE_LAST_PAGE_KEY, value=str(last_page)))
        db.commit()
    finally:
        db.close()

    records_by_id: dict[str, dict] = {}
    first_recent_page = max(1, last_page - recent_pages + 1)
    for page in range(last_page, first_recent_page - 1, -1):
        _, page_records = await get_page(page)
        for item in page_records:
            quote_id = revio_quote_nested_value(item, "quoteId", "quote_id", "id")
            if quote_id in (None, ""):
                continue
            records_by_id[str(quote_id)] = item
    return list(records_by_id.values()), len(page_cache), last_page


async def enrich_revio_quote(quote_record: dict) -> dict:
    result = dict(quote_record)
    if not result.get("customer_id") or not result.get("customer_name") or not result.get("quote_name") or not result.get("sales_owner"):
        try:
            path = os.getenv("REVIO_QUOTE_PATH", "/billing/api/v1/quotes").rstrip("/")
            payload = await revio_psa_api_request(
                "GET", f"{path}/{quote(result['quote_id'], safe='')}"
            )
            detail = payload.get("data", payload) if isinstance(payload, dict) else {}
            if isinstance(detail, dict):
                normalized = normalize_revio_quote(detail)
                if normalized:
                    for key in (
                        "status_name", "approved_at", "customer_id", "customer_name",
                        "quote_name", "sales_owner", "amount", "assigned_to",
                    ):
                        if normalized.get(key) not in (None, "", "Unknown"):
                            result[key] = normalized[key]
                    if "assignedTo" in detail:
                        result["assigned_to"] = normalized.get("assigned_to") if normalized else None
                        if result["assigned_to"] != quote_record.get("assigned_to"):
                            result.pop("assigned_user", None)
                            result.pop("assignee_error", None)
                    result["raw"] = detail
        except (httpx.HTTPError, RuntimeError, ValueError):
            logger.exception("Unable to load details for approved Rev PSA quote %s", result["quote_id"])
    if result.get("customer_id") and not result.get("customer_name"):
        try:
            customer = await revio_lookup_customer(str(result["customer_id"]))
            if customer:
                result["customer_name"] = customer["customer_name"]
        except (httpx.HTTPError, RuntimeError, ValueError):
            logger.exception("Unable to resolve customer for approved Rev PSA quote %s", result["quote_id"])
    if result.get("assigned_to") and (result.get("assigned_to") != quote_record.get("assigned_to") or "assigned_user" not in result):
        from quote_assignees import resolve_quote_assignees
        await resolve_quote_assignees([result], revio_psa_api_request)
    return result


def revio_quote_intake_body(quote_record: dict) -> str:
    lines = [
        "A quote was completed in Rev PSA and is ready for project review.",
        "",
        f"Customer: {quote_record.get('customer_name') or 'Not returned by Rev PSA'}",
        f"Rev PSA Customer ID: {quote_record.get('customer_id') or 'Not returned'}",
        f"Quote ID: {quote_record['quote_id']}",
        f"Quote: {quote_record.get('quote_name') or 'No quote description returned'}",
        f"Status: {quote_record.get('status_name') or 'Complete'}",
        f"Sales Owner: {quote_record.get('sales_owner') or 'Not returned'}",
    ]
    if quote_record.get("assigned_to"):
        assignee = quote_record.get("assigned_user") or {}
        lines.append(f"Assigned to: {assignee.get('name') or 'Unresolved'} (Billing User ID {quote_record['assigned_to']})")
    if quote_record.get("amount") not in (None, ""):
        lines.append(f"Quote Total: {quote_record['amount']}")
    if quote_record.get("approved_at"):
        lines.append(f"Completed/updated: {quote_record['approved_at'].isoformat()} UTC")
    lines.extend(("", "Review the quote details, select the project type and owners, then create the project."))
    return "\n".join(lines)


async def sync_revio_quote_approvals(force_quote_id: str | None = None) -> dict:
    if not revio_configured():
        return {"checked": 0, "approved": 0, "imported": 0, "baselined": 0, "pages": 0, "last_page": 0, "recent_quotes": [], "configured": False}
    force_quote_id = str(force_quote_id or "").strip() or None
    if force_quote_id:
        path = os.getenv("REVIO_QUOTE_PATH", "/billing/api/v1/quotes").rstrip("/")
        payload = await revio_psa_api_request(
            "GET", f"{path}/{quote(force_quote_id, safe='')}"
        )
        detail = payload.get("data", payload) if isinstance(payload, dict) else payload
        raw_quotes = [detail] if isinstance(detail, dict) else []
        pages_checked = 1
        last_page = 0
    else:
        raw_quotes, pages_checked, last_page = await fetch_revio_quotes()
    quote_records = [
        normalized for normalized in (normalize_revio_quote(item) for item in raw_quotes)
        if normalized is not None
    ]
    from quote_assignees import resolve_quote_assignees
    await resolve_quote_assignees(quote_records, revio_psa_api_request)
    minimum_quote_id = revio_quote_min_id()
    db = SessionLocal()
    imported = 0
    baselined = 0
    try:
        baseline = db.get(IntegrationSyncState, REVIO_QUOTE_BASELINE_KEY)
        first_run = baseline is None
        now = datetime.utcnow()
        for quote_record in quote_records:
            quote_id = quote_record["quote_id"]
            state = db.get(QuoteApprovalState, quote_id)
            should_import = (
                quote_record["is_complete"]
                and not (state and state.imported)
                and (
                    quote_id == force_quote_id
                    or revio_quote_meets_minimum(quote_id, minimum_quote_id)
                )
            )
            if should_import:
                quote_record = await enrich_revio_quote(quote_record)
                message_id = f"revio-psa-quote:{quote_id}"
                intake = db.scalar(select(IntakeEmail).where(IntakeEmail.message_id == message_id))
                if not intake:
                    customer_name = quote_record.get("customer_name") or "Customer not returned"
                    intake = IntakeEmail(
                        message_id=message_id,
                        sender_name="Rev PSA Completed Quote",
                        sender_email=None,
                        source_type="Rev PSA Quote",
                        customer_id=quote_record.get("customer_id"),
                        customer_name=quote_record.get("customer_name"),
                        quote_id=quote_id,
                        sales_owner=quote_record.get("sales_owner"),
                        subject=f"Completed Quote #{quote_id} — {customer_name}"[:500],
                        body=revio_quote_intake_body(quote_record),
                        received_at=quote_record.get("approved_at") or now,
                    )
                    db.add(intake)
                    db.flush()
                    imported += 1
                if not state:
                    state = QuoteApprovalState(quote_id=quote_id, payload_json="{}")
                    db.add(state)
                state.imported = True
                state.intake_id = intake.id
            elif not state:
                state = QuoteApprovalState(quote_id=quote_id, payload_json="{}")
                db.add(state)
                if first_run:
                    baselined += 1

            state.status_name = quote_record.get("status_name")
            state.is_approved = quote_record["is_approved"]
            state.customer_id = quote_record.get("customer_id")
            state.customer_name = quote_record.get("customer_name")
            state.quote_name = quote_record.get("quote_name")
            state.sales_owner = quote_record.get("sales_owner")
            state.approved_at = quote_record.get("approved_at")
            state.payload_json = json.dumps(quote_record.get("raw") or {}, sort_keys=True, default=str)
            state.last_seen_at = now

        if first_run:
            db.add(IntegrationSyncState(
                key=REVIO_QUOTE_BASELINE_KEY,
                value=json.dumps({"created_at": now.isoformat(), "quotes_seen": len(quote_records)}),
            ))
        db.commit()
        from quote_handoff import observe_quotes, dispatch_pending
        await observe_quotes(SessionLocal, quote_records, enrich_revio_quote, allow_baseline=force_quote_id is None)
        await dispatch_pending(SessionLocal, graph_send_project_notification, configured=graph_configured())
        recent_quotes = revio_recent_quote_summaries(
            quote_records,
            minimum_quote_id=0 if force_quote_id else minimum_quote_id,
        )
        for recent_quote in recent_quotes:
            quote_state = db.get(QuoteApprovalState, str(recent_quote["quote_id"]))
            intake = db.get(IntakeEmail, quote_state.intake_id) if quote_state and quote_state.intake_id else None
            recent_quote["intake_id"] = intake.id if intake else None
            recent_quote["intake_status"] = intake.status if intake else None
            recent_quote["project_id"] = intake.project_id if intake else None
        return {
            "checked": len(quote_records),
            "approved": sum(1 for item in quote_records if item["is_approved"]),
            "completed": sum(1 for item in quote_records if item["is_complete"]),
            "imported": imported, "baselined": baselined,
            "pages": pages_checked, "last_page": last_page,
            "recent_quotes": recent_quotes,
            "minimum_quote_id": minimum_quote_id,
            "configured": True,
        }
    finally:
        db.close()


async def revio_quote_approval_maintenance():
    interval = max(60, int(os.getenv("REVIO_QUOTE_SYNC_SECONDS", "300")))
    while True:
        try:
            result = await sync_revio_quote_approvals()
            if result.get("imported"):
                logger.info("Imported %s completed Rev PSA quote(s) into Project Intake", result["imported"])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unable to synchronize Rev PSA quote approvals")
        await asyncio.sleep(interval)

async def revio_project_api_request(method: str, path: str, *, json_body: dict | None = None, params: dict | None = None):
    if not revio_configured():
        raise RuntimeError("Rev PSA is not configured")
    base_url = os.getenv("REVIO_PROJECT_BASE_URL", "https://apim.psarev.io").rstrip("/")
    host = os.getenv("REVIO_HOST", "bullfrog.psarev.io").strip()
    async with httpx.AsyncClient(timeout=45.0) as client:
        token = await revio_psa_access_token(client)
        response = await client.request(
            method,
            f"{base_url}/{path.lstrip('/')}",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Revio-Host": host,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            json=json_body,
            params=params,
        )
        response.raise_for_status()
        if not response.content:
            return {}
        payload = response.json()
        return payload if isinstance(payload, dict) else {"data": payload}

def revio_datetime(value: date | None) -> str | None:
    if not value:
        return None
    return datetime.combine(value, datetime.min.time(), tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")

def revio_project_end_date(project: Project) -> date | None:
    if not project.target_date:
        return None
    start = project.start_date or project.created_at.date() or date.today()
    return project.target_date if project.target_date > start else start + timedelta(days=1)

def revio_option_list(payload: dict, *keys: str) -> list[dict]:
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    if not isinstance(data, dict):
        return []
    lowered = {str(key).lower(): value for key, value in data.items()}
    for key in keys:
        value = data.get(key, lowered.get(key.lower()))
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []

def normalize_revio_options(payload: dict) -> dict:
    def normalize(items: list[dict], id_keys: tuple[str, ...], name_keys: tuple[str, ...]) -> list[dict]:
        result = []
        for item in items:
            option_id = revio_value(item, *id_keys)
            name = revio_value(item, *name_keys)
            if option_id not in (None, "") and name not in (None, ""):
                result.append({"id": int(option_id), "name": str(name)})
        return result

    statuses = normalize(
        revio_option_list(payload, "projectStatuses", "statuses", "projectStatusOptions"),
        ("projectStatusId", "statusId", "id"),
        ("projectStatusName", "statusName", "name", "displayName"),
    )
    priorities = normalize(
        revio_option_list(payload, "projectPriorities", "priorities", "projectPriorityOptions"),
        ("projectPriorityId", "priorityId", "id"),
        ("projectPriorityName", "priorityName", "name", "displayName"),
    )
    member_roles = normalize(
        revio_option_list(payload, "memberRoles", "roles", "projectMemberRoles"),
        ("memberRoleId", "roleId", "id"),
        ("memberRoleName", "roleName", "name", "displayName"),
    )
    return {"statuses": statuses, "priorities": priorities, "member_roles": member_roles}

def revio_role_id(roles: list[dict], *terms: str) -> int | None:
    for term in terms:
        for role in roles:
            if term in normalize_customer_name(role.get("name")):
                return int(role["id"])
    return None

async def revio_update_project_details(project: Project) -> dict:
    if not project.revio_project_id:
        raise RuntimeError("This Bullfrog project is not linked to a Rev PSA project")
    if not (project.customer_id or "").isdigit():
        raise RuntimeError("A numeric Rev PSA Customer ID is required")
    project_hours = project.estimated_hours if project.estimated_hours is not None else project.budget_hours
    payload = {
        "projectName": project.project_name,
        "projectDescription": project.scope,
        "projectStatusId": project.revio_project_status_id,
        "projectPriorityId": project.revio_project_priority_id,
        "startDate": revio_datetime(project.start_date),
        "endDate": revio_datetime(revio_project_end_date(project)),
        "budgetHours": project_hours,
        "estimatedHours": project_hours,
        "isBillable": bool(project.is_billable),
        "projectOwnerId": PSA_USERS.get(project.technical_manager),
        "customerId": int(project.customer_id),
        "isAtRisk": project.risk == "Red",
        "notes": project.project_notes,
    }
    payload = {key: value for key, value in payload.items() if value is not None}
    response = await revio_project_api_request(
        "PUT",
        f"/project-management/api/v1/projects/{quote(str(project.revio_project_id), safe='')}",
        json_body=payload,
    )
    return {
        "revio_project_id": project.revio_project_id,
        "project_hours": project_hours,
        "updated": True,
        "response": response,
    }

def revio_phase_owner(project: Project, owner_role: str) -> str | None:
    if owner_role == "csm":
        return PSA_USERS.get(project.technical_manager)
    if owner_role == "sales":
        return PSA_USERS.get(project.sales_owner) or PSA_USERS.get(project.technical_manager)
    return PSA_USERS.get(project.engineer) or PSA_USERS.get(project.technical_manager)

def revio_phase_dates(project: Project, index: int, total: int) -> tuple[date, date]:
    start = project.start_date or project.created_at.date() or date.today()
    effective_end = revio_project_end_date(project) or (start + timedelta(days=max(total, 1)))
    days = max(total, (effective_end - start).days)
    phase_start = start + timedelta(days=round(days * index / total))
    calculated_end = start + timedelta(days=round(days * (index + 1) / total))
    phase_end = max(calculated_end, phase_start + timedelta(days=1))
    return phase_start, phase_end

async def revio_sync_project_phases(project: Project, db: Session) -> dict:
    if not project.revio_project_id:
        raise RuntimeError("Create the Rev PSA project before syncing phases")
    planned_phase_status_id = int(
        (os.getenv("REVIO_PSA_PHASE_PLANNED_STATUS_ID")
         or os.getenv("REVIO_PSA_PHASE_STATUS_ID")
         or "").strip() or "1"
    )
    active_phase_status_id = int(
        (os.getenv("REVIO_PSA_PHASE_ACTIVE_STATUS_ID") or "").strip() or "2"
    )
    if not planned_phase_status_id or not active_phase_status_id:
        raise RuntimeError("Rev PSA Active and Planned phase statuses are required")

    definitions = project_phase_definitions(project.project_type, db)
    configured_names = [phase["name"] for phase in definitions]
    grouped: dict[str, list[Milestone]] = {name: [] for name in configured_names}
    for milestone in project.milestones:
        if milestone.name == did.NAME:
            continue
        phase_name = milestone.phase_name or milestone_phase_info(project.project_type, milestone.name, db)[0]
        milestone.phase_name = phase_name
        grouped.setdefault(phase_name, []).append(milestone)
    phase_names = [name for name in configured_names if grouped.get(name)]
    phase_names += [name for name in grouped if name not in configured_names and grouped[name]]

    phases_created = 0
    milestones_created = 0
    milestones_moved = 0
    total_phases = max(1, len(phase_names))
    for index, phase_name in enumerate(phase_names):
        milestones = grouped[phase_name]
        phase_definition = next((item for item in definitions if item["name"] == phase_name), None)
        owner_role = (phase_definition or {}).get("owner", "engineer")
        owner_id = revio_phase_owner(project, owner_role)
        phase_start, phase_end = revio_phase_dates(project, index, total_phases)
        existing_phase_id = next((item.revio_phase_id for item in milestones if item.revio_phase_id), None)
        completed = sum(1 for item in milestones if item.status == "Complete")
        progress = round((completed / len(milestones)) * 100, 2) if milestones else 0

        phase_status_id = active_phase_status_id if index == 0 else planned_phase_status_id
        phase_payload = {
            "phaseName": phase_name,
            "phaseSequence": index + 1,
            "phaseStatusId": phase_status_id,
            "startDate": revio_datetime(phase_start),
            "endDate": revio_datetime(phase_end),
            "description": f"{phase_name} phase for {project.project_name}",
            "phaseOwnerId": owner_id,
            "plannedHours": (((project.estimated_hours if project.estimated_hours is not None else project.budget_hours) / total_phases) if (project.estimated_hours is not None or project.budget_hours is not None) else None),
            "isAtRisk": project.risk == "Red",
            "progressPercent": progress,
            "baselineStartDate": revio_datetime(phase_start),
            "baselineEndDate": revio_datetime(phase_end),
        }
        phase_payload = {key: value for key, value in phase_payload.items() if value is not None}

        if existing_phase_id:
            phase_id = existing_phase_id
            await revio_project_api_request(
                "PUT",
                f"/project-management/api/v1/phases/{quote(str(phase_id), safe='')}",
                json_body=phase_payload,
            )
        else:
            phase_response = await revio_project_api_request(
                "POST",
                f"/project-management/api/v1/projects/{quote(str(project.revio_project_id), safe='')}/phases",
                json_body=phase_payload,
            )
            phase_data = phase_response.get("data", phase_response)
            phase_id = revio_value(phase_data, "phaseId", "phase_id", "id") if isinstance(phase_data, dict) else None
            if phase_id in (None, ""):
                phase_id = revio_value(phase_response, "phaseId", "phase_id", "id")
            if phase_id in (None, ""):
                raise RuntimeError(f"Rev PSA created phase {phase_name} but did not return a Phase ID")
            phase_id = str(phase_id)
            phases_created += 1

        for milestone in milestones:
            milestone.revio_phase_id = str(phase_id)
            target = milestone.due_date or phase_end or project.target_date or phase_start
            # Preserve the schedule sent to Rev immediately. The read-back below
            # then replaces these fallbacks with Rev's authoritative dates when
            # the milestone response includes them.
            milestone.start_date = phase_start
            milestone.end_date = target
            milestone.due_date = target
            milestone_payload = {
                "milestoneName": milestone.name,
                "description": f"{phase_name} milestone for {project.project_name}",
                "targetDate": revio_datetime(target),
                "ownerId": owner_id,
                "phaseId": int(phase_id),
            }
            milestone_payload = {key: value for key, value in milestone_payload.items() if value is not None}
            if milestone.revio_milestone_id:
                await revio_project_api_request(
                    "PUT",
                    f"/project-management/api/v1/milestones/{quote(str(milestone.revio_milestone_id), safe='')}",
                    json_body=milestone_payload,
                )
                milestones_moved += 1
            else:
                milestone_response = await revio_project_api_request(
                    "POST",
                    f"/project-management/api/v1/projects/{quote(str(project.revio_project_id), safe='')}/milestones",
                    json_body=milestone_payload,
                )
                milestone_data = milestone_response.get("data", milestone_response)
                milestone_id = revio_value(milestone_data, "milestoneId", "milestone_id", "id") if isinstance(milestone_data, dict) else None
                if milestone_id in (None, ""):
                    milestone_id = revio_value(milestone_response, "milestoneId", "milestone_id", "id")
                if milestone_id in (None, ""):
                    raise RuntimeError(f"Rev PSA created milestone {milestone.name} but did not return a Milestone ID")
                milestone.revio_milestone_id = str(milestone_id)
                milestones_created += 1

    milestone_dates_updated = 0
    try:
        response = await revio_project_api_request(
            "GET",
            f"/project-management/api/v1/projects/{quote(str(project.revio_project_id), safe='')}/milestones",
            params={"archivedFilter": "Active", "page": 1, "pageSize": 100},
        )
        revio_milestones = revio_records(response)
        by_id = {
            str(revio_value(item, "milestoneId", "projectMilestoneId", "milestone_id", "id")): item
            for item in revio_milestones
            if revio_value(item, "milestoneId", "projectMilestoneId", "milestone_id", "id") not in (None, "")
        }
        by_name = {
            normalize_customer_name(str(revio_value(item, "milestoneName", "name", "title") or "")): item
            for item in revio_milestones
        }
        for milestone in project.milestones:
            if milestone.name == did.NAME:
                continue
            revio_item = by_id.get(str(milestone.revio_milestone_id)) or by_name.get(
                normalize_customer_name(milestone.name)
            )
            if not revio_item:
                continue
            revio_start = parse_revio_milestone_date(revio_value(
                revio_item, "startDate", "plannedStartDate", "baselineStartDate", "beginDate"
            ))
            revio_end = parse_revio_milestone_date(revio_value(
                revio_item, "endDate", "targetDate", "dueDate", "plannedEndDate", "baselineEndDate"
            ))
            revio_completed = parse_revio_milestone_date(revio_value(
                revio_item, "completedDate", "dateCompleted", "completionDate", "completedAt"
            ))
            if revio_start:
                milestone.start_date = revio_start
            if revio_end:
                milestone.end_date = revio_end
                milestone.due_date = revio_end
            if revio_completed:
                milestone.completed_date = revio_completed
            if revio_start or revio_end or revio_completed:
                milestone_dates_updated += 1
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        # The schedule sent above remains visible even if Rev's immediate
        # read-back is temporarily unavailable.
        logger.exception(
            "Unable to read milestone dates back from Rev PSA project %s",
            project.revio_project_id,
        )

    project.revio_sync_status = "Synced with Phases"
    project.revio_sync_error = None
    project.revio_synced_at = datetime.utcnow()
    db.flush()
    return {
        "revio_project_id": project.revio_project_id,
        "sync_status": project.revio_sync_status,
        "phases_created": phases_created,
        "milestones_created": milestones_created,
        "milestones_moved": milestones_moved,
        "milestone_dates_updated": milestone_dates_updated,
    }

async def revio_create_project_with_milestones(project: Project, db: Session) -> dict:
    if not (project.customer_id or "").isdigit():
        raise RuntimeError("A numeric Rev PSA Customer ID is required")
    if not project.revio_project_status_id:
        raise RuntimeError("Select a Rev PSA Project Status before creating the project")
    start_date = project.start_date or project.created_at.date() or date.today()
    if project.target_date and project.target_date < start_date:
        raise RuntimeError("Target go-live cannot be earlier than the project start date")
    if project.budget_hours is not None and project.budget_hours < 0:
        raise RuntimeError("Budget hours cannot be negative")
    if project.estimated_hours is not None and project.estimated_hours < 0:
        raise RuntimeError("Project hours cannot be negative")
    if project.technical_manager not in PSA_USERS:
        raise RuntimeError("The selected Customer Success Manager is not mapped to a Rev PSA user")

    options_payload = await revio_project_api_request(
        "GET", "/project-management/api/v1/projects/options"
    )
    options = normalize_revio_options(options_payload)
    roles = options["member_roles"]
    warnings: list[str] = []
    team_members = []
    seen_users = set()
    member_specs = [
        (project.technical_manager, True, ("projectmanager", "manager", "lead", "owner")),
        (project.engineer, False, ("engineer", "technician", "technical")),
        (project.sales_owner, False, ("sales",)),
    ]
    for name, is_lead, role_terms in member_specs:
        if not name or name not in PSA_USERS or PSA_USERS[name] in seen_users:
            continue
        role_id = revio_role_id(roles, *role_terms)
        if not role_id:
            warnings.append(f"Could not match a Rev PSA member role for {name}; the project was created without that team assignment.")
            continue
        seen_users.add(PSA_USERS[name])
        team_members.append({
            "globalUserId": PSA_USERS[name],
            "memberRoleId": role_id,
            "isLead": is_lead,
        })

    payload = {
        "projectName": project.project_name,
        "projectStatusId": int(project.revio_project_status_id),
        "startDate": revio_datetime(start_date),
        "isBillable": bool(project.is_billable),
        "projectOwnerId": PSA_USERS.get(project.technical_manager),
        "projectDescription": project.scope,
        "customerId": int(project.customer_id),
        "teamMembers": team_members or None,
        "notes": project.project_notes,
    }
    project_hours = project.estimated_hours if project.estimated_hours is not None else project.budget_hours
    optional_values = {
        "endDate": revio_datetime(revio_project_end_date(project)),
        "budgetHours": project_hours,
        "estimatedHours": project_hours,
        "projectPriorityId": project.revio_project_priority_id,
    }
    payload.update({key: value for key, value in optional_values.items() if value is not None})
    payload = {key: value for key, value in payload.items() if value is not None}

    response = await revio_project_api_request(
        "POST", "/project-management/api/v1/projects", json_body=payload
    )
    data = response.get("data", response)
    project_id = revio_value(data, "projectId", "project_id", "id") if isinstance(data, dict) else None
    if project_id in (None, ""):
        project_id = revio_value(response, "projectId", "project_id", "id")
    if project_id in (None, ""):
        raise RuntimeError("Rev PSA created the project but did not return a Project ID")

    project.revio_project_id = str(project_id)
    project.revio_sync_status = "Creating Phases"
    project.revio_sync_error = None
    project.revio_synced_at = datetime.utcnow()
    db.flush()
    result = await revio_sync_project_phases(project, db)
    result["warnings"] = warnings
    return result

def revio_work_phase_id(project: Project, item: ProjectWorkItem) -> str:
    phase_id = next(
        (milestone.revio_phase_id for milestone in project.milestones
         if milestone.phase_name == item.phase_name and milestone.revio_phase_id),
        None,
    )
    if not phase_id:
        raise RuntimeError(
            f"Rev PSA phase {item.phase_name} has not been created yet. Sync project phases first."
        )
    return str(phase_id)

def revio_work_ticket_payload(project: Project, item: ProjectWorkItem) -> dict:
    if not (project.customer_id or "").isdigit():
        raise RuntimeError("A numeric Rev PSA Customer ID is required")
    assignee = project.engineer if item.name == "Submit to FD" else (item.assignee_name or work_item_assignee(project, item.owner_role))
    if not assignee or assignee not in PSA_USERS:
        raise RuntimeError(f"{item.name} does not have a mapped Rev PSA assignee")
    ticket_type_id, new_status_id, _, priority_id = psa_ticket_ids()
    hours = f"\nEstimated effort: {item.estimated_hours:g} hours" if item.estimated_hours is not None else ""
    return {
        "customerId": int(project.customer_id),
        "ticketDescription": f"{project.customer} — {item.name}",
        "ticketTypeId": ticket_type_id,
        "ticketStatusId": new_status_id,
        "ticketPriorityId": priority_id,
        "techAssigned": assignee,
        "techsAssociated": [{
            "globalUserId": PSA_USERS[assignee],
            "techName": "Matthew" if assignee == "Matt" else assignee,
            "workComplete": False,
            "role": "Assigned",
        }],
        "workRequested": (
            f"{item.description or item.name}{hours}\n\n"
            f"Bullfrog Project: {project.project_name}\n"
            f"Customer: {project.customer}\n"
            f"Project Type: {project.project_type}\n"
            f"Phase: {item.phase_name}"
        ),
    }

async def revio_create_work_ticket(project: Project, item: ProjectWorkItem) -> str:
    path = os.getenv("REVIO_PSA_TICKET_CREATE_PATH", "/psac/api/v1/ticket")
    response = await revio_psa_api_request(
        "POST", path, json_body=revio_work_ticket_payload(project, item)
    )
    data = response.get("data", response)
    ticket_id = revio_value(data, "ticketId", "ticket_id", "id") if isinstance(data, dict) else None
    if ticket_id in (None, ""):
        ticket_id = revio_value(response, "ticketId", "ticket_id", "id")
    if ticket_id in (None, ""):
        raise RuntimeError("Rev PSA created the ticket but did not return a ticket ID")
    return str(ticket_id)


def revio_work_task_dates(project: Project, item: ProjectWorkItem) -> tuple[str, str]:
    """Return the required Rev PSA task window as UTC ISO-8601 timestamps."""
    timezone_name = os.getenv("REVIO_PSA_TASK_TIMEZONE", "America/New_York").strip()
    try:
        local_timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        local_timezone = timezone.utc

    today = datetime.now(local_timezone).date()
    start_day = project.start_date or today
    if start_day < today:
        start_day = today

    try:
        start_hour = int(os.getenv("REVIO_PSA_TASK_START_HOUR", "9").strip())
    except ValueError:
        start_hour = 9
    start_hour = min(23, max(0, start_hour))

    start_local = datetime.combine(
        start_day,
        datetime.min.time(),
        tzinfo=local_timezone,
    ).replace(hour=start_hour)
    duration_hours = max(0.25, float(item.estimated_hours or 1.0))
    end_local = start_local + timedelta(hours=duration_hours)

    def utc_timestamp(value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    return utc_timestamp(start_local), utc_timestamp(end_local)


def revio_work_task_payload(project: Project, item: ProjectWorkItem) -> dict:
    if not (project.customer_id or "").isdigit():
        raise RuntimeError("A numeric Rev PSA Customer ID is required")
    assignee = item.assignee_name or work_item_assignee(project, item.owner_role)
    if not assignee or assignee not in PSA_USERS:
        raise RuntimeError(f"{item.name} does not have a mapped Rev PSA assignee")
    start_date, end_date = revio_work_task_dates(project, item)
    payload = {
        "subject": f"{project.customer} — {item.name}",
        "customerId": int(project.customer_id),
        "allDayEvent": False,
        "startDate": start_date,
        "endDate": end_date,
        "private": False,
        "completedFlag": False,
        "attendees": [{"globalUserId": PSA_USERS[assignee]}],
        "writeDispatchChangeLog": True,
    }
    optional_ids = {
        "calendarItemTypeId": "REVIO_PSA_CALENDAR_ITEM_TYPE_ID",
        "calendarItemActionId": "REVIO_PSA_CALENDAR_ITEM_ACTION_ID",
        "calendarItemPriorityId": "REVIO_PSA_CALENDAR_ITEM_PRIORITY_ID",
    }
    for field, env_name in optional_ids.items():
        configured = os.getenv(env_name, "").strip()
        if configured:
            payload[field] = int(configured) if configured.isdigit() else configured
    return payload

async def revio_create_work_task(project: Project, item: ProjectWorkItem) -> str:
    path = os.getenv("REVIO_PSA_CALENDAR_CREATE_PATH", "/psac/api/v1/calendarItem")
    response = await revio_psa_api_request(
        "POST", path, json_body=revio_work_task_payload(project, item)
    )
    data = response.get("data", response)
    calendar_item_id = revio_value(
        data, "calendarItemId", "calendar_item_id", "calendarId", "id"
    ) if isinstance(data, dict) else None
    if calendar_item_id in (None, ""):
        calendar_item_id = revio_value(
            response, "calendarItemId", "calendar_item_id", "calendarId", "id"
        )
    if calendar_item_id in (None, ""):
        raise RuntimeError("Rev PSA created the task but did not return a Calendar Item ID")
    return str(calendar_item_id)

async def revio_update_work_ticket_assignment(
    project: Project, item: ProjectWorkItem, ticket_id: str
):
    assignee = item.assignee_name or work_item_assignee(project, item.owner_role)
    if not assignee or assignee not in PSA_USERS:
        raise RuntimeError(f"{item.name} does not have a mapped Rev PSA Primary Tech")
    normalized_ticket = int(ticket_id) if str(ticket_id).isdigit() else str(ticket_id)
    path = os.getenv(
        "REVIO_PSA_TICKET_BULK_TECH_PATH",
        "/psac/api/v1/tickets/bulk/technician",
    )
    return await revio_psa_api_request(
        "PUT",
        path,
        json_body={
            "ticketIds": [normalized_ticket],
            "primaryTechId": PSA_USERS[assignee],
            "associatedTechIds": [],
        },
    )

async def revio_onboarding_board_id() -> str:
    configured_id = os.getenv("REVIO_PSA_PROJECT_TICKET_BOARD_ID", "").strip()
    if configured_id:
        return configured_id
    target_name = revio_project_ticket_board()
    path = os.getenv("REVIO_PSA_TICKET_BOARDS_PATH", "/psac/api/v1/boards")
    response = await revio_psa_api_request("GET", path, params={"lookup": "true"})
    boards = revio_records(response)
    match = next((
        board for board in boards
        if normalize_customer_name(str(revio_value(
            board, "boardName", "name", "displayName", "label"
        ) or "")) == normalize_customer_name(target_name)
    ), None)
    if not match:
        available = ", ".join(
            str(revio_value(board, "boardName", "name", "displayName", "label"))
            for board in boards[:20]
            if revio_value(board, "boardName", "name", "displayName", "label")
        )
        suffix = f" Available boards: {available}" if available else ""
        raise RuntimeError(f"Rev PSA board {target_name} was not found.{suffix}")
    board_id = revio_value(match, "boardId", "ticketBoardId", "id", "value")
    if board_id in (None, ""):
        raise RuntimeError(f"Rev PSA board {target_name} did not include an ID")
    return str(board_id)

async def revio_assign_ticket_board(ticket_id: str) -> str:
    board_id = await revio_onboarding_board_id()
    normalized_ticket = int(ticket_id) if str(ticket_id).isdigit() else str(ticket_id)
    normalized_board = int(board_id) if str(board_id).isdigit() else str(board_id)
    path = os.getenv(
        "REVIO_PSA_TICKET_BULK_BOARD_PATH", "/psac/api/v1/tickets/bulk/board"
    )
    await revio_psa_api_request(
        "PUT", path,
        json_body={"ticketIds": [normalized_ticket], "boardId": normalized_board},
    )
    return board_id

async def revio_link_work_item(
    item: ProjectWorkItem, external_id: str, phase_id: str
) -> str:
    is_ticket = item.item_type == "Ticket"
    path = (
        "/project-management/api/v1/work-items/tickets"
        if is_ticket else
        "/project-management/api/v1/work-items/tasks"
    )
    normalized_id = int(external_id) if str(external_id).isdigit() else str(external_id)
    normalized_phase = int(phase_id) if str(phase_id).isdigit() else str(phase_id)
    payload = {
        "ticketId" if is_ticket else "calendarItemId": normalized_id,
        "phaseId": normalized_phase,
    }
    response = await revio_project_api_request("POST", path, json_body=payload)
    data = response.get("data", response)
    work_item_id = revio_value(
        data, "workItemId", "projectWorkItemId", "work_item_id", "id"
    ) if isinstance(data, dict) else None
    if work_item_id in (None, ""):
        work_item_id = revio_value(
            response, "workItemId", "projectWorkItemId", "work_item_id", "id"
        )
    return str(work_item_id or f"linked:{external_id}")

async def sync_project_work_items(project: Project, db: Session) -> dict:
    if not project.revio_project_id:
        raise RuntimeError("Create the Rev PSA project before syncing work")
    add_project_work_items(db, project)
    db.flush()
    work_items = list(db.scalars(
        select(ProjectWorkItem)
        .where(ProjectWorkItem.project_id == project.id)
        .order_by(ProjectWorkItem.id)
    ).all())
    created = linked = already_linked = pending_tasks = failed = 0
    board_updated = board_failed = 0
    errors: list[str] = []
    for item in work_items:
        owner_role = project_work_owner_role(item.phase_name, item.name)
        item.owner_role = owner_role
        item.assignee_name = work_item_assignee(project, owner_role)
        routing_warnings: list[str] = []
        try:
            phase_id = revio_work_phase_id(project, item)
            item.revio_phase_id = phase_id
            external_id = item.revio_item_id
            if not external_id:
                external_id = (
                    await revio_create_work_task(project, item)
                    if item.item_type == "Task"
                    else await revio_create_work_ticket(project, item)
                )
                item.revio_item_id = external_id
                item.status = "Created"
                created += 1
                db.flush()
            if item.item_type == "Ticket":
                try:
                    await revio_update_work_ticket_assignment(project, item, external_id)
                except httpx.HTTPStatusError as exc:
                    routing_warnings.append(revio_http_error_detail(
                        exc, f"Ticket {external_id} assignee update failed"
                    ))
                except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
                    routing_warnings.append(f"Ticket {external_id} assignee update failed: {exc}")
                try:
                    await revio_assign_ticket_board(external_id)
                    board_updated += 1
                except httpx.HTTPStatusError as exc:
                    board_failed += 1
                    routing_warnings.append(revio_http_error_detail(
                        exc,
                        f"Ticket {external_id} was created, but assigning it to "
                        f"{revio_project_ticket_board()} failed",
                    ))
                except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
                    board_failed += 1
                    routing_warnings.append(
                        f"Ticket {external_id} was created, but assigning it to "
                        f"{revio_project_ticket_board()} failed: {exc}"
                    )
            routing_warning = " | ".join(routing_warnings) or None
            if routing_warning:
                errors.append(f"{item.name}: {routing_warning}")
            if item.revio_work_item_id:
                item.status = "Linked" if not routing_warning else "Linked - Routing Warning"
                item.sync_error = routing_warning
                item.synced_at = item.synced_at or datetime.utcnow()
                already_linked += 1
                continue
            item.revio_work_item_id = await revio_link_work_item(item, external_id, phase_id)
            item.status = "Linked" if not routing_warning else "Linked - Routing Warning"
            item.sync_error = routing_warning
            item.synced_at = datetime.utcnow()
            linked += 1
        except httpx.HTTPStatusError as exc:
            detail = revio_http_error_detail(
                exc, f"Rev PSA work link failed with status {exc.response.status_code}"
            )
            item.status = "Needs Attention"
            item.sync_error = detail[:2000]
            failed += 1
            errors.append(f"{item.name}: {detail}")
        except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
            item.status = "Needs Attention"
            item.sync_error = str(exc)[:2000]
            failed += 1
            errors.append(f"{item.name}: {exc}")
    db.flush()
    return {
        "created": created,
        "linked": linked,
        "already_linked": already_linked,
        "pending_tasks": pending_tasks,
        "board_updated": board_updated,
        "board_failed": board_failed,
        "failed": failed,
        "errors": errors,
    }

def revio_http_error_detail(exc: httpx.HTTPStatusError, fallback: str) -> str:
    response = exc.response
    details: list[str] = []

    def collect(value, prefix: str = ""):
        if value in (None, "", [], {}):
            return
        if isinstance(value, dict):
            preferred = ("message", "detail", "title", "error", "description")
            for key in preferred:
                if key in value:
                    collect(value[key], prefix)
            errors = value.get("errors")
            if errors is not None:
                collect(errors, prefix)
            for key, item in value.items():
                if key in preferred or key == "errors" or item in (None, "", [], {}):
                    continue
                if isinstance(item, (dict, list)):
                    collect(item, f"{prefix}{key}: ")
        elif isinstance(value, list):
            for item in value:
                collect(item, prefix)
        else:
            text_value = str(value).strip()
            if text_value:
                details.append(f"{prefix}{text_value}")

    try:
        collect(response.json())
    except ValueError:
        if response.text and response.text.strip():
            details.append(response.text.strip())

    unique = []
    for item in details:
        if item not in unique:
            unique.append(item)
    if unique:
        return f"{fallback}: {' | '.join(unique)}"[:4000]
    return fallback

def psa_ticket_ids() -> tuple[int, int, int, int]:
    return (
        int(os.getenv("REVIO_PSA_TICKET_TYPE_ID", str(PSA_TICKET_TYPE_ID))),
        int(os.getenv("REVIO_PSA_NEW_STATUS_ID", str(PSA_NEW_STATUS_ID))),
        int(os.getenv("REVIO_PSA_COMPLETE_STATUS_ID", str(PSA_COMPLETE_STATUS_ID))),
        int(os.getenv("REVIO_PSA_PRIORITY_ID", str(PSA_PRIORITY_ID))),
    )

PSA_TICKET_RULES = {
    "schedule_internal_handoff": {
        "description": "Schedule Internal Handoff", "assignee": "sales_owner",
        "associate": "csm", "completed_milestone": "Internal Handoff", "next": "kickoff_call",
        "work": "Coordinate and schedule the internal project handoff with Sales and Customer Success.",
    },
    "kickoff_call": {
        "description": "Schedule and Hold Kickoff Call", "assignee": "csm",
        "completed_milestone": "Kickoff Call", "next": "call_flow",
        "work": "Schedule and hold the customer kickoff meeting. Complete this ticket after the meeting is held.",
    },
    "call_flow": {
        "description": "Build Customer Call Flow", "assignee": "engineer",
        "completed_milestone": "Call Flow",
        "work": "Document and configure the customer call flow based on the completed kickoff meeting.",
    },
    "submit_port": {
        "description": "Submit Number Port", "assignee": "engineer",
        "completed_milestone": "Port Submitted",
        "work": "Submit the number port using the completed LOA documentation.",
    },
    "notify_port_date": {
        "description": "Notify Customer of Port Date", "assignee": "csm",
        "work": "Notify the customer of the confirmed FOC and port date.",
    },
    "schedule_go_live_follow_up": {
        "description": "Schedule Go-Live Follow-Up", "assignee": "csm",
        "completed_milestone": "Go Live Follow Up",
        "work": "Schedule the customer go-live follow-up after the number port is complete.",
    },
    "hardware_ordered": {
        "description": "Order Customer Hardware", "assignee": "sales_owner",
        "completed_milestone": "Hardware Ordered", "next": "provide_tracking",
        "work": "Order the hardware listed in the approved Rev.io billing source. Complete this ticket when ordered.",
    },
    "provide_tracking": {
        "description": "Provide Hardware Tracking to Customer", "assignee": "csm",
        "work": "Send the hardware shipment tracking information to the customer.",
    },
    "register_devices": {
        "description": "Register Customer Devices", "assignee": "engineer",
        "completed_milestone": "Devices Registered",
        "work": "Register the delivered customer devices in Rev PSA and the applicable provisioning platform.",
    },
    "add_users": {
        "description": "Add Customer Users", "assignee": "engineer",
        "completed_milestone": "Users Added",
        "work": "Add and configure the users from the completed customer spreadsheet.",
    },
    "update_go_live_license_count": {
        "description": "Update Rev PSA Overview with License Count", "assignee": "csm",
        "work": (
            "Confirm the final license count at go-live and update the Rev PSA Overview page "
            "with the customer's deployed license quantities. Include the license breakdown "
            "and note any difference from the signed proposal."
        ),
    },
}

MILESTONE_TICKET_RULES = {
    "signedproposal": "schedule_internal_handoff",
    "quotesigned": "schedule_internal_handoff",
    "kickoffcall": "call_flow",
    "loadocument": "submit_port",
    "focreceived": "notify_port_date",
    "foc": "notify_port_date",
    "portcomplete": "schedule_go_live_follow_up",
    "hardwareordered": "provide_tracking",
    "hardwaredelivered": "register_devices",
    "hardwaredelivery": "register_devices",
    "userspreadsheet": "add_users",
    "golive": "update_go_live_license_count",
}

def psa_assignee(project: Project, role: str) -> str:
    if role == "sales_owner":
        name = project.sales_owner
    elif role == "csm":
        name = project.technical_manager
    else:
        name = project.engineer
    if not name:
        raise RuntimeError(f"Project has no {role.replace('_', ' ')} assigned")
    if name not in PSA_USERS:
        raise RuntimeError(f"{name} does not have a configured Rev PSA Global User ID")
    return name

def record_psa_activity(db: Session, project_id: int, action: str, description: str):
    db.add(ProjectActivity(
        project_id=project_id, actor_name="Bullfrog Automation", actor_email=None,
        action=action, field_name="revio_psa_ticket_workflow", description=description,
    ))

def queue_psa_ticket(db: Session, project: Project, workflow_key: str) -> PsaTicketWorkflow:
    existing = db.scalar(select(PsaTicketWorkflow).where(
        PsaTicketWorkflow.project_id == project.id,
        PsaTicketWorkflow.workflow_key == workflow_key,
    ))
    if existing:
        return existing
    rule = PSA_TICKET_RULES[workflow_key]
    assignee = psa_assignee(project, rule["assignee"])
    associated = psa_assignee(project, rule["associate"]) if rule.get("associate") else None
    workflow = PsaTicketWorkflow(
        project_id=project.id,
        workflow_key=workflow_key,
        ticket_description=rule["description"],
        assignee_name=assignee,
        associated_name=associated,
        status="Pending",
    )
    db.add(workflow)
    db.flush()
    record_psa_activity(
        db, project.id, "psa_ticket_queued",
        f"Queued Rev PSA ticket: {rule['description']} — assigned to {assignee}",
    )
    return workflow

async def revio_psa_create_ticket(project: Project, workflow: PsaTicketWorkflow) -> str:
    ticket_type_id, new_status_id, _, priority_id = psa_ticket_ids()
    rule = PSA_TICKET_RULES[workflow.workflow_key]
    if not (project.customer_id or "").isdigit():
        raise RuntimeError("Project must have a numeric Rev PSA Customer ID before creating tickets")
    associated_names = [workflow.assignee_name]
    if workflow.associated_name and workflow.associated_name not in associated_names:
        associated_names.append(workflow.associated_name)
    payload = {
        "customerId": int(project.customer_id),
        "ticketDescription": f"{project.customer} — {workflow.ticket_description}",
        "ticketTypeId": ticket_type_id,
        "ticketStatusId": new_status_id,
        "ticketPriorityId": priority_id,
        "userGroupTarget": revio_project_ticket_board(),
        "techAssigned": workflow.assignee_name,
        "techsAssociated": [
            {
                "globalUserId": PSA_USERS[name],
                "techName": "Matthew" if name == "Matt" else name,
                "workComplete": False,
                "role": "Assigned" if name == workflow.assignee_name else "Associated",
            }
            for name in associated_names
        ],
        "workRequested": (
            f"{rule['work']}\n\n"
            f"Bullfrog Project: {project.project_name}\n"
            f"Customer: {project.customer}\n"
            f"Project Type: {project.project_type}"
        ),
    }
    path = os.getenv("REVIO_PSA_TICKET_CREATE_PATH", "/psac/api/v1/ticket")
    response = await revio_psa_api_request("POST", path, json_body=payload)
    data = response.get("data", response)
    if isinstance(data, dict):
        ticket_id = revio_value(data, "ticketId", "ticket_id", "id")
    else:
        ticket_id = None
    if ticket_id in (None, ""):
        ticket_id = revio_value(response, "ticketId", "ticket_id", "id")
    if ticket_id in (None, ""):
        raise RuntimeError("Rev PSA created the ticket but did not return a ticket ID")
    return str(ticket_id)

async def revio_psa_ticket_status(ticket_id: str) -> int:
    path_template = os.getenv("REVIO_PSA_TICKET_DETAIL_PATH", "/psac/api/v1/ticket/{ticket_id}")
    try:
        response = await revio_psa_api_request(
            "GET", path_template.format(ticket_id=quote(ticket_id, safe=""))
        )
        data = response.get("data", response)
        if isinstance(data, list):
            data = data[0] if data else {}
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code not in (404, 405):
            raise
        # Some PSA tenants expose ticket creation but not the matching detail
        # route. Fall back to the known ticket-list endpoint and find the ID.
        data = {}
        list_path = os.getenv("REVIO_PSA_TICKET_LIST_PATH", "/psac/api/v1/ticket-list")
        for page in range(1, 11):
            payload = await revio_psa_api_request(
                "GET", list_path, params={"page": page, "perPage": 100}
            )
            records = revio_records(payload)
            match = next((
                item for item in records
                if str(revio_value(item, "ticketId", "ticket_id", "id")) == str(ticket_id)
            ), None)
            if match:
                data = match
                break
            if len(records) < 100:
                break

    if not isinstance(data, dict) or not data:
        raise RuntimeError(f"Rev PSA ticket {ticket_id} was not found")
    status_id = revio_value(data, "ticketStatusId", "ticket_status_id", "statusId", "status_id")
    nested = data.get("status") if isinstance(data.get("status"), dict) else {}
    if status_id in (None, ""):
        status_id = revio_value(nested, "ticketStatusId", "ticket_status_id", "statusId", "status_id", "id")
    if status_id not in (None, ""):
        try:
            return int(status_id)
        except (TypeError, ValueError):
            pass

    status_name = revio_value(data, "ticketStatus", "ticket_status", "status", "statusName")
    if isinstance(status_name, dict):
        status_name = revio_value(status_name, "name", "statusName")
    if normalize_customer_name(str(status_name or "")) in ("complete", "completed"):
        return psa_ticket_ids()[2]
    raise RuntimeError(f"Rev PSA ticket {ticket_id} did not include a recognizable status")


def normalize_customer_name(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").casefold())

def revio_billing_configured() -> bool:
    if (os.getenv("REVIO_BILLING_AUTHORIZATION") or "").strip():
        return True
    return all((os.getenv(key) or "").strip() for key in (
        "REVIO_BILLING_USERNAME", "REVIO_BILLING_CLIENT_CODE", "REVIO_BILLING_PASSWORD",
    ))

def revio_billing_customer_name(customer: dict) -> str:
    direct = revio_value(customer, "name", "customer_name", "customerName", "company_name", "companyName")
    if direct:
        return str(direct).strip()
    for address_key in ("billing_address", "service_address", "listing_address"):
        address = customer.get(address_key) or {}
        company = revio_value(address, "company_name", "companyName")
        if company:
            return str(company).strip()
        first = str(revio_value(address, "first_name", "firstName") or "").strip()
        last = str(revio_value(address, "last_name", "lastName") or "").strip()
        if first or last:
            return f"{first} {last}".strip()
    return ""

def revio_billing_http_settings() -> tuple[str, dict, httpx.BasicAuth | None]:
    base_url = os.getenv("REVIO_BILLING_BASE_URL", "https://restapi.rev.io").rstrip("/")
    authorization = (os.getenv("REVIO_BILLING_AUTHORIZATION") or "").strip()
    headers = {"Accept": "application/json"}
    auth = None
    if authorization:
        if not authorization.lower().startswith("basic "):
            authorization = f"Basic {authorization}"
        headers["Authorization"] = authorization
    else:
        username = os.environ["REVIO_BILLING_USERNAME"].strip()
        client_code = os.environ["REVIO_BILLING_CLIENT_CODE"].strip()
        password = os.environ["REVIO_BILLING_PASSWORD"]
        auth = httpx.BasicAuth(f"{username}@{client_code}", password)
    return base_url, headers, auth

async def revio_billing_get(path: str, params: dict | None = None) -> dict:
    if not revio_billing_configured():
        raise RuntimeError("Rev.io Billing is not configured")
    base_url, headers, auth = revio_billing_http_settings()
    async with httpx.AsyncClient(timeout=30.0, auth=auth) as client:
        response = await client.get(
            f"{base_url}/{path.lstrip('/')}", params=params or {}, headers=headers,
        )
        response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("Rev.io Billing returned an unexpected response")
    return payload

async def revio_billing_request_statuses() -> dict[str, dict]:
    # Include inactive statuses too. Older signed quotes can retain a status
    # that an administrator later deactivated in Rev.io.
    payload = await revio_billing_get(
        "/v1/RequestStatuses",
        {"search.page_size": 100},
    )
    statuses = {}
    for item in revio_records(payload):
        status_id = revio_value(item, "request_status_id", "requestStatusId", "status_id", "statusId", "id")
        if status_id in (None, ""):
            continue
        statuses[str(status_id)] = {
            "name": str(revio_value(item, "name", "request_status", "requestStatus") or "Unknown status"),
            "type": str(revio_value(item, "status_type", "statusType", "type") or "").upper(),
        }
    return statuses

def revio_billing_quote_status(item: dict, statuses: dict[str, dict]) -> tuple[str, dict]:
    nested = item.get("status") if isinstance(item.get("status"), dict) else {}
    status_id = revio_value(
        item, "request_status_id", "requestStatusId", "status_id", "statusId"
    )
    if status_id in (None, ""):
        status_id = revio_value(nested, "request_status_id", "requestStatusId", "status_id", "statusId", "id")
    status = statuses.get(str(status_id), {}).copy()
    direct_name = revio_value(item, "request_status", "requestStatus", "status_name", "statusName")
    if not direct_name:
        direct_name = revio_value(nested, "name", "request_status", "requestStatus")
    direct_type = revio_value(item, "status_type", "statusType")
    if not direct_type:
        direct_type = revio_value(nested, "status_type", "statusType", "type")
    if direct_name:
        status["name"] = str(direct_name)
    if direct_type:
        status["type"] = str(direct_type).upper()
    status.setdefault("name", "Unknown status")
    status.setdefault("type", "")
    return str(status_id or ""), status

def revio_billing_status_is_signed(status: dict) -> bool:
    if status.get("type") == "COMPLETE":
        return True
    name = normalize_customer_name(status.get("name"))
    return any(word in name for word in ("signed", "complete", "accepted", "approved", "converted", "won"))

async def revio_billing_complete_statuses() -> dict[str, str]:
    statuses = await revio_billing_request_statuses()
    return {
        status_id: status["name"]
        for status_id, status in statuses.items()
        if revio_billing_status_is_signed(status)
    }

async def revio_billing_find_customer(customer_name: str) -> dict:
    payload = await revio_billing_get(
        "/v1/Customers",
        {"search.name": customer_name, "search.page_size": 25},
    )
    records = payload.get("records", [])
    exact = [
        item for item in records
        if isinstance(item, dict)
        and normalize_customer_name(revio_billing_customer_name(item)) == normalize_customer_name(customer_name)
    ]
    if not exact:
        raise RuntimeError(f'No exact Rev.io Billing customer match was found for "{customer_name}"')
    if len(exact) > 1:
        raise RuntimeError(f'Multiple Rev.io Billing customers matched "{customer_name}"')
    customer = exact[0]
    customer_id = revio_value(customer, "customer_id", "customerId", "id")
    finance = customer.get("finance") or {}
    balance_value = revio_value(finance, "balance")
    if customer_id in (None, ""):
        raise RuntimeError("Rev.io Billing returned the customer without an ID")
    balance = None
    if balance_value not in (None, ""):
        try:
            balance = Decimal(str(balance_value))
        except InvalidOperation as exc:
            raise RuntimeError("Rev.io Billing returned an invalid account balance") from exc
    return {"customer_id": str(customer_id), "customer_name": revio_billing_customer_name(customer), "balance": balance}


async def revio_billing_customer_by_id(customer_id: str) -> dict | None:
    payload = await revio_billing_get(
        "/v1/Customers",
        {"search.customer_id": customer_id, "search.page_size": 10},
    )
    matches = [
        item for item in revio_records(payload)
        if str(revio_value(item, "customer_id", "customerId", "id")) == str(customer_id)
    ]
    if not matches:
        return None
    return {
        "customer_id": str(customer_id),
        "customer_name": revio_billing_customer_name(matches[0]),
    }

async def revio_billing_signed_quotes(customer_id: str) -> list[dict]:
    statuses = await revio_billing_request_statuses()
    payload = await revio_billing_get(
        "/v1/Requests",
        {"search.customer_id": customer_id, "search.page_size": 100, "search.sort": "-status_date"},
    )
    quotes = []
    for item in revio_records(payload):
        request_id = revio_value(item, "request_id", "requestId", "id")
        if request_id in (None, ""):
            continue
        _, request_status = revio_billing_quote_status(item, statuses)
        if request_status.get("type") == "CANCELED":
            continue
        quotes.append({
            "source_id": f"request:{request_id}",
            "source_type": "Quote",
            "quote_id": str(request_id),
            "description": str(revio_value(item, "description", "name", "title") or "No quote description"),
            "status": request_status["name"],
            "status_type": request_status["type"],
            "is_signed_status": revio_billing_status_is_signed(request_status),
            "signed_at": revio_value(item, "status_date", "statusDate", "modified_date", "modifiedDate", "created_date", "createdDate"),
        })
    quotes.sort(
        key=lambda item: (item["is_signed_status"], item.get("signed_at") or ""),
        reverse=True,
    )
    return quotes

async def revio_billing_product_names(product_ids: set[str]) -> dict[str, str]:
    if not product_ids:
        return {}
    payload = await revio_billing_get(
        "/v1/Products",
        {"search.product_id": sorted(product_ids), "search.page_size": 100},
    )
    names = {}
    for item in revio_records(payload):
        product_id = revio_value(item, "product_id", "productId", "id")
        name = revio_value(item, "description", "name", "product_name", "productName")
        if product_id not in (None, "") and name:
            names[str(product_id)] = str(name)
    return names

async def revio_billing_charge_lines(charges: list[dict]) -> list[dict]:
    product_ids = {
        str(product_id)
        for item in charges
        if (product_id := revio_value(item, "product_id", "productId")) not in (None, "")
    }
    try:
        product_names = await revio_billing_product_names(product_ids)
    except httpx.HTTPStatusError:
        # Product lookup is only enrichment; charge descriptions may already
        # contain everything needed for the hardware order email.
        product_names = {}
    lines = []
    for item in charges:
        product = item.get("product") if isinstance(item.get("product"), dict) else {}
        product_id = revio_value(item, "product_id", "productId")
        description = (
            revio_value(item, "description", "name", "charge_description", "chargeDescription")
            or revio_value(product, "description", "name", "product_name", "productName")
            or product_names.get(str(product_id))
            or (f"Product {product_id}" if product_id not in (None, "") else "Rev.io charge")
        )
        lines.append({
            "description": str(description).strip(),
            "quantity": revio_value(item, "quantity", "qty") or 1,
            "rate": revio_value(item, "rate", "unit_rate", "unitRate", "price", "amount"),
        })
    return lines

async def revio_billing_bill_sources(customer_id: str) -> list[dict]:
    bills_payload, charges_payload = await asyncio.gather(
        revio_billing_get(
            "/v1/Bills",
            {"search.customer_id": customer_id, "search.page_size": 100, "search.sort": "-created_date"},
        ),
        revio_billing_get(
            "/v1/Charges",
            {"search.customer_id": customer_id, "search.page_size": 100, "search.sort": "-created_date"},
        ),
    )
    bills = revio_records(bills_payload)
    charges = revio_records(charges_payload)
    charges_by_bill: dict[str, list[dict]] = {}
    unbilled_charges = []
    for charge in charges:
        bill_id = revio_value(charge, "bill_id", "billId")
        if bill_id in (None, "", 0, "0"):
            unbilled_charges.append(charge)
        else:
            charges_by_bill.setdefault(str(bill_id), []).append(charge)

    sources = []
    for bill in bills:
        bill_id = revio_value(bill, "bill_id", "billId", "id")
        if bill_id in (None, ""):
            continue
        bill_charges = charges_by_bill.get(str(bill_id), [])
        bill_number = revio_value(bill, "bill_number", "billNumber", "invoice_number", "invoiceNumber")
        created = revio_value(bill, "cycle_date", "cycleDate", "created_date", "createdDate", "due_date", "dueDate")
        amount = revio_value(bill, "amount_due", "amountDue", "balance", "total", "amount")
        label = f"Bill #{bill_number or bill_id}"
        detail = f"{len(bill_charges)} charge{'s' if len(bill_charges) != 1 else ''}"
        if amount not in (None, ""):
            detail += f" · Total {amount}"
        sources.append({
            "source_id": f"bill:{bill_id}",
            "source_type": "Bill",
            "quote_id": str(bill_id),
            "description": f"{label} — {detail}",
            "status": "Billed",
            "status_type": "BILL",
            "is_signed_status": True,
            "signed_at": created,
        })

    if unbilled_charges:
        newest = max(
            (str(revio_value(item, "created_date", "createdDate") or "") for item in unbilled_charges),
            default="",
        )
        sources.append({
            "source_id": "charges:unbilled",
            "source_type": "Charges",
            "quote_id": "unbilled",
            "description": f"Current unbilled charges — {len(unbilled_charges)} item{'s' if len(unbilled_charges) != 1 else ''}",
            "status": "Unbilled",
            "status_type": "CHARGES",
            "is_signed_status": True,
            "signed_at": newest or None,
        })
    return sources

async def revio_billing_sources(customer_id: str) -> list[dict]:
    quotes, billing_sources = await asyncio.gather(
        revio_billing_signed_quotes(customer_id),
        revio_billing_bill_sources(customer_id),
    )
    return quotes + billing_sources

async def revio_billing_selected_source(customer_id: str, selected_id: str | None) -> dict:
    clean_id = (selected_id or "").strip()
    if not clean_id:
        raise RuntimeError("Select a Rev.io Quote, Bill, or Charges entry before completing Quote Signed")
    legacy_numeric = ":" not in clean_id and clean_id.isdigit()
    if ":" in clean_id:
        source_type, source_value = clean_id.split(":", 1)
    elif legacy_numeric:
        source_type, source_value = "request", clean_id
    else:
        raise RuntimeError("The selected Rev.io billing source is invalid")

    if source_type == "request":
        if not source_value.isdigit():
            raise RuntimeError("The selected Rev.io Quote ID is invalid")
        statuses = await revio_billing_request_statuses()
        payload = await revio_billing_get(
            "/v1/Requests",
            {"search.request_id": source_value, "search.page_size": 10},
        )
        matches = [
            item for item in revio_records(payload)
            if str(revio_value(item, "request_id", "requestId", "id")) == source_value
            and str(revio_value(item, "customer_id", "customerId")) == str(customer_id)
        ]
        if len(matches) != 1:
            if legacy_numeric:
                # Projects saved before typed source IDs were introduced only
                # contain a number. Detect whether that number is actually a
                # bill or charge before asking the user to reselect it.
                bill_payload, charge_payload = await asyncio.gather(
                    revio_billing_get("/v1/Bills", {"search.bill_id": source_value, "search.page_size": 10}),
                    revio_billing_get("/v1/Charges", {"search.charge_id": source_value, "search.page_size": 10}),
                )
                bill_match = any(
                    str(revio_value(item, "bill_id", "billId", "id")) == source_value
                    and str(revio_value(item, "customer_id", "customerId")) == str(customer_id)
                    for item in revio_records(bill_payload)
                )
                if bill_match:
                    return await revio_billing_selected_source(customer_id, f"bill:{source_value}")
                charge_match = any(
                    str(revio_value(item, "charge_id", "chargeId", "id")) == source_value
                    and str(revio_value(item, "customer_id", "customerId")) == str(customer_id)
                    for item in revio_records(charge_payload)
                )
                if charge_match:
                    return await revio_billing_selected_source(customer_id, f"charge:{source_value}")
            raise RuntimeError(
                f"Rev.io source {source_value} was not found for the matched Billing customer. "
                "Edit the project and select a Quote, Bill, or Charges entry again."
            )
        request_item = matches[0]
        _, request_status = revio_billing_quote_status(request_item, statuses)
        if request_status.get("type") == "CANCELED":
            raise RuntimeError(f"Rev.io Quote {source_value} is canceled")
        products_payload = await revio_billing_get(
            "/v1/RequestProducts",
            {"search.request_id": source_value, "search.page_size": 100},
        )
        products = [
            {
                "description": str(revio_value(item, "description", "name") or f"Product {revio_value(item, 'product_id', 'productId') or ''}").strip(),
                "quantity": revio_value(item, "quantity", "qty"),
                "rate": revio_value(item, "rate", "price", "amount"),
            }
            for item in revio_records(products_payload)
        ]
        return {
            "source_id": f"request:{source_value}",
            "source_type": "Quote",
            "source_number": source_value,
            "quote_id": source_value,
            "description": str(revio_value(request_item, "description", "name", "title") or "No quote description"),
            "status": request_status["name"],
            "signed_at": revio_value(request_item, "status_date", "statusDate", "created_date", "createdDate"),
            "products": products,
        }

    if source_type == "bill":
        if not source_value.isdigit():
            raise RuntimeError("The selected Rev.io Bill ID is invalid")
        bill_payload, charges_payload = await asyncio.gather(
            revio_billing_get("/v1/Bills", {"search.bill_id": source_value, "search.page_size": 10}),
            revio_billing_get("/v1/Charges", {"search.bill_id": source_value, "search.page_size": 100}),
        )
        matches = [
            item for item in revio_records(bill_payload)
            if str(revio_value(item, "bill_id", "billId", "id")) == source_value
            and str(revio_value(item, "customer_id", "customerId")) == str(customer_id)
        ]
        if len(matches) != 1:
            raise RuntimeError(f"Rev.io Bill {source_value} was not found for the matched Billing customer")
        bill = matches[0]
        charges = [
            item for item in revio_records(charges_payload)
            if str(revio_value(item, "customer_id", "customerId") or customer_id) == str(customer_id)
        ]
        bill_number = revio_value(bill, "bill_number", "billNumber", "invoice_number", "invoiceNumber") or source_value
        amount_due = revio_value(bill, "amount_due", "amountDue")
        if amount_due in (None, ""):
            raise RuntimeError(f"Rev.io Bill {bill_number} did not include an amount due")
        try:
            bill_amount_due = Decimal(str(amount_due))
        except InvalidOperation as exc:
            raise RuntimeError(f"Rev.io Bill {bill_number} returned an invalid amount due") from exc
        return {
            "source_id": f"bill:{source_value}",
            "source_type": "Bill",
            "source_number": str(bill_number),
            "quote_id": source_value,
            "bill_id": source_value,
            "bill_amount_due": bill_amount_due,
            "description": f"Rev.io Bill #{bill_number}",
            "status": "Billed",
            "signed_at": revio_value(bill, "cycle_date", "cycleDate", "created_date", "createdDate", "due_date", "dueDate"),
            "products": await revio_billing_charge_lines(charges),
        }

    if source_type == "charge":
        if not source_value.isdigit():
            raise RuntimeError("The selected Rev.io Charge ID is invalid")
        payload = await revio_billing_get(
            "/v1/Charges",
            {"search.charge_id": source_value, "search.page_size": 10},
        )
        matches = [
            item for item in revio_records(payload)
            if str(revio_value(item, "charge_id", "chargeId", "id")) == source_value
            and str(revio_value(item, "customer_id", "customerId")) == str(customer_id)
        ]
        if len(matches) != 1:
            raise RuntimeError(f"Rev.io Charge {source_value} was not found for the matched Billing customer")
        charge = matches[0]
        return {
            "source_id": f"charge:{source_value}",
            "source_type": "Charge",
            "source_number": source_value,
            "quote_id": source_value,
            "description": str(
                revio_value(charge, "description", "name", "charge_description", "chargeDescription")
                or f"Rev.io Charge #{source_value}"
            ),
            "status": "Charged",
            "signed_at": revio_value(charge, "created_date", "createdDate"),
            "products": await revio_billing_charge_lines([charge]),
        }

    if source_type == "charges" and source_value == "unbilled":
        payload = await revio_billing_get(
            "/v1/Charges",
            {"search.customer_id": customer_id, "search.page_size": 100, "search.sort": "-created_date"},
        )
        charges = [
            item for item in revio_records(payload)
            if revio_value(item, "bill_id", "billId") in (None, "", 0, "0")
        ]
        if not charges:
            raise RuntimeError("No current unbilled Rev.io charges were found for this customer")
        return {
            "source_id": "charges:unbilled",
            "source_type": "Charges",
            "source_number": "Unbilled",
            "quote_id": "unbilled",
            "description": "Current unbilled Rev.io charges",
            "status": "Unbilled",
            "signed_at": max(
                (str(revio_value(item, "created_date", "createdDate") or "") for item in charges),
                default="",
            ) or None,
            "products": await revio_billing_charge_lines(charges),
        }

    raise RuntimeError("The selected Rev.io billing source is not supported")


def revio_billing_flag(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().casefold() in ("1", "true", "yes", "y")


def revio_billing_application_rows(payload, require_amount: bool = True) -> list[dict]:
    """Extract BillAppliedTo rows despite legacy response-wrapper variations."""
    rows: list[dict] = []

    def visit(value):
        if isinstance(value, list):
            for item in value:
                visit(item)
            return
        if not isinstance(value, dict):
            return

        bill_id = revio_value(
            value, "bill_id", "billId", "statement_id", "statementId",
            "billing_statement_id", "billingStatementId", "invoice_id", "invoiceId",
            "applied_to_id", "appliedToId",
        )
        bill_node = value.get("bill") or value.get("Bill") or value.get("invoice")
        if bill_id in (None, "") and isinstance(bill_node, dict):
            bill_id = revio_value(bill_node, "bill_id", "billId", "id")
        amount = revio_value(
            value, "amount_applied", "amountApplied", "applied_amount",
            "appliedAmount", "applied_to_amount", "appliedToAmount",
            "payment_amount", "paymentAmount", "amount",
        )
        if bill_id in (None, "") and amount not in (None, ""):
            bill_id = revio_value(value, "id")
        if bill_id not in (None, "") and (amount not in (None, "") or not require_amount):
            rows.append({"bill_id": str(bill_id), "amount": amount})
            return

        # A few older Rev.io tenants return a bill-to-amount object instead of
        # named fields, for example {"79311": 1089.50}.
        for key, item in value.items():
            if str(key).isdigit() and isinstance(item, (int, float, Decimal, str)):
                try:
                    Decimal(str(item))
                except InvalidOperation:
                    pass
                else:
                    rows.append({"bill_id": str(key), "amount": item})
                    continue
            visit(item)

    visit(payload)
    return rows


async def revio_billing_bill_payment_status(
    customer_id: str, selected_source: dict
) -> dict:
    """Confirm payments applied to the selected bill, not the account balance."""
    if selected_source.get("source_type") != "Bill":
        raise RuntimeError(
            "Hardware Payment Check requires a specific Rev.io Bill. "
            "Edit the project and select the bill associated with the signed quote."
        )

    bill_id = str(selected_source.get("bill_id") or selected_source.get("quote_id") or "")
    bill_number = str(selected_source.get("source_number") or bill_id)
    if not bill_id.isdigit():
        raise RuntimeError("The selected Rev.io Bill ID is invalid")
    try:
        bill_amount = Decimal(str(selected_source["bill_amount_due"]))
    except (KeyError, InvalidOperation) as exc:
        raise RuntimeError(f"Rev.io Bill {bill_number} did not include a valid amount due") from exc

    # Rev.io does not reliably return payments when the payment search is
    # filtered by bill ID. Search the customer's recent payments, then use the
    # authoritative BillAppliedTo endpoint to match each one to this bill.
    payments_payload = await revio_billing_get(
        "/v1/Payments",
        {
            "search.customer_id": customer_id,
            "search.page_size": 100,
            "search.sort": "-received_date",
        },
    )
    payment_details = []
    amount_applied = Decimal("0")
    for payment in revio_records(payments_payload):
        payment_id = revio_value(payment, "payment_id", "paymentId", "id")
        if payment_id in (None, ""):
            continue
        if revio_billing_flag(revio_value(payment, "refund_flag", "refundFlag", "refunded")):
            continue
        if revio_billing_flag(revio_value(payment, "bounced", "is_bounced", "isBounced")):
            continue

        applied_payload = await revio_billing_get(
            f"/v1/Payments/{quote(str(payment_id), safe='')}/billappliedto"
        )
        applied_for_payment = Decimal("0")
        for application in revio_billing_application_rows(applied_payload):
            if application["bill_id"] != bill_id:
                continue
            try:
                applied_for_payment += Decimal(str(application["amount"]))
            except InvalidOperation as exc:
                raise RuntimeError(
                    f"Rev.io payment {payment_id} returned an invalid applied amount"
                ) from exc
        if applied_for_payment == 0:
            continue
        amount_applied += applied_for_payment
        payment_details.append({
            "payment_id": str(payment_id),
            "amount_applied": applied_for_payment,
            "received_date": revio_value(payment, "received_date", "receivedDate", "created_date", "createdDate"),
            "reference_number": revio_value(payment, "reference_number", "referenceNumber"),
        })

    remaining = max(Decimal("0"), bill_amount - amount_applied)
    return {
        "bill_id": bill_id,
        "bill_number": bill_number,
        "bill_amount": bill_amount,
        "amount_applied": amount_applied,
        "remaining": remaining,
        "paid": bool(payment_details) and remaining == Decimal("0"),
        "payments": payment_details,
    }


def revio_webhook_value(payload: dict, *names: str):
    """Read webhook fields across Rev.io's snake/camel/Pascal case formats."""
    wanted = {normalize_customer_name(name) for name in names}
    nodes = [payload]
    for wrapper in ("event", "notification", "data", "payload"):
        nested = payload.get(wrapper)
        if isinstance(nested, dict):
            nodes.append(nested)
    for node in nodes:
        for key, value in node.items():
            if normalize_customer_name(str(key)) in wanted and value not in (None, ""):
                return value
    return None


def normalize_revio_webhook_event_type(value) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", str(value or "").strip().upper()).strip("_")


async def revio_billing_payment_event_context(
    payment_id: str, include_bill_items: bool = False
) -> dict:
    payment_payload, applied_payload = await asyncio.gather(
        revio_billing_get(f"/v1/Payments/{quote(payment_id, safe='')}"),
        revio_billing_get(f"/v1/Payments/{quote(payment_id, safe='')}/billappliedto"),
    )
    records = revio_records(payment_payload)
    payment = records[0] if records else payment_payload.get("record") or payment_payload
    if not isinstance(payment, dict):
        raise RuntimeError(f"Rev.io Payment {payment_id} returned an unexpected response")
    customer_id = revio_value(payment, "customer_id", "customerId")
    customer_name = revio_value(
        payment, "customer_name", "customerName", "company_name", "companyName"
    )
    customer_node = payment.get("customer") or payment.get("Customer")
    if not customer_name and isinstance(customer_node, dict):
        customer_name = revio_billing_customer_name(customer_node)
    if include_bill_items and customer_id not in (None, "") and not customer_name:
        try:
            customer = await revio_billing_customer_by_id(str(customer_id))
            customer_name = customer["customer_name"] if customer else None
        except Exception as exc:
            logger.warning("Unable to load Rev.io customer %s for Payment %s: %s", customer_id, payment_id, exc)
    applications = revio_billing_application_rows(applied_payload, require_amount=False)
    bill_ids = {row["bill_id"] for row in applications if row.get("bill_id")}
    displayed_bill_id = revio_value(payment, "bill_id", "billId")
    if displayed_bill_id not in (None, "", 0, "0"):
        bill_ids.add(str(displayed_bill_id))
    reference_number = revio_value(
        payment, "reference_number", "referenceNumber", "check_number", "checkNumber"
    )
    context = {
        "payment_id": payment_id,
        "customer_id": str(customer_id) if customer_id not in (None, "") else None,
        "customer_name": str(customer_name) if customer_name else None,
        "bill_ids": sorted(bill_ids),
        "applications": applications,
        "reference_number": (
            str(reference_number) if reference_number not in (None, "") else None
        ),
    }
    context["bill_details"] = []
    if include_bill_items and context["customer_id"]:
        for bill_id in context["bill_ids"]:
            try:
                source = await revio_billing_selected_source(
                    context["customer_id"], f"bill:{bill_id}"
                )
                applied_amount = next((
                    row.get("amount") for row in applications
                    if row.get("bill_id") == bill_id
                ), None)
                context["bill_details"].append({
                    "bill_id": bill_id,
                    "bill_number": source.get("source_number") or bill_id,
                    "amount_due": source.get("bill_amount_due"),
                    "amount_applied": applied_amount,
                    "products": source.get("products") or [],
                })
            except Exception as exc:
                logger.warning("Unable to load Rev.io Bill %s details: %s", bill_id, exc)
                context["bill_details"].append({
                    "bill_id": bill_id,
                    "bill_number": bill_id,
                    "error": str(exc),
                    "products": [],
                })
    return context


def automation_event_reference_details(payload_json: str, detail: str | None) -> dict:
    """Read saved payment reference and applied Bill IDs for Automation Center."""
    reference_number = None
    customer_name = None
    bill_ids: list[str] = []
    applications: list[dict] = []
    bill_details: list[dict] = []
    details_loaded = False
    try:
        payload = json.loads(payload_json or "{}")
        metadata = payload.get("_bullfrog") if isinstance(payload, dict) else None
        if isinstance(metadata, dict):
            details_loaded = bool(metadata.get("bill_items_loaded"))
            reference_number = metadata.get("payment_reference")
            customer_name = metadata.get("customer_name")
            bill_ids = [
                str(value) for value in metadata.get("bill_ids", [])
                if value not in (None, "")
            ]
            applications = metadata.get("applications") or []
            bill_details = metadata.get("bill_details") or []
    except (TypeError, ValueError):
        pass
    if not bill_ids and detail:
        match = re.search(
            r"(?:using Bill\(s\)|referenced)\s+([^.;]+)", detail, re.IGNORECASE
        )
        if match:
            bill_ids = re.findall(r"#([^,\s.;]+)", match.group(1))
    return {
        "reference_number": str(reference_number) if reference_number else None,
        "customer_name": str(customer_name) if customer_name else None,
        "bill_ids": list(dict.fromkeys(bill_ids)),
        "applications": applications if isinstance(applications, list) else [],
        "bill_details": bill_details if isinstance(bill_details, list) else [],
        "details_loaded": details_loaded,
    }

def record_automation_activity(db: Session, project_id: int, action: str, description: str, old_value=None, new_value=None):
    db.add(ProjectActivity(
        project_id=project_id, actor_name="Bullfrog Automation", actor_email=None,
        action=action, field_name="hardware_order_workflow",
        old_value=activity_value(old_value) if old_value is not None else None,
        new_value=activity_value(new_value) if new_value is not None else None,
        description=description,
    ))


def ensure_did_milestone(db, project):
    if not did.eligible(project):
        return
    existing = db.scalar(select(Milestone).where(Milestone.project_id == project.id, Milestone.name == did.NAME))
    if not existing:
        db.add(Milestone(project_id=project.id, name=did.NAME, phase_name=did.PHASE))


def ensure_project_workflow_milestones():
    db = SessionLocal()
    try:
        for pilot in db.scalars(select(Project).where(Project.customer_id == '1996').with_for_update()):
            ensure_did_milestone(db, pilot)
        projects = list(db.scalars(select(Project).where(Project.stage != "Complete")).all())
        for project in projects:
            existing_items = list(db.scalars(
                select(Milestone).where(Milestone.project_id == project.id).order_by(Milestone.id)
            ).all())
            for item in existing_items:
                normalized_name = normalize_customer_name(item.name)
                if normalized_name == "quotesigned":
                    item.name = "Signed Proposal"
                elif normalized_name == "hardwarepaid":
                    item.name = "Hardware Payment Check"
            payment_checks = [
                item for item in existing_items
                if normalize_customer_name(item.name) == "hardwarepaymentcheck"
            ]
            if len(payment_checks) > 1:
                keeper = payment_checks[0]
                completed = next((item for item in payment_checks if item.status == "Complete"), None)
                dated = next((item for item in payment_checks if item.due_date), None)
                if completed:
                    keeper.status = "Complete"
                    keeper.completed_date = completed.completed_date or date.today()
                if not keeper.due_date and dated:
                    keeper.due_date = dated.due_date
                for duplicate in payment_checks[1:]:
                    db.delete(duplicate)
                existing_items = [
                    item for item in existing_items
                    if item not in payment_checks[1:]
                ]

            existing_names = {normalize_customer_name(item.name) for item in existing_items}
            for name in WORKFLOW_MILESTONES.get(project.project_type, []):
                if normalize_customer_name(name) not in existing_names:
                    db.add(Milestone(
                        project_id=project.id,
                        name=name,
                        phase_name=milestone_phase_info(project.project_type, name, db)[0],
                    ))
                    existing_names.add(normalize_customer_name(name))

            # Balance checks that were previously started by Signed Proposal
            # must wait for the new, explicit Hardware Payment Check milestone.
            hardware_paid_complete = any(
                normalize_customer_name(item.name) == "hardwarepaymentcheck" and item.status == "Complete"
                for item in existing_items
            )
            hardware_workflow = db.scalar(select(HardwareOrderWorkflow).where(
                HardwareOrderWorkflow.project_id == project.id
            ))
            if hardware_workflow and hardware_workflow.status != "Sent" and not hardware_paid_complete:
                hardware_workflow.status = "Awaiting Hardware Payment Check"
                hardware_workflow.last_error = None
        db.commit()
    finally:
        db.close()

def complete_automation_milestone(db: Session, project: Project, milestone_name: str):
    milestone = db.scalar(select(Milestone).where(
        Milestone.project_id == project.id,
        Milestone.name.ilike(milestone_name),
    ))
    if milestone and milestone.status != "Complete":
        milestone.status = "Complete"
        milestone.completed_date = date.today()
        record_psa_activity(
            db, project.id, "milestone_updated",
            f"Completed milestone {milestone.name} from Rev PSA ticket completion",
        )

async def process_psa_ticket_workflow(workflow_id: int):
    db = SessionLocal()
    try:
        workflow = db.get(PsaTicketWorkflow, workflow_id)
        if not workflow or workflow.status in ("Completed", "Needs Review"):
            return
        project = db.get(Project, workflow.project_id)
        if not project:
            return

        if not workflow.ticket_id:
            workflow.status = "Creating"
            workflow.last_error = None
            db.commit()
            try:
                ticket_id = await revio_psa_create_ticket(project, workflow)
            except httpx.TimeoutException:
                workflow.status = "Needs Review"
                workflow.last_error = "Ticket creation timed out; automatic retry paused to prevent a duplicate ticket."
                record_psa_activity(
                    db, project.id, "psa_ticket_review",
                    f"Rev PSA ticket creation timed out for {workflow.ticket_description}; verify PSA before retrying.",
                )
                db.commit()
                return
            workflow.ticket_id = ticket_id
            workflow.status = "Open"
            workflow.last_checked_at = datetime.utcnow()
            workflow.last_error = None
            record_psa_activity(
                db, project.id, "psa_ticket_created",
                f"Created Rev PSA ticket {ticket_id}: {workflow.ticket_description} — assigned to {workflow.assignee_name}",
            )
            db.commit()
            return

        _, _, completed_status_id, _ = psa_ticket_ids()
        current_status = await revio_psa_ticket_status(workflow.ticket_id)
        workflow.last_checked_at = datetime.utcnow()
        workflow.last_error = None
        if current_status != completed_status_id:
            workflow.status = "Open"
            db.commit()
            return

        workflow.status = "Completed"
        workflow.completed_at = datetime.utcnow()
        rule = PSA_TICKET_RULES[workflow.workflow_key]
        completed_milestone = rule.get("completed_milestone")
        if completed_milestone:
            complete_automation_milestone(db, project, completed_milestone)
        record_psa_activity(
            db, project.id, "psa_ticket_completed",
            f"Rev PSA ticket {workflow.ticket_id} completed: {workflow.ticket_description}",
        )
        next_key = rule.get("next")
        next_workflow = queue_psa_ticket(db, project, next_key) if next_key else None
        db.commit()
        if next_workflow and next_workflow.status in ("Pending", "Retry"):
            await process_psa_ticket_workflow(next_workflow.id)
    except Exception as exc:
        logger.exception("Rev PSA ticket workflow failed for workflow %s", workflow_id)
        db.rollback()
        workflow = db.get(PsaTicketWorkflow, workflow_id)
        if workflow and workflow.status not in ("Completed", "Needs Review"):
            workflow.status = "Needs Review" if (
                isinstance(exc, httpx.HTTPStatusError) and 400 <= exc.response.status_code < 500
            ) else "Retry"
            workflow.last_error = str(exc)[:2000]
            workflow.last_checked_at = datetime.utcnow()
            project = db.get(Project, workflow.project_id)
            if project:
                record_psa_activity(
                    db, project.id, "psa_ticket_retry" if workflow.status == "Retry" else "psa_ticket_review",
                    f"Rev PSA automation could not process {workflow.ticket_description}: {workflow.last_error}",
                )
            db.commit()
    finally:
        db.close()

async def psa_ticket_maintenance():
    interval = max(300, int(os.getenv("REVIO_PSA_TICKET_CHECK_SECONDS", "3600")))
    while True:
        await asyncio.sleep(interval)
        db = SessionLocal()
        try:
            workflow_query = select(PsaTicketWorkflow.id).where(
                PsaTicketWorkflow.status.in_(("Pending", "Retry", "Open"))
            )
            if not psa_ticket_automation_enabled():
                workflow_query = workflow_query.where(
                    PsaTicketWorkflow.workflow_key == "update_go_live_license_count"
                )
            workflow_ids = list(db.scalars(workflow_query).all())
        finally:
            db.close()
        for workflow_id in workflow_ids:
            await process_psa_ticket_workflow(workflow_id)


async def graph_send_project_notification(
    recipient: str,
    subject: str,
    body: str,
    sender: str | None = None,
    *,
    use_order_credentials: bool = False,
):
    if use_order_credentials:
        if not order_graph_configured():
            raise RuntimeError("Microsoft Graph credentials for the Orders monitor are not configured")
    elif not graph_configured():
        raise RuntimeError("Microsoft Graph is not configured")
    sender_address = (
        sender
        or os.getenv("PSA_NOTIFICATION_SENDER", "projectintake@bullfrog.net")
    ).strip()
    if not sender_address:
        raise RuntimeError("The project notification sender is not configured")
    async with httpx.AsyncClient(timeout=30.0) as client:
        token = (
            await order_graph_access_token(client)
            if use_order_credentials
            else await graph_access_token(client)
        )
        response = await client.post(
            f"{GRAPH_API}/users/{quote(sender_address, safe='')}/sendMail",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={
                "message": {
                    "subject": subject,
                    "body": {"contentType": "HTML", "content": body},
                    "toRecipients": [{"emailAddress": {"address": recipient}}],
                },
                "saveToSentItems": True,
            },
        )
        response.raise_for_status()


def notification_was_sent(db: Session, project_id: int, event_key: str) -> bool:
    return db.scalar(
        select(ProjectActivity.id).where(
            ProjectActivity.project_id == project_id,
            ProjectActivity.action == "notification_sent",
            ProjectActivity.field_name == event_key,
        )
    ) is not None


def record_notification_sent(
    db: Session, project_id: int, event_key: str, description: str
):
    db.add(ProjectActivity(
        project_id=project_id,
        actor_name="Bullfrog Automation",
        actor_email=None,
        action="notification_sent",
        field_name=event_key,
        old_value=None,
        new_value="Sent",
        description=description,
    ))


async def send_go_live_notification(project_id: int, milestone_id: int):
    event_key = f"go_live:{milestone_id}"
    db = SessionLocal()
    try:
        project = db.get(Project, project_id)
        milestone = db.get(Milestone, milestone_id)
        if (
            not project
            or not milestone
            or milestone.status != "Complete"
            or normalize_customer_name(milestone.name) != "golive"
            or notification_was_sent(db, project_id, event_key)
        ):
            return False
        snapshot = {
            "customer": project.customer,
            "project_name": project.project_name,
            "project_type": project.project_type,
            "target_date": project.target_date,
            "engineer": project.engineer,
            "csm": project.technical_manager,
        }
    finally:
        db.close()

    app_url = (os.getenv("APP_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
    project_link = (
        f'<p><a href="{html.escape(app_url)}">Open Bullfrog Projects</a></p>'
        if app_url else ""
    )
    body = f"""
      <p><strong>{html.escape(snapshot['customer'])}</strong> has reached the Go Live milestone.</p>
      <table>
        <tr><td><strong>Project</strong></td><td>{html.escape(snapshot['project_name'])}</td></tr>
        <tr><td><strong>Project Type</strong></td><td>{html.escape(snapshot['project_type'])}</td></tr>
        <tr><td><strong>Go-Live Date</strong></td><td>{html.escape(str(snapshot['target_date'] or 'Not set'))}</td></tr>
        <tr><td><strong>Engineer</strong></td><td>{html.escape(snapshot['engineer'] or 'Not assigned')}</td></tr>
        <tr><td><strong>Customer Success Manager</strong></td><td>{html.escape(snapshot['csm'] or 'Not assigned')}</td></tr>
      </table>
      {project_link}
    """
    recipient = os.getenv("GO_LIVE_NOTIFICATION_EMAIL", "carrie@bullfrog.net").strip()
    await graph_send_project_notification(
        recipient,
        f"Project Go Live — {snapshot['customer']}",
        body,
    )

    db = SessionLocal()
    try:
        if not notification_was_sent(db, project_id, event_key):
            record_notification_sent(
                db, project_id, event_key,
                f"Sent Go Live notification to {recipient}",
            )
            db.commit()
    finally:
        db.close()
    return True


def parse_revio_milestone_date(value) -> date | None:
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None


def revio_milestone_complete(item: dict) -> bool:
    completed = revio_value(
        item, "completedDate", "dateCompleted", "completionDate", "completedAt", "isCompleted"
    )
    if isinstance(completed, bool):
        return completed
    if completed not in (None, "", False):
        return True
    status_value = revio_value(item, "statusName", "status", "milestoneStatus")
    if isinstance(status_value, dict):
        status_value = revio_value(status_value, "name", "statusName", "displayName")
    return "complete" in normalize_customer_name(str(status_value or ""))


async def run_daily_project_notifications() -> dict:
    # Retry any Go Live notification that could not be sent at checkbox time.
    db = SessionLocal()
    try:
        completed_go_lives = list(db.execute(
            select(Milestone.project_id, Milestone.id).where(
                Milestone.status == "Complete",
                Milestone.name.ilike("Go Live"),
            )
        ).all())
    finally:
        db.close()
    go_live_sent = 0
    for project_id, milestone_id in completed_go_lives:
        try:
            if await send_go_live_notification(project_id, milestone_id):
                go_live_sent += 1
        except Exception:
            logger.exception("Unable to send Go Live notification for project %s", project_id)

    db = SessionLocal()
    try:
        projects = list(db.scalars(
            select(Project).where(
                Project.revio_project_id.is_not(None),
                Project.stage != "Complete",
            )
        ).all())
        sent_keys = {
            (activity.project_id, activity.field_name)
            for activity in db.scalars(
                select(ProjectActivity).where(
                    ProjectActivity.action == "notification_sent"
                )
            ).all()
        }
    finally:
        db.close()

    today = datetime.now(ZoneInfo(
        os.getenv("PROJECT_NOTIFICATION_TIMEZONE", "America/New_York")
    )).date()
    approaching_days = max(1, int(os.getenv("FOC_APPROACHING_DAYS", "7")))
    alerts: list[dict] = []
    for project in projects:
        try:
            response = await revio_project_api_request(
                "GET",
                f"/project-management/api/v1/projects/{quote(str(project.revio_project_id), safe='')}/milestones",
                params={"archivedFilter": "Active", "page": 1, "pageSize": 100},
            )
            milestones = revio_records(response)
        except Exception:
            logger.exception("Unable to read Rev PSA milestones for project %s", project.id)
            continue
        for item in milestones:
            if revio_milestone_complete(item):
                continue
            name = str(revio_value(item, "milestoneName", "name", "title") or "Unnamed milestone")
            milestone_id = str(revio_value(
                item, "milestoneId", "projectMilestoneId", "id"
            ) or normalize_customer_name(name))
            status_value = revio_value(item, "statusName", "status", "milestoneStatus")
            if isinstance(status_value, dict):
                status_value = revio_value(status_value, "name", "statusName", "displayName")
            status_name = str(status_value or "Active")
            normalized_status = normalize_customer_name(status_name)
            target_date = parse_revio_milestone_date(revio_value(
                item, "targetDate", "dueDate", "endDate"
            ))
            days_until = (target_date - today).days if target_date else None
            target_key = target_date.isoformat() if target_date else "no-date"

            event_type = None
            reason = None
            if (
                normalize_customer_name(name) in ("focreceived", "focrecieved")
                and (
                    "approach" in normalized_status
                    or (days_until is not None and 0 <= days_until <= approaching_days)
                )
            ):
                event_type = "foc_approaching"
                reason = (
                    f"FOC is approaching in {days_until} day{'s' if days_until != 1 else ''}"
                    if days_until is not None else "FOC is marked Approaching in Rev PSA"
                )
            elif (
                "pastdue" in normalized_status
                or "overdue" in normalized_status
                or (days_until is not None and days_until < 0)
            ):
                event_type = "milestone_past_due"
                reason = (
                    f"{abs(days_until)} day{'s' if abs(days_until) != 1 else ''} past due"
                    if days_until is not None else "Marked past due in Rev PSA"
                )
            if not event_type:
                continue
            event_key = f"{event_type}:{milestone_id}:{target_key}"
            if (project.id, event_key) in sent_keys:
                continue
            alerts.append({
                "project_id": project.id,
                "event_key": event_key,
                "customer": project.customer,
                "project_name": project.project_name,
                "milestone": name,
                "status": status_name,
                "target_date": target_date,
                "reason": reason,
            })

    if not alerts:
        return {"go_live_sent": go_live_sent, "milestone_alerts_sent": 0}

    rows = "".join(
        "<tr>"
        f"<td>{html.escape(alert['customer'])}</td>"
        f"<td>{html.escape(alert['project_name'])}</td>"
        f"<td>{html.escape(alert['milestone'])}</td>"
        f"<td>{html.escape(str(alert['target_date'] or 'Not set'))}</td>"
        f"<td>{html.escape(alert['status'])}</td>"
        f"<td>{html.escape(alert['reason'])}</td>"
        "</tr>"
        for alert in alerts
    )
    app_url = (os.getenv("APP_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
    project_link = (
        f'<p><a href="{html.escape(app_url)}">Open Bullfrog Projects</a></p>'
        if app_url else ""
    )
    body = f"""
      <p>The daily Bullfrog Projects milestone review found <strong>{len(alerts)}</strong> item(s) requiring attention.</p>
      <table>
        <thead><tr><th>Customer</th><th>Project</th><th>Milestone</th><th>Target</th><th>Rev PSA Status</th><th>Reason</th></tr></thead>
        <tbody>{rows}</tbody>
      </table>
      {project_link}
    """
    recipient = os.getenv(
        "PSA_MILESTONE_NOTIFICATION_EMAIL", "psanotification@bullfrog.net"
    ).strip()
    await graph_send_project_notification(
        recipient,
        f"Bullfrog Projects milestone alerts — {len(alerts)} item(s)",
        body,
    )
    db = SessionLocal()
    try:
        for alert in alerts:
            if not notification_was_sent(db, alert["project_id"], alert["event_key"]):
                record_notification_sent(
                    db, alert["project_id"], alert["event_key"],
                    f"Sent {alert['reason']} notification for {alert['milestone']} to {recipient}",
                )
        db.commit()
    finally:
        db.close()
    return {"go_live_sent": go_live_sent, "milestone_alerts_sent": len(alerts)}


async def project_notification_maintenance():
    while True:
        timezone_name = os.getenv(
            "PROJECT_NOTIFICATION_TIMEZONE", "America/New_York"
        ).strip() or "America/New_York"
        try:
            local_zone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            logger.error("Unknown project notification timezone %s; using UTC", timezone_name)
            local_zone = timezone.utc
        now = datetime.now(local_zone)
        run_hour = min(23, max(0, int(os.getenv("PROJECT_NOTIFICATION_HOUR", "7"))))
        next_run = now.replace(hour=run_hour, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        await asyncio.sleep(max(1, (next_run - now).total_seconds()))
        try:
            await run_daily_project_notifications()
        except Exception:
            logger.exception("Daily project notification check failed")


def next_hardware_reconciliation_at(now: datetime | None = None) -> datetime:
    """Return the next daily hardware-payment reconciliation as naive UTC."""
    timezone_name = os.getenv(
        "HARDWARE_ORDER_RECONCILIATION_TIMEZONE", "America/New_York"
    ).strip() or "America/New_York"
    try:
        local_zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        logger.error(
            "Unknown hardware reconciliation timezone %s; using UTC", timezone_name
        )
        local_zone = timezone.utc
    run_hour = min(
        23, max(0, int(os.getenv("HARDWARE_ORDER_RECONCILIATION_HOUR", "7")))
    )
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    local_now = current.astimezone(local_zone)
    next_run = local_now.replace(hour=run_hour, minute=0, second=0, microsecond=0)
    if next_run <= local_now:
        next_run += timedelta(days=1)
    return next_run.astimezone(timezone.utc).replace(tzinfo=None)


async def graph_send_hardware_order_email(
    project: dict, billing_customer: dict, signed_quote: dict, payment_status: dict
):
    if not graph_configured():
        raise RuntimeError("Microsoft Graph is not configured")
    sender = quote(os.environ["MS_INTAKE_MAILBOX"], safe="")
    recipient = os.getenv("HARDWARE_ORDER_EMAIL", "sales@bullfrog.net").strip()
    app_url = (os.getenv("APP_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
    customer = html.escape(project["customer"])
    project_name = html.escape(project["project_name"])
    project_type = html.escape(project["project_type"])
    sales_owner = html.escape(project.get("sales_owner") or "Not assigned")
    billing_id = html.escape(billing_customer["customer_id"])
    source_type = html.escape(signed_quote.get("source_type") or "Quote")
    source_number = html.escape(str(signed_quote.get("source_number") or signed_quote.get("quote_id") or ""))
    source_description = html.escape(signed_quote["description"])
    payment_numbers = ", ".join(
        f"#{payment['payment_id']}"
        for payment in payment_status.get("payments", [])
    ) or "Not returned"
    product_rows = "".join(
        "<tr><td>" + html.escape(str(product.get("quantity") or "")) + "</td><td>"
        + html.escape(product.get("description") or "") + "</td><td>"
        + html.escape(str(product.get("rate") if product.get("rate") is not None else "")) + "</td></tr>"
        for product in signed_quote["products"]
    )
    if not product_rows:
        product_rows = '<tr><td colspan="3">No product or charge lines were returned for this selection.</td></tr>'
    project_link = f'<p><a href="{html.escape(app_url)}">Open Bullfrog Projects</a></p>' if app_url else ""
    body = f"""
        <p>The selected bill for <strong>{customer}</strong> has been fully paid in Rev.io Billing.</p>
        <table>
          <tr><td><strong>Rev.io Billing Customer ID</strong></td><td>{billing_id}</td></tr>
          <tr><td><strong>Project</strong></td><td>{project_name}</td></tr>
          <tr><td><strong>Project Type</strong></td><td>{project_type}</td></tr>
          <tr><td><strong>Sales Owner</strong></td><td>{sales_owner}</td></tr>
          <tr><td><strong>Rev.io Source</strong></td><td>{source_type} #{source_number}</td></tr>
          <tr><td><strong>Bill Amount</strong></td><td>${payment_status['bill_amount']:,.2f}</td></tr>
          <tr><td><strong>Payments Applied</strong></td><td>${payment_status['amount_applied']:,.2f}</td></tr>
          <tr><td><strong>Payment Record(s)</strong></td><td>{html.escape(payment_numbers)}</td></tr>
          <tr><td><strong>Verified Bill Balance</strong></td><td>$0.00</td></tr>
        </table>
        <h3>{source_type} Description</h3>
        <p style="white-space: pre-wrap;">{source_description}</p>
        <h3>Products and Charges</h3>
        <table>
          <thead><tr><th>Quantity</th><th>Description</th><th>Rate</th></tr></thead>
          <tbody>{product_rows}</tbody>
        </table>
        <p><strong>Please order the hardware for this customer.</strong></p>
        {project_link}
    """
    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await graph_access_token(client)
        response = await client.post(
            f"{GRAPH_API}/users/{sender}/sendMail",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={
                "message": {
                    "subject": f"Hardware order ready — {project['customer']}",
                    "body": {"contentType": "HTML", "content": body},
                    "toRecipients": [{"emailAddress": {"address": recipient}}],
                },
                "saveToSentItems": True,
            },
        )
        response.raise_for_status()

async def process_hardware_order_workflow(project_id: int):
    db = SessionLocal()
    workflow = None
    try:
        workflow = db.scalar(select(HardwareOrderWorkflow).where(HardwareOrderWorkflow.project_id == project_id))
        project = db.get(Project, project_id)
        if (
            not workflow
            or not project
            or workflow.email_sent_at is not None
            or workflow.status in ("Sent", "Sending", "Needs Review")
        ):
            return
        previous_status = workflow.status
        previous_balance = workflow.last_balance
        claim = db.execute(
            update(HardwareOrderWorkflow)
            .where(
                HardwareOrderWorkflow.id == workflow.id,
                HardwareOrderWorkflow.email_sent_at.is_(None),
                HardwareOrderWorkflow.status.notin_(("Sent", "Sending", "Needs Review", "Checking")),
            )
            .values(status="Checking", updated_at=datetime.utcnow())
            .execution_options(synchronize_session=False)
        )
        if claim.rowcount != 1:
            db.rollback()
            return
        db.commit()
        workflow = db.get(HardwareOrderWorkflow, workflow.id)
        project = db.get(Project, project_id)
        billing_customer = await revio_billing_find_customer(project.customer)
        signed_quote = await revio_billing_selected_source(billing_customer["customer_id"], project.quote_id)
        payment_status = await revio_billing_bill_payment_status(
            billing_customer["customer_id"], signed_quote
        )
        balance = payment_status["remaining"]
        workflow.revio_customer_id = billing_customer["customer_id"]
        workflow.revio_customer_name = billing_customer["customer_name"]
        workflow.last_balance = str(balance)
        workflow.last_checked_at = datetime.utcnow()
        workflow.last_error = None

        if not payment_status["paid"]:
            workflow.status = "Waiting for zero balance"
            if previous_status != workflow.status or previous_balance != workflow.last_balance:
                record_automation_activity(
                    db, project.id, "hardware_order_waiting",
                    f"Rev.io Billing verified {billing_customer['customer_name']}; "
                    f"hardware order is waiting for Bill #{payment_status['bill_number']} "
                    f"to be fully paid (bill amount: ${payment_status['bill_amount']:,.2f}; "
                    f"payments applied: ${payment_status['amount_applied']:,.2f}; "
                    f"remaining: ${balance:,.2f})",
                    old_value=previous_balance, new_value=workflow.last_balance,
                )
            db.commit()
            return

        project_snapshot = {
            "customer": project.customer, "project_name": project.project_name,
            "project_type": project.project_type, "sales_owner": project.sales_owner,
        }
        workflow.status = "Sending"
        db.commit()
        try:
            await graph_send_hardware_order_email(
                project_snapshot, billing_customer, signed_quote, payment_status
            )
        except httpx.TimeoutException:
            workflow.status = "Needs Review"
            workflow.last_error = "The email request timed out. Delivery is uncertain, so automatic retries are paused."
            record_automation_activity(
                db, project.id, "hardware_order_review",
                f"Rev.io Bill #{payment_status['bill_number']} is fully paid, but the Sales email timed out. "
                "Automatic retry is paused to prevent a duplicate email.",
            )
            db.commit()
            logger.exception("Hardware order email timed out for project %s", project_id)
            return

        workflow.status = "Sent"
        workflow.email_sent_at = datetime.utcnow()
        record_automation_activity(
            db, project.id, "hardware_order_sent",
            f"Rev.io Billing verified Bill #{payment_status['bill_number']} was fully paid "
            f"(${payment_status['amount_applied']:,.2f} applied; $0.00 remaining), then notified "
            f"{os.getenv('HARDWARE_ORDER_EMAIL', 'sales@bullfrog.net')} to order hardware",
            old_value=previous_status, new_value="Sent",
        )
        hardware_ticket = None
        if psa_ticket_automation_enabled():
            try:
                hardware_ticket = queue_psa_ticket(db, project, "hardware_ordered")
            except RuntimeError as exc:
                record_psa_activity(
                    db, project.id, "psa_ticket_review",
                    f"Hardware email was sent, but the Rev PSA hardware ticket could not be queued: {exc}",
                )
        db.commit()
        if hardware_ticket and hardware_ticket.status in ("Pending", "Retry"):
            await process_psa_ticket_workflow(hardware_ticket.id)
    except Exception as exc:
        logger.exception("Hardware order workflow failed for project %s", project_id)
        db.rollback()
        workflow = db.scalar(select(HardwareOrderWorkflow).where(HardwareOrderWorkflow.project_id == project_id))
        project = db.get(Project, project_id)
        if workflow and project and workflow.status != "Sent":
            old_error = workflow.last_error
            workflow.status = "Retry"
            workflow.last_error = str(exc)[:2000]
            workflow.last_checked_at = datetime.utcnow()
            if old_error != workflow.last_error:
                record_automation_activity(
                    db, project.id, "hardware_order_retry",
                    f"Hardware order check could not complete: {workflow.last_error}. It will retry automatically.",
                )
            db.commit()
    finally:
        db.close()


async def process_revio_webhook_event(event_id: int):
    db = SessionLocal()
    try:
        event = db.get(AutomationEvent, event_id)
        if not event or event.status == "Completed":
            return
        event.status = "Processing"
        event.attempts += 1
        event.last_error = None
        event_type = event.event_type
        payment_id = event.object_id
        db.commit()
    finally:
        db.close()

    try:
        if event_type not in REVIO_PAYMENT_WEBHOOK_EVENTS:
            db = SessionLocal()
            try:
                event = db.get(AutomationEvent, event_id)
                event.status = "Ignored"
                event.detail = f"No Bullfrog automation is configured for {event_type}."
                event.processed_at = datetime.utcnow()
                db.commit()
            finally:
                db.close()
            return
        if not payment_id or not str(payment_id).isdigit():
            raise RuntimeError(f"{event_type} did not include a numeric payment object ID")

        context = await revio_billing_payment_event_context(str(payment_id))
        bill_ids = context["bill_ids"]
        db = SessionLocal()
        try:
            event = db.get(AutomationEvent, event_id)
            event.customer_id = context["customer_id"]
            try:
                saved_payload = json.loads(event.payload_json or "{}")
            except (TypeError, ValueError):
                saved_payload = {}
            if not isinstance(saved_payload, dict):
                saved_payload = {"notification": saved_payload}
            saved_payload["_bullfrog"] = {
                "bill_items_loaded": False,
                "payment_reference": context.get("reference_number"),
                "customer_name": context.get("customer_name"),
                "bill_ids": bill_ids,
                "applications": context.get("applications") or [],
                "bill_details": [],
            }
            event.payload_json = json.dumps(saved_payload, sort_keys=True, default=str)
            source_ids = [value for bill_id in bill_ids for value in (f"bill:{bill_id}", bill_id)]
            rows = []
            if source_ids:
                rows = list(db.execute(
                    select(Project, HardwareOrderWorkflow)
                    .join(HardwareOrderWorkflow, HardwareOrderWorkflow.project_id == Project.id)
                    .where(Project.quote_id.in_(source_ids))
                ).all())
            if rows and not context.get("customer_name"):
                context["customer_name"] = rows[0][0].customer
                saved_payload["_bullfrog"]["customer_name"] = context["customer_name"]
                event.payload_json = json.dumps(
                    saved_payload, sort_keys=True, default=str
                )

            affected_project_ids = []
            review_project_ids = set()
            review_projects = []
            for project, workflow in rows:
                affected_project_ids.append(project.id)
                if event_type in REVIO_PAYMENT_PROBLEM_EVENTS and workflow.email_sent_at is not None:
                    workflow.status = "Needs Review"
                    workflow.last_error = (
                        f"Rev.io reported {event_type.replace('_', ' ').title()} for Payment "
                        f"#{payment_id} after the hardware-order email was sent."
                    )
                    workflow.last_checked_at = datetime.utcnow()
                    record_automation_activity(
                        db,
                        project.id,
                        "hardware_payment_reversed",
                        workflow.last_error,
                    )
                    review_projects.append(project.customer)
                    review_project_ids.add(project.id)
                elif workflow.email_sent_at is None:
                    workflow.status = "Pending"
                    workflow.last_error = None

            if len(rows) == 1:
                event.project_id = rows[0][0].id
            bill_label = ", ".join(f"#{bill_id}" for bill_id in bill_ids) or "no bill returned"
            if not rows:
                event.status = "Ignored"
                event.detail = (
                    f"Payment #{payment_id} referenced {bill_label}; no active Hardware Payment "
                    "workflow is linked to those bills."
                )
            else:
                event.status = "Completed"
                event.detail = (
                    f"Matched Payment #{payment_id} to {len(rows)} project(s) using Bill(s) "
                    f"{bill_label}."
                )
                if review_projects:
                    event.detail += " Payment reversal review required for: " + ", ".join(review_projects) + "."
            event.processed_at = datetime.utcnow()
            db.commit()
        finally:
            db.close()

        for project_id in affected_project_ids:
            if project_id not in review_project_ids:
                await process_hardware_order_workflow(project_id)
    except Exception as exc:
        logger.exception("Rev.io webhook event %s failed", event_id)
        db = SessionLocal()
        try:
            event = db.get(AutomationEvent, event_id)
            if event:
                event.status = "Failed"
                event.last_error = str(exc)[:2000]
                event.processed_at = datetime.utcnow()
                db.commit()
        finally:
            db.close()

async def hardware_order_maintenance():
    while True:
        next_run = next_hardware_reconciliation_at()
        delay = (
            next_run.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
        ).total_seconds()
        await asyncio.sleep(max(1, delay))
        db = SessionLocal()
        try:
            project_ids = list(db.scalars(
                select(HardwareOrderWorkflow.project_id).where(
                    HardwareOrderWorkflow.status.in_(("Pending", "Waiting for zero balance", "Retry")),
                    HardwareOrderWorkflow.email_sent_at.is_(None),
                )
            ).all())
        finally:
            db.close()
        for project_id in project_ids:
            await process_hardware_order_workflow(project_id)

@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    ensure_database_schema()
    seed_database()
    ensure_project_workflow_milestones()
    ensure_project_phase_names()
    ensure_project_work_items()
    graph_task = asyncio.create_task(graph_subscription_maintenance())
    order_folder_task = asyncio.create_task(order_folder_notification_maintenance())
    quote_task = asyncio.create_task(revio_quote_approval_maintenance())
    hardware_task = asyncio.create_task(hardware_order_maintenance())
    webex_task = asyncio.create_task(project_webex.maintain())
    notification_task = asyncio.create_task(project_notification_maintenance())
    # Always maintain the explicitly enabled Go-Live license-count workflow.
    # The feature flag controls only the broader legacy milestone ticket chain.
    psa_ticket_task = asyncio.create_task(psa_ticket_maintenance())
    try:
        yield
    finally:
        graph_task.cancel()
        order_folder_task.cancel()
        quote_task.cancel()
        hardware_task.cancel()
        webex_task.cancel()
        notification_task.cancel()
        psa_ticket_task.cancel()

app = FastAPI(title="Bullfrog Project Command Center", version="1.6.0", lifespan=lifespan)
def webex_oauth_configured() -> bool:
    return all(os.getenv(key) for key in (
        "WEBEX_CLIENT_ID", "WEBEX_CLIENT_SECRET", "WEBEX_REDIRECT_URI",
        "WEBEX_ALLOWED_DOMAIN", "SESSION_SECRET",
    ))

@app.middleware("http")
async def require_webex_login(request: Request, call_next):
    path = request.url.path
    public_path = (
        path == "/api/health"
        or path == "/login"
        or path == "/auth/webex"
        or path == "/auth/callback"
        or path == "/api/intake/email"
        or path == "/api/graph/notifications"
        or path.startswith("/api/webhooks/revio-billing/")
        or path.startswith("/api/mcp/")
        or path.startswith("/static/")
    )
    if public_path:
        return await call_next(request)
    if not webex_oauth_configured():
        return JSONResponse(
            {"detail": "Webex SSO is not configured. Check the required environment variables."},
            status_code=503,
        )
    if not request.session.get("user"):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        if path == "/":
            project_id = request.query_params.get("project", "")
            if project_id.isascii() and project_id.isdigit() and len(project_id) <= 15:
                request.session["open_project"] = project_id
            else:
                request.session.pop("open_project", None)
        return RedirectResponse("/login", status_code=303)
    return await call_next(request)

# Add SessionMiddleware after the auth middleware so it wraps authentication
# and makes request.session available before the access check runs.
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET") or secrets.token_urlsafe(48),
    same_site="lax",
    https_only=True,
    max_age=8 * 60 * 60,
)

BASE_DIR = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if request.session.get("user"):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"configured": webex_oauth_configured(), "error": None},
    )

@app.get("/auth/webex")
def webex_login(request: Request):
    if not webex_oauth_configured():
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"configured": False, "error": "Webex SSO is not configured."},
            status_code=503,
        )
    state = secrets.token_urlsafe(32)
    request.session["oauth_state"] = state
    params = urlencode({
        "response_type": "code",
        "client_id": os.environ["WEBEX_CLIENT_ID"],
        "redirect_uri": os.environ["WEBEX_REDIRECT_URI"],
        "scope": "spark:people_read",
        "state": state,
    })
    return RedirectResponse(f"https://webexapis.com/v1/authorize?{params}", status_code=303)

@app.get("/auth/callback")
async def webex_callback(request: Request, code: str | None = None, state: str | None = None):
    expected_state = request.session.pop("oauth_state", None)
    if not code or not state or not expected_state or not secrets.compare_digest(state, expected_state):
        return templates.TemplateResponse(
            request=request, name="login.html",
            context={"configured": True, "error": "The Webex sign-in could not be verified. Please try again."},
            status_code=400,
        )

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            token_response = await client.post(
                "https://webexapis.com/v1/access_token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": os.environ["WEBEX_CLIENT_ID"],
                    "client_secret": os.environ["WEBEX_CLIENT_SECRET"],
                    "code": code,
                    "redirect_uri": os.environ["WEBEX_REDIRECT_URI"],
                },
                headers={"Accept": "application/json"},
            )
            token_response.raise_for_status()
            access_token = token_response.json()["access_token"]
            person_response = await client.get(
                "https://webexapis.com/v1/people/me",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            )
            person_response.raise_for_status()
            person = person_response.json()
    except (httpx.HTTPError, KeyError, ValueError):
        return templates.TemplateResponse(
            request=request, name="login.html",
            context={"configured": True, "error": "Webex could not complete the sign-in. Please try again."},
            status_code=502,
        )

    emails = person.get("emails") or []
    email = str(emails[0]).lower().strip() if emails else ""
    allowed_domain = os.environ["WEBEX_ALLOWED_DOMAIN"].lower().lstrip("@").strip()
    allowed_org = os.getenv("WEBEX_ALLOWED_ORG_ID", "").strip()
    valid_domain = email.endswith(f"@{allowed_domain}")
    valid_org = not allowed_org or person.get("orgId") == allowed_org
    if not valid_domain or not valid_org:
        request.session.clear()
        return templates.TemplateResponse(
            request=request, name="login.html",
            context={"configured": True, "error": "This Webex account is not authorized for Bullfrog Projects."},
            status_code=403,
        )

    project_id = request.session.get("open_project")
    request.session.clear()
    request.session["user"] = {
        "name": person.get("displayName") or email,
        "email": email,
        "org_id": person.get("orgId"),
    }
    return RedirectResponse(f"/?project={project_id}" if project_id else "/", status_code=303)

@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"user": request.session.get("user")},
    )

@app.get("/api/health")
def health():
    return {"status": "ok", "sales_intake_version": "2026-11-19-sales-attachments-v2", "email_intake_subject": "New Project", "milestone_owner_display": True, "milestone_owner_rules_version": 2, "quote_handoff_email_version": 2, "project_planner_version": 1, "actual_labor_version": 1, "profitability_inventory_version": 1, "profitability_milestone_version": 1, "profitability_dates_version": 1}


@app.post("/api/webhooks/revio-billing/{token}")
async def receive_revio_billing_webhook(
    token: str, request: Request, background_tasks: BackgroundTasks
):
    expected_token = (os.getenv("REVIO_WEBHOOK_TOKEN") or "").strip()
    if not expected_token:
        raise HTTPException(503, "Rev.io Billing webhooks are not configured")
    if not secrets.compare_digest(token, expected_token):
        raise HTTPException(404, "Webhook receiver not found")

    raw_body = await request.body()
    confirmation_code = request.headers.get("X-Hook-Secret")
    try:
        payload = json.loads(raw_body) if raw_body.strip() else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = {}

    # Rev.io activates a receiver by sending its confirmation code in this
    # header. Echoing it with 200 OK activates the receiver immediately.
    probe = payload if isinstance(payload, dict) else {}
    if confirmation_code and not revio_webhook_value(probe, "event_id", "eventId", "event_type", "eventType"):
        return JSONResponse(
            {"ok": True, "receiver": "confirmed"},
            headers={"X-Hook-Secret": confirmation_code},
        )

    notifications = payload if isinstance(payload, list) else [payload]
    queued = []
    db = SessionLocal()
    try:
        for notification in notifications:
            if not isinstance(notification, dict):
                continue
            event_type = normalize_revio_webhook_event_type(
                revio_webhook_value(notification, "event_type", "eventType", "type")
            )
            if not event_type:
                continue
            object_id = revio_webhook_value(
                notification, "object_id", "objectId", "resource_id", "resourceId"
            )
            provider_event_id = revio_webhook_value(
                notification, "event_id", "eventId", "id"
            )
            fingerprint = hashlib.sha256(
                json.dumps(notification, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            event_key = f"revio:{provider_event_id or fingerprint}"
            existing = db.scalar(
                select(AutomationEvent).where(AutomationEvent.event_key == event_key)
            )
            if existing:
                queued.append({"id": existing.id, "status": existing.status, "duplicate": True})
                continue
            event = AutomationEvent(
                event_key=event_key,
                source="Rev.io Billing",
                event_type=event_type,
                object_id=str(object_id) if object_id not in (None, "") else None,
                status="Received",
                payload_json=json.dumps(notification, sort_keys=True, default=str),
                detail="Webhook received and queued for processing.",
            )
            db.add(event)
            db.flush()
            queued.append({"id": event.id, "status": event.status, "duplicate": False})
        db.commit()
    finally:
        db.close()

    for item in queued:
        if not item["duplicate"]:
            background_tasks.add_task(process_revio_webhook_event, item["id"])
    return {"ok": True, "accepted": len(queued), "events": queued}


@app.get("/api/automations")
def get_automation_center(db: Session = Depends(get_db)):
    next_reconciliation = next_hardware_reconciliation_at()
    workflow_rows = list(db.execute(
        select(HardwareOrderWorkflow, Project)
        .join(Project, Project.id == HardwareOrderWorkflow.project_id)
        .order_by(HardwareOrderWorkflow.updated_at.desc())
    ).all())
    workflows = []
    for workflow, project in workflow_rows:
        next_check = None
        if workflow.email_sent_at is None and workflow.status in ("Pending", "Waiting for zero balance", "Retry"):
            next_check = next_reconciliation
        workflows.append({
            "id": workflow.id,
            "project_id": project.id,
            "customer": project.customer,
            "project_name": project.project_name,
            "billing_source": project.quote_id,
            "status": workflow.status,
            "remaining_balance": workflow.last_balance,
            "last_checked_at": workflow.last_checked_at,
            "next_check_at": next_check,
            "email_sent_at": workflow.email_sent_at,
            "last_error": workflow.last_error,
        })
    events = []
    for event in db.scalars(
        select(AutomationEvent).order_by(AutomationEvent.received_at.desc()).limit(100)
    ).all():
        references = automation_event_reference_details(event.payload_json, event.detail)
        events.append({
            "id": event.id,
            "source": event.source,
            "event_type": event.event_type,
            "object_id": event.object_id,
            "reference_number": references["reference_number"],
            "customer_name": references["customer_name"],
            "applied_to_bill_ids": references["bill_ids"],
            "applications": references["applications"],
            "bill_details": references["bill_details"],
            "details_loaded": references["details_loaded"],
            "customer_id": event.customer_id,
            "project_id": event.project_id,
            "status": event.status,
            "attempts": event.attempts,
            "detail": event.detail,
            "last_error": event.last_error,
            "received_at": event.received_at,
            "processed_at": event.processed_at,
        })
    attention_statuses = {"Retry", "Needs Review", "Failed"}
    return {
        "summary": {
            "active": sum(item["email_sent_at"] is None for item in workflows),
            "waiting": sum(item["status"] == "Waiting for zero balance" for item in workflows),
            "sent": sum(item["email_sent_at"] is not None for item in workflows),
            "attention": (
                sum(item["status"] in attention_statuses for item in workflows)
                + sum(item["status"] in attention_statuses for item in events)
            ),
        },
        "webhook": {
            "configured": bool((os.getenv("REVIO_WEBHOOK_TOKEN") or "").strip()),
            "events": sorted(REVIO_PAYMENT_WEBHOOK_EVENTS),
            "fallback_schedule": {
                "hour": min(23, max(0, int(os.getenv("HARDWARE_ORDER_RECONCILIATION_HOUR", "7")))),
                "timezone": os.getenv(
                    "HARDWARE_ORDER_RECONCILIATION_TIMEZONE", "America/New_York"
                ).strip() or "America/New_York",
                "next_run_at": next_reconciliation,
            },
        },
        "workflows": workflows,
        "events": events,
    }


@app.post("/api/automations/hardware/{project_id}/run")
async def run_hardware_automation_now(
    project_id: int, background_tasks: BackgroundTasks,
    request: Request, db: Session = Depends(get_db),
):
    project = db.get(Project, project_id)
    workflow = db.scalar(select(HardwareOrderWorkflow).where(
        HardwareOrderWorkflow.project_id == project_id
    ))
    if not project or not workflow:
        raise HTTPException(404, "Hardware Payment workflow not found")
    if workflow.email_sent_at is not None:
        raise HTTPException(409, "The hardware-order email has already been sent")
    old_status = workflow.status
    workflow.status = "Pending"
    workflow.last_error = None
    record_activity(
        db, project_id, request, "automation_run_requested",
        "Requested an immediate Hardware Payment Check from the Automation Center",
        field_name="hardware_order_workflow", old_value=old_status, new_value="Pending",
    )
    db.commit()
    background_tasks.add_task(process_hardware_order_workflow, project_id)
    return {"queued": True, "project_id": project_id}


@app.post("/api/automations/events/{event_id}/retry")
async def retry_automation_event(
    event_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db)
):
    event = db.get(AutomationEvent, event_id)
    if not event:
        raise HTTPException(404, "Automation event not found")
    if event.status not in ("Failed", "Received"):
        raise HTTPException(409, f"A {event.status} event cannot be retried")
    event.status = "Received"
    event.last_error = None
    event.detail = "Manual retry queued from the Automation Center."
    db.commit()
    background_tasks.add_task(process_revio_webhook_event, event_id)
    return {"queued": True, "event_id": event_id}


@app.post("/api/automations/events/{event_id}/details")
async def refresh_automation_event_details(
    event_id: int, db: Session = Depends(get_db)
):
    event = db.get(AutomationEvent, event_id)
    if not event:
        raise HTTPException(404, "Automation event not found")
    if not event.object_id or not str(event.object_id).isdigit():
        raise HTTPException(400, "This event does not include a numeric Rev.io Payment ID")
    context = await revio_billing_payment_event_context(
        str(event.object_id), include_bill_items=True
    )
    try:
        saved_payload = json.loads(event.payload_json or "{}")
    except (TypeError, ValueError):
        saved_payload = {}
    if not isinstance(saved_payload, dict):
        saved_payload = {"notification": saved_payload}
    saved_payload["_bullfrog"] = {
        "bill_items_loaded": True,
        "payment_reference": context.get("reference_number"),
        "customer_name": context.get("customer_name"),
        "bill_ids": context["bill_ids"],
        "applications": context.get("applications") or [],
        "bill_details": context.get("bill_details") or [],
    }
    event.payload_json = json.dumps(saved_payload, sort_keys=True, default=str)
    event.customer_id = context["customer_id"]
    db.commit()
    return {
        "payment_id": event.object_id,
        "reference_number": context.get("reference_number"),
        "customer_name": context.get("customer_name"),
        "applied_to_bill_ids": context["bill_ids"],
        "applications": context.get("applications") or [],
        "bill_details": context.get("bill_details") or [],
    }

@app.get("/api/me")
def get_current_user(request: Request):
    return request.session["user"]

@app.post("/api/notifications/test")
async def test_project_notifications(request: Request):
    user = request.session.get("user") or {}
    requested_by = html.escape(user.get("name") or user.get("email") or "Bullfrog user")
    sender = os.getenv("PSA_NOTIFICATION_SENDER", "projectintake@bullfrog.net").strip()
    recipients = [
        ("Go Live", os.getenv("GO_LIVE_NOTIFICATION_EMAIL", "carrie@bullfrog.net").strip()),
        ("Milestone Alert", os.getenv(
            "PSA_MILESTONE_NOTIFICATION_EMAIL", "psanotification@bullfrog.net"
        ).strip()),
    ]
    timestamp = datetime.now(timezone.utc).strftime("%B %d, %Y at %I:%M %p UTC")
    body = f"""
      <p><strong>Bullfrog Projects notification test</strong></p>
      <p>This is a test only. No project or milestone was changed.</p>
      <table>
        <tr><td><strong>Requested by</strong></td><td>{requested_by}</td></tr>
        <tr><td><strong>Sent at</strong></td><td>{html.escape(timestamp)}</td></tr>
        <tr><td><strong>Sender</strong></td><td>{html.escape(sender)}</td></tr>
      </table>
    """
    results = []
    errors = []
    for notification_type, recipient in recipients:
        try:
            await graph_send_project_notification(
                recipient,
                f"TEST — Bullfrog Projects {notification_type}",
                body,
                sender=sender,
            )
            results.append({"type": notification_type, "recipient": recipient, "status": "Sent"})
        except httpx.HTTPStatusError as exc:
            detail = f"HTTP {exc.response.status_code}"
            try:
                graph_error = exc.response.json().get("error", {})
                detail = graph_error.get("message") or detail
            except ValueError:
                pass
            errors.append(f"{notification_type} to {recipient}: {detail}")
            results.append({"type": notification_type, "recipient": recipient, "status": "Failed"})
        except (httpx.HTTPError, KeyError, RuntimeError) as exc:
            errors.append(f"{notification_type} to {recipient}: {exc}")
            results.append({"type": notification_type, "recipient": recipient, "status": "Failed"})
    if errors:
        raise HTTPException(
            502,
            "Notification test had an error: " + " | ".join(errors),
        )
    return {"status": "ok", "sender": sender, "results": results}

@app.post("/api/graph/notifications")
async def graph_notifications(
    request: Request, background_tasks: BackgroundTasks,
    validation_token: str | None = Query(None, alias="validationToken"),
):
    if validation_token is not None:
        return PlainTextResponse(validation_token)
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(400, "Invalid Microsoft Graph notification")
    expected_state = os.getenv("INTAKE_WEBHOOK_SECRET", "")
    message_ids = []
    for notification in payload.get("value", []):
        supplied_state = str(notification.get("clientState") or "")
        if not expected_state or not secrets.compare_digest(supplied_state, expected_state):
            continue
        resource_data = notification.get("resourceData") or {}
        message_id = resource_data.get("id")
        if not message_id:
            resource = unquote(str(notification.get("resource") or ""))
            marker = "/messages/"
            if marker in resource:
                message_id = resource.split(marker, 1)[1]
        if message_id:
            message_ids.append(str(message_id))
    if message_ids:
        background_tasks.add_task(graph_fetch_messages, message_ids)
    return Response(status_code=status.HTTP_202_ACCEPTED)

@app.post("/api/graph/sync")
async def sync_graph_mailbox():
    mailbox_result, quote_result = await asyncio.gather(
        graph_sync_recent_messages() if graph_configured() else asyncio.sleep(0, result=0),
        sync_revio_quote_approvals(),
        return_exceptions=True,
    )
    errors = []
    if isinstance(mailbox_result, Exception):
        detail = "Microsoft Graph rejected the mailbox request"
        if isinstance(mailbox_result, httpx.HTTPStatusError):
            try:
                graph_error = mailbox_result.response.json().get("error", {})
                detail = graph_error.get("message") or detail
            except ValueError:
                pass
        else:
            detail = str(mailbox_result)
        errors.append(f"Mailbox: {detail}")
        mailbox_imported = 0
    else:
        mailbox_imported = int(mailbox_result)
        try:
            await ensure_graph_subscription()
        except Exception:
            logger.exception("Unable to renew Graph subscription during manual intake sync")

    if isinstance(quote_result, Exception):
        errors.append(f"Rev PSA quotes: {quote_result}")
        quote_summary = {"checked": 0, "imported": 0, "baselined": 0}
    else:
        quote_summary = quote_result

    if errors and isinstance(mailbox_result, Exception) and isinstance(quote_result, Exception):
        raise HTTPException(502, " | ".join(errors))
    quote_imported = int(quote_summary.get("imported", 0))
    return {
        "status": "ok" if not errors else "partial",
        "imported": mailbox_imported + quote_imported,
        "mailbox_imported": mailbox_imported,
        "quote_imported": quote_imported,
        "quotes_checked": int(quote_summary.get("checked", 0)),
        "quotes_baselined": int(quote_summary.get("baselined", 0)),
        "warnings": errors,
    }


@app.post("/api/order-monitor/sync")
async def sync_order_monitor_now():
    try:
        return {"status": "ok", **(await sync_order_folder_notifications())}
    except httpx.HTTPStatusError as exc:
        detail = revio_http_error_detail(exc, "Microsoft Graph rejected the Orders-folder check")
        raise HTTPException(502, f"Orders-folder check failed with status {exc.response.status_code}: {detail}")
    except (httpx.HTTPError, RuntimeError, ValueError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(502, f"Orders-folder check failed: {exc}")


@app.get("/api/revio/quote-handoffs")
def quote_handoff_status(db: Session = Depends(get_db)):
    from quote_handoff import summary
    return {**summary(db), "mail_configured": graph_configured()}


@app.post("/api/revio/quote-handoffs/{quote_id}/retry")
async def retry_quote_handoff(quote_id: str, db: Session = Depends(get_db)):
    from quote_handoff import dispatch_pending
    # Only definitive mail rejections can be retried here, never ambiguous sends.
    result = db.execute(update(QuoteHandoffNotice).where(QuoteHandoffNotice.quote_id == quote_id,
        QuoteHandoffNotice.status == "Failed").values(status="Pending", error=None))
    db.commit()
    if result.rowcount != 1:
        raise HTTPException(409, "Only a rejected, unsent email can be retried. Check the delivery status first.")
    await dispatch_pending(SessionLocal, graph_send_project_notification, configured=graph_configured())
    return quote_handoff_status(db)


@app.post("/api/revio/quotes/sync-approved")
async def sync_approved_revio_quotes(request: Request):
    try:
        payload = await request.json()
    except ValueError:
        payload = {}
    quote_id = str(payload.get("quote_id") or "").strip() if isinstance(payload, dict) else ""
    try:
        result = await sync_revio_quote_approvals(quote_id or None)
    except httpx.HTTPStatusError as exc:
        detail = revio_http_error_detail(exc, "Rev PSA rejected the approved quote check")
        raise HTTPException(
            502,
            f"Rev PSA approved quote check failed with status {exc.response.status_code}: {detail}",
        )
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        raise HTTPException(502, f"Rev PSA approved quote check failed: {exc}")
    if not result.get("configured"):
        raise HTTPException(503, "Rev PSA is not configured")
    return {"status": "ok", **result}

@app.post("/api/intake/email", response_model=IntakeEmailOut, status_code=status.HTTP_201_CREATED)
def receive_intake_email(
    payload: IntakeEmailCreate, request: Request, response: Response,
    db: Session = Depends(get_db),
):
    configured_secret = os.getenv("INTAKE_WEBHOOK_SECRET", "")
    supplied_secret = request.headers.get("X-Intake-Secret", "")
    if not configured_secret:
        raise HTTPException(503, "Email intake is not configured")
    if not supplied_secret or not secrets.compare_digest(supplied_secret, configured_secret):
        raise HTTPException(401, "Invalid intake secret")

    if not is_project_intake_subject(payload.subject):
        return JSONResponse({"status": "ignored", "reason": "subject_not_new_project"}, status_code=200)

    existing = db.scalar(select(IntakeEmail).where(IntakeEmail.message_id == payload.message_id))
    if existing:
        response.status_code = status.HTTP_200_OK
        return existing

    item = IntakeEmail(**payload.model_dump())
    db.add(item)
    db.commit()
    db.refresh(item)
    return item

@app.get("/api/intake", response_model=list[IntakeEmailOut])
def list_intake(status_filter: str = Query("Pending", alias="status"), db: Session = Depends(get_db)):
    stmt = select(IntakeEmail).order_by(IntakeEmail.received_at.desc().nullslast(), IntakeEmail.created_at.desc())
    if status_filter:
        stmt = stmt.where(IntakeEmail.status == status_filter)
    return list(db.scalars(stmt).all())

@app.patch("/api/intake/{intake_id}/dismiss", response_model=IntakeEmailOut)
def dismiss_intake(intake_id: int, db: Session = Depends(get_db)):
    item = db.get(IntakeEmail, intake_id)
    if not item:
        raise HTTPException(404, "Intake email not found")
    if item.status == "Converted":
        raise HTTPException(409, "Converted intake cannot be dismissed")
    item.status = "Dismissed"
    db.commit()
    db.refresh(item)
    return item

@app.post("/api/intake/{intake_id}/convert", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
def convert_intake(intake_id: int, payload: IntakeConvert, request: Request, db: Session = Depends(get_db)):
    item = db.scalar(select(IntakeEmail).where(IntakeEmail.id == intake_id).with_for_update())
    if not item:
        raise HTTPException(404, "Intake email not found")
    if item.status != "Pending":
        raise HTTPException(409, "This intake email has already been handled")

    values=payload.project.model_dump()
    details=item.sales_details if item.source_type=="Sales Portal" else None
    snapshot=None
    if details and details.get("labor_budget") is not None:
        from sales_intake_contract import IntakeLaborBudget
        try:
            budget=IntakeLaborBudget.model_validate(details["labor_budget"])
        except Exception:
            raise HTTPException(422,"Stored intake labor budget is invalid; review the intake before creating.")
        if not item.customer_id or values.get("customer_id")!=item.customer_id:
            raise HTTPException(422,"Project customer must match the verified labor budget customer.")
        original=budget.original or budget.planned
        values["budget_hours"]=original.total_hours()
        if values.get("estimated_hours") is None:
            values["estimated_hours"]=round(budget.planned.total_hours(),2)
        if values["estimated_hours"]<0 or not __import__("math").isfinite(values["estimated_hours"]):
            raise HTTPException(422,"Project hours must be finite and nonnegative.")
        snapshot={**budget.model_dump(mode="json"),"original":original.model_dump(mode="json"),"customer_id":item.customer_id,
                  "quote_reference":item.quote_id,"intake_id":item.id,"reviewed_total_hours":values["estimated_hours"]}
    project = Project(**values)
    if snapshot is not None:
        project.original_labor_budget_json=json.dumps(snapshot)
    db.add(project)
    db.flush()
    for name, phase_name in project_template_milestones(project.project_type, db):
        if name == 'Closeout':
            ensure_did_milestone(db, project)
        db.add(Milestone(project_id=project.id, name=name, phase_name=phase_name))
    add_project_work_items(db, project)
    record_activity(
        db, project.id, request, "project_created",
        f"Created project from email intake: {item.subject}",
    )
    from sales_intake import promote_attachments
    promote_attachments(db, item, project)
    item.status = "Converted"
    item.project_id = project.id
    project_webex.enqueue(db, project)
    db.commit()
    return db.scalar(project_query().where(Project.id == project.id))

@app.get("/api/revio/customers/{customer_id}")
async def lookup_revio_customer(customer_id: str):
    clean_id = customer_id.strip()
    if not clean_id.isdigit():
        raise HTTPException(400, "Customer ID must contain numbers only")
    if not revio_configured():
        raise HTTPException(503, "Rev PSA is not configured")
    try:
        customer = await revio_lookup_customer(clean_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise HTTPException(502, "Rev PSA rejected the API key or its permissions")
        raise HTTPException(502, f"Rev PSA lookup failed with status {exc.response.status_code}")
    except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
        raise HTTPException(502, str(exc))
    if not customer:
        raise HTTPException(404, f"No Rev PSA customer was found for ID {clean_id}")
    return {"customer_id": customer["customer_id"], "customer_name": customer["customer_name"]}

@app.get("/api/revio/billing/quotes")
async def list_revio_billing_quotes(customer_name: str = Query(..., min_length=1)):
    try:
        customer = await revio_billing_find_customer(customer_name.strip())
        sources = await revio_billing_sources(customer["customer_id"])
        return {
            "billing_customer_id": customer["customer_id"],
            "billing_customer_name": customer["customer_name"],
            "quotes": sources,
            "sources": sources,
        }
    except httpx.HTTPStatusError as exc:
        detail = f"Rev.io Billing quote lookup failed with status {exc.response.status_code}"
        try:
            payload = exc.response.json()
            detail = payload.get("message") or payload.get("error") or detail
        except ValueError:
            pass
        raise HTTPException(502, detail)
    except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
        raise HTTPException(502, str(exc))

@app.get("/api/revio/projects/options")
async def revio_project_options():
    try:
        payload = await revio_project_api_request(
            "GET", "/project-management/api/v1/projects/options"
        )
        return normalize_revio_options(payload)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"Rev PSA project options failed with status {exc.response.status_code}")
    except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
        raise HTTPException(502, str(exc))

@app.post("/api/projects/{project_id}/revio/sync-work")
async def sync_revio_project_work(
    project_id: int, request: Request, db: Session = Depends(get_db)
):
    project = db.scalar(project_query().where(Project.id == project_id))
    if not project:
        raise HTTPException(404, "Project not found")
    if not project.revio_project_id:
        raise HTTPException(409, "Create the Rev PSA project before syncing work")
    try:
        result = await sync_project_work_items(project, db)
        description = (
            f"Synced Rev PSA work: {result['linked']} linked, "
            f"{result['pending_tasks']} task(s) need scheduling"
        )
        if result["failed"]:
            description += f", {result['failed']} need attention"
        record_activity(db, project.id, request, "revio_work_synced", description)
        db.commit()
        return result
    except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
        db.commit()
        raise HTTPException(502, str(exc))

@app.post("/api/work-items/{work_item_id}/link")
async def link_revio_project_work_item(
    work_item_id: int, payload: WorkItemLink, request: Request,
    db: Session = Depends(get_db),
):
    item = db.get(ProjectWorkItem, work_item_id)
    if not item:
        raise HTTPException(404, "Project work item not found")
    project = db.scalar(project_query().where(Project.id == item.project_id))
    if not project:
        raise HTTPException(404, "Project not found")
    if not project.revio_project_id:
        raise HTTPException(409, "Create the Rev PSA project before linking work")
    external_id = payload.external_id.strip()
    try:
        phase_id = revio_work_phase_id(project, item)
        item.revio_item_id = external_id
        item.revio_phase_id = phase_id
        item.revio_work_item_id = await revio_link_work_item(item, external_id, phase_id)
        item.status = "Linked"
        item.sync_error = None
        item.synced_at = datetime.utcnow()
        record_activity(
            db, project.id, request, "revio_work_linked",
            f"Linked {item.item_type.lower()} {external_id} to {item.phase_name}: {item.name}",
        )
        db.commit()
        return {
            "id": item.id,
            "status": item.status,
            "external_id": item.revio_item_id,
            "work_item_id": item.revio_work_item_id,
        }
    except httpx.HTTPStatusError as exc:
        detail = revio_http_error_detail(
            exc, f"Rev PSA work-item link failed with status {exc.response.status_code}"
        )
        item.status = "Needs Attention"
        item.sync_error = str(detail)[:2000]
        db.commit()
        raise HTTPException(502, detail)
    except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
        item.status = "Needs Attention"
        item.sync_error = str(exc)[:2000]
        db.commit()
        raise HTTPException(502, str(exc))

@app.post("/api/projects/{project_id}/revio/create", status_code=status.HTTP_201_CREATED)
async def create_revio_project(project_id: int, request: Request, db: Session = Depends(get_db)):
    project = db.scalar(project_query().where(Project.id == project_id))
    if not project:
        raise HTTPException(404, "Project not found")
    if project.revio_project_id:
        raise HTTPException(409, f"Already linked to Rev PSA Project {project.revio_project_id}")
    project.revio_sync_status = "Creating"
    project.revio_sync_error = None
    db.commit()
    try:
        result = await revio_create_project_with_milestones(project, db)
        work_result = await sync_project_work_items(project, db)
        result["work"] = work_result
        record_activity(
            db, project.id, request, "revio_project_created",
            (
                f"Created Rev PSA Project {result['revio_project_id']} with "
                f"{result['milestones_created']} milestone(s) and "
                f"{work_result['linked']} linked work item(s)"
            ),
        )
        db.commit()
        return result
    except httpx.HTTPStatusError as exc:
        fallback = (
            f"Rev PSA Project {project.revio_project_id} was created, but phase sync failed with status {exc.response.status_code}"
            if project.revio_project_id
            else f"Rev PSA project creation failed with status {exc.response.status_code}"
        )
        detail = revio_http_error_detail(exc, fallback)
        project.revio_sync_status = "Phase Sync Failed" if project.revio_project_id else "Failed"
        project.revio_sync_error = str(detail)[:4000]
        db.commit()
        raise HTTPException(502, detail)
    except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
        project.revio_sync_status = "Failed"
        project.revio_sync_error = str(exc)[:4000]
        db.commit()
        raise HTTPException(502, str(exc))

@app.put("/api/projects/{project_id}/revio/sync")
async def sync_revio_project(project_id: int, request: Request, db: Session = Depends(get_db)):
    project = db.scalar(project_query().where(Project.id == project_id))
    if not project:
        raise HTTPException(404, "Project not found")
    if not project.revio_project_id:
        raise HTTPException(409, "This project has not been created in Rev PSA")
    try:
        result = await revio_update_project_details(project)
        project.revio_sync_status = "Synced with Phases" if all(item.revio_phase_id for item in project.milestones) else "Synced"
        project.revio_sync_error = None
        project.revio_synced_at = datetime.utcnow()
        record_activity(
            db, project.id, request, "revio_project_updated",
            f"Updated Rev PSA Project {project.revio_project_id}"
            + (f" with {result['project_hours']} project hours" if result["project_hours"] is not None else ""),
        )
        db.commit()
        return result
    except httpx.HTTPStatusError as exc:
        detail = revio_http_error_detail(
            exc, f"Rev PSA project update failed with status {exc.response.status_code}"
        )
        project.revio_sync_error = str(detail)[:4000]
        db.commit()
        raise HTTPException(502, detail)
    except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
        project.revio_sync_error = str(exc)[:4000]
        db.commit()
        raise HTTPException(502, str(exc))

@app.post("/api/projects/{project_id}/revio/sync-phases")
async def sync_revio_project_phases(project_id: int, request: Request, db: Session = Depends(get_db)):
    project = db.scalar(project_query().where(Project.id == project_id))
    if not project:
        raise HTTPException(404, "Project not found")
    if not project.revio_project_id:
        raise HTTPException(409, "Create the Rev PSA project before syncing phases")
    project.revio_sync_status = "Syncing Phases"
    project.revio_sync_error = None
    db.commit()
    try:
        result = await revio_sync_project_phases(project, db)
        work_result = await sync_project_work_items(project, db)
        result["work"] = work_result
        record_activity(
            db, project.id, request, "revio_phases_synced",
            (
                f"Synced {result['phases_created']} Rev PSA phase(s), created "
                f"{result['milestones_created']} milestone(s), organized "
                f"{result['milestones_moved']} existing milestone(s), and linked "
                f"{work_result['linked']} work item(s)"
            ),
        )
        db.commit()
        return result
    except httpx.HTTPStatusError as exc:
        detail = revio_http_error_detail(
            exc, f"Rev PSA phase sync failed with status {exc.response.status_code}"
        )
        project.revio_sync_status = "Phase Sync Failed"
        project.revio_sync_error = str(detail)[:4000]
        db.commit()
        raise HTTPException(502, detail)
    except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
        project.revio_sync_status = "Phase Sync Failed"
        project.revio_sync_error = str(exc)[:4000]
        db.commit()
        raise HTTPException(502, str(exc))

def serialize_project_template(template: CustomProjectTemplate) -> dict:
    try:
        phases = json.loads(template.phases_json)
    except (TypeError, ValueError):
        phases = []
    return {
        "id": template.id,
        "name": template.name,
        "description": template.description,
        "phases": phases,
        "created_at": template.created_at,
        "updated_at": template.updated_at,
    }

def normalized_project_template(payload: ProjectTemplateCreate) -> tuple[str, str | None, list[dict]]:
    name = payload.name.strip()
    description = payload.description.strip() if payload.description and payload.description.strip() else None
    phases: list[dict] = []
    phase_names: set[str] = set()
    milestone_names: set[str] = set()
    for item in payload.phases:
        phase_name = item.name.strip()
        phase_key = phase_name.casefold()
        if phase_key in phase_names:
            raise HTTPException(400, f"Phase name {phase_name} is duplicated")
        phase_names.add(phase_key)
        owner_role = item.owner_role.strip().lower()
        if owner_role not in {"csm", "engineer", "sales"}:
            raise HTTPException(400, f"Invalid owner role for phase {phase_name}")
        milestones = []
        for raw_name in item.milestones:
            milestone_name = raw_name.strip()
            if not milestone_name:
                continue
            milestone_key = milestone_name.casefold()
            if milestone_key in milestone_names:
                raise HTTPException(400, f"Milestone name {milestone_name} is duplicated")
            milestone_names.add(milestone_key)
            milestones.append(milestone_name)
        if not milestones:
            raise HTTPException(400, f"Phase {phase_name} needs at least one milestone")
        work_items = []
        for work in item.work_items:
            work_name = work.name.strip()
            work_type = work.item_type.strip().title()
            work_owner = work.owner_role.strip().lower()
            if work_type not in {"Ticket", "Task"}:
                raise HTTPException(400, f"Work item {work_name} must be a Ticket or Task")
            if work_owner not in {"csm", "engineer", "sales"}:
                raise HTTPException(400, f"Invalid owner role for work item {work_name}")
            work_items.append({
                "name": work_name,
                "item_type": work_type,
                "owner_role": work_owner,
                "estimated_hours": work.estimated_hours,
                "description": work.description.strip() if work.description and work.description.strip() else None,
            })
        phases.append({"name": phase_name, "owner_role": owner_role, "milestones": milestones, "work_items": work_items})
    return name, description, phases

def ensure_template_name_available(
    db: Session, name: str, exclude_id: int | None = None
):
    if name.casefold() in {item.casefold() for item in PROJECT_TYPES}:
        raise HTTPException(409, "That name is already used by a built-in project type")
    for item in db.scalars(select(CustomProjectTemplate)).all():
        if item.id != exclude_id and item.name.casefold() == name.casefold():
            raise HTTPException(409, "A custom project type with that name already exists")

@app.get("/api/project-templates", response_model=list[ProjectTemplateOut])
def list_project_templates(db: Session = Depends(get_db)):
    items = db.scalars(select(CustomProjectTemplate).order_by(CustomProjectTemplate.name)).all()
    return [serialize_project_template(item) for item in items]

@app.post("/api/project-templates", response_model=ProjectTemplateOut, status_code=status.HTTP_201_CREATED)
def create_project_template(payload: ProjectTemplateCreate, db: Session = Depends(get_db)):
    name, description, phases = normalized_project_template(payload)
    ensure_template_name_available(db, name)
    item = CustomProjectTemplate(
        name=name, description=description, phases_json=json.dumps(phases)
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return serialize_project_template(item)

@app.put("/api/project-templates/{template_id}", response_model=ProjectTemplateOut)
def update_project_template(
    template_id: int, payload: ProjectTemplateCreate, db: Session = Depends(get_db)
):
    item = db.get(CustomProjectTemplate, template_id)
    if not item:
        raise HTTPException(404, "Custom project type not found")
    name, description, phases = normalized_project_template(payload)
    ensure_template_name_available(db, name, exclude_id=template_id)
    if name != item.name and db.scalar(select(Project.id).where(Project.project_type == item.name).limit(1)):
        raise HTTPException(409, "This project type is already in use and cannot be renamed")
    item.name = name
    item.description = description
    item.phases_json = json.dumps(phases)
    db.commit()
    db.refresh(item)
    return serialize_project_template(item)

@app.delete("/api/project-templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project_template(template_id: int, db: Session = Depends(get_db)):
    item = db.get(CustomProjectTemplate, template_id)
    if not item:
        raise HTTPException(404, "Custom project type not found")
    if db.scalar(select(Project.id).where(Project.project_type == item.name).limit(1)):
        raise HTTPException(409, "This project type is in use and cannot be deleted")
    db.delete(item)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

@app.get("/api/options")
def options(db: Session = Depends(get_db)):
    custom_items = db.scalars(select(CustomProjectTemplate).order_by(CustomProjectTemplate.name)).all()
    custom_types = [item.name for item in custom_items]
    templates = dict(TEMPLATES)
    for item in custom_items:
        phases = custom_template_phases(db, item.name) or []
        templates[item.name] = [name for phase in phases for name in phase["milestones"]]
    return {"stages": STAGES, "risks": RISKS, "priorities": PRIORITIES,
            "project_types": PROJECT_TYPES + custom_types, "templates": templates,
            "engineers": ENGINEERS, "sales_owners": SALES_OWNERS,
            "customer_success_managers": CUSTOMER_SUCCESS_MANAGERS,
            "next_action_owners": NEXT_ACTION_OWNERS}

def require_mcp_service_token(request: Request):
    expected = (os.getenv("BULLFROG_MCP_SERVICE_TOKEN") or "").strip()
    authorization = request.headers.get("authorization", "")
    supplied = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    if not expected:
        logger.warning("MCP service auth failed: BULLFROG_MCP_SERVICE_TOKEN is not configured")
        raise HTTPException(status_code=503, detail={"code": "service_token_not_configured"})
    if not supplied:
        logger.warning("MCP service auth failed: Authorization Bearer token was not supplied")
        raise HTTPException(status_code=401, detail={"code": "bearer_token_missing"})
    if not secrets.compare_digest(supplied, expected):
        logger.warning(
            "MCP service auth failed: token mismatch (supplied_length=%s expected_length=%s)",
            len(supplied), len(expected),
        )
        raise HTTPException(status_code=401, detail={"code": "service_token_mismatch", "supplied_length": len(supplied), "expected_length": len(expected)})


@app.get("/api/mcp/customers/1996/project-dids")
def mcp_project_dids(request: Request, db: Session = Depends(get_db)):
    require_mcp_service_token(request)
    rows = db.scalars(select(Project).where(Project.customer_id == "1996")
                      .order_by(Project.updated_at.desc())).all()
    return {"customer_id": "1996", "projects": [
        {"project_id": p.id, "project_name": p.project_name, "quote_id": p.quote_id,
         "revio_project_id": p.revio_project_id, "dids": p.dids} for p in rows]}


@app.get("/api/mcp/customers/{customer_id}/projects")
def mcp_customer_projects(
    customer_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    require_mcp_service_token(request)
    clean_id = customer_id.strip()
    if not clean_id.isdigit():
        raise HTTPException(400, "Customer ID must contain numbers only")

    projects = list(
        db.scalars(
            project_query()
            .where(Project.customer_id == clean_id)
            .order_by(Project.updated_at.desc())
        ).unique().all()
    )

    def date_value(value):
        return value.isoformat() if value else None

    return {
        "customer_id": clean_id,
        "project_count": len(projects),
        "projects": [
            {
                "project_id": project.id,
                "revio_project_id": project.revio_project_id,
                "project_name": project.project_name,
                "project_type": project.project_type,
                "stage": project.stage,
                "risk": project.risk,
                "priority": project.priority,
                "engineer": project.engineer,
                "customer_success_manager": project.technical_manager,
                "sales_owner": project.sales_owner,
                "start_date": date_value(project.start_date),
                "target_go_live": date_value(project.target_date),
                "updated_at": date_value(project.updated_at),
                "milestones": [
                    {
                        "name": item.name,
                        "phase": item.phase_name,
                        "status": item.status,
                        "due_date": date_value(item.due_date),
                        "completed_date": date_value(item.completed_date),
                    }
                    for item in project.milestones
                ],
            }
            for project in projects
        ],
    }


@app.get("/api/projects", response_model=list[ProjectOut])
def list_projects(
    search: str | None = None, stage: str | None = None, risk: str | None = None,
    engineer: str | None = None, project_type: str | None = Query(None, alias="type"),
    db: Session = Depends(get_db),
):
    stmt = project_query().order_by(Project.target_date.asc().nullslast(), Project.updated_at.desc())
    if search:
        term = f"%{search}%"
        stmt = stmt.where(or_(Project.customer.ilike(term), Project.project_name.ilike(term)))
    if stage: stmt = stmt.where(Project.stage == stage)
    if risk: stmt = stmt.where(Project.risk == risk)
    if engineer: stmt = stmt.where(Project.engineer == engineer)
    if project_type: stmt = stmt.where(Project.project_type == project_type)
    return list(db.scalars(stmt).unique().all())

@app.post("/api/projects", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
def create_project(payload: ProjectCreate, request: Request, db: Session = Depends(get_db)):
    project = Project(**payload.model_dump())
    db.add(project)
    db.flush()
    for name, phase_name in project_template_milestones(project.project_type, db):
        if name == 'Closeout':
            ensure_did_milestone(db, project)
        db.add(Milestone(project_id=project.id, name=name, phase_name=phase_name))
    add_project_work_items(db, project)
    project_webex.enqueue(db, project)
    record_activity(db, project.id, request, "project_created", f"Created project {project.project_name}")
    db.commit()
    return db.scalar(project_query().where(Project.id == project.id))

def project_detail_output(project: Project, db: Session) -> ProjectOut:
    """Resolve milestone responsibility, falling back to the configured phase role."""
    output = ProjectOut.model_validate(project)
    output.milestones.sort(key=lambda m: 1 if m.name == 'Closeout' and m.phase_name == did.PHASE else 0)
    phases = project_phase_definitions(project.project_type, db)
    for milestone in output.milestones:
        phase = next((p for p in phases if p["name"] == milestone.phase_name), None)
        if phase is None and not milestone.phase_name:
            phase = next((p for p in phases if milestone.name in p["milestones"]), None)
        role = phase.get("milestone_owners", {}).get(milestone.name, phase.get("owner")) if phase else None
        if role in ("csm", "engineer", "sales"):
            milestone.owner_role = role
            milestone.owner_name = work_item_assignee(project, role)
    return output


@app.get("/api/projects/{project_id}", response_model=ProjectOut)
def get_project(project_id: int, db: Session = Depends(get_db)):
    project = db.scalar(project_query().where(Project.id == project_id))
    if not project:
        raise HTTPException(404, "Project not found")
    return project_detail_output(project, db)

@app.put("/api/projects/{project_id}", response_model=ProjectOut)
def update_project(project_id: int, payload: ProjectUpdate, request: Request, db: Session = Depends(get_db)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    updates=payload.model_dump(exclude_unset=True)
    if project.original_labor_budget_json is not None:
        for key in ("customer_id","budget_hours"):
            if key in updates and updates[key]!=getattr(project,key):
                raise HTTPException(422,"The original intake labor budget and customer are locked.")
    for key, value in updates.items():
        old_value = getattr(project, key)
        if old_value != value:
            setattr(project, key, value)
            if key in ("dids", "fax_numbers"):
                record_activity(db, project.id, request, "project_updated",
                                "Updated project DIDs" if key == "dids" else "Updated project fax numbers", field_name=key)
                continue
            label = FIELD_LABELS.get(key, key.replace("_", " ").title())
            record_activity(
                db, project.id, request, "project_updated",
                f"Changed {label} from {activity_value(old_value) or 'Not set'} to {activity_value(value) or 'Not set'}",
                field_name=key, old_value=old_value, new_value=value,
            )
    ensure_did_milestone(db, project)
    db.commit()
    return db.scalar(project_query().where(Project.id == project_id))

from stage_moves import StageMove, move_project_stage

@app.patch("/api/projects/{project_id}/stage", response_model=ProjectOut)
def change_project_stage(project_id: int, payload: StageMove, request: Request, db: Session = Depends(get_db)):
    project = move_project_stage(db, project_id, payload, request, STAGES, record_activity)
    return db.scalar(project_query().where(Project.id == project.id))


@app.delete("/api/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project(project_id: int, db: Session = Depends(get_db)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    db.delete(project)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

@app.post("/api/projects/{project_id}/milestones", response_model=MilestoneOut, status_code=201)
def add_milestone(project_id: int, payload: MilestoneCreate, request: Request, db: Session = Depends(get_db)):
    if payload.status == "Complete":
        raise HTTPException(422, "Create the milestone first, then complete it with actual labor.")
    if not db.get(Project, project_id):
        raise HTTPException(404, "Project not found")
    item = Milestone(project_id=project_id, **payload.model_dump())
    db.add(item)
    db.flush()
    record_activity(db, project_id, request, "milestone_added", f"Added milestone {item.name}")
    db.commit(); db.refresh(item)
    return item

async def sync_revio_milestone_completion(
    item: Milestone, project: Project, db: Session,
) -> bool:
    """Keep a linked Rev PSA milestone's completed state aligned with Bullfrog Projects."""
    if not project.revio_project_id:
        return False

    # Older projects can already contain the milestone in Rev PSA without the
    # local record retaining its Rev ID. Reconcile by name first so completing
    # it does not create a duplicate milestone.
    if not item.revio_milestone_id:
        response = await revio_project_api_request(
            "GET",
            f"/project-management/api/v1/projects/{quote(str(project.revio_project_id), safe='')}/milestones",
            params={"archivedFilter": "Active", "page": 1, "pageSize": 100},
        )
        normalized_name = normalize_customer_name(item.name)
        match = next((
            candidate for candidate in revio_records(response)
            if normalize_customer_name(str(revio_value(
                candidate, "milestoneName", "name", "title"
            ) or "")) == normalized_name
        ), None)
        if match:
            matched_id = revio_value(
                match, "milestoneId", "projectMilestoneId", "milestone_id", "id"
            )
            if matched_id not in (None, ""):
                item.revio_milestone_id = str(matched_id)

    # A milestone added after project creation may truly be absent from Rev.
    # Sync the phase structure to create and map it before completing it.
    if not item.revio_milestone_id:
        await revio_sync_project_phases(project, db)
        db.flush()
    if not item.revio_milestone_id:
        raise RuntimeError(
            f"Rev PSA milestone mapping is missing for {item.name}. Sync the project phases and try again."
        )

    milestone_id = quote(str(item.revio_milestone_id), safe="")
    if item.status == "Complete":
        await revio_project_api_request(
            "PATCH",
            f"/project-management/api/v1/milestones/{milestone_id}/complete",
            json_body={},
        )
        verification = await revio_project_api_request(
            "GET",
            f"/project-management/api/v1/milestones/{milestone_id}",
        )
        verified = verification.get("data", verification)
        if isinstance(verified, dict) and isinstance(verified.get("milestone"), dict):
            verified = verified["milestone"]
        if not isinstance(verified, dict) or not revio_milestone_complete(verified):
            raise RuntimeError(
                f"Rev PSA did not confirm {item.name} as complete after the update."
            )
    else:
        await revio_project_api_request(
            "PATCH",
            f"/project-management/api/v1/milestones/{milestone_id}/reopen",
            json_body={},
        )
    return True


@app.get("/api/projects/{project_id}/dids")
async def did_inventory(project_id: int, request: Request, db: Session = Depends(get_db)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    return await did.run(project, current_actor(request)[1], revio_psa_access_token)


@app.post("/api/projects/{project_id}/dids/preview")
async def did_preview(project_id: int, batch: did.Batch, request: Request, db: Session = Depends(get_db)):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    return await did.run(project, current_actor(request)[1], revio_psa_access_token, batch)


@app.patch("/api/milestones/{milestone_id}", response_model=MilestoneOut)
async def update_milestone(
    milestone_id: int, payload: MilestoneUpdate, request: Request,
    background_tasks: BackgroundTasks, db: Session = Depends(get_db),
):
    item = db.scalar(select(Milestone).where(Milestone.id == milestone_id).with_for_update())
    if not item:
        raise HTTPException(404, "Milestone not found")
    is_did = item.name == did.NAME
    if payload.name == did.NAME or (is_did and payload.name is not None):
        raise HTTPException(422, "The DID milestone has a reserved name.")
    if is_did:
        project = db.scalar(select(Project).where(Project.id == item.project_id).with_for_update())
        did.authorize(project, current_actor(request)[1])
        if payload.status == "Complete" and (item.status == "Complete" or not payload.did_batch):
            raise HTTPException(409, "Open the DID milestone to preview assignments first.")
    old_status = item.status
    if payload.status == "Complete" and old_status != "Complete":
        try:
            record_completion(db, item, payload.actual_labor, current_actor(request)[1] or current_actor(request)[0])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if is_did:
            result = await did.run(project, current_actor(request)[1], revio_psa_access_token,
                                   payload.did_batch, apply=True)
            record_activity(db, item.project_id, request, "milestone_updated",
                f"Verified {result['total']} DIDs on Rev service #2358 ({result['sent']} newly assigned) "
                f"and {result['fax_count']} customer fax numbers.")
    for key, value in payload.model_dump(exclude_unset=True, exclude={"actual_labor","did_batch"}).items():
        setattr(item, key, value)
    item.completed_date = date.today() if item.status == "Complete" else None
    if old_status != item.status:
        project = db.get(Project, item.project_id)
        revio_completion_synced = False
        if not is_did and project and project.revio_project_id and (
            item.status == "Complete" or old_status == "Complete"
        ):
            try:
                revio_completion_synced = await sync_revio_milestone_completion(item, project, db)
                project.revio_sync_error = None
                project.revio_synced_at = datetime.utcnow()
            except httpx.HTTPStatusError as exc:
                db.rollback()
                detail = revio_http_error_detail(
                    exc,
                    f"Rev PSA milestone update failed with status {exc.response.status_code}",
                )
                raise HTTPException(502, detail)
            except (httpx.HTTPError, KeyError, ValueError, RuntimeError) as exc:
                db.rollback()
                raise HTTPException(502, f"Rev PSA milestone update failed: {exc}")

        verb = "Completed" if item.status == "Complete" else "Changed status of"
        description = f"{verb} milestone {item.name}"
        if revio_completion_synced:
            description += " in Bullfrog Projects and Rev PSA"
        record_activity(db, item.project_id, request, "milestone_updated", description,
                        field_name="milestone_status", old_value=old_status, new_value=item.status)

        # Keep the project summary aligned with the milestone checklist. The
        # first incomplete milestone becomes the next action automatically.
        db.flush()
        next_milestone = db.scalar(
            select(Milestone)
            .where(Milestone.project_id == item.project_id, Milestone.status != "Complete")
            .order_by(Milestone.id.asc())
            .limit(1)
        )
        next_action = next_milestone.name if next_milestone else "Review project for completion"
        next_due = next_milestone.due_date if next_milestone else None
        if project and not (is_did and project.stage == "Complete") and (project.next_action != next_action or project.next_action_due != next_due):
            old_action = project.next_action
            project.next_action = next_action
            project.next_action_due = next_due
            record_activity(
                db, project.id, request, "project_updated",
                f"Advanced Next Action to {next_action}", field_name="next_action",
                old_value=old_action, new_value=next_action,
            )
    normalized_milestone = normalize_customer_name(item.name)
    should_check_hardware_order = (
        old_status != "Complete"
        and item.status == "Complete"
        and normalized_milestone == "hardwarepaymentcheck"
    )
    should_send_go_live = (
        old_status != "Complete"
        and item.status == "Complete"
        and normalized_milestone == "golive"
    )
    psa_workflow_id = None
    if should_check_hardware_order:
        workflow = db.scalar(
            select(HardwareOrderWorkflow).where(HardwareOrderWorkflow.project_id == item.project_id)
        )
        if not workflow:
            workflow = HardwareOrderWorkflow(project_id=item.project_id, status="Pending")
            db.add(workflow)
        elif workflow.email_sent_at is None:
            workflow.status = "Pending"
            workflow.last_error = None
        if workflow.email_sent_at is None:
            record_automation_activity(
                db, item.project_id, "hardware_order_queued",
                "Hardware Payment Check is complete; queued the selected Rev.io Bill payment check",
            )

    # Go Live's CSM license-count ticket is an explicitly enabled workflow even
    # while the older milestone ticket chain remains paused globally.
    milestone_ticket_enabled = (
        psa_ticket_automation_enabled() or normalized_milestone == "golive"
    )
    if milestone_ticket_enabled and old_status != "Complete" and item.status == "Complete":
        workflow_key = MILESTONE_TICKET_RULES.get(normalized_milestone)
        if workflow_key:
            project = db.get(Project, item.project_id)
            try:
                psa_workflow = queue_psa_ticket(db, project, workflow_key)
                if psa_workflow.status in ("Pending", "Retry"):
                    psa_workflow_id = psa_workflow.id
            except RuntimeError as exc:
                record_psa_activity(
                    db, item.project_id, "psa_ticket_review",
                    f"Could not queue Rev PSA ticket for {item.name}: {exc}",
                )

    db.commit(); db.refresh(item)
    if should_check_hardware_order and workflow.email_sent_at is None:
        background_tasks.add_task(process_hardware_order_workflow, item.project_id)
    if should_send_go_live:
        background_tasks.add_task(
            send_go_live_notification, item.project_id, item.id
        )
    if psa_workflow_id:
        background_tasks.add_task(process_psa_ticket_workflow, psa_workflow_id)
    return item

@app.delete("/api/milestones/{milestone_id}", status_code=204)
def delete_milestone(milestone_id: int, request: Request, db: Session = Depends(get_db)):
    item = db.get(Milestone, milestone_id)
    if not item:
        raise HTTPException(404, "Milestone not found")
    record_activity(db, item.project_id, request, "milestone_deleted", f"Deleted milestone {item.name}")
    db.delete(item); db.commit()
    return Response(status_code=204)

@app.post("/api/projects/{project_id}/contacts", response_model=ContactOut, status_code=201)
def add_contact(project_id: int, payload: ContactCreate, request: Request, db: Session = Depends(get_db)):
    if not db.get(Project, project_id):
        raise HTTPException(404, "Project not found")
    if payload.is_primary:
        for existing in db.scalars(select(CustomerContact).where(CustomerContact.project_id == project_id)):
            existing.is_primary = False
    contact = CustomerContact(project_id=project_id, **payload.model_dump())
    db.add(contact)
    db.flush()
    record_activity(db, project_id, request, "contact_added", f"Added customer contact {contact.name}")
    db.commit(); db.refresh(contact)
    return contact

@app.put("/api/contacts/{contact_id}", response_model=ContactOut)
def update_contact(contact_id: int, payload: ContactUpdate, request: Request, db: Session = Depends(get_db)):
    contact = db.get(CustomerContact, contact_id)
    if not contact:
        raise HTTPException(404, "Contact not found")
    data = payload.model_dump(exclude_unset=True)
    if data.get("is_primary"):
        for existing in db.scalars(select(CustomerContact).where(
            CustomerContact.project_id == contact.project_id,
            CustomerContact.id != contact.id,
        )):
            existing.is_primary = False
    for key, value in data.items():
        setattr(contact, key, value)
    record_activity(db, contact.project_id, request, "contact_updated", f"Updated customer contact {contact.name}")
    db.commit(); db.refresh(contact)
    return contact

@app.delete("/api/contacts/{contact_id}", status_code=204)
def delete_contact(contact_id: int, request: Request, db: Session = Depends(get_db)):
    contact = db.get(CustomerContact, contact_id)
    if not contact:
        raise HTTPException(404, "Contact not found")
    record_activity(db, contact.project_id, request, "contact_deleted", f"Deleted customer contact {contact.name}")
    db.delete(contact); db.commit()
    return Response(status_code=204)

@app.post("/api/projects/{project_id}/notes", response_model=NoteOut, status_code=201)
def add_note(
    project_id: int,
    request: Request,
    note: str = Form(...),
    files: list[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
):
    if not db.get(Project, project_id):
        raise HTTPException(404, "Project not found")
    if not note.strip():
        raise HTTPException(422, "Note is required")
    if len(files) > MAX_ATTACHMENTS_PER_NOTE:
        raise HTTPException(413, f"Maximum {MAX_ATTACHMENTS_PER_NOTE} attachments per note")
    actor_name, _ = current_actor(request)
    item = ProjectNote(project_id=project_id, author=actor_name, note=note.strip())
    db.add(item)
    db.flush()
    for upload in files:
        filename = Path(upload.filename or "").name
        if not filename:
            continue
        extension = Path(filename).suffix.lower()
        if extension not in ALLOWED_ATTACHMENT_EXTENSIONS:
            raise HTTPException(415, f"Unsupported attachment type: {extension or 'unknown'}")
        content = upload.file.read(MAX_ATTACHMENT_BYTES + 1)
        if len(content) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(413, f"{filename} exceeds the 10 MB limit")
        db.add(NoteAttachment(
            note_id=item.id,
            filename=filename,
            content_type=upload.content_type or "application/octet-stream",
            size_bytes=len(content),
            data=content,
        ))
    attachment_count = len([upload for upload in files if upload.filename])
    detail = f"Added a project note with {attachment_count} attachment{'s' if attachment_count != 1 else ''}" if attachment_count else "Added a project note"
    record_activity(db, project_id, request, "note_added", detail)
    db.commit()
    return db.scalar(
        select(ProjectNote)
        .options(selectinload(ProjectNote.attachments))
        .where(ProjectNote.id == item.id)
    )

@app.get("/api/intake/attachments/{attachment_id}")
def download_intake_attachment(attachment_id: int, db: Session = Depends(get_db)):
    attachment = db.get(IntakeAttachment, attachment_id)
    if not attachment:
        raise HTTPException(404, "Attachment not found")
    return Response(content=attachment.data, media_type="application/octet-stream",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(attachment.filename, safe=""),
                 "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@app.get("/api/attachments/{attachment_id}")
def download_attachment(attachment_id: int, db: Session = Depends(get_db)):
    attachment = db.get(NoteAttachment, attachment_id)
    if not attachment:
        raise HTTPException(404, "Attachment not found")
    disposition = "inline" if attachment.content_type in INLINE_ATTACHMENT_TYPES else "attachment"
    encoded_name = quote(attachment.filename)
    return Response(
        content=attachment.data,
        media_type=attachment.content_type,
        headers={"Content-Disposition": f"{disposition}; filename*=UTF-8''{encoded_name}"},
    )


# Existing service authentication is checked independently on every intake route.
from sales_intake import install_routes as install_sales_intake_routes
install_sales_intake_routes(app, require_mcp_service_token, lookup_revio_customer, options, get_db)



@app.get("/api/mcp/profitability/projects/{project_id}")
def mcp_project_labor(project_id: int, request: Request, db: Session = Depends(get_db)):
    require_mcp_service_token(request)
    project=db.scalar(project_query().where(Project.id==project_id))
    if not project:raise HTTPException(404,"Project not found")
    detail=project_detail_output(project,db)
    milestones=[{'id':str(m.id),'name':m.name,'phase':m.phase_name,'status':m.status,'owner_name':m.owner_name,'owner_role':m.owner_role} for m in detail.milestones]
    return {"ok":True,**export_labor(db,project),'milestones':milestones}


@app.get("/api/mcp/profitability/projects")
def mcp_profitability_project_inventory(request: Request, offset: int = Query(0,ge=0,le=1000000), limit: int = Query(100,ge=1,le=100), db: Session = Depends(get_db)):
    require_mcp_service_token(request)
    return project_inventory(db,offset,limit)
