from datetime import date
from decimal import Decimal
from uuid import uuid4
import pytest
from fastapi import BackgroundTasks,HTTPException
from starlette.requests import Request
from sqlalchemy import create_engine,select
from sqlalchemy.orm import sessionmaker
from database import Base
from models import Project,Milestone
from schemas import MilestoneUpdate
from labor_tracking import CompletionEffort,ProjectLabor,export_labor
import main

@pytest.fixture
def db():
    engine=create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        p=Project(customer='Synthetic',customer_id='100',project_name='Test',project_type='Other')
        p.milestones=[Milestone(name='Implementation',phase_name='Delivery'),Milestone(name='Training',phase_name='Delivery')]
        s.add(p);s.commit()
        yield s,p
    engine.dispose()


def req():return Request({'type':'http','method':'PATCH','path':'/','headers':[], 'session':{'user':{'name':'Test employee','email':'employee@example.test'}}})


def effort(**changes):
    return {'submission_id':str(uuid4()),'entries':[{'employee':'Gabriel','work_date':'2026-12-01','hours':'2.50'},{'employee':'Chad','work_date':'2026-12-02','hours':'1.25'}],**changes}


@pytest.mark.asyncio
async def test_completion_requires_effort_before_changing_status(db):
    s,p=db;m=p.milestones[0]
    with pytest.raises(HTTPException) as error:await main.update_milestone(m.id,MilestoneUpdate(status='Complete'),req(),BackgroundTasks(),s)
    assert error.value.status_code==422 and m.status=='Not Started'
    assert s.scalars(select(ProjectLabor)).all()==[]


@pytest.mark.asyncio
async def test_completion_records_multiple_people_and_reopen_keeps_incurred_labor(db):
    s,p=db;m=p.milestones[0];payload=MilestoneUpdate(status='Complete',actual_labor=effort())
    await main.update_milestone(m.id,payload,req(),BackgroundTasks(),s)
    rows=s.scalars(select(ProjectLabor)).all()
    assert sum(r.hours for r in rows)==Decimal('3.75')
    assert {r.employee for r in rows}=={'Gabriel','Chad'}
    assert all(r.recorded_by=='employee@example.test' for r in rows)
    await main.update_milestone(m.id,payload,req(),BackgroundTasks(),s)
    assert len(s.scalars(select(ProjectLabor)).all())==2
    await main.update_milestone(m.id,MilestoneUpdate(status='Not Started'),req(),BackgroundTasks(),s)
    assert len(s.scalars(select(ProjectLabor)).all())==2
    await main.update_milestone(m.id,MilestoneUpdate(status='Complete',actual_labor=effort(entries=[],no_additional_labor_reason='Already logged for this milestone')),req(),BackgroundTasks(),s)
    data=export_labor(s,p)
    assert len(data['labor'])==3 and not data['completed_without_time']
    assert 'cost_rate' not in str(data)


@pytest.mark.asyncio
async def test_external_failure_rolls_back_time_and_completion(db,monkeypatch):
    s,p=db;m=p.milestones[0];p.revio_project_id='44';s.commit()
    async def fail(*args):raise RuntimeError('Synthetic provider rejection')
    monkeypatch.setattr(main,'sync_revio_milestone_completion',fail)
    with pytest.raises(HTTPException):await main.update_milestone(m.id,MilestoneUpdate(status='Complete',actual_labor=effort()),req(),BackgroundTasks(),s)
    assert s.get(Milestone,m.id).status=='Not Started'
    assert s.scalars(select(ProjectLabor)).all()==[]


def test_invalid_or_unexplained_zero_effort_rejected():
    for payload in [effort(entries=[]),effort(entries=[],no_additional_labor_reason='x'),effort(entries=[{'employee':'Gabriel','work_date':'2026-12-01','hours':'25'}]),effort(entries=[{'employee':'Other','work_date':'2026-12-01','hours':'1'}])]:
        with pytest.raises(ValueError):CompletionEffort.model_validate(payload)


def test_historical_source_checkmarks_remain_explicitly_missing(db):
    s,p=db;p.milestones[0].status='Complete';s.commit()
    data=export_labor(s,p)
    assert data['completed_without_time']==[{'id':p.milestones[0].id,'name':'Implementation'}]
