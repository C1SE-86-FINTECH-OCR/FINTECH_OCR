"""Isolated tax verification development server; never writes the main database."""
import os, sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from dotenv import dotenv_values
from sqlalchemy.engine import make_url
config=dotenv_values(Path(__file__).resolve().parents[1]/'.env')
url=make_url(config['DATABASE_URL']).set(database='fintech_ocr_tax_verification_test')
if url.host not in ('localhost','127.0.0.1','::1') or url.get_backend_name()!='postgresql':
    raise RuntimeError('Local PostgreSQL required')
os.environ.update(DATABASE_URL=url.render_as_string(hide_password=False),APP_ENV='testing',OCR_PIPELINE='current',
                  OCR_LOCAL_PREVIEW_ENABLED='false',UPLOAD_DIR='uploads_tax_verification_test')
import psycopg
from psycopg import sql
admin_url=url.set(drivername='postgresql',database='postgres').render_as_string(hide_password=False)
with psycopg.connect(admin_url,autocommit=True) as db:
    if not db.execute('select 1 from pg_database where datname=%s',(url.database,)).fetchone():
        db.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(url.database)))
if '--public-casso-test' in sys.argv:
    import httpx, re
    page=httpx.get('https://www.vietqr.io/tra-cuu-mst',timeout=15).text
    app_id=re.search(r'trial-app_[A-Za-z0-9]+',page)
    secret=re.search(r'sec_[A-Za-z0-9]+',page)
    if not app_id or not secret:
        raise RuntimeError('Official public starter credentials unavailable')
    os.environ.update(CASSO_APP_ID=app_id.group(),CASSO_APP_SECRET=secret.group())
from app.core import Base,engine
from app.main import app
Base.metadata.create_all(engine)
if __name__=='__main__':
    # Dedicated local test login; never copy production users or credentials.
    import secrets
    from app.core import SessionLocal, hash_password
    from app.models import User
    from sqlalchemy import select
    login_path=Path(__file__).resolve().parents[1]/'.env.tax-preview'
    if not login_path.exists():
        with login_path.open('x',encoding='utf-8') as file:
            file.write('TAX_PREVIEW_EMAIL=tax-preview@localhost.test\nTAX_PREVIEW_PASSWORD='+secrets.token_urlsafe(24)+'\n')
    login=dotenv_values(login_path)
    with SessionLocal() as db:
        if not db.scalar(select(User.id).where(User.email==login['TAX_PREVIEW_EMAIL'])):
            db.add(User(full_name='Tax Preview',email=login['TAX_PREVIEW_EMAIL'],
                        password_hash=hash_password(login['TAX_PREVIEW_PASSWORD']),role='employee',status='active'))
            db.commit()
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=8000)
