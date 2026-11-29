"""Loopback-only gateway: built SPA and streaming API behind access authentication.

No database access, credentials, schema changes or development source serving.
"""
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
import re
import secrets
import time
import logging
import hashlib
import hmac
from urllib.parse import parse_qs

import httpx
import jwt
import anyio
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.background import BackgroundTask


HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
       'te', 'trailer', 'transfer-encoding', 'upgrade'}
BLOCKED = ('/docs', '/redoc', '/openapi.json', '/metrics', '/backend', '/research',
           '/uploads', '/src', '/@vite', '/@fs', '/node_modules', '/Mobile')
logger = logging.getLogger('fintech.mobile')
# Windows registry MIME associations may label .js as text/plain. Module
# scripts require a JavaScript MIME, especially with nosniff enabled.
STATIC_MEDIA_TYPES = {
    '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css',
    '.html': 'text/html', '.json': 'application/json', '.wasm': 'application/wasm',
    '.svg': 'image/svg+xml',
}


@dataclass(frozen=True)
class GatewayConfig:
    public_url: str
    team_domain: str
    audience: str
    dist: Path
    launcher_token: str
    backend_url: str = 'http://127.0.0.1:8000'
    max_body_bytes: int = 32 * 1024 * 1024
    access_password: str = ""
    remember_sessions: bool = False

    def __post_init__(self):
        p = urlsplit(self.public_url)
        if (p.scheme != 'https' or not p.hostname or p.port not in (None, 443)
                or p.username or p.password or p.path not in ('', '/') or p.query or p.fragment
                or p.hostname in ('localhost', '127.0.0.1')
                or not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}', p.hostname)):
            raise ValueError('MOBILE_PUBLIC_URL phải là hostname HTTPS hợp lệ, không có token hoặc đường dẫn.')
        if self.access_password:
            if not 24 <= len(self.access_password) <= 256 or not re.fullmatch(r'[a-z0-9-]+\.ngrok-free\.(app|dev)', p.hostname):
                raise ValueError('ngrok requires its assigned Free domain and a gateway password of at least 24 characters.')
        elif not re.fullmatch(r'[a-z0-9-]+\.cloudflareaccess\.com', self.team_domain):
            raise ValueError('Cần tên miền nhóm Cloudflare Access hợp lệ.')
        if (not self.access_password and not self.audience.strip()) or len(self.launcher_token) < 32:
            raise ValueError('Thiếu Access Audience hoặc khóa điều khiển nội bộ.')
        if self.backend_url != 'http://127.0.0.1:8000':
            raise ValueError('Gateway chỉ được kết nối Backend cục bộ cổng 8000.')


class AccessVerifier:
    def __init__(self, config):
        self.issuer = 'https://' + config.team_domain
        self.audience = config.audience
        self.keys = jwt.PyJWKClient(self.issuer + '/cdn-cgi/access/certs', timeout=10)

    def __call__(self, token):
        key = self.keys.get_signing_key_from_jwt(token)
        return jwt.decode(token, key.key, algorithms=['RS256'], audience=self.audience,
                          issuer=self.issuer, options={'require': ['exp', 'iat', 'iss', 'aud', 'sub']})


class BodyTooLarge(Exception):
    pass


class GatewayDiagnostics:
    """Record HTTP completion without request URLs, identities or payloads."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        path = scope.get('path', '')
        route = ('entry' if path == '/' else 'access' if path == '/__mobile/login'
                 else 'api' if path.startswith('/api/') else 'asset')
        status, completed = 0, False

        async def tracked_send(message):
            nonlocal status, completed
            await send(message)
            if message['type'] == 'http.response.start':
                status = message['status']
            elif message['type'] == 'http.response.body' and not message.get('more_body', False):
                completed = True
        try:
            await self.app(scope, receive, tracked_send)
        except Exception as error:
            logger.error('stage=http_exchange route=%s status=%s completed=%s error_type=%s',
                         route, status, completed, type(error).__name__)
            raise
        else:
            logger.info('stage=http_exchange route=%s status=%s completed=%s', route, status, completed)


def create_gateway(config: GatewayConfig, *, verifier=None, transport=None):
    verify = verifier or (None if config.access_password else AccessVerifier(config))
    session_key = secrets.token_urlsafe(48)
    if config.remember_sessions and config.access_password:
        # Existing private high-entropy gateway password is the root secret.
        # Domain separation prevents token reuse across apps/hostnames; rotating
        # that password revokes every remembered session without a new key file.
        session_key = hmac.new(config.access_password.encode(),
                               ('fintech-mobile-session-v1:' + config.public_url).encode(),
                               hashlib.sha256).hexdigest()
    login_attempts = []
    cookie_name = "__Host-fintech-mobile"
    login_html = '''<!doctype html><html lang="vi"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>FINTECH Mobile Access</title><body style="font-family:system-ui;max-width:420px;margin:10vh auto;padding:24px"><h1>FINTECH Mobile</h1><p>Nhập mật khẩu truy cập do quản trị viên cung cấp. Sau đó đăng nhập tài khoản FINTECH hiện có.</p><form method="post" action="/__mobile/login"><label>Mật khẩu truy cập<input style="display:block;padding:12px;margin:16px 0;width:90%" type="password" name="password" maxlength="256" required autocomplete="current-password"></label><button style="padding:12px" type="submit">Tiếp tục</button></form></body></html>'''
    if config.remember_sessions:
        login_html = login_html.replace('<button ', '<label style="display:block;margin:16px 0"><input type="checkbox" name="remember" value="yes"> Ghi nhớ thiết bị này trong 7 ngày</label><small>Chỉ chọn trên thiết bị riêng. Không chọn khi dùng máy chung.</small><br><button ')

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(base_url=config.backend_url, trust_env=False,
                                     follow_redirects=False, transport=transport,
                                     timeout=httpx.Timeout(connect=5, read=None, write=120, pool=10)) as client:
            app.state.client = client
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def protect(request: Request, call_next):
        # Private readiness never serves the SPA or forwards any API request.
        if request.url.path == '/__mobile/status':
            supplied = request.headers.get('x-mobile-launcher-token', '')
            if (request.client and request.client.host in ('127.0.0.1', '::1', 'testclient')
                    and secrets.compare_digest(supplied, config.launcher_token)):
                return JSONResponse({'service': 'fintech-mobile-gateway', 'public_url': config.public_url})
            return JSONResponse({'detail': 'Không có quyền truy cập.'}, status_code=403)
        if request.url.hostname != urlsplit(config.public_url).hostname:
            return JSONResponse({'detail': 'Hostname không hợp lệ.'}, status_code=403)
        if config.access_password:
            if request.url.path == '/__mobile/login':
                if request.method == 'GET':
                    return HTMLResponse(login_html, headers={'Cache-Control': 'no-store', 'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"})
                if request.method != 'POST' or request.headers.get('origin', '').rstrip('/') != config.public_url.rstrip('/'):
                    return JSONResponse({'detail': 'Invalid origin.'}, status_code=403)
                now = time.monotonic()
                login_attempts[:] = [t for t in login_attempts if now - t < 60]
                if len(login_attempts) >= 5:
                    return JSONResponse({'detail': 'Please retry after one minute.'}, status_code=429, headers={'Retry-After': '60'})
                login_attempts.append(now)
                body = bytearray()
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > 2048:
                        return JSONResponse({'detail': 'Request too large.'}, status_code=413)
                fields = parse_qs(body.decode('utf-8', errors='replace'))
                supplied = fields.get('password', [''])[0]
                if not secrets.compare_digest(supplied.encode(), config.access_password.encode()):
                    return JSONResponse({'detail': 'Access denied.'}, status_code=403)
                lifetime = 7 * 86400 if config.remember_sessions and fields.get('remember') == ['yes'] else 3600
                token = jwt.encode({'aud': config.public_url, 'exp': int(time.time()) + lifetime}, session_key, algorithm='HS256')
                response = RedirectResponse('/', status_code=303)
                response.set_cookie(cookie_name, token, max_age=lifetime, secure=True, httponly=True, samesite='strict', path='/')
                response.headers['Cache-Control'] = 'no-store'
                return response
            try:
                jwt.decode(request.cookies.get(cookie_name, ''), session_key, algorithms=['HS256'], audience=config.public_url, options={'require': ['exp', 'aud']})
            except jwt.InvalidTokenError:
                if request.url.path.startswith('/api/'):
                    return JSONResponse({'detail': 'Mobile access expired. Open /__mobile/login.'}, status_code=401)
                return RedirectResponse('/__mobile/login', status_code=303)
        else:
            token = request.headers.get('cf-access-jwt-assertion', '')
            if not token or len(token) > 16384:
                return JSONResponse({'detail': 'Access authentication required.'}, status_code=403)
            try:
                await run_in_threadpool(verify, token)
            except Exception:
                return JSONResponse({'detail': 'Access session invalid.'}, status_code=403)
        origin = request.headers.get('origin')
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and origin and origin.rstrip('/') != config.public_url.rstrip('/'):
            return JSONResponse({'detail': 'Nguồn yêu cầu không hợp lệ.'}, status_code=403)
        try:
            response = await call_next(request)
        except Exception as error:
            # No URL, query, identity, headers, body or exception message in logs.
            logger.error('stage=gateway_response error_type=%s', type(error).__name__)
            return JSONResponse({'detail': 'Mobile Gateway temporarily unavailable.'}, status_code=502)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'same-origin'
        response.headers['Permissions-Policy'] = 'camera=(self), microphone=(), geolocation=()'
        response.headers['Content-Security-Policy'] = "frame-ancestors 'self'; object-src 'none'; base-uri 'self'"
        response.headers['Cache-Control'] = ('no-store, no-transform' if 'text/event-stream' in response.headers.get('content-type', '') else 'no-store')
        return response

    @app.api_route('/{path:path}', methods=['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'])
    async def gateway(request: Request, path: str):
        clean = '/' + path
        if (any(part.startswith('.') for part in path.split('/')) or '\\' in path or path.endswith('.map')
                or any(clean == p or clean.startswith(p + '/') for p in BLOCKED)):
            return JSONResponse({'detail': 'Không tìm thấy.'}, status_code=404)
        if clean.startswith('/api/v1/'):
            try:
                length = int(request.headers.get('content-length', '0'))
                if length < 0:
                    raise ValueError()
            except ValueError:
                return JSONResponse({'detail': 'Dung lượng yêu cầu không hợp lệ.'}, status_code=400)
            if length > config.max_body_bytes:
                return JSONResponse({'detail': 'Tệp hoặc nội dung yêu cầu quá lớn.'}, status_code=413)

            async def body():
                consumed = 0
                async for chunk in request.stream():
                    consumed += len(chunk)
                    if consumed > config.max_body_bytes:
                        raise BodyTooLarge()
                    yield chunk

            connection_headers = {p.strip().lower() for p in request.headers.get('connection', '').split(',')}
            headers = {k: v for k, v in request.headers.items()
                       if k.lower() not in HOP | connection_headers | {'host', 'cookie', 'cf-access-jwt-assertion'}
                       and not k.lower().startswith(('cf-', 'x-forwarded-'))}
            # Preserve public Host: never disguise remote traffic as Local Preview.
            headers['host'] = urlsplit(config.public_url).netloc
            url = clean + (('?' + request.url.query) if request.url.query else '')
            upstream = None
            try:
                outgoing = app.state.client.build_request(request.method, url, headers=headers, content=body())
                upstream = await app.state.client.send(outgoing, stream=True)
            except BodyTooLarge:
                return JSONResponse({'detail': 'Tệp hoặc nội dung yêu cầu quá lớn.'}, status_code=413)
            except httpx.HTTPError as error:
                logger.warning('stage=backend_connect error_type=%s', type(error).__name__)
                return JSONResponse({'detail': 'Backend tạm thời không khả dụng.'}, status_code=502)
            upstream_connection_headers = {p.strip().lower() for p in upstream.headers.get('connection', '').split(',')}
            out_headers = {k: v for k, v in upstream.headers.items()
                           if k.lower() not in HOP | upstream_connection_headers and not k.lower().startswith('access-control-')}
            if out_headers.get('location'):
                location = urlsplit(out_headers['location'])
                if location.hostname in (urlsplit(config.backend_url).hostname, urlsplit(config.public_url).hostname):
                    out_headers['location'] = urlunsplit(('https', urlsplit(config.public_url).netloc,
                                                         location.path, location.query, location.fragment))
            if 'text/event-stream' in upstream.headers.get('content-type', ''):
                out_headers.update({'X-Accel-Buffering': 'no', 'Cache-Control': 'no-cache, no-transform'})

            async def response_body():
                try:
                    async for chunk in upstream.aiter_raw():
                        yield chunk
                except Exception as error:
                    logger.error('stage=backend_stream status=%s error_type=%s', upstream.status_code, type(error).__name__)
                    raise
                finally:
                    with anyio.CancelScope(shield=True):
                        await upstream.aclose()
            return StreamingResponse(response_body(), status_code=upstream.status_code, headers=out_headers,
                                     background=BackgroundTask(upstream.aclose))
        if request.method not in ('GET', 'HEAD') or clean.startswith('/api'):
            return JSONResponse({'detail': 'Không tìm thấy.'}, status_code=404)
        dist = config.dist.resolve()
        file = (dist / path).resolve()
        if not file.is_relative_to(dist):
            return JSONResponse({'detail': 'Không tìm thấy.'}, status_code=404)
        if file.is_file():
            return FileResponse(file, media_type=STATIC_MEDIA_TYPES.get(file.suffix.lower()))
        if '.' in Path(path).name or clean.startswith('/assets/'):
            return JSONResponse({'detail': 'Không tìm thấy.'}, status_code=404)
        index = dist / 'index.html'
        if not index.is_file():
            return JSONResponse({'detail': 'Chưa build Frontend.'}, status_code=503)
        return FileResponse(index, media_type='text/html')

    app.add_middleware(GatewayDiagnostics)
    return app
