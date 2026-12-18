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
