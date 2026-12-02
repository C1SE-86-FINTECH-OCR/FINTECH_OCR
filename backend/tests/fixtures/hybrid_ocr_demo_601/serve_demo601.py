"""Start a loopback-only DEMO-601 Backend after verifying its database and storage."""
from hashlib import sha256
import json
import logging.config
import os
from pathlib import Path
import re
from secrets import token_hex
import sys
from tempfile import gettempdir


HERE = Path(__file__).resolve().parent
APPROVED_SHA = 'fd5700b9d8ee099709fe662db481b29c896874047906fb0de8ffd919bd2824d4'
APPROVAL = 'DEMO-601-OPERATOR-APPROVAL-2026-12-02'


class LaunchStopped(Exception):
    pass


def serve(config):
    sys.path.insert(0, str(HERE))
    from bootstrap_demo601 import BACKEND, EMPLOYEE, IDENTITY

    database, role, marker = (config[key] for key in ('database', 'role', 'marker'))
    match = re.fullmatch(r'fintech_demo601_([a-f0-9]{24})', database)
    if not match or role != f'demo601_runner_{match[1]}' or marker != f'FINTECH-DEMO601:{match[1]}':
        raise LaunchStopped('database, role and marker do not match the DEMO-601 format')
    upload_dir = Path(gettempdir()).resolve() / f'fintech-demo601-{match[1]}' / 'uploads'
    if (Path(config['upload_dir']) != upload_dir or upload_dir.resolve() != upload_dir
            or not upload_dir.is_dir() or upload_dir.is_relative_to(BACKEND.parent)):
        raise LaunchStopped('UploadDir does not match the isolated bootstrap directory')

    from sqlalchemy import select, text
    from sqlalchemy.engine import URL

    for name in list(os.environ):
        if name.upper().startswith('PG'):
            del os.environ[name]
    os.environ.update(PGHOSTADDR='127.0.0.1', PGCONNECT_TIMEOUT='5')
    url = URL.create('postgresql+psycopg', username=role, password=config['runner_password'],
                     host='127.0.0.1', port=55432, database=database)
    manifest = HERE / 'vision_manifest.json'
    vision = config['vision'] is True
    api_key = config['api_key'].strip()
    if vision:
        sys.path.insert(0, str(BACKEND))
        from app.ocr_free_tier import load_approved_vision_images

        grants = load_approved_vision_images(manifest)
        image_hash = sha256((HERE / 'demo_601_ambiguous.png').read_bytes()).hexdigest()
        if (not api_key or image_hash != APPROVED_SHA or set(grants) != {APPROVED_SHA}
                or grants[APPROVED_SHA].approval_reference != APPROVAL
                or grants[APPROVED_SHA].data_class != 'sample'):
            raise LaunchStopped('the approved DEMO-601 image, manifest or key is not ready')
    else:
        sys.path.insert(0, str(BACKEND))

    enabled = str(vision).lower()
    os.environ.update(
        DATABASE_URL=url.render_as_string(hide_password=False), UPLOAD_DIR=str(upload_dir),
        APP_ENV='testing', JWT_SECRET=token_hex(32), OCR_PIPELINE='current',
        OCR_LOCAL_PREVIEW_ENABLED='false', OCR_INVOICE_GEMINI_ENABLED='false',
        GEMINI_ENABLED='false', GEMINI_ALLOW_EXTERNAL_TRANSFER='false',
        GEMINI_AUTO_POLICY_ENABLED='false', GEMINI_SEARCH_GROUNDING_ENABLED='false',
        GEMINI_VISION_ENABLED=enabled, GEMINI_VISION_ALLOW_IMAGE_TRANSFER=enabled,
        GEMINI_API_KEY=api_key if vision else '', GEMINI_VISION_MANIFEST=str(manifest),
        GEMINI_VISION_MODEL='gemini-3.1-flash-lite', GEMINI_PAID_TIER_CONFIRMED='false',
        GEMINI_FREE_TIER_CONFIRMED=enabled, GEMINI_BILLING_DISABLED_CONFIRMED=enabled,
        GEMINI_DATA_PROCESSING_APPROVED=enabled, GEMINI_FREE_TIER_REFERENCE=APPROVAL,
        GEMINI_APPROVAL_REFERENCE=APPROVAL, GEMINI_REQUESTS_PER_MINUTE='1', GEMINI_REQUESTS_PER_DAY='1',
    )
    from app.core import engine
    from app.models import User

    def verify_database():
        with engine.connect() as conn:
            conn.execute(text('SET TRANSACTION READ ONLY'))
            if conn.execute(text(IDENTITY)).one_or_none() != (database, role, role, 5432, marker, True, True, True):
                raise LaunchStopped('PostgreSQL identity or role privileges failed verification')
            accounts = conn.execute(select(User.email, User.role, User.status)).all()
            if accounts != [(EMPLOYEE, 'employee', 'active')]:
                raise LaunchStopped('expected exactly the bootstrapped DEMO-601 employee')

    verify_database()
    import uvicorn
    from fastapi import HTTPException
    from app import main

    @main.app.get('/__demo601/identity', include_in_schema=False)
    def demo_identity():
        try:
            verify_database()
        except Exception:
            raise HTTPException(status_code=503, detail='DEMO-601 verification failed') from None
        return {'verified': True, 'database': database, 'role': role, 'marker': marker, 'vision_enabled': vision}

    # Avoid external tax requests from Upload in this dedicated process.
    def local_tax_only(*_args, **_kwargs):
        return {'status': 'unavailable', 'source': 'DEMO-601 local only', 'reason': 'disabled_in_trial'}

    main.verify_tax_code = local_tax_only
    print(f'DEMO-601 verified: {database}; Vision {enabled}; http://127.0.0.1:8000', flush=True)
    logging.config.dictConfig({
        'version': 1,
        'disable_existing_loggers': True,
        'handlers': {'vision': {'class': 'logging.StreamHandler', 'stream': 'ext://sys.stderr'}},
        'loggers': {'app.gemini_vision': {'handlers': ['vision'], 'level': 'WARNING', 'propagate': False}},
        'root': {'handlers': [], 'level': 'CRITICAL'},
    })
    server = uvicorn.Server(uvicorn.Config(main.app, host='127.0.0.1', port=8000, workers=1, reload=False,
                                           access_log=False, log_config=None))
    server.run()
    if not server.started:
        raise LaunchStopped('Uvicorn did not start on 127.0.0.1:8000')


if __name__ == '__main__':
    try:
        sys.stdin.reconfigure(encoding='utf-8')
        serve(json.load(sys.stdin))
    except LaunchStopped as exc:
        print(f'DEMO-601 stopped: {exc}', file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f'DEMO-601 stopped: {type(exc).__name__}', file=sys.stderr)
        sys.exit(1)
