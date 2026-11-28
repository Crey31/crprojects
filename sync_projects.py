"""Mirror public @crprojects documents using a bot-only MTProto session."""
import asyncio
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import quote

import requests
from telethon import TelegramClient
from telethon.sessions import MemorySession
from telethon.tl.types import DocumentAttributeFilename

CHANNEL = 'crprojects'
REPO = os.environ.get('GITHUB_REPOSITORY', 'Crey31/crprojects')
TAG = 'projects'
CATALOG = Path('catalog.json')
API = f'https://api.github.com/repos/{REPO}'


def checked(response):
    if not response.ok:
        raise RuntimeError(f'GitHub HTTP {response.status_code}: {response.text[:400]}')
    return response


def hash_file(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def public_latest():
    try:
        response = requests.get(f'https://t.me/s/{CHANNEL}', timeout=30)
        response.raise_for_status()
        ids = re.findall(r'data-post=[\"\']' + CHANNEL + r'/(\d+)[\"\']', response.text, re.I)
        if ids:
            return max(map(int, ids))
    except requests.RequestException:
        pass
    print('Public preview unavailable; using a limited ID probe.', flush=True)
    return 0


def release_assets(session):
    response = session.get(f'{API}/releases/tags/{TAG}', timeout=30)
    if response.status_code == 404:
        response = session.post(f'{API}/releases', json={
            'tag_name': TAG, 'name': 'CR Projects', 'body': 'Public project files from https://t.me/crprojects',
            'draft': False, 'prerelease': False}, timeout=30)
    release = checked(response).json()
    assets = {}
    url = f"{API}/releases/{release['id']}/assets?per_page=100"
    while url:
        response = checked(session.get(url, timeout=30))
        for asset in response.json():
            assets[asset['name']] = asset
        url = response.links.get('next', {}).get('url')
    return release, assets


def clean_asset_name(name):
    # GitHub may rename unsafe characters in asset names, so use ASCII here.
    return re.sub(r'[^a-zA-Z0-9._-]', '_', name).strip('.')[:120] or 'file'


def windows_safe(name):
    return (bool(name) and len(name) <= 180 and name not in ('.', '..')
            and not re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            and not name.endswith(('.', ' '))
            and not re.match(r'(?i)^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)', name))


def verify_remote(asset, digest, size):
    if asset.get('state') != 'uploaded' or asset.get('size') != size:
        return False
    remote = asset.get('digest')
    if remote:
        return remote.lower() == 'sha256:' + digest
    # On older API responses without a digest, validate the public bytes.
    h = hashlib.sha256()
    with requests.get(asset['browser_download_url'], stream=True, timeout=(30, 120)) as r:
        r.raise_for_status()
        for part in r.iter_content(1024 * 1024):
            h.update(part)
    return h.hexdigest() == digest


async def sync():
    old = json.loads(CATALOG.read_text(encoding='utf-8')) if CATALOG.exists() else {}
    previous = {p['asset_name']: p for p in old.get('projects', [])}
    observed = int(old.get('last_message_id', 0))
    public_id = public_latest()
    forced = int(os.environ.get('TG_LAST_ID', '') or '0')
    if forced < 0:
        raise ValueError('TG_LAST_ID must be positive or empty')
    # Full ID scan to include old posts and edited captions. If preview is blocked,
    # probe ahead of last observed ID; a manual upper bound can recover large gaps.
    upper = max(public_id, forced, observed, 200 if not public_id and not forced else 0)
    if not public_id and not forced:
        upper = max(upper, observed + 100)
    if upper > 10000:
        raise RuntimeError('ID range exceeds 10000; adjust scanning strategy for a large channel.')
    print(f'Scanning Telegram message IDs 1..{upper}', flush=True)
    client = TelegramClient(MemorySession(), int(os.environ['TG_API_ID']), os.environ['TG_API_HASH'], flood_sleep_threshold=60)
    try:
        await client.start(bot_token=os.environ['TG_BOT_TOKEN'])
        if not (await client.get_me()).bot:
            raise RuntimeError('Expected bot account')
        entity = await client.get_input_entity(CHANNEL)
        projects = {}
        last = 0
        for start in range(1, upper + 1, 100):
            messages = await client.get_messages(entity, ids=list(range(start, min(start + 100, upper + 1))))
            for message in messages:
                if not message:
                    continue
                last = max(last, message.id)
                doc = message.document
                if not doc:
                    continue
                name = next((a.file_name for a in doc.attributes if isinstance(a, DocumentAttributeFilename)), None)
                if not name:
                    continue
                if not windows_safe(name):
                    print(f'Skipping unsafe Windows filename at message {message.id}', flush=True)
                    continue
                # Latest post with a case-insensitively identical filename wins.
                key = name.casefold()
                if key not in projects or message.id > projects[key][0].id:
                    projects[key] = (message, name)
        if not projects:
            raise RuntimeError('No project documents found. Verify bot access and the last message ID; existing catalog was not changed.')
        if last < public_id:
            raise RuntimeError('Bot could not read the most recent public message; not publishing a partial catalog.')
        with requests.Session() as gh:
            gh.headers.update({'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'],
                               'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'})
            release, assets = release_assets(gh)
            result = []
            with tempfile.TemporaryDirectory() as temp:
                for message, name in sorted(projects.values(), key=lambda p: p[0].id):
                    doc = message.document
                    size = doc.size
                    if size >= 2 * 1024**3:
                        raise RuntimeError(f'Message {message.id}: file exceeds GitHub Releases asset size limit')
                    asset_name = f'{message.id}-{doc.id}-{clean_asset_name(name)}'
                    asset = assets.get(asset_name)
                    saved = previous.get(asset_name, {})
                    digest = saved.get('sha256')
                    if not (asset and digest and asset.get('state') == 'uploaded' and asset.get('size') == size
                            and (not asset.get('digest') or asset['digest'].lower() == 'sha256:' + digest)
                            and saved.get('asset_id') == asset['id']):
                        local = Path(temp) / 'download.bin'
                        print(f'Downloading message {message.id}: {name}', flush=True)
                        await client.download_media(message, file=str(local))
                        if not local.exists() or local.stat().st_size != size:
                            raise RuntimeError(f'Telegram download incomplete for message {message.id}')
                        digest = hash_file(local)
                        if asset and not verify_remote(asset, digest, size):
                            # A failed GitHub upload can leave a zero-byte starter asset.
                            if asset.get('state') == 'starter':
                                checked(gh.delete(f"{API}/releases/assets/{asset['id']}", timeout=30))
                                asset = None
                            else:
                                raise RuntimeError(f'Existing release asset differs: {asset_name}')
                        if not asset:
                            with local.open('rb') as stream:
                                asset = checked(gh.post(release['upload_url'].split('{', 1)[0],
                                    params={'name': asset_name}, data=stream,
                                    headers={'Content-Type': 'application/octet-stream', 'Content-Length': str(size)},
                                    timeout=(30, 600))).json()
                            if not verify_remote(asset, digest, size):
                                raise RuntimeError(f'Uploaded asset verification failed: {asset_name}')
                        local.unlink()
                    result.append({'name': name, 'description': message.raw_text or '',
                                   'message_id': message.id, 'size': size, 'sha256': digest,
                                   'asset_id': asset['id'], 'asset_name': asset_name,
                                   'url': f'https://github.com/{REPO}/releases/download/{TAG}/{quote(asset_name)}',
                                   'telegram_url': f'https://t.me/{CHANNEL}/{message.id}'})
            catalog = {'channel': CHANNEL, 'last_message_id': max(last, public_id, observed), 'projects': result}
            CATALOG.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            print(f'Catalog ready: {len(result)} projects.', flush=True)
    finally:
        await client.disconnect()


if __name__ == '__main__':
    asyncio.run(sync())
