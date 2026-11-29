"""Isolated gateway contracts: real JWT signatures, no Cloudflare/API/database writes."""
import asyncio
from dataclasses import replace
import threading
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.mobile_gateway import AccessVerifier, GatewayConfig, create_gateway


def test_remember_device_is_opt_in_survives_restart_and_revokes_on_password_change(tmp_path):
    (tmp_path / 'index.html').write_text('FINTECH', encoding='utf-8')
    config = GatewayConfig('https://fixture.ngrok-free.dev', '', '', tmp_path,
                           'isolated-control-key-' * 3, access_password='isolated-long-private-password-12345',
                           remember_sessions=True)
    with TestClient(create_gateway(config), base_url=config.public_url) as client:
        page = client.get('/__mobile/login').text
        assert 'name="remember"' in page and 'checked' not in page
        normal = client.post('/__mobile/login', data={'password': config.access_password},
                             headers={'origin': config.public_url}, follow_redirects=False)
        assert 'Max-Age=3600' in normal.headers['set-cookie']
        remembered = client.post('/__mobile/login', data={'password': config.access_password, 'remember': 'yes'},
                                 headers={'origin': config.public_url}, follow_redirects=False)
        assert 'Max-Age=604800' in remembered.headers['set-cookie']
        cookie = client.cookies.get('__Host-fintech-mobile')
        claims = jwt.decode(cookie, options={'verify_signature': False})
        assert 604790 <= claims['exp'] - int(time.time()) <= 604800
    with TestClient(create_gateway(config), base_url=config.public_url) as restarted:
        restarted.cookies.set('__Host-fintech-mobile', cookie, domain='fixture.ngrok-free.dev', path='/')
        assert restarted.get('/').text == 'FINTECH'
        assert restarted.post('/api/v1/auth/login', headers={'origin': 'https://evil.invalid'}).status_code == 403
    with TestClient(create_gateway(replace(config, access_password='different-isolated-password-123456')),
                    base_url=config.public_url) as rotated:
        rotated.cookies.set('__Host-fintech-mobile', cookie, domain='fixture.ngrok-free.dev', path='/')
        assert rotated.get('/', follow_redirects=False).status_code == 303


def test_agent_diagnostics_never_store_sensitive_message(caplog):
    import json
    import logging
    from tools.mobile_access import record_agent_event
    logger = logging.getLogger('isolated-mobile-diagnostics')
    with caplog.at_level(logging.WARNING):
        record_agent_event(json.dumps({'lvl': 'warn', 'msg': 'invalid HTTP response',
                                      'err': 'ERR_NGROK_3004 secret-test-marker',
                                      'url': 'https://private.invalid/?token=private-marker'}), logger)
        record_agent_event('not-json-private-marker', logger)
    assert 'ERR_NGROK_3004' in caplog.text and 'invalid_http' in caplog.text
    assert 'secret-test-marker' not in caplog.text and 'private-marker' not in caplog.text


def test_ngrok_cookie_gate_keeps_fintech_bearer_and_limits_login(tmp_path):
    (tmp_path / 'index.html').write_text('FINTECH SPA', encoding='utf-8')
    config = GatewayConfig('https://fixture.ngrok-free.app', '', '', tmp_path,
                           'isolated-launcher-token-' * 3,
                           access_password='isolated-test-password-only-12345')
    observed = []

    def backend(request):
        observed.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(b'data: {"done":true}\n\n'),
                              headers={'content-type': 'text/event-stream'})

    app = create_gateway(config, transport=httpx.MockTransport(backend))
    with TestClient(app, base_url=config.public_url) as client:
        assert client.get('/', follow_redirects=False).headers['location'] == '/__mobile/login'
        assert client.get('/api/v1/auth/me').status_code == 401
        assert client.get('/api/v1/auth/me', headers={'cf-access-jwt-assertion': 'untrusted'}).status_code == 401
        assert client.get('/__mobile/login').status_code == 200
        assert client.post('/__mobile/login', data={'password': config.access_password}).status_code == 403
        headers = {'origin': config.public_url}
        assert client.post('/__mobile/login', data={'password': 'wrong'}, headers=headers).status_code == 403
        result = client.post('/__mobile/login', data={'password': config.access_password}, headers=headers,
                             follow_redirects=False)
        assert result.status_code == 303
        cookie = result.headers['set-cookie'].lower()
        assert 'secure' in cookie and 'httponly' in cookie and 'samesite=strict' in cookie
        assert client.get('/').text == 'FINTECH SPA'
        result = client.post('/api/v1/chatbot/stream', headers={**headers, 'authorization': 'Bearer test-app-token'})
        assert result.status_code == 200 and result.text.startswith('data:')
        assert observed[-1].headers['authorization'] == 'Bearer test-app-token'
        assert 'cookie' not in observed[-1].headers
        assert observed[-1].headers['host'] == 'fixture.ngrok-free.app'
        assert client.post('/api/v1/chatbot/stream', headers={'origin': 'https://evil.example'}).status_code == 403
        for _ in range(3):
            assert client.post('/__mobile/login', data={'password': 'wrong'}, headers=headers).status_code == 403
        assert client.post('/__mobile/login', data={'password': 'wrong'}, headers=headers).status_code == 429
        saved_cookie = client.cookies.get('__Host-fintech-mobile')
        client.cookies.clear()
        client.cookies.set('__Host-fintech-mobile', saved_cookie + 'tampered', domain='fixture.ngrok-free.app', path='/')
        assert client.get('/api/v1/auth/me').status_code == 401
    with TestClient(create_gateway(config), base_url=config.public_url) as restarted:
        restarted.cookies.set('__Host-fintech-mobile', saved_cookie, domain='fixture.ngrok-free.app', path='/')
        assert restarted.get('/api/v1/auth/me').status_code == 401
    with pytest.raises(ValueError):
        replace(config, access_password='short')
    with pytest.raises(ValueError):
        replace(config, public_url='https://custom.example.com')


@pytest.fixture
def secured(tmp_path):
    (tmp_path / 'index.html').write_text('<html>FINTECH SPA</html>', encoding='utf-8')
    (tmp_path / 'assets').mkdir()
    (tmp_path / 'assets/app.js').write_text('/* production */', encoding='utf-8')
    (tmp_path / 'assets/app.js.map').write_text('not-public-development-source', encoding='utf-8')
    config = GatewayConfig('https://ocr.example.com', 'team.cloudflareaccess.com',
                           'isolated-audience', tmp_path, 'private-local-fixture-token-' * 3)
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = AccessVerifier(config)

    class Key:
        key = private.public_key()

    class Keys:
        def get_signing_key_from_jwt(self, _):
            return Key()

    verifier.keys = Keys()

    def token(**overrides):
        payload = {'iss': 'https://team.cloudflareaccess.com', 'aud': 'isolated-audience',
                   'sub': 'isolated-public-test-identity', 'iat': int(time.time()), 'exp': int(time.time()) + 60}
        return jwt.encode({**payload, **overrides}, private, algorithm='RS256')
    return config, verifier, token


def test_missing_wrong_expired_access_never_serves_spa(secured):
    config, verifier, token = secured
    with TestClient(create_gateway(config, verifier=verifier), base_url=config.public_url) as client:
        assert client.get('/').status_code == 403
        for value in ('not-a-jwt', token(aud='different-application'), token(exp=int(time.time())-1)):
            assert client.get('/', headers={'cf-access-jwt-assertion': value}).status_code == 403
        assert client.get('/', headers={'cf-access-jwt-assertion': token()}).status_code == 200
        assert client.get('https://wrong.example.com/', headers={'cf-access-jwt-assertion': token()}).status_code == 403
        assert client.get('/__mobile/status').status_code == 403
        assert client.get('/__mobile/status', headers={'x-mobile-launcher-token': config.launcher_token}).status_code == 200


def test_only_built_assets_spa_and_api_are_routable(secured):
    config, verifier, token = secured
    headers = {'cf-access-jwt-assertion': token()}
    with TestClient(create_gateway(config, verifier=verifier), base_url=config.public_url) as client:
        for path in ('/docs', '/openapi.json', '/backend/.env', '/research/ocr_development',
                     '/.git/config', '/src/App.jsx', '/@vite/client', '/assets/app.js.map', '/missing.js', '/api/internal'):
            assert client.get(path, headers=headers).status_code == 404, path
        assert client.get('/finance', headers=headers).text == '<html>FINTECH SPA</html>'
        assert client.get('/assets/app.js', headers=headers).status_code == 200
        assert client.post('/finance', headers=headers).status_code == 404


def test_javascript_mime_does_not_depend_on_windows_registry(secured, monkeypatch):
    import mimetypes
    config, verifier, token = secured
    # Reproduce the Windows association responsible for a blank production SPA.
    monkeypatch.setattr(mimetypes, 'guess_type', lambda *args, **kwargs: ('text/plain', None))
    if hasattr(mimetypes, 'guess_file_type'):
        monkeypatch.setattr(mimetypes, 'guess_file_type', lambda *args, **kwargs: ('text/plain', None))
    headers = {'cf-access-jwt-assertion': token()}
    with TestClient(create_gateway(config, verifier=verifier), base_url=config.public_url) as client:
        response = client.get('/assets/app.js', headers=headers)
        assert response.status_code == 200
        assert response.headers['content-type'].startswith('text/javascript')
        assert response.headers['x-content-type-options'] == 'nosniff'
        assert "frame-ancestors 'self'" in response.headers['content-security-policy']
        assert client.get('/', headers=headers).headers['content-type'].startswith('text/html')


def test_upload_auth_query_download_and_remote_preview_boundary(secured):
    config, verifier, token = secured
    captured = []

    async def backend(request):
        captured.append((request, await request.aread()))
        return httpx.Response(200, headers={'content-type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                                            'content-disposition': 'attachment; filename="report.xlsx"'},
                              stream=httpx.ByteStream(b'isolated-workbook-bytes'))

    with TestClient(create_gateway(config, verifier=verifier, transport=httpx.MockTransport(backend)), base_url=config.public_url) as client:
        response = client.post('/api/v1/invoices/upload?source=mobile', content=b'isolated-file-bytes',
                               headers={'cf-access-jwt-assertion': token(), 'Authorization': 'Bearer app-session-fixture',
                                        'x-forwarded-host': 'localhost', 'cookie': 'not-forwarded', 'Origin': config.public_url})
        assert response.content == b'isolated-workbook-bytes'
        assert 'report.xlsx' in response.headers['content-disposition']
        req, body = captured[0]
        assert body == b'isolated-file-bytes' and req.url.query == b'source=mobile'
        assert req.headers['authorization'] == 'Bearer app-session-fixture'
        assert req.headers['host'] == 'ocr.example.com'
        assert not any(h in req.headers for h in ('cookie', 'cf-access-jwt-assertion', 'x-forwarded-host'))
        assert client.post('/api/v1/invoices/upload', headers={'cf-access-jwt-assertion': token(), 'Origin': 'https://foreign.example.com'}).status_code == 403


def test_body_limit_and_backend_failure_keep_truthful_status(secured):
    config, verifier, token = secured
    config = replace(config, max_body_bytes=8)

    def unavailable(request):
        raise httpx.ConnectError('Isolated offline backend', request=request)

    with TestClient(create_gateway(config, verifier=verifier, transport=httpx.MockTransport(unavailable)), base_url=config.public_url) as client:
        h = {'cf-access-jwt-assertion': token()}
        assert client.post('/api/v1/invoices/upload', content=b'012345678', headers=h).status_code == 413
        assert client.get('/api/v1/invoices', headers=h).status_code == 502


def test_streamed_upload_limit_and_https_redirect_are_enforced(secured):
    config, verifier, token = secured
    config = replace(config, max_body_bytes=8)

    async def backend(request):
        await request.aread()
        return httpx.Response(307, headers={'location': 'http://ocr.example.com/api/v1/invoices',
                                            'connection': 'x-internal', 'x-internal': 'not-public'},
                              stream=httpx.ByteStream(b''))

    with TestClient(create_gateway(config, verifier=verifier, transport=httpx.MockTransport(backend)), base_url=config.public_url) as client:
        headers = {'cf-access-jwt-assertion': token()}
        assert client.post('/api/v1/invoices/upload', content=b'012345678', headers={**headers, 'content-length': '0'}).status_code == 413
        redirect = client.get('/api/v1/invoices/', headers=headers, follow_redirects=False)
        assert redirect.headers['location'] == 'https://ocr.example.com/api/v1/invoices'
        assert 'x-internal' not in redirect.headers


def test_sse_first_frame_is_not_buffered_until_completion(secured):
    import socket
    import uvicorn
    config, verifier, token = secured
    release = threading.Event()

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'event: token\ndata: first\n\n'
            await asyncio.to_thread(release.wait, 5)
            yield b'event: done\ndata: {}\n\n'

    def backend(request):
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Events())

    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_gateway(config, verifier=verifier, transport=httpx.MockTransport(backend)),
                                          access_log=False, log_level='error'))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(.02)
        with httpx.stream('POST', f'http://127.0.0.1:{port}/api/v1/chatbot/stream',
                          headers={'Host': 'ocr.example.com', 'cf-access-jwt-assertion': token()}, timeout=3) as response:
            assert response.status_code == 200
            assert response.headers['x-accel-buffering'] == 'no'
            assert 'no-transform' in response.headers['cache-control']
            chunks = response.iter_bytes()
            assert b'first' in next(chunks)
            assert not release.is_set()
            release.set()
            assert b'done' in b''.join(chunks)
    finally:
        release.set()
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()


def test_launcher_validates_config_and_qr_contains_only_url(tmp_path):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
    from mobile_access import terminal_qr, tunnel_config
    credential = tmp_path / 'private-tunnel.json'
    credential.write_text('{}', encoding='utf-8')
    tunnel_id = '00000000-0000-0000-0000-000000000001'
    path = tmp_path / 'config.yml'
    path.write_text(f'tunnel: {tunnel_id}\ncredentials-file: {credential.as_posix()}\ningress:\n  - hostname: ocr.example.com\n    service: http://127.0.0.1:8787\n  - service: http_status:404\n', encoding='utf-8')
    tunnel_config(path, tunnel_id, 'https://ocr.example.com')
    path.write_text(path.read_text().replace(':8787', ':5173'), encoding='utf-8')
    with pytest.raises(RuntimeError):
        tunnel_config(path, tunnel_id, 'https://ocr.example.com')
    assert len(terminal_qr('https://ocr.example.com').splitlines()) >= 29
    assert 'token' not in terminal_qr('https://ocr.example.com')
    import re
    import cv2
    import numpy as np
    rows = [re.sub(r'\x1b\[[0-9;]*m', '', line) for line in terminal_qr('https://ocr.example.com').splitlines()]
    raster = np.array([[0 if line[x] == '█' else 255 for x in range(0, len(line), 2)] for line in rows], dtype=np.uint8)
    raster = cv2.resize(raster, None, fx=10, fy=10, interpolation=cv2.INTER_NEAREST)
    decoded, _, _ = cv2.QRCodeDetector().detectAndDecode(raster)
    assert decoded == 'https://ocr.example.com'


def test_launcher_stops_only_its_owned_child_process():
    import subprocess
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
    from mobile_access import stop_owned
    owned = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    unrelated = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        stop_owned(owned)
        owned.wait(timeout=8)
        assert unrelated.poll() is None
    finally:
        stop_owned(owned)
        stop_owned(unrelated)
        unrelated.wait(timeout=8)
