"""读取固定私库提交并构建正式版本，仅发布版本号与 latest 标签。"""
import base64
import importlib.util
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import ssl
import sys
import shutil
import tempfile
import time
import urllib.error
import urllib.parse

ROOT = Path('source').resolve()
REGISTRY = 'ghcr.io'
ORIGIN_IMAGE = REGISTRY + '/sdbcbt/cloudlinkpos'
registry_host = runpy.run_path(str(Path(__file__).with_name('ghcr-delivery-config.py')))['registry_host']
IMAGE = registry_host(required=False) + '/sdbcbt/cloudlinkpos'
STAGE = '初始化'
# 已有公开收据的迁移下限。后续有效策略只从部署清单读取。
MIGRATION_FLOOR = {'generation': 11, 'grayRequired': False}
# 只缓存白名单内的策略字段，放在源码目录之外。
DEPLOY_MANIFEST = ROOT.parent / 'fleet-policy.json'


# 正式镜像只发布 linux/amd64（2026-12-14 用户决定取消双架构）。固定源码即便仍声明 CI_IMAGE_PLATFORMS
# （#924 之后的历史提交）也一律按单架构构建，避免重跑历史提交时再次产生双平台开销或与新提交混出不同格式。
PLATFORMS = ('linux/amd64',)


# 推送前的网络步骤（读源码、读私库标签、拉基础镜像、编译）遇到偶发网络故障时重试。
RETRY_ATTEMPTS = 2  # 总共最多 2 次：失败后只再试 1 次
RETRY_WAIT_SECONDS = 30
VERIFY_ATTEMPTS = 3  # 推送后的只读回读核验总共最多 3 次
PUSH_ATTEMPTS = 3  # 整批几十个服务有一个推送失败就全部作废，推送总共最多 3 次
# GHCR 原始镜像发布到私有包，经 Cloudflare 回源核验后生成正式收据。
SLEEP = time.sleep


def retry(stage, action, retryable=(Exception,), attempts=None):
    attempts = attempts or RETRY_ATTEMPTS
    for attempt in range(1, attempts + 1):
        try:
            return action()
        except retryable:
            if attempt == attempts:
                raise
            print('::warning::' + stage + '失败，第 ' + str(attempt) + ' 次重试', flush=True)
            SLEEP(RETRY_WAIT_SECONDS * attempt)


def transient(error):
    """区分瞬时故障与确定性结论：匿名可读、摘要不符、清单无效等已确认的错误必须立即停止，不得靠重试掩盖。"""
    if isinstance(getattr(error, 'reason', error), ssl.SSLCertVerificationError):
        return False
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (408, 429) or 500 <= error.code < 600
    if isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)):
        return True
    return isinstance(error, ValueError) and re.fullmatch('(?:GHCR|OCI)_[A-Z_]+_UNAVAILABLE|OCI_DELIVERY_NETWORK_FAILED|OIDC_HTTP_(?:408|429|5[0-9]{2})', str(error)) is not None


def verify_published(stage, action):
    """对已推送版本做只读核验，仅瞬时故障重试；不重新推送，也不占用新的版本号。"""
    for attempt in range(1, VERIFY_ATTEMPTS + 1):
        try:
            return action()
        except Exception as error:
            if attempt == VERIFY_ATTEMPTS or not transient(error):
                raise
            print('::warning::' + stage + '暂时不可用，第 ' + str(attempt) + ' 次重试', flush=True)
            SLEEP(RETRY_WAIT_SECONDS * attempt)


def run(args, cwd=None, env=None, data=None, timeout=None, show_error=False, private_admin=False):
    """执行命令；show_error=True 时失败会打印输出末尾，便于判断网络、认证还是限流（不含凭据的命令才可开启）。"""
    try:
        result = subprocess.run(args, cwd=cwd, env=env, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        if private_admin:
            save_admin_failure(error.stdout, error.stderr)
        if show_error:
            tail(error.stdout, error.stderr)
        raise RuntimeError('阶段超时')
    if result.returncode:
        if private_admin:
            save_admin_failure(result.stdout, result.stderr)
        if show_error:
            tail(result.stdout, result.stderr)
        raise RuntimeError('阶段失败')
    return result.stdout


def save_admin_failure(stdout, stderr):
    """将后台失败输出仅保存在执行器私有临时文件，禁止向公开日志泄露私库内容。"""
    content = (stdout or b'') + b'\n' + (stderr or b'')
    target = Path(os.environ['RUNNER_TEMP']) / 'cloudlinkpos-admin-first-failure.log'
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(content)
    except FileExistsError:
        pass
    print('后台构建失败；具体输出仅保存于私有临时日志，并由后续步骤回写私库检查。', flush=True)


def tail(stdout, stderr, lines=20):
    text = ((stdout or b'') + b'\n' + (stderr or b'')).decode(errors='replace').strip().splitlines()
    for line in text[-lines:]:
        print('  | ' + line, file=sys.stderr, flush=True)


def push_image(client, version, folder, env):
    """只向 GHCR 推送原始镜像，不输出可能含私有内容的 Docker 响应。"""
    reference = ORIGIN_IMAGE + ':' + version
    run(['docker', 'tag', 'local-fullbuild:build', reference], env=env)
    # 推送偶发网络失败时重试：同一镜像推同一标签可重复执行，已传完的层会跳过，标签和摘要不变。
    retry('推送固定版本', lambda: run(['docker', 'push', reference], env=env, timeout=20 * 60), (RuntimeError,), PUSH_ATTEMPTS)
    values = json.loads(run(['docker', 'image', 'inspect', reference, '--format', '{{json .RepoDigests}}'], env=env))
    digests = [value.split('@', 1)[1] for value in values if value.startswith(ORIGIN_IMAGE + '@')]
    if len(digests) != 1 or not re.fullmatch('sha256:[0-9a-f]{64}', digests[0]):
        raise ValueError('GHCR_PUSH_DIGEST_INVALID')
    return digests[0]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def source_platforms(catalog):
    """整批平台固定为 linux/amd64；私库 CI_IMAGE_PLATFORMS 声明只保留为历史元数据，不再触发多架构构建。"""
    return PLATFORMS


def planned_platforms(catalog):
    """构建任务核对计划阶段输出的平台，防止新旧工作流版本交叉时混出多架构批次。"""
    platforms = source_platforms(catalog)
    if ','.join(platforms) != os.environ.get('EXPECTED_PLATFORMS', ''):
        raise ValueError('PLATFORM_PLAN_MISMATCH')
    return platforms


def checkout():
    """读取源码；只对 git 网络失败（RuntimeError）重试，提交不属于主线等确定性错误直接停止。"""
    if not re.fullmatch('[0-9a-f]{40}', os.environ['SOURCE_SHA']):
        raise ValueError('提交格式无效')

    def attempt():
        # 重试前清理上一次留下的半成品目录。
        shutil.rmtree(ROOT, ignore_errors=True)
        if DEPLOY_MANIFEST.exists():
            DEPLOY_MANIFEST.unlink()
        checkout_once()
    retry('读取私库源码', attempt, (RuntimeError,))


def checkout_once():
    sha = os.environ['SOURCE_SHA']
    ROOT.mkdir()
    run(['git', 'init', '--quiet', str(ROOT)])
    run(['git', 'remote', 'add', 'origin', 'https://github.com/sdbcbt/CloudLinkPOS.git'], ROOT)
    token = os.environ['SOURCE_TOKEN']
    header = base64.b64encode(('x-access-token:' + token).encode()).decode()
    env = dict(os.environ, GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='http.https://github.com/.extraheader', GIT_CONFIG_VALUE_0='AUTHORIZATION: basic ' + header)
    run(['git', 'fetch', '--quiet', '--no-tags', 'origin', 'refs/heads/main'], ROOT, env)
    history = run(['git', 'rev-list', '--first-parent', 'FETCH_HEAD'], ROOT).decode().splitlines()
    if sha not in history:
        raise ValueError('提交不属于主线')
    run(['git', 'checkout', '--quiet', '--detach', sha], ROOT)


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('FLEET_DUPLICATE_FIELD')
    return result


def fleet_target(raw):
    """只接受受控仓库设置，禁止工作流调用者传入任意 Git 引用或路径。"""
    try:
        target = json.loads(raw, object_pairs_hook=unique_fields)
    except ValueError:
        raise ValueError('FLEET_TARGET_INVALID') from None
    if not isinstance(target, dict) or set(target) != {'branch', 'manifestPath'}:
        raise ValueError('FLEET_TARGET_INVALID')
    branch, path = target['branch'], target['manifestPath']
    if not isinstance(branch, str) or not re.fullmatch('fleet-[a-z0-9][a-z0-9-]*-do-not-delete', branch):
        raise ValueError('FLEET_TARGET_INVALID')
    if not isinstance(path, str) or not re.fullmatch(r'deploy/helm/[a-z0-9][a-z0-9-]*/fleet/images\.yaml', path):
        raise ValueError('FLEET_TARGET_INVALID')
    return branch, path


def target_id(target, run_id):
    """按规范化的分支、清单路径与运行编号绑定目标，只在本次运行各作业间传递摘要。"""
    encoded = json.dumps([run_id, *target], separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def checked_target():
    target = fleet_target(os.environ.pop('FLEET_RELEASE_TARGET', ''))
    if target_id(target, os.environ['GITHUB_RUN_ID']) != os.environ.get('EXPECTED_TARGET'):
        raise ValueError('FLEET_TARGET_CHANGED_REPLAN_REQUIRED')
    return target


def fetch_deploy_manifest(target):
    """按分支确定唯一提交，在独立临时仓库读取同一提交下的清单。"""
    branch, path = target
    credential = base64.b64encode(('x-access-token:' + os.environ['SOURCE_TOKEN']).encode()).decode()
    env = dict(os.environ, GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='http.https://github.com/.extraheader', GIT_CONFIG_VALUE_0='AUTHORIZATION: basic ' + credential)
    remote = 'https://github.com/sdbcbt/CloudLinkPOS.git'
    ref = 'refs/heads/' + branch
    refs = run(['git', 'ls-remote', '--heads', remote, ref], ROOT, env).decode().split()
    if len(refs) != 2 or refs[1] != ref or not re.fullmatch('[0-9a-f]{40}', refs[0]):
        raise ValueError('FLEET_DEPLOY_BRANCH_REQUIRED')
    with tempfile.TemporaryDirectory() as directory:
        run(['git', 'init', '--quiet', directory])
        run(['git', 'fetch', '--quiet', '--no-tags', '--depth=1', remote, refs[0]], directory, env)
        return run(['git', 'show', 'FETCH_HEAD:' + path], directory).decode()


def checked_policy(policy, floor=None):
    if not isinstance(policy, dict) or type(policy.get('grayRequired')) is not bool or type(policy.get('generation')) is not int or not 1 <= policy['generation'] < 2**63:
        raise ValueError('FLEET_POLICY_INVALID')
    if floor is not None and (policy['generation'] < floor['generation'] or (
            policy['generation'] == floor['generation'] and policy['grayRequired'] != floor['grayRequired'])):
        raise ValueError('FLEET_POLICY_CONFLICT')
    return {'generation': policy['generation'], 'grayRequired': policy['grayRequired']}


def expected_policy():
    return checked_policy(json.loads(os.environ['EXPECTED_POLICY'], object_pairs_hook=unique_fields), MIGRATION_FLOOR)


def release_policy(content, floor=MIGRATION_FLOOR):
    manifest = json.loads('\n'.join(row for row in content.splitlines() if not row.lstrip().startswith('#')), object_pairs_hook=unique_fields)
    return checked_policy(manifest.get('releasePolicy') if isinstance(manifest, dict) else None, floor)


def next_version(service, tags, floors=()):
    pattern = re.compile(re.escape(service) + r'-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)')
    versions = [tuple(int(v) for v in match.groups()) for tag in list(tags) + list(floors) if (match := pattern.fullmatch(tag))]
    major, minor, patch = max(versions, default=(0, 1, 0))
    return f'{service}-v{major}.{minor}.{patch + 1}'


def all_tags(client):
    result, last = set(), ''
    for _ in range(1000):
        query = urllib.parse.urlencode({'n': 1000, **({'last': last} if last else {})})
        code, _, body = client.authenticated(f'/v2/{client.repository}/tags/list?{query}')
        if code == 404 and not last:
            return result
        value = json.loads(body)
        tags = value.get('tags') or []
        if code != 200 or value.get('name') != client.repository or not isinstance(tags, list):
            raise ValueError('仓库标签读取未核验')
        if not tags:
            return result
        if tags[-1] == last:
            raise ValueError('仓库分页停滞')
        result.update(tags)
        last = tags[-1]
    raise ValueError('仓库分页超出上限')



IMAGE_FIELDS = ('repository', 'tag', 'digest', 'sourceSHA')
# 自动全量计划成员的发布前正式版本；首发成员此处为四个字段全空的镜像对象。
FIRST_DEPLOY_PATH = ('flagger', 'management', 'automatic', 'members', None, 'previous')


def first_deploy_slot(path):
    """仅 automatic.members[] 的 previous 精确位置允许首发空历史，其他同名字段不放宽。"""
    return len(path) == len(FIRST_DEPLOY_PATH) and all(
        isinstance(step, int) if expected is None else step == expected
        for step, expected in zip(path, FIRST_DEPLOY_PATH))


def empty_history(value):
    """完整合法的首发空历史：恰好四个镜像字段且全部为空字符串；部分为空交由调用方拒绝。"""
    if not any(value.get(field) for field in IMAGE_FIELDS):
        if set(value) != set(IMAGE_FIELDS) or any(value[field] != '' for field in IMAGE_FIELDS):
            raise ValueError('FLEET_FIRST_DEPLOY_HISTORY_INVALID')
        return True
    if any(value.get(field) == '' for field in IMAGE_FIELDS):
        raise ValueError('FLEET_FIRST_DEPLOY_HISTORY_PARTIAL')
    return False


def fleet_records(content):
    """读取受管部署清单中的全部版本对象，涵盖正式与灰度状态。

    自动全量计划成员的 previous 若为完整的首发空历史则跳过；实际镜像照常核验摘要并计入版本下限。
    """
    manifest = json.loads('\n'.join(row for row in content.splitlines() if not row.lstrip().startswith('#')))
    records = []
    def visit(value, path):
        if isinstance(value, dict):
            if 'repository' in value and 'tag' in value and 'digest' in value:
                if first_deploy_slot(path) and empty_history(value):
                    return
                if not isinstance(value['digest'], str) or not re.fullmatch('sha256:[0-9a-f]{64}', value['digest']):
                    raise ValueError('FLEET_DIGEST_INVALID')
                records.append(value)
            for key, child in value.items():
                visit(child, path + (key,))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, path + (index,))
    visit(manifest, ())
    if not records:
        raise ValueError('FLEET_DEPLOYMENT_RECORDS_MISSING')
    return records


def fresh_fleet_records(target, planned):
    """发布前重读同一目标，禁止策略退回计划代次之前或同代次改变灰度开关。"""
    content = fetch_deploy_manifest(target)
    release_policy(content, planned)
    return fleet_records(content)


def baseline_floors():
    """只读取输入源码提交中的受控迁移版本基线，不信任可变工作目录。"""
    sha = os.environ['SOURCE_SHA']
    if not re.fullmatch('[0-9a-f]{40}', sha):
        raise ValueError('BASELINE_SOURCE_SHA_INVALID')
    path = 'deploy/ci/registry-version-baseline.json'
    tracked = run(['git', 'ls-tree', '--name-only', sha, '--', path], ROOT).decode().splitlines()
    if not tracked:
        return {}
    if tracked != [path]:
        raise ValueError('BASELINE_PATH_INVALID')
    value = json.loads(run(['git', 'show', sha + ':' + path], ROOT))
    services = value.get('services')
    if value.get('schema') != 'cloudlinkpos.registry-baseline/v1' or not isinstance(services, dict):
        raise ValueError('BASELINE_SCHEMA_INVALID')
    for service, tag in services.items():
        if not re.fullmatch('[a-z][a-z0-9]*(?:-[a-z0-9]+)*', service) or not isinstance(tag, str) or not re.fullmatch(re.escape(service) + r'-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', tag):
            raise ValueError('BASELINE_VERSION_INVALID')
    return services


def stamp_admin_version(output, version):
    """将已验证的手动构建上下文标记为注册表分配版本，并重新计算上下文证据。"""
    if not re.fullmatch(r'admin-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', version):
        raise ValueError('后台正式版本无效')
    path = output / 'release.json'
    metadata = json.loads(path.read_text())
    dockerfile = output / 'context/Dockerfile'
    content = dockerfile.read_text()
    old = 'LABEL io.cloudlinkpos.release-tag="' + metadata['release_tag'] + '"'
    if content.count(old) != 1 or metadata['release_source'] != 'manual' or metadata['git_tag']:
        raise ValueError('后台手动构建标记不符')
    dockerfile.write_text(content.replace(old, 'LABEL io.cloudlinkpos.release-tag="' + version + '"'))
    artifacts = output / 'context/artifacts'
    archive = run([sys.executable, str(ROOT / 'deploy/scripts/normalized-context-tar.py'), 'artifacts=' + str(artifacts), 'Dockerfile=' + str(dockerfile)])
    (output / 'context.tar').write_bytes(archive)
    metadata.update(release_tag=version, context_sha256=hashlib.sha256(archive).hexdigest(), tag=version, image=IMAGE + ':' + version, aliases=[IMAGE + ':' + version], tag_policy='version-and-latest-v1')
    path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + '\n')


def build(service, target, planned):
    global STAGE
    publisher = module('ghcr_publish', Path(__file__).with_name('ghcr-publish.py'))
    delivery = module('ghcr_delivery', Path(__file__).with_name('ghcr-delivery.py'))
    client = publisher.Registry()
    # 只认计划阶段的单架构输出；旧工作流计划或多架构计划在此停止，不会推送任何版本。
    planned_platforms(module('source_catalog', ROOT / 'deploy/scripts/prepare-service-ci-context.py'))
    STAGE = '验证私有仓库与正式版本'
    print(STAGE, flush=True)

    def resolve_version():
        client.check_private_existing()
        records = fresh_fleet_records(target, planned)
        floors = [record['tag'] for record in records if record['tag'].startswith(service + '-v')]
        baseline = baseline_floors().get(service)
        if baseline:
            floors.append(baseline)
        tags = all_tags(client)
        if not floors and not any(tag.startswith(service + '-v') for tag in tags):
            raise ValueError('SERVICE_VERSION_FLOOR_REQUIRED')
        candidate = next_version(service, tags, floors)
        client.reject_existing_tags([candidate])
        return candidate
    # 只读核验与版本计算，网络超时可安全重试。
    version = retry(STAGE, resolve_version)
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        base_out = folder / 'base.out'
        profile = 'nginx' if service == 'admin' else 'alpine'
        STAGE = '拉取并核验固定官方基础镜像'
        print(STAGE, flush=True)
        base_helper = module('public_base_image', Path(__file__).with_name('pull-ci-base-image.py'))
        base_helper.prepare(ROOT, profile, base_out)
        base = dict(line.split('=', 1) for line in base_out.read_text().splitlines())['base_image']
        if service == 'admin':
            STAGE = '构建管理后台'
            print(STAGE, flush=True)
            # 托管 Runner 直接访问官方源，不运行自建主机的强制代理初始化。
            run(['pnpm', '--dir', 'apps/admin', 'install', '--frozen-lockfile', '--registry=https://registry.npmjs.org', '--fetch-timeout=120000', '--fetch-retries=2'], ROOT, private_admin=True)
            STAGE = '编译管理后台页面'
            print(STAGE, flush=True)
            run(['pnpm', '--dir', 'apps/admin', 'run', 'build:antd'], ROOT, private_admin=True)
            script, extra = 'prepare-admin-ci-context.py', []
        else:
            script, extra = 'prepare-service-ci-context.py', ['--service', service]
        STAGE = '准备经过校验的构建上下文'
        print(STAGE, flush=True)
        output = folder / 'build'
        run([sys.executable, 'deploy/scripts/' + script, '--repo-root', str(ROOT), '--output-dir', str(output), '--release-tag', '' if service == 'admin' else version, '--release-source', 'manual', '--source-sha', os.environ['SOURCE_SHA'], '--build-number', os.environ['GITHUB_RUN_NUMBER'], '--run-attempt', os.environ['GITHUB_RUN_ATTEMPT'], '--image-repository', IMAGE, '--base-image', base, *extra], ROOT)
        if service == 'admin':
            stamp_admin_version(output, version)
        metadata = json.loads((output / 'release.json').read_text())
        STAGE = '编译正式镜像'
        print(STAGE, flush=True)
        retry(STAGE, lambda: run(['docker', 'build', '--platform', 'linux/amd64', '-t', 'local-fullbuild:build', str(output / 'context')]))
        # 仅将版本号推送到注册表，不使用上下文 SHA 标签。
        client.reject_existing_tags([version])
        env = dict(os.environ, DOCKER_CONFIG=str(folder / 'docker'))
        run(['docker', 'login', REGISTRY, '-u', os.environ['GITHUB_ACTOR'], '--password-stdin'], env=env, data=os.environ['GITHUB_TOKEN'].encode())
        try:
            STAGE = '发布并回读固定版本'
            print(STAGE, flush=True)
            digest = push_image(client, version, folder, env)
            raw, origin_evidence = verify_published(STAGE, lambda: (client.verify_image(version, digest), client.prove_private(digest)))
            STAGE = '通过生产域名回读原始镜像'
            evidence = verify_published(STAGE, lambda: delivery.verify(version, digest, raw))
        finally:
            run(['docker', 'logout', REGISTRY], env=env)
        receipt = {'schema': 'cloudlinkpos.public-full-build/v1', 'sourceRepository': 'sdbcbt/CloudLinkPOS', 'sourceSHA': os.environ['SOURCE_SHA'], 'buildRepository': os.environ['GITHUB_REPOSITORY'], 'workflowSHA': os.environ['GITHUB_SHA'], 'runID': os.environ['GITHUB_RUN_ID'], 'attempt': os.environ['GITHUB_RUN_ATTEMPT'], 'service': service, 'repository': IMAGE, 'tag': version, 'digest': digest, 'privateEvidence': evidence, 'origin': {'repository': ORIGIN_IMAGE, 'digest': digest, 'privateEvidence': origin_evidence}, 'tagPolicy': 'version-and-latest-v1', 'metadataSHA256': hashlib.sha256((output / 'release.json').read_bytes()).hexdigest()}
        dest = Path('receipts')
        dest.mkdir(exist_ok=True)
        (dest / (service + '.json')).write_text(json.dumps(receipt, indent=2) + '\n')
        print(service + ' ' + version + ' ' + digest)


def main():
    global STAGE
    if sys.argv[1] == 'checkout':
        checkout()
    elif sys.argv[1] == 'checkout-fleet':
        target = fleet_target(os.environ.pop('FLEET_RELEASE_TARGET', ''))
        checkout()
        content = retry('读取部署清单', lambda: fetch_deploy_manifest(target), (RuntimeError,))
        DEPLOY_MANIFEST.write_text(json.dumps({'releasePolicy': release_policy(content)}))
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            out.write('target=' + target_id(target, os.environ['GITHUB_RUN_ID']) + '\n')
    elif sys.argv[1] == 'plan':
        policy = release_policy(DEPLOY_MANIFEST.read_text())
        catalog = module('source_catalog', ROOT / 'deploy/scripts/prepare-service-ci-context.py')
        platforms = source_platforms(catalog)
        names = sorted(catalog.SERVICES) + ['admin']
        selected = os.environ.get('SOURCE_SERVICES', 'all')
        before = os.environ.get('SOURCE_BEFORE_SHA', '')
        if selected == 'changed':
            if not re.fullmatch('[0-9a-f]{40}', before) or set(before) == {'0'}:
                raise ValueError('自动发布需要完整推送基线')
            history = run(['git', 'rev-list', '--first-parent', os.environ['SOURCE_SHA']], ROOT).decode().splitlines()
            if before not in history:
                raise ValueError('自动发布基线不属于主线历史')
            names = catalog.detect_changed_services(ROOT, before, os.environ['SOURCE_SHA'])['services']
            paths = run(['git', 'diff', '--name-only', '--no-renames', before, os.environ['SOURCE_SHA']], ROOT).decode().splitlines()
            admin = module('admin_catalog', ROOT / 'deploy/scripts/prepare-admin-ci-context.py')
            if any(path == entry or path.startswith(entry + '/') for path in paths for entry in admin.ADMIN_SOURCE_PATHS):
                names.append('admin')
            names = sorted(set(names))
        if selected not in ('all', 'changed'):
            requested = selected.split(',')
            if not requested or any(name not in names for name in requested) or len(set(requested)) != len(requested):
                raise ValueError('服务选择无效')
            names = requested
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            out.write('matrix=' + json.dumps({'include': [{'service': name} for name in names]}) + '\n')
            out.write('has_services=' + str(bool(names)).lower() + '\n')
            # 只重跑失败任务时本任务不再执行，后续任务据此读取原计划并拒绝更早的收据。
            out.write('attempt=' + os.environ['GITHUB_RUN_ATTEMPT'] + '\n')
            out.write('policy=' + json.dumps(policy) + '\n')
            out.write('platforms=' + ','.join(platforms) + '\n')
        if os.environ.get('PUBLISH_RECEIPTS') == 'true':
            # explicit：补建指定服务，只代表部分服务，不能作为该源码提交的整批 PR 收据。
            plan = {'schema': 'cloudlinkpos.public-source-plan/v1', 'sourceSHA': os.environ['SOURCE_SHA'], 'beforeSHA': before, 'expectedServices': names, 'publicationPolicy': policy, 'selection': 'explicit' if selected not in ('all', 'changed') else selected}
            Path('source-build-plan.json').write_text(json.dumps(plan, indent=2) + '\n')
    else:
        build(os.environ['BUILD_SERVICE'], checked_target(), expected_policy())


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        # 只输出异常类别与本仓库/发布脚本定义的固定原因文本，便于区分网络、协议与核验失败。
        category = str(error) if isinstance(error, ValueError) and re.fullmatch('[A-Z_0-9]{3,80}', str(error)) else 'BUILD_STAGE_FAILED'
        print('::error::全量构建停止于：' + STAGE + '（' + type(error).__name__ + '/' + category + '）', file=sys.stderr)
        sys.exit(1)
