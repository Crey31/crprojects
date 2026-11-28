"""Mirror private or public CR Projects documents with a dedicated bot session."""
import asyncio
import base64
import sys
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import quote

import requests
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeFilename, InputPeerChannel

CHANNEL = 'crprojects'
REPO = os.environ.get('GITHUB_REPOSITORY', 'Crey31/crprojects')
TAG = 'projects'
CATALOG = Path('catalog.json')
API = f'https://api.github.com/repos/{REPO}'
PLAN = Path(os.environ.get('RUNNER_TEMP', tempfile.gettempdir())) / 'crprojects-cleanup.json'
MANAGED = re.compile(r'^(\d+)-(\d+)-[A-Za-z0-9._-]+$')


def github_session():
    session = requests.Session()
    session.headers.update({'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'],
                            'Accept': 'application/vnd.github+json',
                            'X-GitHub-Api-Version': '2022-11-28'})
    return session


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def managed_id(name):
    match = MANAGED.fullmatch(name)
    return int(match[1]) if match else 0


def run_key():
    return [os.environ.get('GITHUB_RUN_ID', ''), os.environ.get('GITHUB_RUN_ATTEMPT', '')]


def choose_catalog(previous, current, assets, old_pending):
    # Keep an absent project for one successful observation, unless a new
    # file of the same name is ready. Only prune assets confirmed twice.
    active = {p['asset_name'] for p in current}
    candidates = set(previous) | {name for name in assets if managed_id(name)}
    stale = {name for name in candidates - active if managed_id(name)}
    confirmed = stale & set(old_pending)
    pending = sorted(stale)
    result = list(current)
    names = {p['name'].casefold() for p in result}
    for name, project in previous.items():
        if name in stale - confirmed and project['name'].casefold() not in names:
            result.append(project)
            names.add(project['name'].casefold())
    result.sort(key=lambda p: p['message_id'])
    kept = {p['asset_name'] for p in result}
    cleanup = [ {'name': name, 'id': assets[name]['id']}
                for name in sorted(confirmed - kept) if name in assets ]
    return result, pending, cleanup



def checked(response):
    if not response.ok:
        raise RuntimeError(f'GitHub HTTP {response.status_code}: {response.text[:400]}')
    return response


def hash_file(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def release_assets(session, create=True):
    response = session.get(f'{API}/releases/tags/{TAG}', timeout=30)
    if response.status_code == 404 and create:
        response = session.post(f'{API}/releases', json={
            'tag_name': TAG, 'name': 'CR Projects', 'body': 'CR Projects public downloads',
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
    PLAN.unlink(missing_ok=True)
    old = json.loads(CATALOG.read_text(encoding='utf-8')) if CATALOG.exists() else {}
    if old and (old.get('channel') != CHANNEL or not isinstance(old.get('projects'), list)):
        raise RuntimeError('Unexpected existing catalog; refusing to change it.')
    previous = {p['asset_name']: p for p in old.get('projects', [])}
    observed = max([int(old.get('last_message_id', 0))] + [int(p['message_id']) for p in previous.values()])
    forced = int(os.environ.get('TG_LAST_ID', '') or '0')
    if forced < 0:
        raise ValueError('TG_LAST_ID must be positive or empty')
    # Include every previously mirrored ID, including orphaned assets.
    with github_session() as gh:
        _, existing_assets = release_assets(gh)
    asset_high = max([managed_id(name) for name in existing_assets] + [0])
    upper = max(forced, observed, asset_high) + 100
    if upper > 10000:
        raise RuntimeError('ID range exceeds 10000; adjust scanning strategy for a large channel.')
    print(f'Scanning Telegram message IDs 1..{upper}', flush=True)
    config = json.loads(os.environ['TG_PRIVATE_CONFIG'])
    client = TelegramClient(StringSession(config['session']), int(os.environ['TG_API_ID']),
                            os.environ['TG_API_HASH'], flood_sleep_threshold=60, receive_updates=False)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError('Bot session expired; regenerate TG_PRIVATE_CONFIG. Mirror unchanged.')
        me = await client.get_me()
        expected_bot = int(os.environ['TG_BOT_TOKEN'].split(':', 1)[0])
        if not me or not me.bot or me.id != expected_bot or me.id != int(config['bot_id']):
            raise RuntimeError('Expected configured bot account')
        entity = InputPeerChannel(int(config['channel_id']), int(config['access_hash']))
        channel = await client.get_entity(entity)
        if channel.id != int(config['channel_id']):
            raise RuntimeError('Unexpected channel identity.')
        if not getattr(channel, 'broadcast', False):
            raise RuntimeError('Expected a broadcast channel.')
        if old.get('channel_id') is not None and int(old['channel_id']) != channel.id:
            raise RuntimeError('Channel identity changed; refusing to modify the catalog.')
        await require_admin(client, entity, me)
        projects = {}
        last = 0
        for start in range(1, upper + 1, 100):
            ids = list(range(start, min(start + 100, upper + 1)))
            messages = await client.get_messages(entity, ids=ids)
            if len(messages) != len(ids):
                raise RuntimeError('Incomplete Telegram response; no catalog or archive will be removed.')
            for expected, message in zip(ids, messages):
                if not message:
                    continue
                if message.id != expected:
                    raise RuntimeError('Unexpected Telegram response order; refusing to publish.')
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
                key = name.casefold()
                if key not in projects or message.id > projects[key][0].id:
                    projects[key] = (message, name)
        if forced and last < forced:
            raise RuntimeError('The specified latest message was not found; check its ID.')
        if old.get('source_mode') != 'private-ready' and previous and not projects:
            raise RuntimeError('Migration check found no projects; keeping the existing mirror.')
        await require_admin(client, entity, me)
        print(f'Telegram scan complete: {len(projects)} projects.', flush=True)
        with github_session() as gh:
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
                                   'telegram_url': ''})
            # Only a successful, complete scan contributes to removal confirmation.
            # Count distinct workflow runs, not retries of the same run.
            current_run = run_key()
            previous_run = old.get('scan_run', [])
            old_pending = old.get('pending_removals', [])
            same_run = bool(current_run[0]) and bool(previous_run) and previous_run[0] == current_run[0]
            if same_run:
                old_pending = old.get('confirmed_removals', [])
            result, pending, cleanup = choose_catalog(previous, result, assets, old_pending)
            # Do not expose private post links (including retained stale entries).
            result = [dict(project, telegram_url='') for project in result]
            # Avoid authorizing new cleanup if bot permissions changed during upload.
            await require_admin(client, entity, me)
            catalog = {'channel': CHANNEL, 'channel_id': channel.id, 'source_mode': 'private-ready',
                       'last_message_id': max(last, observed), 'projects': result,
                       'pending_removals': pending,
                       'confirmed_removals': sorted(set(pending) & set(old_pending))}
            # No periodic commits when nothing changed. Retain the observation run
            # when the pending/confirmed sets do not change.
            if pending:
                catalog['scan_run'] = (previous_run if pending == old.get('pending_removals')
                                       and catalog['confirmed_removals'] == old.get('confirmed_removals')
                                       and previous_run else current_run)
            write_json(CATALOG, catalog)
            write_json(PLAN, {'run': current_run, 'catalog_sha256': hash_file(CATALOG),
                              'release_id': release['id'], 'assets': cleanup})
            print(f'Catalog ready: {len(result)} projects; {len(pending)} stale candidates; '
                  f'{len(cleanup)} archives eligible for cleanup after publication.', flush=True)
    finally:
        await client.disconnect()


async def require_admin(client, entity, me):
    permissions = await client.get_permissions(entity, me)
    if not (getattr(permissions, 'is_admin', False) or getattr(permissions, 'is_creator', False)):
        raise RuntimeError('Bot is no longer an administrator; refusing to change the mirror.')


def cleanup_after_publish():
    plan = json.loads(PLAN.read_text(encoding='utf-8'))
    if plan['run'] != run_key() or plan['catalog_sha256'] != hash_file(CATALOG):
        raise RuntimeError('Cleanup plan does not match this run and catalog.')
    if not plan['assets']:
        print('No confirmed stale archives to delete.', flush=True)
        return
    catalog = json.loads(CATALOG.read_text(encoding='utf-8'))
    active_names = {p['asset_name'] for p in catalog['projects']}
    active_ids = {p['asset_id'] for p in catalog['projects']}
    with github_session() as gh:
        # Verify main really contains the new catalog before deleting any file.
        published = checked(gh.get(f'{API}/contents/catalog.json', params={'ref': 'main'}, timeout=30)).json()
        if published.get('encoding') != 'base64' or hashlib.sha256(base64.b64decode(published['content'])).hexdigest() != plan['catalog_sha256']:
            raise RuntimeError('Published catalog differs; cleanup cancelled.')
        release, assets = release_assets(gh, create=False)
        if release['id'] != plan['release_id']:
            raise RuntimeError('Release changed; cleanup cancelled.')
        for entry in plan['assets']:
            name, asset_id = entry['name'], entry['id']
            asset = assets.get(name)
            if (not managed_id(name) or name in active_names or asset_id in active_ids
                    or name not in catalog['confirmed_removals']):
                raise RuntimeError(f'Unsafe cleanup candidate: {name}')
            if asset is None:
                continue
            if asset['id'] != asset_id:
                raise RuntimeError(f'Asset identity changed: {name}')
            response = gh.delete(f'{API}/releases/assets/{asset_id}', timeout=30)
            if response.status_code != 404:
                checked(response)
            print(f'Deleted obsolete archive: {name}', flush=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['--cleanup']:
        cleanup_after_publish()
    elif not sys.argv[1:]:
        asyncio.run(sync())
    else:
        raise SystemExit('Usage: sync_projects.py [--cleanup]')
