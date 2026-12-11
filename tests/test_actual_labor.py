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


def test_existing_project_inventory_paginates_and_does_not_invent_time(db):
    from labor_tracking import project_inventory,record_completion
    s,p=db
    p2=Project(customer='Other',customer_id=None,project_name='Second',project_type='Other',stage='Complete')
    s.add(p2);s.commit()
    first=project_inventory(s,0,1)
    assert first['total']==2 and first['has_more'] and first['next_offset']==1
    assert first['projects'][0]['project_id']==p.id
    assert first['projects'][0]['recorded_hours'] is None and first['projects'][0]['labor_entry_count']==0
    record_completion(s,p.milestones[0],CompletionEffort.model_validate(effort()),'test@example.test');s.commit()
    assert Decimal(project_inventory(s,0,1)['projects'][0]['recorded_hours'])==Decimal('3.75')
    second=project_inventory(s,1,1)
    assert second['projects'][0]['project_name']=='Second' and second['projects'][0]['customer_id'] is None
    assert not second['has_more'] and second['next_offset'] is None
    assert 'cost_rate' not in str(second)


def test_project_inventory_endpoint_requires_existing_service_token(db,monkeypatch):
    s,p=db
    monkeypatch.setenv('BULLFROG_MCP_SERVICE_TOKEN','synthetic-service-token')
    with pytest.raises(HTTPException) as error:main.mcp_profitability_project_inventory(req(),offset=0,limit=100,db=s)
    assert error.value.status_code==401
    request=Request({'type':'http','method':'GET','path':'/','headers':[(b'authorization',b'Bearer synthetic-service-token')]})
    assert main.mcp_profitability_project_inventory(request,offset=0,limit=100,db=s)['projects'][0]['project_id']==p.id


def test_mcp_project_labor_lists_all_milestones_and_responsibility(db,monkeypatch):
    s,p=db;p.engineer='Gabriel';p.technical_manager='Chad';s.commit()
    monkeypatch.setenv('BULLFROG_MCP_SERVICE_TOKEN','synthetic-service-token')
    request=Request({'type':'http','method':'GET','path':'/','headers':[(b'authorization',b'Bearer synthetic-service-token')]})
    result=main.mcp_project_labor(p.id,request,db=s)
    assert len(result['milestones'])==2 and result['labor']==[]
    first=result['milestones'][0]
    assert first['id']==str(p.milestones[0].id) and first['name']=='Implementation'
    assert first['status']=='Not Started' and first['owner_name']=='Gabriel' and first['owner_role']=='engineer'
    assert 'cost_rate' not in str(result)


def test_project_dates_use_entered_start_and_recorded_completion_not_targets(db):
    from datetime import datetime
    from models import ProjectActivity
    from labor_tracking import project_date_evidence
    s,p=db;p.start_date=date(2026,11,1);p.target_date=date(2026,12,31);p.stage='Complete';s.commit()
    assert project_date_evidence(s,p)['end_date'] is None
    entry=ProjectActivity(project_id=p.id,actor_name='Synthetic',action='project_updated',field_name='stage',old_value='Implementation',new_value='Complete',description='Synthetic completion',created_at=datetime(2026,12,2,2))
    s.add(entry);s.commit()
    dates=project_date_evidence(s,p)
    assert dates['start_date']=='2026-11-01' and dates['end_date']=='2026-12-01'
    assert 'America/New_York' in dates['end_date_source']
    p.stage='Implementation';s.commit()
    assert project_date_evidence(s,p)['end_date'] is None
    p.stage='Complete';s.add(ProjectActivity(project_id=p.id,actor_name='Synthetic',action='project_updated',field_name='stage',old_value='Testing',new_value='Complete',description='Synthetic recompletion',created_at=datetime(2026,12,6,15)));s.commit()
    assert project_date_evidence(s,p)['end_date']=='2026-12-06'
    p.start_date=date(2026,12,10);s.commit()
    assert project_date_evidence(s,p)['end_date'] is None


@pytest.mark.asyncio
async def test_selected_project_work_reference_saved_and_foreign_reference_rejected(db):
    from models import ProjectWorkItem
    s,p=db;m=p.milestones[0]
    work=ProjectWorkItem(project_id=p.id,template_key='test-task',phase_name='Delivery',name='Configure calling',item_type='Task',revio_item_id='77')
    s.add(work);s.commit()
    payload=effort(entries=[{'employee':'Gabriel','work_date':'2026-12-01','hours':'1','work_item_id':work.id,'note':'Tested routing'}])
    await main.update_milestone(m.id,MilestoneUpdate(status='Complete',actual_labor=payload),req(),BackgroundTasks(),s)
    row=s.scalars(select(ProjectLabor)).one()
    assert 'Task: Configure calling' in row.note and 'Rev #77' in row.note and 'Tested routing' in row.note
    other=Project(customer='Other',project_name='Other',project_type='Other');s.add(other);s.flush()
    foreign=ProjectWorkItem(project_id=other.id,template_key='foreign',phase_name='Delivery',name='Other work',item_type='Ticket');s.add(foreign);s.commit()
    payload=effort(entries=[{'employee':'Gabriel','work_date':'2026-12-01','hours':'1','work_item_id':foreign.id}])
    with pytest.raises(HTTPException) as error:
        await main.update_milestone(p.milestones[1].id,MilestoneUpdate(status='Complete',actual_labor=payload),req(),BackgroundTasks(),s)
    assert error.value.status_code==422
    assert len(s.scalars(select(ProjectLabor)).all())==1


def test_sales_ryan_harris_is_distinct_from_csm_ryan():
    from labor_tracking import ROLES
    assert 'Ryan Harris' in main.SALES_OWNERS and 'Ryan Harris' not in main.CUSTOMER_SUCCESS_MANAGERS
    assert ROLES['Ryan Harris']=='sales' and ROLES['Ryan']=='csm'
    payload=CompletionEffort.model_validate(effort(entries=[{'employee':'Ryan Harris','work_date':'2026-12-01','hours':'1'}]))
    assert payload.entries[0].employee=='Ryan Harris'
