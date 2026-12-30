"""Actual milestone effort. No compensation rates are stored in Command Center."""
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Date, DateTime, ForeignKey, Numeric, String, Text, UniqueConstraint, select
from sqlalchemy.orm import Mapped, mapped_column
from database import Base

ROLES={'Gabriel':'engineer','Zach':'engineer','Michael':'engineer','Chad':'csm','Ryan':'csm','Jack':'sales','Matt':'sales','Ryan Harris':'sales'}

class EffortLine(BaseModel):
    model_config=ConfigDict(extra='forbid')
    employee:Literal['Gabriel','Zach','Michael','Chad','Ryan','Jack','Matt','Ryan Harris']
    work_date:date
    hours:Decimal=Field(gt=0,le=24,max_digits=6,decimal_places=2)
    note:str=Field(default='',max_length=500)
    work_item_id:int|None=Field(default=None,gt=0)
    @model_validator(mode='after')
    def actual_date(self):
        if self.work_date>datetime.now(ZoneInfo('America/New_York')).date():raise ValueError('Work date cannot be in the future.')
        return self

class CompletionEffort(BaseModel):
    model_config=ConfigDict(extra='forbid')
    submission_id:UUID
    entries:list[EffortLine]=Field(default_factory=list,max_length=30)
    no_additional_labor_reason:str=Field(default='',max_length=500)
    @model_validator(mode='after')
    def required_effort(self):
        if bool(self.entries)==bool(self.no_additional_labor_reason.strip()):raise ValueError('Enter actual effort or explain why no additional labor is being recorded, not both.')
        if not self.entries and len(self.no_additional_labor_reason.strip())<5:raise ValueError('Explain why no additional labor is recorded.')
        daily={}
        for row in self.entries:
            key=(row.employee,row.work_date);daily[key]=daily.get(key,Decimal(0))+row.hours
            if daily[key]>24:raise ValueError('An employee cannot record over 24 hours per day.')
        return self

class ProjectLabor(Base):
    __tablename__='project_actual_labor'
    __table_args__=(UniqueConstraint('submission_id','line_index',name='uq_project_labor_submission_line'),)
    id:Mapped[int]=mapped_column(primary_key=True)
    # Retain the effort audit even if a project or milestone is later deleted.
    project_id:Mapped[int]=mapped_column(index=True)
    milestone_id:Mapped[int]=mapped_column(String(30))
    submission_id:Mapped[str]=mapped_column(String(40),index=True)
    line_index:Mapped[int]=mapped_column()
    employee:Mapped[str]=mapped_column(String(100))
    role:Mapped[str]=mapped_column(String(30))
    work_date:Mapped[date]=mapped_column(Date)
    hours:Mapped[Decimal]=mapped_column(Numeric(8,2))
    note:Mapped[str]=mapped_column(Text)
    recorded_by:Mapped[str]=mapped_column(String(254))
    recorded_at:Mapped[datetime]=mapped_column(DateTime,default=datetime.utcnow)


def record_completion(db,item,effort,actor):
    if effort is None:raise ValueError('Record actual labor before completing this milestone.')
    sid=str(effort.submission_id)
    existing=db.scalars(select(ProjectLabor).where(ProjectLabor.submission_id==sid)).all()
    if existing:raise ValueError('This labor submission was already used. Reload the project before trying again.')
    from models import ProjectWorkItem
    references={}
    for line in effort.entries:
        if line.work_item_id is None:continue
        work=db.get(ProjectWorkItem,line.work_item_id)
        if work is None or work.project_id!=item.project_id:raise ValueError('Selected ticket/task does not belong to this project. Reload the project and select again.')
        references[line.work_item_id]=f"{work.item_type}: {work.name} (project work #{work.id}"+(f"; Rev #{work.revio_item_id}" if work.revio_item_id else "; planned / not synced")+")"
    rows=effort.entries or [None]
    for index,row in enumerate(rows):
        db.add(ProjectLabor(project_id=item.project_id,milestone_id=str(item.id),submission_id=sid,line_index=index,
            employee=row.employee if row else 'No additional labor',role=ROLES[row.employee] if row else 'none',
            work_date=row.work_date if row else datetime.now(ZoneInfo('America/New_York')).date(),hours=row.hours if row else Decimal(0),
            note=(' · '.join(filter(None,[references.get(row.work_item_id,''),row.note]))) if row else effort.no_additional_labor_reason.strip(),recorded_by=actor))
    db.flush()


def project_date_evidence(db,project):
    from models import ProjectActivity
    completion=None
    if project.stage=='Complete':
        completion=db.scalars(select(ProjectActivity).where(ProjectActivity.project_id==project.id,ProjectActivity.field_name=='stage',ProjectActivity.new_value=='Complete').order_by(ProjectActivity.created_at.desc(),ProjectActivity.id.desc())).first()
    finished=None
    if completion:
        stamp=completion.created_at
        # ProjectActivity timestamps are written using datetime.utcnow().
        if stamp.tzinfo is None:stamp=stamp.replace(tzinfo=timezone.utc)
        candidate=stamp.astimezone(ZoneInfo('America/New_York')).date()
        if candidate<=datetime.now(ZoneInfo('America/New_York')).date() and (not project.start_date or candidate>=project.start_date):finished=candidate.isoformat()
    return {'start_date':project.start_date.isoformat() if project.start_date else None,'end_date':finished,
        'start_date_source':'Command Center project start; review against actual work' if project.start_date else '',
        'end_date_source':'Latest recorded move to Complete (America/New_York)' if finished else '',
        'date_notice':'Project start is the entered Command Center date. Finish uses the latest recorded Complete stage change only while the project remains Complete. Target dates and last-modified dates are not used; missing historical completion evidence stays blank.'}


def export_labor(db,project):
    rows=db.scalars(select(ProjectLabor).where(ProjectLabor.project_id==project.id).order_by(ProjectLabor.id)).all()
    covered={r.milestone_id for r in rows}
    return {'project_id':project.id,'customer_id':project.customer_id,'customer_name':project.customer,'project_name':project.project_name,'quote_reference':project.quote_id,'stage':project.stage,'start_date':project.start_date.isoformat() if project.start_date else None,
        **project_date_evidence(db,project),'budget_hours':str(project.budget_hours) if project.budget_hours is not None else None,
        'original_labor_budget':project.original_labor_budget,'revised_budget_hours':str(project.estimated_hours) if project.estimated_hours is not None else None,
        'completed_without_time':[{'id':m.id,'name':m.name} for m in project.milestones if m.status=='Complete' and str(m.id) not in covered],
        'milestone_count':len(project.milestones),'labor':[{'source_entry_id':str(r.id),'employee':r.employee,'role':r.role,'date':r.work_date.isoformat(),'hours':str(r.hours),'note':r.note,'milestone_id':r.milestone_id,'recorded_by':r.recorded_by,'recorded_at':r.recorded_at.isoformat()} for r in rows],
        'notice':'Actual effort captured at milestone completion. Historical or externally completed milestones may lack time. Reopened milestone effort remains incurred; later completions must record additional effort only. No compensation data is included.'}


def project_inventory(db, offset=0, limit=100):
    """One bounded page of source projects; recorded effort is not completeness."""
    from sqlalchemy import func
    from models import Project
    total=db.scalar(select(func.count()).select_from(Project))
    projects=db.scalars(select(Project).order_by(Project.id).offset(offset).limit(limit)).all()
    ids=[p.id for p in projects]
    effort={row[0]:(row[1],row[2]) for row in db.execute(select(ProjectLabor.project_id,func.count(ProjectLabor.id),func.sum(ProjectLabor.hours)).where(ProjectLabor.project_id.in_(ids)).group_by(ProjectLabor.project_id))} if ids else {}
    return {'ok':True,'projects':[{'project_id':p.id,'customer_id':p.customer_id,'customer_name':p.customer,'project_name':p.project_name,'stage':p.stage,'engineer':p.engineer,'customer_success_manager':p.technical_manager,'quote_reference':p.quote_id,'budget_hours':str(p.budget_hours) if p.budget_hours is not None else None,'revised_budget_hours':str(p.estimated_hours) if p.estimated_hours is not None else None,'has_quote_budget':bool(p.original_labor_budget),'labor_entry_count':effort.get(p.id,(0,None))[0],'recorded_hours':str(effort[p.id][1]) if p.id in effort else None} for p in projects], 'total':total,'offset':offset,'next_offset':offset+len(projects) if offset+len(projects)<total else None,'has_more':offset+len(projects)<total}
