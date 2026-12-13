"""读取固定私库提交并构建正式版本，仅发布版本号与 latest 标签。"""
import base64
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import shutil
import tempfile
import time
import urllib.parse

ROOT = Path('source').resolve()
REGISTRY = 'ghcr.io'
ORIGIN_IMAGE = REGISTRY + '/sdbcbt/cloudlinkpos'
IMAGE = 'registry.cloudlinkpos.com/sdbcbt/cloudlinkpos'
STAGE = '初始化'
MANIFEST = 'deploy/helm/cloudlinkpos/fleet/rancher-images.yaml'
# Fleet 专用部署分支：受管镜像清单迁移后只在此分支更新；名称表明该分支不能删除。
DEPLOY_BRANCH = 'fleet-deploy-do-not-delete'
# checkout 把部署分支清单另存在源码目录之外，plan 读取；文件不存在表示部署分支尚未建立。
DEPLOY_MANIFEST = ROOT.parent / 'fleet-deploy-manifest.yaml'


# 多架构：同一正式版本以一个 OCI 索引发布 linux/amd64 与 linux/arm64，原生产与 arm64 测试集群按同一摘要原生拉取。
# 仅当固定源码的私库上下文脚本声明 CI_IMAGE_PLATFORMS 时启用；未声明的旧固定源码保持单架构旧流程与旧收据格式。
PLATFORMS = ('linux/amd64', 'linux/arm64')
LEGACY_PLATFORMS = ('linux/amd64',)
# 构建工具镜像固定摘要：BuildKit 容器驱动负责多平台导出，binfmt 只为运行阶段的 RUN 指令注册 arm64 模拟器；
# Go 二进制由私库脚本交叉编译，不在模拟器中编译。
BUILDKIT_IMAGE = 'docker.io/moby/buildkit:v0.35.2@sha256:806a47f64ca083ba5729962932a9a5221cce2caf09948e20e671161835091f0c'
BINFMT_IMAGE = 'docker.io/tonistiigi/binfmt:qemu-v10.2.3@sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0'
# 与工作流 docker/setup-buildx-action 固定的版本一致；多架构构建在私有 DOCKER_CONFIG 下也必须使用它。
BUILDX_VERSION = 'v0.20.1'
# ELF e_machine：x86-64 为 62，AArch64 为 183。
ELF_MACHINES = {'linux/amd64': 62, 'linux/arm64': 183}


# 推送前的网络步骤（读源码、读私库标签、拉基础镜像、编译）遇到偶发网络故障时重试。
RETRY_ATTEMPTS = 2  # 总共最多 2 次：失败后只再试 1 次
RETRY_WAIT_SECONDS = 30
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
    run(['docker', 'push', reference], env=env, timeout=20 * 60)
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
    """由固定源码决定整批平台：声明了 CI_IMAGE_PLATFORMS 的源码必须是完整双架构，部分声明一律拒绝。"""
    declared = getattr(catalog, 'CI_IMAGE_PLATFORMS', None)
    if declared is None:
        return LEGACY_PLATFORMS
    if tuple(declared) != PLATFORMS or not callable(getattr(catalog, 'parse_platforms', None)):
        raise ValueError('SOURCE_PLATFORM_CONTRACT_INVALID')
    return PLATFORMS


def planned_platforms(catalog):
    """构建任务重新读取固定源码的平台声明，必须与计划阶段输出一致，避免同批出现单双架构混合。"""
    platforms = source_platforms(catalog)
    if ','.join(platforms) != os.environ.get('EXPECTED_PLATFORMS', ''):
        raise ValueError('PLATFORM_PLAN_MISMATCH')
    return platforms


def elf_machine(path):
    header = path.read_bytes()[:20]
    # 64 位小端 ELF 可执行文件或位置无关可执行文件。
    if len(header) < 20 or header[:4] != b'\x7fELF' or header[4] != 2 or header[5] != 1 or int.from_bytes(header[16:18], 'little') not in (2, 3):
        raise ValueError('ARTIFACT_ELF_INVALID')
    return int.from_bytes(header[18:20], 'little')


def verify_platform_artifacts(output, metadata, platforms):
    """后端上下文必须为每个平台各带一个对应架构的二进制，并与上下文元数据中的摘要一致。"""
    expected = metadata.get('binary_sha256_by_platform')
    if metadata.get('platforms') != list(platforms) or not isinstance(expected, dict) or set(expected) != set(platforms):
        raise ValueError('ARTIFACT_PLATFORMS_INVALID')
    for platform in platforms:
        folder = output / 'context/artifacts' / platform.split('/', 1)[1]
        files = [path for path in folder.iterdir()] if folder.is_dir() and not folder.is_symlink() else []
        if len(files) != 1 or files[0].is_symlink() or not files[0].is_file():
            raise ValueError('ARTIFACT_PLATFORMS_INVALID')
        if hashlib.sha256(files[0].read_bytes()).hexdigest() != expected[platform] or elf_machine(files[0]) != ELF_MACHINES[platform]:
            raise ValueError('ARTIFACT_ARCHITECTURE_MISMATCH')


def prepare_multiarch_builder(name, env):
    """注册 arm64 模拟器并创建固定版本的 BuildKit 容器构建器；构建器状态放在本任务私有的 DOCKER_CONFIG 下。"""
    pin_buildx(env)
    remove_builder(name, env)
    run(['docker', 'run', '--privileged', '--rm', BINFMT_IMAGE, '--install', 'arm64'], env=env, timeout=5 * 60, show_error=True)
    handler = Path('/proc/sys/fs/binfmt_misc/qemu-aarch64')
    lines = handler.read_text().splitlines() if handler.is_file() else []
    # F 标志让解释器在注册时固定打开，BuildKit 容器内无需看到宿主路径；缺少时 arm64 RUN 会失败。
    flags = next((line.split(':', 1)[1].strip() for line in lines if line.startswith('flags:')), '')
    if lines[:1] != ['enabled'] or 'F' not in flags:
        raise ValueError('BINFMT_ARM64_UNAVAILABLE')
    run(['docker', 'buildx', 'create', '--name', name, '--driver', 'docker-container', '--driver-opt', 'image=' + BUILDKIT_IMAGE, '--bootstrap'], env=env, timeout=5 * 60, show_error=True)


def pin_buildx(env, home=None):
    """私有 DOCKER_CONFIG 不会继承 ~/.docker/cli-plugins；链接工作流已安装的固定 buildx 并核对版本，不使用 Runner 自带版本。"""
    source = Path(home or Path.home()) / '.docker/cli-plugins/docker-buildx'
    if not source.is_file():
        raise ValueError('BUILDX_PINNED_UNAVAILABLE')
    plugins = Path(env['DOCKER_CONFIG']) / 'cli-plugins'
    plugins.mkdir(parents=True, exist_ok=True)
    target = plugins / 'docker-buildx'
    if not target.exists():
        target.symlink_to(source.resolve())
    version = run(['docker', 'buildx', 'version'], env=env, timeout=60).decode().split()
    if len(version) < 2 or version[1] != BUILDX_VERSION:
        raise ValueError('BUILDX_PINNED_VERSION_MISMATCH')


def remove_builder(name, env):
    """清理本任务的构建器；不存在时忽略，供重试与收尾使用。"""
    subprocess.run(['docker', 'buildx', 'rm', '--force', name], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def multiarch_build(name, platforms, context, env, reference=None, metadata_file=None):
    """不推送时只把多平台结果留在构建器缓存；推送时复用缓存并以一个索引发布。不生成额外证明清单，保持索引只含两个平台。"""
    command = ['docker', 'buildx', 'build', '--builder', name, '--platform', ','.join(platforms), '--provenance=false', '--sbom=false']
    if reference:
        command += ['--tag', reference, '--push', '--metadata-file', str(metadata_file)]
    run(command + [str(context)], env=env, timeout=40 * 60)


def pushed_digest(metadata_file):
    value = json.loads(Path(metadata_file).read_text()).get('containerimage.digest')
    if not isinstance(value, str) or not re.fullmatch('sha256:[0-9a-f]{64}', value):
        raise ValueError('GHCR_PUSH_DIGEST_INVALID')
    return value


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
    fetch_deploy_manifest(env)


def fetch_deploy_manifest(env):
    """读取 Fleet 部署分支上的受管清单。

    只有 ls-remote 成功且确认分支不存在时才沿用主线清单；网络、认证等读取失败直接停止，
    不能把它们当作尚未迁移，否则迁移后会绑定冻结主线的旧策略代次。
    部署分支在独立的临时仓库中浅拉取，不改变源码仓库的浅克隆边界与主线历史核验。
    """
    remote = 'https://github.com/sdbcbt/CloudLinkPOS.git'
    refs = run(['git', 'ls-remote', '--heads', remote, 'refs/heads/' + DEPLOY_BRANCH], ROOT, env).decode().split()
    if not refs:
        print('::warning::Fleet 部署分支尚未建立，发布策略使用主线清单')
        return
    if not re.fullmatch('[0-9a-f]{40}', refs[0]):
        raise ValueError('部署分支引用无效')
    with tempfile.TemporaryDirectory() as directory:
        run(['git', 'init', '--quiet', directory])
        run(['git', 'fetch', '--quiet', '--no-tags', '--depth=1', remote, refs[0]], directory, env)
        DEPLOY_MANIFEST.write_bytes(run(['git', 'show', 'FETCH_HEAD:' + MANIFEST], directory))


def manifest_policy(content):
    manifest = json.loads('\n'.join(row for row in content.splitlines() if not row.lstrip().startswith('#')))
    policy = manifest.get('releasePolicy')
    if not isinstance(policy, dict) or type(policy.get('grayRequired')) is not bool or type(policy.get('generation')) is not int or policy['generation'] < 1:
        raise ValueError('自动发布策略未初始化')
    return policy


def release_policy(main_content, deploy_content):
    """选取代次更高的发布策略。

    受管清单迁到部署分支前，主线是权威、部署分支由 grayconfig-api 滞后同步；迁移后部署分支是权威、主线清单冻结。
    策略每次修改都会递增 generation，取较高代次即为当前权威策略，迁移前后都不需要额外开关。
    """
    policy = manifest_policy(main_content)
    if deploy_content is not None:
        deployed = manifest_policy(deploy_content)
        if deployed['generation'] > policy['generation']:
            policy = deployed
    return policy


def deploy_manifest():
    if not DEPLOY_MANIFEST.exists():
        return None
    return DEPLOY_MANIFEST.read_text()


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


def fresh_fleet_records():
    """在发布保护前重读 Fleet 分支，认证失败和缺失不得回退旧快照。"""
    credential = base64.b64encode(('x-access-token:' + os.environ['SOURCE_TOKEN']).encode()).decode()
    env = dict(os.environ, GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='http.https://github.com/.extraheader', GIT_CONFIG_VALUE_0='AUTHORIZATION: basic ' + credential)
    if DEPLOY_MANIFEST.exists():
        DEPLOY_MANIFEST.unlink()
    fetch_deploy_manifest(env)
    if not DEPLOY_MANIFEST.exists():
        raise ValueError('FLEET_DEPLOY_BRANCH_REQUIRED')
    return fleet_records(DEPLOY_MANIFEST.read_text())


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


def build(service):
    global STAGE
    publisher = module('ghcr_publish', Path(__file__).with_name('ghcr-publish.py'))
    delivery = module('ghcr_delivery', Path(__file__).with_name('ghcr-delivery.py'))
    client = publisher.Registry()
    platforms = planned_platforms(module('source_catalog', ROOT / 'deploy/scripts/prepare-service-ci-context.py'))
    multi = platforms != LEGACY_PLATFORMS
    STAGE = '验证私有仓库与正式版本'
    print(STAGE, flush=True)

    def resolve_version():
        client.check_private_existing()
        records = fresh_fleet_records()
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
        if multi:
            STAGE = '核验固定官方基础镜像的双架构子镜像'
            print(STAGE, flush=True)
            base_helper.verify_platforms(base, platforms)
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
        run([sys.executable, 'deploy/scripts/' + script, '--repo-root', str(ROOT), '--output-dir', str(output), '--release-tag', '' if service == 'admin' else version, '--release-source', 'manual', '--source-sha', os.environ['SOURCE_SHA'], '--build-number', os.environ['GITHUB_RUN_NUMBER'], '--run-attempt', os.environ['GITHUB_RUN_ATTEMPT'], '--image-repository', IMAGE, '--base-image', base, *extra, *(['--platforms', ','.join(platforms)] if multi else [])], ROOT)
        if service == 'admin':
            stamp_admin_version(output, version)
        metadata = json.loads((output / 'release.json').read_text())
        if multi:
            STAGE = '核验各架构构建制品'
            print(STAGE, flush=True)
            if metadata.get('platform') != ','.join(platforms):
                raise ValueError('ARTIFACT_PLATFORMS_INVALID')
            if service != 'admin':
                verify_platform_artifacts(output, metadata, platforms)
        env = dict(os.environ, DOCKER_CONFIG=str(folder / 'docker'))
        builder = 'clp-' + os.environ.get('GITHUB_RUN_ID', 'local') + '-' + os.environ.get('GITHUB_RUN_ATTEMPT', '1')
        STAGE = '编译正式镜像'
        print(STAGE, flush=True)
        if multi:
            retry('准备多架构构建器', lambda: prepare_multiarch_builder(builder, env))
            retry(STAGE, lambda: multiarch_build(builder, platforms, output / 'context', env))
        else:
            retry(STAGE, lambda: run(['docker', 'build', '--platform', 'linux/amd64', '-t', 'local-fullbuild:build', str(output / 'context')]))
        # 仅将版本号推送到注册表，不使用上下文 SHA 标签。
        client.reject_existing_tags([version])
        run(['docker', 'login', REGISTRY, '-u', os.environ['GITHUB_ACTOR'], '--password-stdin'], env=env, data=os.environ['GITHUB_TOKEN'].encode())
        children = None
        try:
            STAGE = '发布并回读固定版本'
            print(STAGE, flush=True)
            if multi:
                # 同一缓存结果一次推送为索引；任一平台失败都不会产生版本标签。
                multiarch_build(builder, platforms, output / 'context', env, ORIGIN_IMAGE + ':' + version, folder / 'push-metadata.json')
                digest = pushed_digest(folder / 'push-metadata.json')
                raw, children = client.verify_platform_image(version, digest, platforms)
            else:
                digest = push_image(client, version, folder, env)
                raw = client.verify_image(version, digest)
            origin_evidence = client.prove_private(digest)
            STAGE = '通过生产域名回读原始镜像'
            evidence = delivery.verify(version, digest, raw, platforms if multi else None)
        finally:
            run(['docker', 'logout', REGISTRY], env=env)
            if multi:
                remove_builder(builder, env)
        receipt = {'schema': 'cloudlinkpos.public-full-build/v1', 'sourceRepository': 'sdbcbt/CloudLinkPOS', 'sourceSHA': os.environ['SOURCE_SHA'], 'buildRepository': os.environ['GITHUB_REPOSITORY'], 'workflowSHA': os.environ['GITHUB_SHA'], 'runID': os.environ['GITHUB_RUN_ID'], 'attempt': os.environ['GITHUB_RUN_ATTEMPT'], 'service': service, 'repository': IMAGE, 'tag': version, 'digest': digest, 'privateEvidence': evidence, 'origin': {'repository': ORIGIN_IMAGE, 'digest': digest, 'privateEvidence': origin_evidence}, 'tagPolicy': 'version-and-latest-v1', 'metadataSHA256': hashlib.sha256((output / 'release.json').read_bytes()).hexdigest()}
        if children:
            # 多架构收据额外记录两个平台的子清单摘要；正式部署仍使用索引摘要 digest。
            receipt['platforms'] = dict(sorted(children.items()))
        dest = Path('receipts')
        dest.mkdir(exist_ok=True)
        (dest / (service + '.json')).write_text(json.dumps(receipt, indent=2) + '\n')
        print(service + ' ' + version + ' ' + digest + (' ' + json.dumps(receipt['platforms'], sort_keys=True) if children else ''))


def main():
    global STAGE
    if sys.argv[1] == 'checkout':
        checkout()
    elif sys.argv[1] == 'plan':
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
            out.write('platforms=' + ','.join(platforms) + '\n')
        if os.environ.get('PUBLISH_RECEIPTS') == 'true':
            policy = release_policy((ROOT / MANIFEST).read_text(), deploy_manifest())
            # explicit：补建指定服务，只代表部分服务，不能作为该源码提交的整批 PR 收据。
            plan = {'schema': 'cloudlinkpos.public-source-plan/v1', 'sourceSHA': os.environ['SOURCE_SHA'], 'beforeSHA': before, 'expectedServices': names, 'publicationPolicy': policy, 'selection': 'explicit' if selected not in ('all', 'changed') else selected}
            if platforms != LEGACY_PLATFORMS:
                plan['imagePlatforms'] = list(platforms)
            Path('source-build-plan.json').write_text(json.dumps(plan, indent=2) + '\n')
    else:
        build(os.environ['BUILD_SERVICE'])


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        # 只输出异常类别与本仓库/发布脚本定义的固定原因文本，便于区分网络、协议与核验失败。
        category = str(error) if isinstance(error, ValueError) and re.fullmatch('[A-Z_0-9]{3,80}', str(error)) else 'BUILD_STAGE_FAILED'
        print('::error::全量构建停止于：' + STAGE + '（' + type(error).__name__ + '/' + category + '）', file=sys.stderr)
        sys.exit(1)
