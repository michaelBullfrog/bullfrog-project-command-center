from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from starlette.requests import Request
from fastapi import HTTPException
import pytest
from database import Base
from models import Project
from schemas import ProjectUpdate
import main


def test_project_dids(monkeypatch):
    monkeypatch.setenv('BULLFROG_MCP_SERVICE_TOKEN','fixture')
    engine=create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for customer in ('1996','1997'):
            db.add(Project(customer='Test',customer_id=customer,project_name='Voice',project_type='Other'))
        db.commit()
        request = Request(dict(type='http',headers=[],session={}))
        main.update_project(1,ProjectUpdate(dids='2485550100'),request,db)
        with pytest.raises(HTTPException):
            main.mcp_project_dids(request,db)
        request = Request(dict(type='http',headers=[(b'authorization',b'Bearer fixture')]))
        rows = main.mcp_project_dids(request,db)['projects']
        assert len(rows)==1 and rows[0]['dids']=='2485550100'


@pytest.mark.asyncio
async def test_closeout_assignment(monkeypatch):
    from fastapi import BackgroundTasks
    from schemas import MilestoneUpdate
    import did_assignment as did
    from uuid import uuid4
    monkeypatch.setenv('SESSION_SECRET','fixture')
    engine=create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        p=Project(customer='Demo',customer_id='1996',project_name='Voice',project_type='Webex Calling',
                  engineer='Zach',technical_manager='Ryan',stage='Complete',revio_project_id='885')
        db.add(p);db.flush()
        main.ensure_did_milestone(db,p)
        db.flush()
        main.ensure_did_milestone(db,p)
        db.commit()
        item,=p.milestones
        assert item.phase_name=='Go Live & Closeout'
        for email in ('michael','ryan','zach'):
            did.authorize(p,email+'@bullfrog.net')
        for email in ('ryan.harris','gabriel','chad'):
            with pytest.raises(HTTPException):
                did.authorize(p,email+'@bullfrog.net')
        email='zach@bullfrog.net'
        req=Request(dict(type='http',headers=[],session={'user':{'email':email}}))
        with pytest.raises(HTTPException):
            await main.update_milestone(item.id,MilestoneUpdate(status='Complete'),req,BackgroundTasks(),db)
        records=[]
        async def get(path, **params):
            if path=='/services/2358':
                return dict(serviceId=2358,customerId=1996,status='Active')
            data=[dict(groupId=88,groupName='Voice',status='ACTIVE')] if path.endswith('groups') else records
            return dict(data=data,pagination=dict(currentPage=1,lastPage=1,total=len(data)))
        async def send(method,path,body):
            assert body==dict(numbers=['2485550100'],numberGroupId=88,serviceId=2358)
            records.append(dict(identifier='2485550100',numberGroupId=88,customerId=1996,serviceId=2358,status='ASSIGNED'))
        batch=did.Batch(numbers='DID\n2485550100',group=88)
        batch.proof=(await did.process(p,email,batch,get))['proof']
        async def fake(project,actor,fn,batch,apply):
            assert apply
            return await did.process(project,actor,batch,get,send)
        monkeypatch.setattr(did,'run',fake)
        with pytest.raises(did.Hold):
            await did.process(p,email,batch,get,lambda *args:noop())
        assert item.status!='Complete'
        payload=MilestoneUpdate(status='Complete',did_batch=batch,actual_labor=dict(
            submission_id=uuid4(),entries=[],no_additional_labor_reason='Already logged against support ticket'))
        await main.update_milestone(item.id,payload,req,BackgroundTasks(),db)
        assert item.status=='Complete' and p.stage=='Complete' and p.dids=='2485550100'
        with pytest.raises(HTTPException):
            await main.update_milestone(item.id,payload,req,BackgroundTasks(),db)
        assert len(records)==1


async def noop():
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario',['mixed','fax_only','changed','missing','unverified','duplicate'])
async def test_customer_fax(monkeypatch,scenario):
    import did_assignment as did
    import customer_fax as fax
    from copy import deepcopy
    from types import SimpleNamespace
    monkeypatch.setenv('SESSION_SECRET','fixture')
    p=SimpleNamespace(id=47,customer_id='1996',project_type='Webex Calling',engineer='Zach',
        technical_manager='Ryan',dids='2485550108',fax_numbers=None,revio_project_id='885')
    actor='zach@bullfrog.net'
    info=dict(customerId=1996,name='Demo',billProfileId=2,identity='Business',type='Test',status='Open',
              address=dict(addressLine1='123 Main',countryCode='USA',cityMunicipality='Troy',postalCode='48084',postalCodeExt='0100'),
              faxNumber='2485550199',customFields=[dict(key='BF Sales Rep',value='Existing'),
              dict(key='fax_numbers',value=dict(value='2485550102'))])
    assigned=[]
    writes=[]
    async def get(path,**kw):
        if path==fax.DEFINITIONS:
            return [] if scenario=='missing' else [dict(fieldName='fax_numbers',displayName='Fax Numbers',fieldType='TextArea')]
        if path==fax.CUSTOMER_PATH:
            return deepcopy(info)
        if path=='/services/2358':
            return dict(serviceId=2358,customerId=1996,status='Active')
        if path.endswith('groups'):
            data=[dict(groupId=88,groupName='Test',status='ACTIVE')]
        else:
            data=[r for r in assigned if kw.get('IdentifierPart',r['identifier'])==r['identifier']]
        return dict(data=data,pagination=dict(currentPage=1,lastPage=1,total=len(data)))
    async def send(method,path,body):
        writes.append((method,path))
        if method=='POST':
            assert body['serviceId']==2358 and body['numbers']==voice+faxes
            for n in body['numbers']:
                assigned.append(dict(identifier=n,customerId=1996,serviceId=2358,status='ASSIGNED',numberGroupId=88))
        else:
            assert path==fax.CUSTOMER_PATH and method=='PUT'
            assert body['companyName']=='Demo' and body['faxNumber']=='2485550199'
            assert body['address']['postalCodeExtension']=='0100'
            assert body['customFields'][0]==info['customFields'][0]
            assert body['customFields'][1]['value']['value']=='2485550102, 2485550103, 2485550104'
            if scenario!='unverified':
                info['customFields']=body['customFields']
    voice=[] if scenario=='fax_only' else ['2485550101']
    faxes=['2485550102','2485550103','2485550104']
    batch=did.Batch(numbers=','.join(voice),faxes=','.join(faxes),group=88)
    if scenario=='duplicate':
        batch.faxes='12485550101'
    if scenario in ('duplicate','missing'):
        with pytest.raises(did.Hold):
            await did.process(p,actor,batch,get)
        return
    preview=await did.process(p,actor,batch,get)
    assert preview['count']==len(voice)+3 and preview['faxNew']==2
    batch.proof=preview['proof']
    if scenario=='changed':
        info['customFields'][0]['value']='Changed'
        with pytest.raises(did.Hold):
            await did.process(p,actor,batch,get,send)
        assert not writes
        return
    if scenario=='unverified':
        with pytest.raises(did.Hold,match='Fax update not verified'):
            await did.process(p,actor,batch,get,send)
        assert p.fax_numbers is None
        return
    result=await did.process(p,actor,batch,get,send)
    assert result['fax_count']==3 and p.fax_numbers.splitlines()==faxes
    assert p.dids==('2485550108' if not voice else voice[0])
    batch.proof=(await did.process(p,actor,batch,get))['proof']
    await did.process(p,actor,batch,get,send)
    assert len(writes)==2
