"""Sales submissions exercise the real Intake table with isolated synthetic data."""
import json
from uuid import uuid4
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from database import Base
from models import IntakeEmail, Project, ProjectWorkItem
from sales_intake import install_routes
from schemas import IntakeEmailOut


@pytest.fixture
def site(monkeypatch):
    monkeypatch.setenv('WEBEX_ALLOWED_DOMAIN','bullfrog.net')
    engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory=sessionmaker(bind=engine)
    def db_dep():
        with factory() as db: yield db
    def auth(request: Request):
        if request.headers.get('authorization')!='Bearer synthetic-service': raise HTTPException(401,'Unauthorized')
    calls=[]
    async def customer(customer_id):
        calls.append(customer_id)
        if customer_id=='404': raise HTTPException(404,'Not found')
        return {'customer_id':customer_id if customer_id!='999' else '888','customer_name':'Synthetic Customer','extra':'private upstream field'}
    def options(db): return {'project_types':['Webex Calling','Other'],'sales_owners':['Jack','Matt']}
    app=FastAPI();install_routes(app,auth,customer,options,db_dep)
    return TestClient(app),factory,calls


def payload():
    return {'submission_id':str(uuid4()),'submitter':{'name':'Synthetic Sales','email':'jack@bullfrog.net'},'details':{
        'customer_id':'1005','project_name':'Synthetic deployment','project_type':'Webex Calling','request_type':'Sold project','sales_owner':'Jack',
        'scope':'Deploy calling for the synthetic office <10 users>.','contact_name':'Synthetic Contact','contact_email':'contact@example.test',
        'requested_go_live':None,'go_live_unknown':True,'quote_reference':'Q-123','supporting_links':['https://files.example.test/statement']}}


AUTH={'Authorization':'Bearer synthetic-service'}
BASE='/api/mcp/sales-intake'


def test_auth_required_for_every_service_route(site):
    client,_,calls=site
    for path in ['/options','/customers/1005','/submissions?email=jack@bullfrog.net']:
        assert client.get(BASE+path).status_code==401
    assert client.post(BASE,json=payload()).status_code==401
    assert not calls


def test_sales_creates_one_pending_intake_and_no_project_or_work(site):
    client,factory,calls=site
    body=payload();r=client.post(BASE,headers=AUTH,json=body)
    assert r.status_code==200 and r.json()['status']=='Pending'
    assert r.json()['reference'].startswith('PCC-INTAKE-') and r.json()['project_id'] is None
    assert r.json()['submission_id']==body['submission_id']
    with factory() as db:
        item=db.scalar(select(IntakeEmail))
        assert item.source_type=='Sales Portal' and item.sender_email=='jack@bullfrog.net'
        assert item.customer_name=='Synthetic Customer' and item.quote_id=='Q-123'
        assert item.sales_details['project_type']=='Webex Calling'
        assert '&lt;10 users&gt;' in item.body
        assert IntakeEmailOut.model_validate(item).sales_details['contact_email']=='contact@example.test'
        assert db.scalar(select(func.count()).select_from(Project))==0
        assert db.scalar(select(func.count()).select_from(ProjectWorkItem))==0
    duplicate=client.post(BASE,headers=AUTH,json=body)
    assert duplicate.json()['intake_id']==r.json()['intake_id']
    assert calls==['1005']
    with factory() as db: assert db.scalar(select(func.count()).select_from(IntakeEmail))==1
    body['details']['scope']='Changed scope after a saved submission'
    assert client.post(BASE,headers=AUTH,json=body).status_code==409


def test_my_submissions_filters_submitter_and_returns_review_status(site):
    client,factory,_=site
    body=payload();first=client.post(BASE,headers=AUTH,json=body).json()
    other=payload();other['submitter']['email']='matthew@bullfrog.net';client.post(BASE,headers=AUTH,json=other)
    with factory() as db:
        item=db.get(IntakeEmail,first['intake_id']);item.status='Dismissed';db.commit()
    result=client.get(BASE+'/submissions?email=jack@bullfrog.net',headers=AUTH).json()
    assert len(result['submissions'])==1 and result['submissions'][0]['status']=='Dismissed'
    assert 'body' not in result['submissions'][0] and 'details' not in result['submissions'][0]
    # A delayed retry never creates a fresh request after review.
    assert client.post(BASE,headers=AUTH,json=body).json()['status']=='Dismissed'


@pytest.mark.parametrize('change',[
    {'scope':' '},{'sales_owner':'Unknown'},{'project_type':'Deleted type'},{'quote_reference':''},
    {'go_live_unknown':False},{'go_live_unknown':'true'},{'requested_go_live':'2026-12-01'},
    {'supporting_links':['javascript:alert(1)']},{'supporting_links':['https://user:secret@example.test']},
    {'contact_email':'bad'},{'customer_id':'x'},{'status':'Converted'}])
def test_invalid_or_incomplete_details_do_not_write_intake(site,change):
    client,factory,_=site;body=payload();body['details'].update(change)
    assert client.post(BASE,headers=AUTH,json=body).status_code==422
    with factory() as db: assert db.scalar(select(func.count()).select_from(IntakeEmail))==0


def test_trial_unknown_date_missing_customer_and_customer_identity_validation(site):
    client,factory,_=site
    trial=payload();trial['details'].update(request_type='Trial',quote_reference='')
    assert client.post(BASE,headers=AUTH,json=trial).status_code==200
    for cid,code in [('404',404),('999',502)]:
        body=payload();body['details']['customer_id']=cid
        assert client.post(BASE,headers=AUTH,json=body).status_code==code
    customer=client.get(BASE+'/customers/1005',headers=AUTH).json()
    assert customer=={'ok':True,'customer_id':'1005','customer_name':'Synthetic Customer'}
    assert client.get(BASE+'/customers/abc',headers=AUTH).status_code==400
    body=payload();body['submitter']['email']='sales@outside.test'
    assert client.post(BASE,headers=AUTH,json=body).status_code==403
    assert client.post(BASE,headers=AUTH,content='x'*40001).status_code==413


def test_existing_review_conversion_remains_the_only_project_creation_step(site):
    import main
    from schemas import IntakeConvert,ProjectCreate
    client,factory,_=site
    created=client.post(BASE,headers=AUTH,json=payload()).json()
    with factory() as db:
        request=Request({'type':'http','method':'POST','path':'/review','headers':[], 'session':{'user':{'name':'Reviewer','email':'reviewer@bullfrog.net'}}})
        result=main.convert_intake(created['intake_id'],IntakeConvert(project=ProjectCreate(customer='Synthetic Customer',customer_id='1005',project_name='Reviewed project',project_type='Other')),request,db)
        assert result.id and db.get(IntakeEmail,created['intake_id']).status=='Converted'
        assert db.scalar(select(func.count()).select_from(Project))==1


def test_upload_retry_and_promotion_are_atomic(site):
    from models import IntakeAttachment, ProjectNote, NoteAttachment
    from sales_intake import promote_attachments
    client,factory,_=site
    body=payload()
    def send(data=b"%PDF-synthetic", name="../proposal.pdf"):
        return client.post(BASE, headers=AUTH, data={'payload':json.dumps(body)}, files=[('files',(name,data,'text/html'))])
    r=send();assert r.status_code==200, r.text
    ident=r.json()['intake_id']
    assert send().json()['intake_id']==ident
    assert send(b'%PDF-changed').status_code==409
    with factory() as db:
        item=db.get(IntakeEmail,ident)
        meta=IntakeEmailOut.model_validate(item).model_dump()['attachments']
        assert meta[0]['filename']=='proposal.pdf' and meta[0]['content_type']=='application/pdf'
        assert 'data' not in meta[0]
        project=Project(customer='Synthetic',project_name='Upload test',project_type='Other')
        db.add(project);db.flush()
        promote_attachments(db,item,project)
        db.flush()
        assert db.scalar(select(func.count(NoteAttachment.id)))==1
        db.rollback()
    with factory() as db:
        item=db.get(IntakeEmail,ident)
        assert len(item.attachments)==1 and item.status=='Pending'
        assert db.scalar(select(func.count(ProjectNote.id)))==0
        project=Project(customer='Synthetic',project_name='Upload test',project_type='Other')
        db.add(project);db.flush();pid=project.id
        promote_attachments(db,item,project)
        item.status='Converted';item.project_id=pid;db.commit()
        assert db.scalar(select(func.count(IntakeAttachment.id)))==0
        attachment=db.scalar(select(NoteAttachment))
        assert attachment.data==b'%PDF-synthetic'
        assert db.scalar(select(ProjectNote)).author=='Synthetic Sales'
        promote_attachments(db,item,project);db.commit()
        assert db.scalar(select(func.count(NoteAttachment.id)))==1
    assert send().json()['status']=='Converted'


@pytest.mark.parametrize('files,status',[
    ([('bad.exe',b'no')],415),([('blank.pdf',b'')],422),
    ([('big.pdf',b'x'*(10*1024*1024+1))],413),
    ([('part.pdf',b'x')]*6,400),
])
def test_invalid_files_never_save_partial_intake(site,files,status):
    client,factory,_=site
    r=client.post(BASE,headers=AUTH,data={'payload':json.dumps(payload())},files=[('files',(n,d)) for n,d in files])
    assert r.status_code==status,r.text
    with factory() as db:
        assert db.scalar(select(func.count(IntakeEmail.id)))==0


def test_real_conversion_moves_attachments_and_downloads_remain_private(site,monkeypatch):
    import main
    from models import NoteAttachment
    from schemas import IntakeConvert,ProjectCreate
    client,factory,_=site
    created=client.post(BASE,headers=AUTH,data={'payload':json.dumps(payload())},files=[('files',('scope.txt',b'Customer scope'))]).json()
    with factory() as db:
        aid=db.get(IntakeEmail,created['intake_id']).attachments[0].id
        download=main.download_intake_attachment(aid,db)
        assert download.body==b'Customer scope'
        assert download.headers['cache-control']=='no-store'
        req=Request({'type':'http','method':'POST','path':'/review','headers':[],'session':{'user':{'name':'Reviewer'}}})
        result=main.convert_intake(created['intake_id'],IntakeConvert(project=ProjectCreate(customer='Synthetic',project_name='Reviewed',project_type='Other')),req,db)
        assert len(result.notes)==1 and result.notes[0].attachments[0].filename=='scope.txt'
        assert main.download_attachment(result.notes[0].attachments[0].id,db).body==b'Customer scope'
        with pytest.raises(HTTPException) as gone:main.download_intake_attachment(aid,db)
        assert gone.value.status_code==404
        with pytest.raises(HTTPException) as duplicate:main.convert_intake(created['intake_id'],IntakeConvert(project=ProjectCreate(customer='Synthetic',project_name='Reviewed',project_type='Other')),req,db)
        assert duplicate.value.status_code==409
    monkeypatch.setattr(main,'webex_oauth_configured',lambda:True)
    with TestClient(main.app) as staff:
        assert staff.get('/api/intake/attachments/'+str(aid)).status_code==401


def test_combined_rev_description_boundary(site):
    client,factory,_=site
    data=payload()
    header=('Synthetic deployment · Webex Calling · Sold project\n'
            'Customer #1005 · Sales: Jack\nQuote: Q-123\nGo-live: Unknown\n'
            'Contact: Synthetic Contact · contact@example.test\n')
    data['details']['scope']='x'*(500-len(header)-2)+'🐸'
    data['details']['sales_owner']='Jack!'
    from sales_intake_contract import SalesDetails
    import pytest
    with pytest.raises(ValueError, match='500 characters'):
        SalesDetails.model_validate(data['details'])
    data['details']['sales_owner']='Jack'
    assert client.post(BASE,headers=AUTH,json=data).status_code==200
    with factory() as db:
        item=db.scalar(select(IntakeEmail))
        assert item.sales_details['project_description']==header+data['details']['scope']


@pytest.mark.parametrize('shared', [False, True])
def test_sales_contact_roles(site,shared):
    client,factory,_=site
    data=payload()
    details=data['details']
    details['same_as_billing']=shared
    tech={'name':'Tech Person','email':'tech@example.test','phone':'555-0101'}
    details['technical_contact']=tech if shared else None
    assert client.post(BASE,headers=AUTH,json=data).status_code==422
    details['technical_contact']=None if shared else tech
    assert client.post(BASE,headers=AUTH,json=data).status_code==200
    with factory() as db:
        item=db.scalar(select(IntakeEmail))
        description=item.sales_details['project_description']
        assert description.count('contact@example.test')==1
        assert item.sales_details['same_as_billing'] is shared
        if shared:
            assert 'Billing & Technical: Synthetic Contact' in description
            assert 'Billing &amp; Technical:' in item.body
        else:
            assert 'Billing: Synthetic Contact' in description
            assert 'Technical: Tech Person · tech@example.test · 555-0101' in description
            assert 'tech@example.test' in item.body


def test_vendors_flow_through_intake_and_count_toward_limit(site):
    client,factory,_=site
    data=payload()
    details=data['details']
    details['third_party_vendors']='x'*450
    assert client.post(BASE,headers=AUTH,json=data).status_code==422
    details['third_party_vendors']=' Acme & Co — ports\r\nNorthstar — IT '
    assert client.post(BASE,headers=AUTH,json=data).status_code==200
    with factory() as db:
        item=db.scalar(select(IntakeEmail))
        assert 'Third-party vendors: Acme &amp; Co — ports\nNorthstar — IT' in item.body
        assert item.sales_details['project_description'].endswith(
            'Vendors: Acme & Co — ports\nNorthstar — IT\n'+details['scope'])
    details['third_party_vendors']='Changed vendor'
    assert client.post(BASE,headers=AUTH,json=data).status_code==409


@pytest.mark.parametrize('outcome', ['ok', 'timeout', 'denied'])
def test_webex_only_on_creation(site, monkeypatch, outcome):
    import asyncio
    import httpx
    import main
    import project_webex as bot
    from schemas import IntakeConvert, ProjectCreate
    from models import ProjectActivity
    client, factory, _ = site
    monkeypatch.setenv(bot.TOKEN, 'test-only')
    monkeypatch.setenv('APP_BASE_URL', 'https://example.test')
    created = client.post(BASE, headers=AUTH, json=payload()).json()
    request = Request({'type':'http','method':'POST','path':'/review','headers':[], 'session':{}})
    with factory() as db:
        assert not db.scalar(select(ProjectActivity).where(ProjectActivity.action == bot.PENDING))
        data = ProjectCreate(customer='Example <@all>', project_name='Test project',
            project_type='Other', technical_manager='Chad', engineer='Gabriel', scope='private scope')
        main.convert_intake(created['intake_id'], IntakeConvert(project=data), request, db)
        main.create_project(data, request, db)
    calls = []

    def mock(req):
        body = json.loads(req.content)
        assert body['roomId'] == bot.ROOM
        text = body['markdown']
        assert '<@personEmail:chad@bullfrog.net|Chad>' in text
        assert '<@personEmail:gabriel@bullfrog.net|Gabriel>' in text
        assert '<@all>' not in text and 'private scope' not in text
        assert 'https://example.test/?project=' in text
        calls.append(text)
        if outcome == 'timeout':
            raise httpx.ReadTimeout('unknown')
        return httpx.Response(403 if outcome == 'denied' else 200)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as c:
            await bot.dispatch(factory, c, 'test-only')
            await bot.dispatch(factory, c, 'test-only')
    asyncio.run(run())
    assert len(set(calls)) == len(calls) == 2
    expected = {'ok':'notification_sent','timeout':'webex_project_unconfirmed','denied':'webex_project_failed'}
    with factory() as db:
        assert len(db.scalars(select(ProjectActivity).where(ProjectActivity.action == expected[outcome])).all()) == 2
