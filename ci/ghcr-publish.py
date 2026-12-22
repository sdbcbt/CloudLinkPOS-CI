"""构建正式镜像的私有 GHCR 原始仓库，所有请求禁止自动跨域转发凭据。"""
import base64
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

REPOSITORY = 'sdbcbt/cloudlinkpos'
IMAGE = 'ghcr.io/' + REPOSITORY
MANIFEST_TYPES = ('application/vnd.docker.distribution.manifest.v2+json', 'application/vnd.oci.image.manifest.v1+json')
INDEX_TYPES = ('application/vnd.oci.image.index.v1+json', 'application/vnd.docker.distribution.manifest.list.v2+json')
# 同时接受单架构清单与多架构索引：仅声明单清单类型时，注册表可能对索引版本返回 404，
# 进而把已存在的多架构版本误判为不存在。
ACCEPT = ', '.join(MANIFEST_TYPES + INDEX_TYPES)
DIGEST = re.compile('sha256:[0-9a-f]{64}')


def unavailable(status, missing=False):
    """只有限流和服务端错误算暂时不可用；missing=True 时刚推送版本的 404 也允许等待其可见。"""
    return status in (408, 429) or status >= 500 or (missing and status == 404)


def is_index(manifest):
    return isinstance(manifest, dict) and manifest.get('mediaType') in INDEX_TYPES


def platform_name(descriptor):
    """只承认 linux/amd64 与 linux/arm64（arm64 仅允许缺省或 v8 变体），其他平台和附加证明条目一律视为无效。"""
    platform = descriptor.get('platform') if isinstance(descriptor, dict) else None
    if not isinstance(platform, dict) or platform.get('os') != 'linux' or set(platform) - {'os', 'architecture', 'variant'}:
        return None
    architecture, variant = platform.get('architecture'), platform.get('variant')
    if architecture == 'amd64' and variant is None:
        return 'linux/amd64'
    if architecture == 'arm64' and variant in (None, 'v8'):
        return 'linux/arm64'
    return None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(url, headers=None, data=None, method='GET', *, status_only=False):
    headers = {'User-Agent': 'cloudlinkpos-registry/1.0', **(headers or {})}
    try:
        with urllib.request.build_opener(NoRedirect()).open(urllib.request.Request(url, headers=headers, data=data, method=method), timeout=60) as response:
            return response.status, dict(response.headers), b'' if status_only else response.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), b''


def token(anonymous=False):
    headers = {}
    if not anonymous:
        credentials = os.environ['GITHUB_ACTOR'] + ':' + os.environ['GITHUB_TOKEN']
        headers['Authorization'] = 'Basic ' + base64.b64encode(credentials.encode()).decode()
    query = urllib.parse.urlencode({'scope': 'repository:' + REPOSITORY + (':pull' if anonymous else ':pull,push'), 'service': 'ghcr.io'})
    status, _, raw = request('https://ghcr.io/token?' + query, headers)
    if anonymous and status in (401, 403):
        return None
    if status != 200:
        raise ValueError('GHCR_TOKEN_UNAVAILABLE' if unavailable(status) else 'GHCR_TOKEN_FAILED')
    result = json.loads(raw)
    return result.get('token') or result['access_token']


def config_digest(client, raw, platform='linux/amd64'):
    """读取单架构清单或多架构索引中指定平台的配置摘要，兼容旧单架构 latest。"""
    manifest = json.loads(raw)
    if is_index(manifest):
        child = [item['digest'] for item in manifest.get('manifests') or [] if platform_name(item) == platform and isinstance(item.get('digest'), str) and DIGEST.fullmatch(item['digest'])]
        if len(child) != 1:
            raise ValueError('OCI_PLATFORM_INDEX_INVALID')
        manifest = json.loads(client.verify_image(child[0], child[0]))
        if is_index(manifest):
            raise ValueError('OCI_PLATFORM_INDEX_INVALID')
    digest = (manifest.get('config') or {}).get('digest')
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError('GHCR_LATEST_CONFIG_INVALID')
    return digest


class Registry:
    repository = REPOSITORY

    def authenticated(self, path, data=None, method='GET', extra=None):
        headers = {'Authorization': 'Bearer ' + token(), 'Accept': ACCEPT}
        headers.update(extra or {})
        return request('https://ghcr.io' + path, headers, data, method)

    def check_private_existing(self):
        status, _, raw = request('https://api.github.com/orgs/sdbcbt/packages/container/cloudlinkpos', {'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'], 'Accept': 'application/vnd.github+json'})
        if status == 200 and json.loads(raw).get('visibility') == 'private':
            return
        # 新包默认私有，推送后还会按本次 digest 核验匿名拒绝。
        if status != 404:
            raise ValueError('GHCR_PACKAGE_NOT_PRIVATE')

    def reject_existing_tags(self, tags):
        for tag in tags:
            status, _, _ = self.authenticated('/v2/' + self.repository + '/manifests/' + tag)
            if status != 404:
                raise ValueError('GHCR_VERSION_EXISTS_OR_UNVERIFIED')

    def manifest(self, reference):
        status, _, raw = self.authenticated('/v2/' + self.repository + '/manifests/' + reference)
        if status != 200:
            raise ValueError('GHCR_MANIFEST_UNAVAILABLE' if unavailable(status, missing=True) else 'GHCR_MANIFEST_READ_FAILED')
        return raw

    def verify_image(self, reference, digest):
        raw = self.manifest(reference)
        if 'sha256:' + hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('GHCR_DIGEST_MISMATCH')
        manifest = json.loads(raw)
        if manifest.get('schemaVersion') != 2:
            raise ValueError('GHCR_MANIFEST_INVALID')
        if is_index(manifest):
            if not isinstance(manifest.get('manifests'), list) or not manifest['manifests']:
                raise ValueError('GHCR_MANIFEST_INVALID')
        elif not isinstance(manifest.get('layers'), list) or not isinstance(manifest.get('config'), dict):
            raise ValueError('GHCR_MANIFEST_INVALID')
        return raw

    def prove_private(self, digest):
        self.verify_image(digest, digest)
        anonymous = token(True)
        headers = {'Accept': ACCEPT}
        if anonymous:
            headers['Authorization'] = 'Bearer ' + anonymous
        status, _, _ = request('https://ghcr.io/v2/' + self.repository + '/manifests/' + digest, headers, status_only=True)
        if unavailable(status):
            raise ValueError('GHCR_ANONYMOUS_STATE_UNAVAILABLE')
        if status not in (401, 403):
            raise ValueError('GHCR_ANONYMOUS_READ_NOT_DENIED')
        return {'authenticated_read': True, 'anonymous_pull_denied': True, 'image_digest': digest}

    def update_latest(self, service, digest):
        raw = self.verify_image(digest, digest)
        media = json.loads(raw)['mediaType']
        status, _, _ = self.authenticated('/v2/' + self.repository + '/manifests/' + service + '-latest', raw, 'PUT', {'Content-Type': media})
        if status not in (200, 201, 202):
            raise ValueError('GHCR_LATEST_WRITE_FAILED')
        return self.verify_image(service + '-latest', digest)

