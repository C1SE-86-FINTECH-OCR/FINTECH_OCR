import hashlib
import os
import time
from pathlib import Path
import httpx


def _config():
    cloud = os.getenv('CLOUDINARY_CLOUD_NAME', '').strip()
    key = os.getenv('CLOUDINARY_API_KEY', '').strip()
    secret = os.getenv('CLOUDINARY_API_SECRET', '').strip()
    if cloud and key and secret:
        return cloud, key, secret
    return None


def upload_to_cloudinary(data: bytes, storage_key: str, filename: str) -> None:
    cfg = _config()
    if not cfg:
        return
    cloud, key, secret = cfg
    ts = str(int(time.time()))
    public_id = f'fintech_ocr/{storage_key}'
    asset_folder = 'fintech_ocr'
    sig_str = f'asset_folder={asset_folder}&public_id={public_id}&timestamp={ts}{secret}'
    signature = hashlib.sha1(sig_str.encode('utf-8')).hexdigest()
    url = f'https://api.cloudinary.com/v1_1/{cloud}/auto/upload'
    try:
        with httpx.Client(timeout=30.0) as client:
            client.post(
                url,
                data={
                    'api_key': key,
                    'asset_folder': asset_folder,
                    'timestamp': ts,
                    'public_id': public_id,
                    'signature': signature,
                },
                files={'file': (filename, data)},
            )
    except Exception:
        pass


def restore_from_cloudinary(storage_key: str, dest_path: Path) -> bool:
    cfg = _config()
    if not cfg:
        return False
    cloud, _, _ = cfg
    public_id = f'fintech_ocr/{storage_key}'
    for resource_type in ('image', 'raw'):
        url = f'https://res.cloudinary.com/{cloud}/{resource_type}/upload/{public_id}'
        try:
            with httpx.Client(timeout=20.0, follow_redirects=True) as client:
                resp = client.get(url)
                if resp.status_code == 200 and resp.content:
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    dest_path.write_bytes(resp.content)
                    return True
        except Exception:
            continue
    return False
