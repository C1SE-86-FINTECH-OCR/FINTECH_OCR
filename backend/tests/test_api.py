import secrets
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient
from app.core import Base,hash_password,db_session
from app.models import User
from app.main import app
import app.main as api

@pytest.fixture
def auth_database(monkeypatch,tmp_path):
    engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
    factory=sessionmaker(bind=engine)
    Base.metadata.create_all(engine)
    def session():
        with factory() as db:yield db
    previous=dict(app.dependency_overrides)
    app.dependency_overrides[db_session]=session
    monkeypatch.setattr(api,'engine',engine)
    monkeypatch.setattr(api,'storage_dir',lambda:tmp_path)
    try:yield engine,factory
    finally:
        app.dependency_overrides.clear();app.dependency_overrides.update(previous)
        engine.dispose()

def test_auth_and_rbac(auth_database):
    engine,SessionLocal=auth_database
    test_password=secrets.token_urlsafe(24)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        for email,role in [('emp@test.local','employee'),('adm@test.local','admin')]:
            user=db.query(User).filter_by(email=email).first()
            if not user:
                user=User(email=email,full_name='Test Person',role=role,password_hash=hash_password(test_password))
                db.add(user)
            else:
                user.password_hash=hash_password(test_password)
        db.commit()
    with TestClient(app) as c:
        assert c.get('/health').status_code==200
        res=c.post('/api/v1/auth/login',json={'email':'emp@test.local','password':test_password})
        assert res.status_code==200,res.text
        h={'Authorization':'Bearer '+res.json()['access_token']}
        assert c.get('/api/v1/auth/me',headers=h).json()['role']=='employee'
        assert c.get('/api/v1/users',headers=h).status_code==403
        assert c.get('/api/v1/invoices',headers=h).status_code==200
        assert c.post('/api/v1/auth/logout',headers=h).status_code==200
        assert c.get('/api/v1/auth/me',headers=h).status_code==401
