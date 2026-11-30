"""Launcher safety tests: no real services or main database are modified."""
import importlib.util
from pathlib import Path
from unittest.mock import Mock
import pytest

spec=importlib.util.spec_from_file_location('runtime_launch_test',Path(__file__).parents[1]/'tools/runtime_launch.py')
runtime=importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)

def test_port_ownership_requires_project_path():
    assert runtime.owned({'CommandLine':str(runtime.ROOT/'backend/.venv/Scripts/python.exe')+' tools/serve_tax_main.py'},'backend')
    assert not runtime.owned({'CommandLine':'python other/serve_tax_main.py'},'backend')
    assert not runtime.owned({'CommandLine':'node C:/other/vite.js'},'frontend')

@pytest.mark.parametrize('service,port',[('backend',8000),('frontend',5173),('mobile',8787)])
def test_foreign_port_never_stopped(monkeypatch,service,port):
    monkeypatch.setattr(runtime,'listening',lambda value:True)
    monkeypatch.setattr(runtime,'port_process',lambda value:[{'ProcessId':55,'CommandLine':'unrelated application','CreationDate':'now'}])
    stop=Mock();monkeypatch.setattr(runtime,'stop_verified',stop)
    with pytest.raises(RuntimeError,match='another'):
        {'backend':runtime.backend_ready,'frontend':runtime.frontend,'mobile':runtime.stop_mobile}[service]()
    stop.assert_not_called()

def test_recycled_pid_never_stopped(monkeypatch):
    monkeypatch.setattr(runtime,'processes',lambda:[{'ProcessId':55,'CommandLine':'other','CreationDate':'new'}])
    kill=Mock();monkeypatch.setattr(runtime.subprocess,'run',kill)
    with pytest.raises(RuntimeError,match='ownership changed'):
        runtime.stop_verified({'ProcessId':55,'CreationDate':'old'},'backend')
    kill.assert_not_called()

def test_concurrent_build_lock_rejects_second_session():
    with runtime.lock('test-build'):
        with pytest.raises(RuntimeError,match='already running'):
            with runtime.lock('test-build'):pytest.fail('Concurrent build allowed')

def test_build_stops_gateway_before_vite_and_keeps_assets_directory(monkeypatch):
    events=[]
    monkeypatch.setattr(runtime,'stop_mobile',lambda:events.append('stop-mobile'))
    def build(command,**kwargs):
        events.append('build');assert '--emptyOutDir=false' in command
        assert kwargs['env']['VITE_API_URL']=='/api/v1'
        return Mock(returncode=0)
    monkeypatch.setattr(runtime.subprocess,'run',build)
    runtime.build();assert events==['stop-mobile','build']

def test_unknown_ngrok_not_stopped(monkeypatch):
    monkeypatch.setattr(runtime,'listening',lambda value:False)
    monkeypatch.setattr(runtime,'read_record',lambda service:{})
    monkeypatch.setattr(runtime,'processes',lambda:[{'ProcessId':66,'CreationDate':'now','CommandLine':'ngrok http http://127.0.0.1:8787'}])
    stop=Mock();monkeypatch.setattr(runtime,'stop_verified',stop)
    runtime.stop_mobile();stop.assert_not_called()
