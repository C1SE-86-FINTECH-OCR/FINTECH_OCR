"""Local launcher coordination. Runtime records stay in the OS temporary directory."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
PREFIX = 'fintech-' + hashlib.sha256(str(ROOT).lower().encode()).hexdigest()[:16]

def record_path(service):
    return Path(tempfile.gettempdir()) / (PREFIX + '-' + service + '.json')

def processes():
    command = 'Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CommandLine,CreationDate | ConvertTo-Json -Compress'
    result = subprocess.run(['powershell.exe','-NoProfile','-Command',command],capture_output=True,text=True)
    if result.returncode:
        raise RuntimeError('Cannot verify Windows processes. Run this terminal with sufficient permissions; no process was stopped.')
    values=json.loads(result.stdout or '[]')
    return values if isinstance(values,list) else [values]

def owned(process, service):
    command=(process.get('CommandLine') or '').lower().replace('/', '\\')
    root=str(ROOT).lower()
    markers={'backend':'serve_tax_main.py','frontend':'vite','mobile':'mobile_access.py','ngrok':'127.0.0.1:8787'}
    return markers[service] in command and (root in command if service!='ngrok' else 'ngrok' in command)

def listening(port):
    with socket.socket() as probe:
        probe.settimeout(.3)
        return probe.connect_ex(('127.0.0.1',port))==0

def port_process(port):
    result=subprocess.run(['powershell.exe','-NoProfile','-Command',
        f'Get-NetTCPConnection -State Listen -LocalPort {int(port)} -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique'],capture_output=True,text=True)
    pids={int(line) for line in result.stdout.splitlines() if line.strip().isdigit()}
    return [p for p in processes() if p['ProcessId'] in pids]

def fingerprint(service):
    paths=list((ROOT/'backend/app').glob('*.py'))+[ROOT/'backend/tools/serve_tax_main.py',Path(__file__)] if service=='backend' else list((ROOT/'web/src').rglob('*'))+list((ROOT/'web/public').rglob('*'))+[ROOT/'web/package.json',ROOT/'web/package-lock.json',ROOT/'web/index.html',ROOT/'web/vite.config.js',ROOT/'backend/tools/mobile_access.py',ROOT/'backend/tools/mobile_access.mjs',ROOT/'backend/app/mobile_gateway.py',Path(__file__)]
    digest=hashlib.sha256()
    for path in sorted(p for p in paths if p.is_file()):
        digest.update(str(path.relative_to(ROOT)).encode());digest.update(path.read_bytes())
    return digest.hexdigest()

def read_record(service):
    try:return json.loads(record_path(service).read_text())
    except (ValueError,OSError):return {}

def save_record(service, **extra):
    process=next(p for p in processes() if p['ProcessId']==os.getpid())
    record_path(service).write_text(json.dumps({'pid':os.getpid(),'created':process['CreationDate'],'fingerprint':fingerprint(service),**extra}))

def stop_verified(process, service):
    fresh=next((p for p in processes() if p['ProcessId']==process['ProcessId']),None)
    if not fresh or fresh['CreationDate']!=process['CreationDate'] or not owned(fresh,service):
        raise RuntimeError('Process ownership changed; refusing to stop it.')
    subprocess.run(['taskkill','/PID',str(fresh['ProcessId']),'/T','/F'],check=True,stdout=subprocess.DEVNULL)

def stop_mobile():
    entries=port_process(8787) if listening(8787) else []
    if any(not owned(p,'mobile') for p in entries):
        raise RuntimeError('Port 8787 belongs to another application; stop it manually or keep its port unchanged.')
    for process in entries:stop_verified(process,'mobile')
    # Only ngrok explicitly forwarding to this project's gateway port.
    record=read_record('mobile')
    for process in processes():
        if owned(process,'ngrok') and process['ProcessId']==record.get('ngrok_pid') and process['CreationDate']==record.get('ngrok_created'):
            stop_verified(process,'ngrok')
    for _ in range(50):
        if not listening(8787):return
        time.sleep(.1)
    raise RuntimeError('Gateway 8787 did not release its port; build was not started.')

@contextlib.contextmanager
def lock(name):
    path=Path(tempfile.gettempdir())/(PREFIX+'-'+name+'.lock')
    handle=path.open('a+b')
    try:
        if not path.stat().st_size:handle.write(b'0');handle.flush()
        handle.seek(0)
        import msvcrt
        try:msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:raise RuntimeError(f'{name} is already running in another terminal; wait for that session.') from None
        try:yield
        finally:handle.seek(0);msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
    finally:handle.close()

def backend_ready(restart=False):
    if not listening(8000):return False
    entries=port_process(8000)
    if not entries or any(not owned(p,'backend') for p in entries):
        raise RuntimeError('Port 8000 belongs to another/unverified application; it was not stopped.')
    import httpx
    try:
        response=httpx.get('http://127.0.0.1:8000/health',timeout=5,trust_env=False)
        healthy=response.status_code==200 and response.json().get('project')=='FINTECH OCR'
    except (httpx.HTTPError,ValueError):healthy=False
    record=read_record('backend')
    if healthy and not restart and record.get('pid')==entries[0]['ProcessId'] and record.get('created')==entries[0]['CreationDate'] and record.get('fingerprint')==fingerprint('backend'):
        print('Backend already healthy at http://127.0.0.1:8000; reused.',flush=True);return True
    for process in entries:stop_verified(process,'backend')
    for _ in range(50):
        if not listening(8000):return False
        time.sleep(.1)
    raise RuntimeError('Backend 8000 did not release its port.')

def frontend_ready():
        if listening(5173):
            entries=port_process(5173)
            if not entries or any(not owned(p,'frontend') for p in entries):raise RuntimeError('Port 5173 belongs to another/unverified application; it was not stopped.')
            import httpx
            response=httpx.get('http://127.0.0.1:5173/@vite/client',timeout=5,trust_env=False)
            if response.status_code==200:
                print('Frontend Vite already ready at http://127.0.0.1:5173; reused (HMR).');return True
            raise RuntimeError('Project Vite is not healthy. Stop its verified terminal and retry.')
        return False

def frontend(restart=False):
    if restart and listening(5173):
        entries=port_process(5173)
        if not entries or any(not owned(p,'frontend') for p in entries):raise RuntimeError('Port 5173 belongs to another/unverified application; it was not stopped.')
        for process in entries:stop_verified(process,'frontend')
        for _ in range(50):
            if not listening(5173):break
            time.sleep(.1)
    if frontend_ready():return
    with lock('frontend-start'):
        if frontend_ready():return
        subprocess.run(['node',str(ROOT/'web/node_modules/vite/bin/vite.js'),'--host','127.0.0.1','--port','5173','--strictPort'],cwd=ROOT/'web',check=True)

def build():
    with lock('build'):
        stop_mobile()
        env={**os.environ,'VITE_API_URL':'/api/v1'}
        # Do not delete the assets directory: Windows sessions may own it under
        # another account. Vite writes content-hashed assets and replaces index.
        # Unreferenced old build assets remain inert; never alter ACLs forcibly.
        result=subprocess.run(['node',str(ROOT/'web/node_modules/vite/bin/vite.js'),'build','--emptyOutDir=false'],cwd=ROOT/'web',env=env)
        if result.returncode:raise RuntimeError('Frontend build failed (see Vite error above). Close external dist/assets viewers or antivirus locks and retry; no files were forcibly deleted.')

if __name__=='__main__':
    try:
        if '--build' in sys.argv:build()
        elif '--frontend' in sys.argv:frontend('--restart' in sys.argv)
        else:raise RuntimeError('Expected --build or --frontend')
    except KeyboardInterrupt:pass
    except Exception as error:
        print('BLOCKED: '+(str(error) if isinstance(error,RuntimeError) else type(error).__name__),file=sys.stderr);sys.exit(1)
