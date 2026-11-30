"""One foreground session; Ctrl+C stops only services started by this launcher."""
import argparse
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import time
import json
import logging
from logging.handlers import RotatingFileHandler
import re
from urllib.parse import urlsplit
from uuid import UUID

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))


def record_agent_event(line, logger):
    """Retain error categories only; agent messages may contain private URLs."""
    try:
        event = json.loads(line)
    except (ValueError, TypeError):
        return
    if not isinstance(event, dict) or event.get('lvl') not in ('warn', 'error', 'eror', 'crit'):
        return
    detail = str(event.get('err', '')) + ' ' + str(event.get('msg', ''))
    code = re.search(r'ERR_NGROK_\d+', detail)
    category = 'agent_warning'
    for fragment, name in [('incomplete', 'incomplete_http'), ('invalid', 'invalid_http'),
                           ('reset', 'connection_reset'), ('EOF', 'connection_eof'),
                           ('timeout', 'timeout'), ('refused', 'connection_refused')]:
        if fragment.lower() in detail.lower():
            category = name
            break
    logger.warning('stage=ngrok_agent code=%s category=%s', code.group() if code else 'unspecified', category)


def tunnel_config(path, tunnel_id, public_url):
    import yaml
    try:
        data = yaml.safe_load(path.read_text(encoding='utf-8-sig'))
        rules = data['ingress']
        credential = Path(data['credentials-file']).expanduser()
        if not credential.is_absolute():
            credential = path.parent / credential
        valid = (str(data['tunnel']) == str(UUID(tunnel_id)) and credential.is_file()
                 and not credential.resolve().is_relative_to(ROOT)
                 and len(rules) == 2 and rules[0].get('hostname') == urlsplit(public_url).hostname
                 and rules[0].get('service') == 'http://127.0.0.1:8787'
                 and rules[1] == {'service': 'http_status:404'}
                 and not any(k in rules[0] for k in ('originRequest', 'path')))
        if not valid:
            raise ValueError()
    except Exception:
        raise RuntimeError('Cấu hình Named Tunnel không hợp lệ: cần đúng hostname, gateway 127.0.0.1:8787, credentials ngoài Git và fallback 404.') from None


def terminal_qr(url):
    from reportlab.graphics.barcode.qrencoder import QRCode, QRErrorCorrectLevel
    model = QRCode(None, QRErrorCorrectLevel.M)
    model.addData(url)
    model.make()
    size = model.getModuleCount()
    lines = []
    for y in range(-4, size + 4):
        line = ''.join('██' if 0 <= y < size and 0 <= x < size and model.isDark(y, x) else '  '
                       for x in range(-4, size + 4))
        lines.append('\x1b[30;47m' + line + '\x1b[0m')
    return '\n'.join(lines)


def stop_owned(process):
    if process.poll() is not None:
        return
    if os.name == 'nt':
        # Only the PID returned by our own Popen and its children, never by port/name.
        result = subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode and process.poll() is None:
            # An owned Popen handle can still terminate the child when a restricted
            # Windows session disallows taskkill's process enumeration.
            process.terminate()
    else:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()


def backend_preflight():
    from app.core import engine, settings, Base
    from app import models, finance, approval_sla, travel
    from sqlalchemy import inspect, text
    if engine.url.get_backend_name() != 'postgresql':
        raise RuntimeError('Mobile phải dùng PostgreSQL hiện có, không tạo database khác.')
    if settings.ocr_local_preview_enabled:
        raise RuntimeError('Local Preview chỉ dành cho localhost; không công khai phiên Backend này qua Mobile.')
    with engine.connect() as connection:
        connection.execute(text('SET TRANSACTION READ ONLY'))
        inspector = inspect(connection)
        for name, table in Base.metadata.tables.items():
            if not inspector.has_table(name):
                raise RuntimeError('Database thiếu migration; không tự chạy migration từ Mobile.')
            if {column.name for column in table.columns} - {c['name'] for c in inspector.get_columns(name)}:
                raise RuntimeError('Database thiếu cột; cần kiểm tra migration trước khi khởi động.')
        connection.execute(text('SELECT 1'))


def run_session():
    from dotenv import dotenv_values
    import httpx
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-local', action='store_true', help='Kiểm tra/build local, không chạy tunnel hoặc tạo URL công khai')
    parser.add_argument('--restart',action='store_true',help='Restart the verified Mobile session before rebuilding')
    args = parser.parse_args()
    config = {**dotenv_values(ROOT / '.env.mobile', interpolate=False), **os.environ}
    owned = []
    gateway = None
    logger = logging.getLogger('fintech.mobile')
    handler = RotatingFileHandler(BACKEND / 'mobile-gateway.log', maxBytes=1024*1024,
                                 backupCount=1, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)sZ %(levelname)s %(message)s'))
    handler.formatter.converter = time.gmtime
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        if not args.check_local:
            required = ('MOBILE_PUBLIC_URL', 'MOBILE_ACCESS_PASSWORD')
            missing = [key for key in required if not str(config.get(key) or '').strip()]
            if missing:
                raise RuntimeError('Configure private .env.mobile: ' + ', '.join(missing))
            from app.mobile_gateway import GatewayConfig, create_gateway
            gateway_config = GatewayConfig(config['MOBILE_PUBLIC_URL'].rstrip('/'), '', '',
                                           ROOT / 'web/dist', secrets.token_urlsafe(32),
                                           access_password=config['MOBILE_ACCESS_PASSWORD'], remember_sessions=True)
            ngrok = config.get('MOBILE_NGROK') or shutil.which('ngrok')
            if not ngrok:
                bundled_cli = Path(sys.executable).parent / ('ngrok.exe' if os.name == 'nt' else 'ngrok')
                ngrok = str(bundled_cli) if bundled_cli.is_file() else None
            if not ngrok or not Path(ngrok).is_file():
                raise RuntimeError('Install ngrok: winget install --id Ngrok.Ngrok --exact; authenticate locally following README.')
        backend_preflight()
        print('PostgreSQL và schema hiện có: sẵn sàng (chỉ kiểm tra, không migration).', flush=True)
        npm = shutil.which('npm.cmd' if os.name == 'nt' else 'npm')
        if not npm or not (ROOT / 'web/node_modules/vite').is_dir():
            raise RuntimeError('Thiếu Node/npm hoặc web/node_modules; cài đúng web/package-lock.json trước.')
        env = {**os.environ, 'VITE_API_URL': '/api/v1'}
        build = subprocess.run([npm, 'run', 'build'], cwd=ROOT / 'web', env=env)
        if build.returncode:
            raise RuntimeError('Build Frontend thất bại; chạy npm --prefix web run build để xem chi tiết.')
        print('Frontend production: đã build, API cùng origin.', flush=True)
        with httpx.Client(timeout=10, trust_env=False) as client:
            try:
                health = client.get('http://127.0.0.1:8000/health')
            except httpx.ConnectError:
                process = subprocess.Popen([sys.executable, 'tools/serve_tax_main.py'], cwd=BACKEND,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                owned.append(process)
                for _ in range(30):
                    if process.poll() is not None:
                        raise RuntimeError('Backend chưa khởi động được; không thay đổi database/cấu hình.')
                    try:
                        health = client.get('http://127.0.0.1:8000/health')
                        break
                    except httpx.ConnectError:
                        time.sleep(1)
                else:
                    raise RuntimeError('Backend không sẵn sàng sau 30 giây.')
            if health.status_code != 200 or health.json().get('project') != 'FINTECH OCR':
                raise RuntimeError('Cổng 8000 không phải Backend FINTECH OCR sẵn sàng; không dừng dịch vụ khác.')
            if args.check_local:
                print('PASS local: PostgreSQL, build và Backend. Không khởi động tunnel, không gửi dữ liệu ra ngoài.')
                return
            import socket
            with socket.socket() as probe:
                if probe.connect_ex(('127.0.0.1', 8787)) == 0:
                    raise RuntimeError('Cổng gateway 8787 đang được dùng; hãy dừng phiên mobile:qr trước, không chạy trùng.')
            import threading
            import uvicorn
            gateway = uvicorn.Server(uvicorn.Config(create_gateway(gateway_config), host='127.0.0.1',
                                                    port=8787, access_log=False, log_level='warning'))
            threading.Thread(target=gateway.run, daemon=True).start()
            for _ in range(50):
                if gateway.started:
                    break
                time.sleep(.1)
            else:
                raise RuntimeError('Gateway không khởi động được.')
            ready = client.get('http://127.0.0.1:8787/__mobile/status',
                               headers={'X-Mobile-Launcher-Token': gateway_config.launcher_token})
            if ready.status_code != 200:
                raise RuntimeError('Không xác nhận được gateway nội bộ.')
            process = subprocess.Popen([ngrok, 'http', 'http://127.0.0.1:8787',
                                        '--url', gateway_config.public_url, '--inspect=false',
                                        '--log=stdout', '--log-format=json', '--log-level=warn'],
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                       encoding='utf-8', errors='replace')
            owned.append(process)
            from runtime_launch import save_record, processes
            ngrok_process=next(p for p in processes() if p['ProcessId']==process.pid)
            save_record('mobile',ngrok_pid=process.pid,ngrok_created=ngrok_process['CreationDate'],public_url=gateway_config.public_url)
            def drain_agent():
                for line in process.stdout:
                    record_agent_event(line, logger)
            threading.Thread(target=drain_agent, daemon=True).start()
            print('Checking HTTPS access protection before QR...', flush=True)
            for _ in range(15):
                if process.poll() is not None:
                    raise RuntimeError('ngrok stopped. Check local account authentication and assigned Free domain; no QR issued.')
                try:
                    public = client.get(gateway_config.public_url, follow_redirects=False,
                                        headers={'ngrok-skip-browser-warning': 'gateway-readiness'})
                    denied = client.get(gateway_config.public_url + '/api/v1/auth/me',
                                        headers={'ngrok-skip-browser-warning': 'gateway-readiness'})
                    if public.status_code == 303 and public.headers.get('location') == '/__mobile/login' and denied.status_code == 401:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(2)
            else:
                raise RuntimeError('HTTPS access protection not verified. Tunnel stopped; no QR issued.')
            print('\n' + gateway_config.public_url + '\n' + terminal_qr(gateway_config.public_url), flush=True)
            logger.info('stage=public_readiness status=verified')
            print('Quét bằng camera, nhập mật khẩu Mobile rồi đăng nhập FINTECH OCR. Ctrl+C để dừng phiên Mobile.', flush=True)
            while process.poll() is None:
                time.sleep(1)
            raise RuntimeError('Tunnel mất kết nối; chạy lại mobile:qr sau khi kiểm tra mạng.')
    finally:
        if gateway:
            gateway.should_exit = True
        for process in reversed(owned):
            stop_owned(process)
        logger.removeHandler(handler)
        handler.close()


def run():
    from runtime_launch import lock, listening, port_process, owned, read_record, fingerprint, stop_mobile
    from dotenv import dotenv_values
    import httpx
    if listening(8787) and '--restart' not in sys.argv and '--check-local' not in sys.argv:
        entries=port_process(8787)
        if not entries or any(not owned(p,'mobile') for p in entries):
            raise RuntimeError('Port 8787 belongs to another/unverified application; it was not stopped.')
        record=read_record('mobile')
        if record.get('pid')==entries[0]['ProcessId'] and record.get('created')==entries[0]['CreationDate'] and record.get('fingerprint')==fingerprint('mobile'):
            config={**dotenv_values(ROOT/'.env.mobile',interpolate=False),**os.environ}
            url=str(config.get('MOBILE_PUBLIC_URL') or '').rstrip('/')
            if record.get('public_url')!=url:
                raise RuntimeError('Mobile hostname changed; rerun mobile:qr -- --restart to rebuild the verified session.')
            with httpx.Client(timeout=10,trust_env=False) as client:
                headers={'ngrok-skip-browser-warning':'gateway-readiness'}
                response=client.get(url,headers=headers,follow_redirects=False)
                denied=client.get(url+'/api/v1/auth/me',headers=headers)
                health=client.get('http://127.0.0.1:8000/health')
                if response.status_code==303 and response.headers.get('location')=='/__mobile/login' and denied.status_code==401 and health.status_code==200 and health.json().get('project')=='FINTECH OCR':
                    print('Mobile already ready; reused.\n'+url+'\n'+terminal_qr(url),flush=True)
                    return
    if listening(8787):stop_mobile()
    with lock('mobile-start'):
        run_session()

if __name__ == '__main__':
    try:
        run()
    except KeyboardInterrupt:
        print('\nĐã dừng các dịch vụ Mobile do phiên này khởi tạo; giữ dịch vụ có sẵn.')
    except Exception as error:
        # Only our curated RuntimeErrors are printed; SDK/DB errors may contain credentials.
        print('BLOCKED: ' + (str(error) if isinstance(error, RuntimeError) else 'Không khởi động được; kiểm tra kết nối/cấu hình cục bộ theo README.'), file=sys.stderr)
        sys.exit(1)
