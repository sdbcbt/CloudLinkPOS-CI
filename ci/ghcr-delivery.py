"""核验生产 Cloudflare 拉取代理转发了私有 GHCR 的原始镜像。"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import ssl
import sys
import time
import urllib.error
import urllib.request

REPOSITORY = 'sdbcbt/cloudlinkpos'
BASE = '/v2/' + REPOSITORY
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
spec = importlib.util.spec_from_file_location('registry_source', Path(__file__).with_name('ghcr-delivery-auth.py'))
SOURCE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(SOURCE)
spec = importlib.util.spec_from_file_location('receipt_attempts', Path(__file__).with_name('receipt-attempts.py'))
ATTEMPTS = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ATTEMPTS)


def request(path, *, method='GET', token=None):
    host = os.environ.get('REGISTRY_HOST')
    if not host:
        raise ValueError('OCI_DELIVERY_REGISTRY_HOST_MISSING')
    if host not in ('registry.sdnwkj.com', 'registry.cloudlinkpos.com'):
        raise ValueError('OCI_DELIVERY_REGISTRY_HOST_INVALID')
    headers = {
        'User-Agent': 'cloudlinkpos-registry/1.0',
        'Accept': SOURCE.GHCR.ACCEPT,
    }
    if token:
        headers['Authorization'] = 'Bearer ' + token
    opener = urllib.request.build_opener(SOURCE.GHCR.NoRedirect())
    for attempt in range(3):
        req = urllib.request.Request('https://' + host + BASE + path, headers=headers, method=method)
        try:
            with opener.open(req, timeout=35) as response:
                raw = response.read(65537) if token and method == 'GET' else b''
                if len(raw) > 65536:
                    raise ValueError('OCI_DELIVERY_BODY_TOO_LARGE')
                return response.status, response.headers, raw
        except urllib.error.HTTPError as error:
            if error.code not in (408, 429, 502, 503, 504) or attempt == 2:
                return error.code, error.headers, b''
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            if isinstance(getattr(error, 'reason', error), ssl.SSLCertVerificationError):
                raise ValueError('OCI_DELIVERY_CERTIFICATE_INVALID') from None
            if attempt == 2:
                raise ValueError('OCI_DELIVERY_NETWORK_FAILED') from None
        time.sleep((1, 3)[attempt])


def preflight():
    status, reply, raw = request('/manifests/admin-latest', token=SOURCE.pull_token())
    digest = reply.get('Docker-Content-Digest', '')
    if status != 200 or not DIGEST.fullmatch(digest) or 'sha256:' + hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('OCI_DELIVERY_ORIGIN_UNAVAILABLE')
    print('Cloudflare 只读入口已按摘要回源 GHCR', flush=True)


def verify_manifest(reference, digest, raw, token):
    path = '/manifests/' + reference
    status, headers, received = request(path, token=token)
    if SOURCE.GHCR.unavailable(status, missing=True):
        raise ValueError('OCI_DELIVERY_READBACK_UNAVAILABLE')
    if status != 200 or headers.get('Docker-Content-Digest') != digest or received != raw:
        raise ValueError('OCI_DELIVERY_READBACK_FAILED')


def verify(version, digest, raw):
    """核验生产入口回读本次单架构正式镜像。新构建只发布 linux/amd64；索引只作为历史版本读取，不能作为新收据。"""
    if not DIGEST.fullmatch(digest) or 'sha256:' + hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('OCI_ORIGIN_MANIFEST_DIGEST_MISMATCH')
    token = SOURCE.pull_token()
    path = '/manifests/' + digest
    verify_manifest(digest, digest, raw, token)
    verify_manifest(version, digest, raw, token)
    manifest = json.loads(raw)
    if SOURCE.GHCR.is_index(manifest):
        raise ValueError('OCI_PLATFORM_INDEX_UNEXPECTED')
    if not isinstance(manifest.get('layers'), list) or not isinstance(manifest.get('config'), dict):
        raise ValueError('OCI_BLOB_DESCRIPTOR_INVALID')
    unique = {item['digest']: item for item in [manifest['config'], *manifest['layers']]}
    for layer_digest, item in unique.items():
        if not DIGEST.fullmatch(layer_digest) or type(item['size']) is not int or item['size'] < 0:
            raise ValueError('OCI_BLOB_DESCRIPTOR_INVALID')
        status, headers, _ = request('/blobs/' + layer_digest, method='HEAD', token=token)
        if SOURCE.GHCR.unavailable(status, missing=True):
            raise ValueError('OCI_DELIVERY_BLOB_UNAVAILABLE')
        if (status != 200 or headers.get('Docker-Content-Digest') != layer_digest
                or headers.get('Docker-Content-Length', headers.get('Content-Length')) != str(item['size'])):
            raise ValueError('OCI_DELIVERY_BLOB_HEAD_FAILED')
    status, _, _ = request(path)
    if SOURCE.GHCR.unavailable(status):
        raise ValueError('OCI_ANONYMOUS_STATE_UNAVAILABLE')
    if status != 401:
        raise ValueError('OCI_ANONYMOUS_ACCESS_UNVERIFIED')
    return {'authenticated_read': True, 'anonymous_pull_denied': True, 'image_digest': digest}


def expected_platforms(env):
    """整批平台只能是 linux/amd64（缺省同义）；其他值说明计划与工作流版本交叉，停止推进 latest。"""
    if (env.get('EXPECTED_PLATFORMS', '') or 'linux/amd64') != 'linux/amd64':
        raise ValueError('OCI_DELIVERY_PLATFORMS_INVALID')


def verify_batch(folder, env):
    names = {item['service'] for item in json.loads(env['EXPECTED_MATRIX'])['include']}
    expected_platforms(env)
    receipts = {}
    for name, item in ATTEMPTS.select(folder, env).items():
        tag, digest = item['tag'], item['digest']
        if (name not in names or item['schema'] != 'cloudlinkpos.public-full-build/v1'
                or item['sourceSHA'] != env['SOURCE_SHA'] or item['workflowSHA'] != env['GITHUB_SHA']
                or item['runID'] != env['GITHUB_RUN_ID']
                or not re.fullmatch(re.escape(name) + r'-v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}', tag)
                or not DIGEST.fullmatch(digest) or 'platforms' in item):
            raise ValueError('OCI_DELIVERY_BATCH_INVALID')
        receipts[name] = (name, tag, digest)
    if not names or names != receipts.keys():
        raise ValueError('OCI_DELIVERY_BATCH_INCOMPLETE')
    return receipts.values()


def latest_manifest(client, reference):
    status, _, raw = client.authenticated(BASE + '/manifests/' + reference)
    if status == 404:
        return None, None
    if status != 200:
        raise ValueError('GHCR_LATEST_STATE_UNKNOWN')
    return 'sha256:' + hashlib.sha256(raw).hexdigest(), raw


def service_version(service, reference):
    match = re.fullmatch(re.escape(service) + r'-v([0-9]+)\.([0-9]+)\.([0-9]+)', reference)
    if not match:
        raise ValueError('GHCR_LATEST_VERSION_UNKNOWN')
    return tuple(map(int, match.groups()))


def prepare_promotion(entry, token):
    service, version, digest = entry
    client = SOURCE.GHCR.Registry()
    raw = client.verify_image(version, digest)
    reference = service + '-latest'
    previous, previous_raw = latest_manifest(client, reference)
    if previous and previous != digest:
        # 旧 latest 可能是单架构清单，也可能是 2026-12-13 双架构期间的历史索引；索引按 amd64 子清单读取版本标签。
        # 取消双架构后只按版本号决定：更新的单架构版本照常替换历史索引，旧版本不覆盖更新版本。
        config = SOURCE.GHCR.config_digest(client, previous_raw)
        status, _, body = request('/blobs/' + config, token=token)
        if status != 200 or 'sha256:' + hashlib.sha256(body).hexdigest() != config:
            raise ValueError('GHCR_LATEST_CONFIG_UNVERIFIED')
        previous_version = json.loads(body)['config']['Labels']['io.cloudlinkpos.release-tag']
        if service_version(service, previous_version) >= service_version(service, version):
            # 连续合并时后合并的构建可能先完成并推进 latest：本服务保留更新版本、不回退，
            # 其余服务照常推进；生产发布服务另按源码祖先核对，不会用旧源码覆盖新版本。
            return service, None, previous_version, previous
    return service, digest, raw, previous


def confirm_latest(client, reference, digest):
    for attempt in range(6):
        try:
            actual, raw = latest_manifest(client, reference)
            if actual == digest:
                return raw
        except (ValueError, urllib.error.URLError, TimeoutError, ConnectionError):
            pass
        if attempt < 5:
            time.sleep(2 ** attempt)
    raise ValueError('GHCR_LATEST_STATE_UNCONFIRMED')


def write_latest(client, service, digest):
    try:
        return client.update_latest(service, digest)
    except (ValueError, urllib.error.URLError, TimeoutError, ConnectionError):
        # 超时或临时读回失败时，PUT 仍可能在源站完成。
        return confirm_latest(client, service + '-latest', digest)


def verify_latest(reference, digest, raw, token):
    try:
        verify_manifest(reference, digest, raw, token)
    except (ValueError, urllib.error.URLError, TimeoutError, ConnectionError):
        # 短暂的跨入口可见性延迟可以收敛，先复核再考虑恢复。
        time.sleep(1)
        verify_manifest(reference, digest, raw, token)


def promote(entry, token):
    service, digest, raw, previous = entry
    reference = service + '-latest'
    client = SOURCE.GHCR.Registry()
    try:
        if previous != digest:
            write_latest(client, service, digest)
        verify_latest(reference, digest, raw, token)
    except (ValueError, urllib.error.URLError, TimeoutError, ConnectionError) as error:
        if not previous or previous == digest:
            raise
        try:
            current_raw = confirm_latest(client, reference, digest)
        except ValueError:
            raise ValueError('GHCR_LATEST_STATE_UNCONFIRMED') from None
        if str(error) == 'GHCR_LATEST_STATE_UNCONFIRMED':
            try:
                verify_latest(reference, digest, current_raw, token)
                return service
            except (ValueError, urllib.error.URLError, TimeoutError, ConnectionError):
                pass
        try:
            previous_raw = write_latest(client, service, previous)
            verify_latest(reference, previous, previous_raw, token)
        except (ValueError, urllib.error.URLError, TimeoutError, ConnectionError):
            raise ValueError('GHCR_LATEST_RESTORE_UNCONFIRMED') from None
        raise
    return service

def finalize():
    receipts = verify_batch(Path('input'), os.environ)
    token = SOURCE.pull_token()
    with ThreadPoolExecutor(max_workers=10) as executor:
        prepared = list(executor.map(lambda entry: prepare_promotion(entry, token), receipts))
        promotions = [entry for entry in prepared if entry[1] is not None]
        list(executor.map(lambda entry: promote(entry, token), promotions))
    for service, _, newer, _ in sorted(entry for entry in prepared if entry[1] is None):
        print(f'{service} 的 latest 已是更新版本 {newer}，保留不回退', flush=True)
    print('整批 GHCR latest 已更新并经生产入口核验', flush=True)


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['--finalize']:
            finalize()
        else:
            preflight()
    except Exception as error:
        code = str(error) if isinstance(error, ValueError) and re.fullmatch('[A-Z_0-9]+', str(error)) else 'OCI_DELIVERY_PREFLIGHT_FAILED'
        print('::error::正式镜像分发核验失败 ' + code)
        raise SystemExit(1)
