"""Isolated service-monitor tests: no main DB or external provider calls."""
from concurrent.futures import Future
from unittest.mock import Mock
import pytest
from sqlalchemy import create_engine
from app import system_health as health
from tests.test_mobile_upload import api_env
from app.core import make_token


def test_roles_and_no_sensitive_details():
    report={'checked_at':'2026-01-01T00:00:00Z','services':{key:{'state':'unknown','reason':'no_recent_observation'} for key in ('backend','database','ocr','gemini','tax','mobile')}}
    assert health.for_role(report,'employee')['services']=={}
    accountant=health.for_role(report,'accountant')['services']
    assert set(accountant)=={'backend','ocr','gemini','tax'}
    assert all('reason' not in item for item in accountant.values())
    assert len(health.for_role(report,'admin')['services'])==6
    assert health.for_role(report,'admin')['state']=='unknown'
    report['services']['database']['state']='error'
    assert health.for_role(report,'employee')['state']=='error'


def test_passive_success_failure_staleness_and_cache(monkeypatch):
    monkeypatch.setattr(health,'_events',{})
    @health.observe('gemini')
    def success():return 'not retained'
    success()
    assert health.passive('gemini')['state']=='healthy'
    @health.observe('gemini')
    def failure():raise ValueError('private-key-must-not-be-stored')
    with pytest.raises(ValueError):failure()
    assert health.passive('gemini')['state']=='error'
    assert 'private-key' not in str(health._events)
    health._events['gemini']['_time']-=health.STALE+1
    assert health.passive('gemini')['state']=='unknown'
    @health.observe('tax_vietqr')
    def cached():return {'cached':True,'status':'found'}
    cached()
    assert health.passive('tax_vietqr')['state']=='unknown'


def test_database_probe_slow_failed_and_no_external_http(monkeypatch):
    urls=[]
    class Client:
        def __init__(self,*a,**k):pass
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def get(self,url,**kwargs):
            urls.append(url)
            raise OSError('isolated agent offline')
    monkeypatch.setattr(health.httpx,'Client',Client)
    engine=create_engine('sqlite:///:memory:')
    assert health.probe(engine)['services']['database']['state']=='healthy'
    broken=Mock();broken.connect.side_effect=RuntimeError('private database URL')
    assert health.probe(broken)['services']['database']['state']=='error'
    ticks=iter([0,2,2])
    monkeypatch.setattr(health.time,'monotonic',lambda: next(ticks,2))
    assert health.probe(engine)['services']['database']['state']=='limited'
    assert all(url.startswith('http://127.0.0.1:') for url in urls)
    engine.dispose()


def test_cache_and_timeout_are_bounded(monkeypatch):
    report={'checked_at':'fixture','services':{}}
    monkeypatch.setattr(health,'_cache',report)
    monkeypatch.setattr(health,'_cached_at',health.time.monotonic())
    assert health.snapshot(None) is report
    monkeypatch.setattr(health,'_cached_at',0)
    pending=Mock();pending.result.side_effect=health.TimeoutError()
    monkeypatch.setattr(health,'_pending',pending)
    result=health.snapshot(None)
    assert all(item['state']=='unknown' for item in result['services'].values())
    assert health._pending is pending


def test_endpoint_authentication_and_roles(api_env,monkeypatch):
    from app import main
    client,users,_=api_env
    report={'checked_at':'2026-01-01T00:00:00Z','services':{key:{'state':'unknown','reason':'no_recent_observation'} for key in ('backend','database','ocr','gemini','tax','mobile')}}
    monkeypatch.setattr(health,'snapshot',lambda engine:report)
    assert client.get('/api/v1/system/health').status_code==401
    for name,role,count in [('employee1','employee',0),('accountant','accountant',4),('admin','admin',6)]:
        response=client.get('/api/v1/system/health',headers={'Authorization':'Bearer '+make_token(users[name+'@phase2.test'],role)})
        assert response.status_code==200 and len(response.json()['services'])==count
