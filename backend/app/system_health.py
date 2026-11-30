"""Bounded local probes and passive, payload-free service observations."""
import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timezone
from functools import wraps
import inspect
from threading import Lock
import time
import httpx
from sqlalchemy import text

_lock = Lock()
_events = {}
_cache = None
_cached_at = 0
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='system-health')
_pending = None
TTL = 60
STALE = 900


def record(service, state, reason):
    with _lock:
        _events[service] = {'state': state, 'reason': reason, 'observed_at': datetime.now(timezone.utc).isoformat(), '_time': time.monotonic()}


def observe(service):
    def decorate(function):
        if inspect.isasyncgenfunction(function):
            @wraps(function)
            async def stream(*args, **kwargs):
                try:
                    async for value in function(*args, **kwargs):
                        yield value
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    record(service, 'unknown' if getattr(error, 'code', '') == 'not_configured' else 'error', 'not_confirmed' if getattr(error, 'code', '') == 'not_configured' else 'recent_operation_failed')
                    raise
                else:
                    record(service, 'healthy', 'recent_operation_succeeded')
            return stream
        @wraps(function)
        def call(*args, **kwargs):
            try:
                result = function(*args, **kwargs)
            except Exception as error:
                record(service, 'unknown' if getattr(error, 'code', '') == 'not_configured' else 'error', 'not_confirmed' if getattr(error, 'code', '') == 'not_configured' else 'recent_operation_failed')
                raise
            if isinstance(result, dict) and result.get('cached'):
                return result
            if isinstance(result, dict) and result.get('status') in ('unavailable', 'invalid_provider_response'):
                record(service, 'error', 'recent_operation_failed')
            elif service.startswith('tax') and result is None:
                record(service, 'unknown', 'not_confirmed')
            elif service.startswith('tax') and isinstance(result, dict) and result.get('status') == 'invalid_or_missing_tax_code':
                pass
            else:
                record(service, 'healthy', 'recent_operation_succeeded')
            return result
        return call
    return decorate


def passive(service):
    with _lock:
        entry = dict(_events.get(service, {}))
    if not entry:
        return {'state': 'unknown', 'reason': 'no_recent_observation', 'observed_at': None}
    if time.monotonic() - entry.pop('_time') > STALE:
        entry.update(state='unknown', reason='observation_expired')
    return entry


def probe(engine):
    services = {'backend': {'state': 'healthy', 'reason': 'request_served'}}
    started = time.monotonic()
    try:
        with engine.connect() as connection:
            if connection.dialect.name == 'postgresql':
                connection.execute(text("SET LOCAL statement_timeout = '1500ms'"))
            connection.execute(text('SELECT 1'))
        services['database'] = {'state': 'limited' if time.monotonic()-started > 1 else 'healthy', 'reason': 'slow_response' if time.monotonic()-started > 1 else 'local_probe_succeeded'}
    except Exception:
        services['database'] = {'state': 'error', 'reason': 'local_probe_failed'}
    for name in ('ocr', 'gemini'):
        services[name] = passive(name)
    from . import gemini_chat
    services['gemini']['configured'] = bool(gemini_chat.configured())
    tax = [passive('tax_vietqr'), passive('tax_casso')]
    services['tax'] = next((item for item in tax if item['state'] == 'error'), None) or (
        tax[0] if all(item['state'] == 'healthy' for item in tax) else
        {'state': 'limited' if any(item['state'] == 'healthy' for item in tax) else 'unknown', 'reason': 'partial_provider_observation'})
    # Only loopback agent metadata and gateway login are checked, never public
    # invoices or external providers. Never return URLs/configuration to callers.
    services['mobile'] = {'state': 'unknown', 'reason': 'not_confirmed'}
    try:
        with httpx.Client(timeout=.7, trust_env=False) as client:
            tunnels = client.get('http://127.0.0.1:4040/api/tunnels').json().get('tunnels', [])
            for tunnel in tunnels:
                if tunnel.get('config', {}).get('addr') != 'http://127.0.0.1:8787':
                    continue
                from urllib.parse import urlsplit
                url = urlsplit(tunnel.get('public_url', ''))
                if url.scheme != 'https' or not url.hostname:
                    continue
                response = client.get('http://127.0.0.1:8787/__mobile/login', headers={'host': url.netloc})
                if response.status_code == 200:
                    services['mobile'] = {'state': 'limited', 'reason': 'local_gateway_ready_internet_unverified'}
                    break
    except Exception:
        pass
    return {'checked_at': datetime.now(timezone.utc).isoformat(), 'services': services}


def snapshot(engine):
    global _cache, _cached_at, _pending
    with _lock:
        if _cache is not None and time.monotonic()-_cached_at < TTL:
            return _cache
        if _pending is None:
            _pending = _pool.submit(probe, engine)
        pending = _pending
    try:
        result = pending.result(timeout=2.5)
    except TimeoutError:
        return {'checked_at': datetime.now(timezone.utc).isoformat(), 'services': {name: {'state': 'unknown', 'reason': 'probe_timeout'} for name in ('backend','database','ocr','gemini','tax','mobile')}}
    except Exception:
        result = {'checked_at': datetime.now(timezone.utc).isoformat(), 'services': {name: {'state': 'unknown', 'reason': 'probe_failed'} for name in ('backend','database','ocr','gemini','tax','mobile')}}
    with _lock:
        _cache, _cached_at, _pending = result, time.monotonic(), None
    return result


def for_role(report, role):
    allowed = ('backend','database','ocr','gemini','tax','mobile') if role == 'admin' else ('backend','ocr','gemini','tax') if role == 'accountant' else ()
    states = [value['state'] for value in report['services'].values()]
    overall = 'error' if 'error' in states else 'limited' if 'limited' in states else 'unknown' if 'unknown' in states else 'healthy'
    return {'checked_at': report['checked_at'], 'state': overall, 'services': {name: {key:value for key,value in report['services'][name].items() if key != 'reason' or role == 'admin'} for name in allowed}}
