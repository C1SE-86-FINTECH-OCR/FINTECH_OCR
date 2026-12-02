"""Bootstrap one verified, empty DEMO-601 database. Credentials arrive via stdin."""
import json
import os
from pathlib import Path
import re
import sys
from tempfile import gettempdir


BACKEND = Path(__file__).resolve().parents[3]
EMPLOYEE = 'demo601@example.com'
IDENTITY = """
    SELECT current_database(), session_user, current_user, inet_server_port(),
           shobj_description(d.oid, 'pg_database'), d.datdba = r.oid,
           r.rolcanlogin AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
                                OR r.rolinherit OR r.rolreplication OR r.rolbypassrls),
           NOT EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid)
    FROM pg_database d JOIN pg_roles r ON r.rolname = session_user
    WHERE d.datname = current_database()
"""
SCHEMA_OCCUPIED = """
    SELECT EXISTS (
        SELECT FROM pg_namespace WHERE nspname NOT IN ('public', 'information_schema') AND nspname !~ '^pg_'
        UNION ALL
        SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'
        UNION ALL
        SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public'
        UNION ALL
        SELECT FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace WHERE n.nspname = 'public'
    )
"""


class BootstrapStopped(Exception):
    pass


def bootstrap(config):
    database, role, marker = (config[key] for key in ('database', 'role', 'marker'))
    match = re.fullmatch(r'fintech_demo601_([a-f0-9]{24})', database)
    if (config['host'] != '127.0.0.1' or config['port'] != 55432 or not match
            or role != f'demo601_runner_{match[1]}' or marker != f'FINTECH-DEMO601:{match[1]}'):
        raise BootstrapStopped('input identity')
    runner_password, employee_password = (config[key] for key in ('runner_password', 'employee_password'))
    if not runner_password or len(employee_password) < 12 or runner_password == employee_password:
        raise BootstrapStopped('password validation')

    upload_dir = Path(gettempdir()).resolve() / f'fintech-demo601-{match[1]}' / 'uploads'
    if upload_dir.is_relative_to(BACKEND.parent) or upload_dir.parent.exists() or upload_dir.parent.is_symlink():
        raise BootstrapStopped('isolated upload path')

    # Imports initialize an engine in app.core. Keep it inert and use only the
    # explicitly configured PostgreSQL engine below.
    os.environ.update(DATABASE_URL='sqlite:///:memory:', APP_ENV='testing', OCR_PIPELINE='current',
                      OCR_LOCAL_PREVIEW_ENABLED='false', GEMINI_ENABLED='false', GEMINI_VISION_ENABLED='false')
    for name in list(os.environ):
        if name.upper().startswith('PG'):
            del os.environ[name]
    sys.path.insert(0, str(BACKEND))

    from sqlalchemy import create_engine, select, text
    from sqlalchemy.engine import URL
    from sqlalchemy.pool import NullPool
    from app.core import Base, hash_password
    from app.models import User
    from app import approval_sla, finance, travel  # Register the remaining ORM tables.

    url = URL.create('postgresql+psycopg', username=role, password=runner_password,
                     host='127.0.0.1', port=55432, database=database)
    engine = create_engine(url, poolclass=NullPool, hide_parameters=True, connect_args={
        'hostaddr': '127.0.0.1', 'connect_timeout': 5,
        'options': '-c search_path=pg_catalog -c lock_timeout=5000 -c statement_timeout=15000',
    })
    try:
        with engine.begin() as conn:
            if conn.execute(text(IDENTITY)).one_or_none() != (database, role, role, 5432, marker, True, True, True):
                raise BootstrapStopped('PostgreSQL identity and privileges')
            conn.execute(text('SELECT pg_advisory_xact_lock(820261130)'))
            if conn.scalar(text("SELECT to_regnamespace('public') IS NULL")) or conn.scalar(text(SCHEMA_OCCUPIED)):
                raise BootstrapStopped('empty schema check')
            upload_dir.parent.mkdir(exist_ok=False)
            upload_dir.mkdir()

            conn.execute(text('SET LOCAL search_path TO public'))
            Base.metadata.create_all(bind=conn, checkfirst=False)
            conn.execute(User.__table__.insert().values(
                full_name='DEMO-601 Employee', email=EMPLOYEE, role='employee', status='active',
                password_hash=hash_password(employee_password),
            ))
            users = conn.execute(select(User.email, User.role, User.status)).all()
            if users != [(EMPLOYEE, 'employee', 'active')]:
                raise BootstrapStopped('employee verification')
    finally:
        engine.dispose()
    return {'Status': 'verified', 'Database': database, 'Role': role, 'TablesCreated': len(Base.metadata.tables),
            'EmployeeEmail': EMPLOYEE, 'EmployeeRole': 'employee', 'UploadDir': str(upload_dir)}


if __name__ == '__main__':
    try:
        sys.stdin.reconfigure(encoding='utf-8')
        report = bootstrap(json.load(sys.stdin))
    except BootstrapStopped as exc:
        print(json.dumps({'Status': 'stopped', 'Stage': str(exc)}))
        sys.exit(1)
    except Exception as exc:
        # SQL exceptions can contain credentials or payloads. Report class only.
        print(json.dumps({'Status': 'stopped', 'Stage': type(exc).__name__}))
        sys.exit(1)
    print(json.dumps(report))
