"""覆盖 linux/amd64 + linux/arm64 双架构正式镜像：平台声明、制品架构、索引、生产入口实证、收据与 latest 兼容。"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


BUILD = load('full_build', 'full-build.py')
GHCR = load('ghcr_publish', 'ghcr-publish.py')
DELIVERY = load('delivery', 'ghcr-delivery.py')
PUBLISH = load('publish_receipts', 'publish-receipts.py')
BASE = load('public_base', 'pull-ci-base-image.py')
PLATFORMS = ('linux/amd64', 'linux/arm64')
OCI_MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
OCI_INDEX = 'application/vnd.oci.image.index.v1+json'


def sha(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


def config(platform, version='user-api-v1.2.4'):
    os_name, architecture = platform.split('/')
    return json.dumps({'os': os_name, 'architecture': architecture, 'config': {'Labels': {'io.cloudlinkpos.release-tag': version}}}).encode()


def child(platform, version='user-api-v1.2.4'):
    raw_config = config(platform, version)
    layer = 'sha256:' + ('1' if platform.endswith('amd64') else '2') * 64
    raw = json.dumps({'schemaVersion': 2, 'mediaType': OCI_MANIFEST, 'config': {'digest': sha(raw_config), 'size': len(raw_config)}, 'layers': [{'digest': layer, 'size': 10}]}).encode()
    return raw, raw_config, layer


def index(children, extra=()):
    entries = [{'mediaType': OCI_MANIFEST, 'digest': sha(raw), 'size': len(raw), 'platform': {'os': platform.split('/')[0], 'architecture': platform.split('/')[1]}} for platform, raw in children]
    raw = json.dumps({'schemaVersion': 2, 'mediaType': OCI_INDEX, 'manifests': entries + list(extra)}).encode()
    return raw


class SourceContract(unittest.TestCase):
    def test_old_source_stays_single_amd64_and_new_source_must_declare_full_set(self):
        self.assertEqual(BUILD.source_platforms(SimpleNamespace()), ('linux/amd64',))
        declared = SimpleNamespace(CI_IMAGE_PLATFORMS=PLATFORMS, parse_platforms=lambda value: value)
        self.assertEqual(BUILD.source_platforms(declared), PLATFORMS)
        for value in (('linux/amd64',), ('linux/arm64',), ('linux/amd64', 'linux/arm64', 'linux/arm/v7')):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'SOURCE_PLATFORM_CONTRACT_INVALID'):
                BUILD.source_platforms(SimpleNamespace(CI_IMAGE_PLATFORMS=value, parse_platforms=lambda item: item))
        with self.assertRaisesRegex(ValueError, 'SOURCE_PLATFORM_CONTRACT_INVALID'):
            BUILD.source_platforms(SimpleNamespace(CI_IMAGE_PLATFORMS=PLATFORMS))

    def test_build_job_refuses_platform_set_different_from_plan(self):
        declared = SimpleNamespace(CI_IMAGE_PLATFORMS=PLATFORMS, parse_platforms=lambda value: value)
        for expected, catalog in (('linux/amd64', declared), ('linux/amd64,linux/arm64', SimpleNamespace()), ('', declared)):
            with self.subTest(expected=expected), patch.dict(os.environ, {'EXPECTED_PLATFORMS': expected}), self.assertRaisesRegex(ValueError, 'PLATFORM_PLAN_MISMATCH'):
                BUILD.planned_platforms(catalog)
        with patch.dict(os.environ, {'EXPECTED_PLATFORMS': 'linux/amd64,linux/arm64'}):
            self.assertEqual(BUILD.planned_platforms(declared), PLATFORMS)

    def test_plan_outputs_platforms_and_records_them_only_for_multiarch_batches(self):
        for declared, expected in ((SimpleNamespace(CI_IMAGE_PLATFORMS=PLATFORMS, parse_platforms=str), 'linux/amd64,linux/arm64'), (SimpleNamespace(), 'linux/amd64')):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                catalog = SimpleNamespace(SERVICES={'user-api': 'api/user'}, **vars(declared))
                output = Path(directory) / 'out'
                manifest = Path(directory) / 'manifest.yaml'
                manifest.write_text(json.dumps({'releasePolicy': {'grayRequired': False, 'generation': 2}}))
                env = {'GITHUB_OUTPUT': str(output), 'SOURCE_SERVICES': 'user-api', 'SOURCE_SHA': 'b' * 40, 'PUBLISH_RECEIPTS': 'true'}
                cwd = os.getcwd()
                os.chdir(directory)
                try:
                    with patch.dict(os.environ, env), patch.object(BUILD, 'module', return_value=catalog), patch.object(BUILD.sys, 'argv', ['full-build.py', 'plan']), patch.object(BUILD, 'ROOT', Path(directory)), patch.object(BUILD, 'MANIFEST', 'manifest.yaml'), patch.object(BUILD, 'deploy_manifest', return_value=None):
                        BUILD.main()
                    plan = json.loads((Path(directory) / 'source-build-plan.json').read_text())
                finally:
                    os.chdir(cwd)
                self.assertIn('platforms=' + expected + '\n', output.read_text())
                if expected == 'linux/amd64':
                    self.assertNotIn('imagePlatforms', plan)
                else:
                    self.assertEqual(plan['imagePlatforms'], list(PLATFORMS))


def elf(machine):
    return b'\x7fELF\x02\x01' + b'\0' * 10 + (2).to_bytes(2, 'little') + machine.to_bytes(2, 'little') + b'\0' * 40


class Artifacts(unittest.TestCase):
    def prepare(self, directory, machines):
        output = Path(directory)
        digests = {}
        for platform, machine in machines.items():
            folder = output / 'context/artifacts' / platform.split('/')[1]
            folder.mkdir(parents=True)
            (folder / 'user').write_bytes(elf(machine))
            digests[platform] = hashlib.sha256(elf(machine)).hexdigest()
        return output, {'platforms': list(PLATFORMS), 'binary_sha256_by_platform': digests}

    def test_each_platform_needs_matching_elf_architecture_and_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            output, metadata = self.prepare(directory, {'linux/amd64': 62, 'linux/arm64': 183})
            BUILD.verify_platform_artifacts(output, metadata, PLATFORMS)
            bad = dict(metadata, binary_sha256_by_platform=dict(metadata['binary_sha256_by_platform'], **{'linux/arm64': '0' * 64}))
            with self.assertRaisesRegex(ValueError, 'ARTIFACT_ARCHITECTURE_MISMATCH'):
                BUILD.verify_platform_artifacts(output, bad, PLATFORMS)
            with self.assertRaisesRegex(ValueError, 'ARTIFACT_PLATFORMS_INVALID'):
                BUILD.verify_platform_artifacts(output, dict(metadata, platforms=['linux/amd64']), PLATFORMS)
        with tempfile.TemporaryDirectory() as directory:
            # arm64 目录误放了 x86-64 二进制。
            output, metadata = self.prepare(directory, {'linux/amd64': 62, 'linux/arm64': 62})
            with self.assertRaisesRegex(ValueError, 'ARTIFACT_ARCHITECTURE_MISMATCH'):
                BUILD.verify_platform_artifacts(output, metadata, PLATFORMS)
        with tempfile.TemporaryDirectory() as directory:
            output, metadata = self.prepare(directory, {'linux/amd64': 62})
            with self.assertRaisesRegex(ValueError, 'ARTIFACT_PLATFORMS_INVALID'):
                BUILD.verify_platform_artifacts(output, dict(metadata, binary_sha256_by_platform=dict(metadata['binary_sha256_by_platform'], **{'linux/arm64': '0' * 64})), PLATFORMS)

    def test_multiarch_build_pins_tools_and_omits_attestation_entries(self):
        calls = []
        with patch.object(BUILD, 'run', lambda args, **kw: calls.append(args)):
            BUILD.multiarch_build('b', PLATFORMS, Path('/ctx'), {})
            BUILD.multiarch_build('b', PLATFORMS, Path('/ctx'), {}, 'ghcr.io/sdbcbt/cloudlinkpos:user-api-v1.2.4', Path('/m.json'))
        self.assertNotIn('--push', calls[0])
        self.assertIn('--push', calls[1])
        for command in calls:
            self.assertEqual(command[command.index('--platform') + 1], 'linux/amd64,linux/arm64')
            self.assertIn('--provenance=false', command)
            self.assertIn('--sbom=false', command)
        self.assertRegex(BUILD.BUILDKIT_IMAGE, r'@sha256:[0-9a-f]{64}$')
        self.assertRegex(BUILD.BINFMT_IMAGE, r'@sha256:[0-9a-f]{64}$')

    def test_private_docker_config_uses_workflow_pinned_buildx(self):
        with tempfile.TemporaryDirectory() as directory:
            home, config = Path(directory) / 'home', Path(directory) / 'docker'
            env = {'DOCKER_CONFIG': str(config)}
            with self.assertRaisesRegex(ValueError, 'BUILDX_PINNED_UNAVAILABLE'):
                BUILD.pin_buildx(env, home)
            plugin = home / '.docker/cli-plugins/docker-buildx'
            plugin.parent.mkdir(parents=True)
            plugin.write_text('#!/bin/sh\n')
            with patch.object(BUILD, 'run', return_value=b'github.com/docker/buildx v0.20.1 de56a3c\n'):
                BUILD.pin_buildx(env, home)
            self.assertEqual((config / 'cli-plugins/docker-buildx').resolve(), plugin.resolve())
            with patch.object(BUILD, 'run', return_value=b'github.com/docker/buildx v0.30.0 abc\n'), self.assertRaisesRegex(ValueError, 'BUILDX_PINNED_VERSION_MISMATCH'):
                BUILD.pin_buildx(env, home)

    def test_arm64_emulator_must_be_enabled_with_fixed_interpreter(self):
        class Handler:
            def __init__(self, text):
                self.text = text
            def is_file(self):
                return self.text is not None
            def read_text(self):
                return self.text
        for text, ok in (('enabled\ninterpreter /usr/bin/qemu-aarch64\nflags: POCF\n', True), ('enabled\nflags: OC\n', False), ('disabled\nflags: F\n', False), (None, False)):
            with self.subTest(text=text), patch.object(BUILD, 'pin_buildx'), patch.object(BUILD, 'remove_builder'), patch.object(BUILD, 'run') as run, patch.object(BUILD, 'Path', side_effect=lambda value: Handler(text)):
                if ok:
                    BUILD.prepare_multiarch_builder('b', {})
                    self.assertIn('--bootstrap', run.call_args_list[-1].args[0])
                else:
                    with self.assertRaisesRegex(ValueError, 'BINFMT_ARM64_UNAVAILABLE'):
                        BUILD.prepare_multiarch_builder('b', {})

    def test_pushed_digest_comes_from_buildx_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'm.json'
            path.write_text(json.dumps({'containerimage.digest': 'sha256:' + 'a' * 64}))
            self.assertEqual(BUILD.pushed_digest(path), 'sha256:' + 'a' * 64)
            path.write_text(json.dumps({'containerimage.digest': 'sha256:short'}))
            with self.assertRaisesRegex(ValueError, 'GHCR_PUSH_DIGEST_INVALID'):
                BUILD.pushed_digest(path)


class Index(unittest.TestCase):
    def setUp(self):
        self.children = {platform: child(platform) for platform in PLATFORMS}
        self.raw = index([(platform, value[0]) for platform, value in self.children.items()])

    def test_accept_covers_index_so_existing_multiarch_versions_are_never_overwritten(self):
        for media in GHCR.INDEX_TYPES + GHCR.MANIFEST_TYPES:
            self.assertIn(media, GHCR.ACCEPT)

    def test_index_must_hold_exactly_amd64_and_arm64(self):
        manifest = json.loads(self.raw)
        self.assertEqual(set(GHCR.index_children(manifest, PLATFORMS)), set(PLATFORMS))
        missing = dict(manifest, manifests=manifest['manifests'][:1])
        attestation = dict(manifest, manifests=manifest['manifests'] + [{'mediaType': OCI_MANIFEST, 'digest': 'sha256:' + '3' * 64, 'size': 5, 'platform': {'os': 'unknown', 'architecture': 'unknown'}}])
        duplicate = dict(manifest, manifests=[manifest['manifests'][0], manifest['manifests'][0]])
        armv7 = dict(manifest, manifests=[manifest['manifests'][0], dict(manifest['manifests'][1], platform={'os': 'linux', 'architecture': 'arm', 'variant': 'v7'})])
        nested = dict(manifest, manifests=[manifest['manifests'][0], dict(manifest['manifests'][1], mediaType=OCI_INDEX)])
        for value in (missing, attestation, duplicate, armv7, nested, {'schemaVersion': 2, 'mediaType': OCI_MANIFEST}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'OCI_PLATFORM_INDEX_INVALID'):
                GHCR.index_children(value, PLATFORMS)

    def test_registry_reads_every_child_by_digest(self):
        stored = {sha(self.raw): self.raw, 'user-api-v1.2.4': self.raw, **{sha(raw): raw for raw, _, _ in self.children.values()}}
        with patch.object(GHCR.Registry, 'manifest', side_effect=lambda reference: stored[reference]) as manifest:
            raw, children = GHCR.Registry().verify_platform_image('user-api-v1.2.4', sha(self.raw), PLATFORMS)
        self.assertEqual(raw, self.raw)
        self.assertEqual(children, {platform: sha(value[0]) for platform, value in self.children.items()})
        self.assertEqual(manifest.call_count, 3)

    def test_latest_config_is_read_from_single_manifest_or_amd64_child(self):
        legacy, _, _ = child('linux/amd64')
        self.assertEqual(GHCR.config_digest(None, legacy), json.loads(legacy)['config']['digest'])
        amd64 = self.children['linux/amd64'][0]
        client = SimpleNamespace(verify_image=lambda reference, digest: amd64 if reference == digest == sha(amd64) else None)
        self.assertEqual(GHCR.config_digest(client, self.raw), json.loads(amd64)['config']['digest'])


class Delivery(unittest.TestCase):
    def setUp(self):
        self.children = {platform: child(platform) for platform in PLATFORMS}
        self.raw = index([(platform, value[0]) for platform, value in self.children.items()])
        self.digest = sha(self.raw)

    def responder(self, configs=None, anonymous=401):
        configs = configs or {}
        manifests = {self.digest: self.raw, 'user-api-v1.2.4': self.raw, **{sha(raw): raw for raw, _, _ in self.children.values()}}
        blobs = {}
        for platform, (raw, raw_config, layer) in self.children.items():
            blobs[sha(raw_config)] = configs.get(platform, raw_config)
            blobs[layer] = b'0' * 10

        def request(path, method='GET', token=None):
            kind, reference = path.split('/')[1:]
            if kind == 'manifests':
                if token is None:
                    return anonymous, {}, b''
                raw = manifests[reference]
                return 200, {'Docker-Content-Digest': sha(raw) if reference.startswith('sha256:') else self.digest}, raw
            body = blobs[reference]
            if method == 'HEAD':
                return 200, {'Docker-Content-Digest': reference, 'Content-Length': str(len(body))}, b''
            return 200, {}, body
        return request

    def test_production_entry_proves_both_architectures(self):
        with patch.object(DELIVERY.SOURCE, 'pull_token', return_value='oidc'), patch.object(DELIVERY, 'request', side_effect=self.responder()) as request:
            evidence = DELIVERY.verify('user-api-v1.2.4', self.digest, self.raw, PLATFORMS)
        self.assertEqual(evidence, {'authenticated_read': True, 'anonymous_pull_denied': True, 'image_digest': self.digest})
        paths = [entry.args[0] for entry in request.call_args_list]
        for raw, raw_config, layer in self.children.values():
            self.assertIn('/manifests/' + sha(raw), paths)
            self.assertIn('/blobs/' + sha(raw_config), paths)
            self.assertIn('/blobs/' + layer, paths)

    def test_wrong_architecture_or_version_in_child_config_fails(self):
        # 配置内容被替换后摘要不符，或摘要相符但版本标签不同，都不能作为该架构的实证。
        for changed in (config('linux/amd64'), config('linux/arm64', 'user-api-v1.2.3')):
            with self.subTest(changed=changed), patch.object(DELIVERY.SOURCE, 'pull_token', return_value='oidc'), patch.object(DELIVERY, 'request', side_effect=self.responder({'linux/arm64': changed})):
                with self.assertRaisesRegex(ValueError, 'OCI_PLATFORM_CONFIG_UNVERIFIED|OCI_PLATFORM_CONFIG_MISMATCH'):
                    DELIVERY.verify('user-api-v1.2.4', self.digest, self.raw, PLATFORMS)

    def test_config_mismatch_is_detected_even_with_matching_digest(self):
        # 子配置声明 amd64 但被放在 arm64 位置：构造一个摘要正确、平台错误的 arm64 子清单。
        amd_config = config('linux/amd64')
        raw = json.dumps({'schemaVersion': 2, 'mediaType': OCI_MANIFEST, 'config': {'digest': sha(amd_config), 'size': len(amd_config)}, 'layers': [{'digest': 'sha256:' + '2' * 64, 'size': 10}]}).encode()
        self.children['linux/arm64'] = (raw, amd_config, 'sha256:' + '2' * 64)
        self.raw = index([(platform, value[0]) for platform, value in self.children.items()])
        self.digest = sha(self.raw)
        with patch.object(DELIVERY.SOURCE, 'pull_token', return_value='oidc'), patch.object(DELIVERY, 'request', side_effect=self.responder()):
            with self.assertRaisesRegex(ValueError, 'OCI_PLATFORM_CONFIG_MISMATCH'):
                DELIVERY.verify('user-api-v1.2.4', self.digest, self.raw, PLATFORMS)

    def test_single_platform_batch_rejects_index(self):
        with patch.object(DELIVERY.SOURCE, 'pull_token', return_value='oidc'), patch.object(DELIVERY, 'request', side_effect=self.responder()):
            with self.assertRaisesRegex(ValueError, 'OCI_PLATFORM_INDEX_UNEXPECTED'):
                DELIVERY.verify('user-api-v1.2.4', self.digest, self.raw)

    def batch(self, folder, env, platforms):
        item = {'service': 'user-api', 'tag': 'user-api-v1.2.4', 'digest': self.digest, 'sourceSHA': 's', 'schema': 'cloudlinkpos.public-full-build/v1', 'runID': '1', 'attempt': '1', 'workflowSHA': 'w'}
        if platforms is not None:
            item['platforms'] = platforms
        (folder / 'user-api.json').write_text(json.dumps(item))
        return DELIVERY.verify_batch(folder, env)

    def test_latest_is_promoted_only_when_every_receipt_matches_batch_platforms(self):
        env = {'SOURCE_SHA': 's', 'GITHUB_SHA': 'w', 'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '1', 'EXPECTED_MATRIX': json.dumps({'include': [{'service': 'user-api'}]})}
        both = {platform: sha(value[0]) for platform, value in self.children.items()}
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            self.assertEqual(len(list(self.batch(folder, dict(env, EXPECTED_PLATFORMS='linux/amd64,linux/arm64'), both))), 1)
            self.assertEqual(len(list(self.batch(folder, env, None))), 1)
            for expected, platforms in (('linux/amd64,linux/arm64', None), ('linux/amd64,linux/arm64', {'linux/amd64': both['linux/amd64']}), ('linux/amd64,linux/arm64', dict(both, **{'linux/arm64': self.digest})), ('linux/amd64', both)):
                with self.subTest(expected=expected, platforms=platforms), self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_BATCH_INVALID'):
                    self.batch(folder, dict(env, EXPECTED_PLATFORMS=expected), platforms)
            with self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_PLATFORMS_INVALID'):
                self.batch(folder, dict(env, EXPECTED_PLATFORMS='linux/arm64'), both)

    def test_newer_index_latest_is_compared_through_amd64_child(self):
        amd64, amd_config, _ = self.children['linux/amd64']
        newer = config('linux/amd64', 'user-api-v1.2.9')
        self.children['linux/amd64'] = (json.dumps({'schemaVersion': 2, 'mediaType': OCI_MANIFEST, 'config': {'digest': sha(newer), 'size': len(newer)}, 'layers': []}).encode(), newer, None)
        latest_raw = index([(platform, value[0]) for platform, value in self.children.items()])
        current = self.raw
        client = SimpleNamespace(verify_image=lambda reference, digest: self.children['linux/amd64'][0] if reference == digest == sha(self.children['linux/amd64'][0]) else current)
        with patch.object(DELIVERY.SOURCE.GHCR, 'Registry', return_value=client), patch.object(DELIVERY, 'latest_manifest', return_value=(sha(latest_raw), latest_raw)), patch.object(DELIVERY, 'request', return_value=(200, {}, newer)):
            self.assertEqual(DELIVERY.prepare_promotion(('user-api', 'user-api-v1.2.4', self.digest), 'oidc'), ('user-api', None, 'user-api-v1.2.9', sha(latest_raw)))


    def test_single_platform_rebuild_never_replaces_multiarch_latest(self):
        legacy, _, _ = child('linux/amd64', 'user-api-v1.2.99')
        latest_raw = self.raw
        client = SimpleNamespace(verify_image=lambda reference, digest: legacy)
        with patch.object(DELIVERY.SOURCE.GHCR, 'Registry', return_value=client), patch.object(DELIVERY, 'latest_manifest', return_value=(sha(latest_raw), latest_raw)), patch.object(DELIVERY, 'request') as request:
            self.assertEqual(DELIVERY.prepare_promotion(('user-api', 'user-api-v1.2.99', sha(legacy)), 'oidc')[1], None)
        request.assert_not_called()


class Receipts(unittest.TestCase):
    def execute(self, plan_platforms, receipt_platforms, expected):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {'GITHUB_SHA': 'c' * 40, 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2', 'EXPECTED_PLATFORMS': expected}
            plan = {'schema': 'cloudlinkpos.public-source-plan/v1', 'sourceSHA': 'b' * 40, 'beforeSHA': 'a' * 40, 'expectedServices': ['user-api'], 'publicationPolicy': {'grayRequired': False, 'generation': 1}}
            if plan_platforms is not None:
                plan['imagePlatforms'] = plan_platforms
            digest = 'sha256:' + 'd' * 64
            evidence = {'authenticated_read': True, 'anonymous_pull_denied': True, 'image_digest': digest}
            receipt = {'schema': 'cloudlinkpos.public-full-build/v1', 'sourceRepository': 'sdbcbt/CloudLinkPOS', 'sourceSHA': 'b' * 40, 'buildRepository': PUBLISH.REPO, 'workflowSHA': env['GITHUB_SHA'], 'runID': '123', 'attempt': '2', 'service': 'user-api', 'repository': PUBLISH.IMAGE, 'tag': 'user-api-v1.2.4', 'digest': digest, 'tagPolicy': 'version-and-latest-v1', 'metadataSHA256': 'e' * 64, 'privateEvidence': evidence, 'origin': {'repository': 'ghcr.io/sdbcbt/cloudlinkpos', 'digest': digest, 'privateEvidence': evidence}}
            if receipt_platforms is not None:
                receipt['platforms'] = receipt_platforms
            (root / 'source-build-plan.json').write_text(json.dumps(plan))
            (root / 'user-api.json').write_text(json.dumps(receipt))
            return PUBLISH.build_batch(root, env)

    def test_multiarch_receipts_publish_child_digests_and_legacy_stays_unchanged(self):
        both = {'linux/amd64': 'sha256:' + '1' * 64, 'linux/arm64': 'sha256:' + '2' * 64}
        batch = self.execute(list(PLATFORMS), both, 'linux/amd64,linux/arm64')
        self.assertEqual(batch['imagePlatforms'], list(PLATFORMS))
        self.assertEqual(batch['receipts'][0]['platforms'], both)
        legacy = self.execute(None, None, '')
        self.assertNotIn('imagePlatforms', legacy)
        self.assertNotIn('platforms', legacy['receipts'][0])
        for plan_platforms, receipt_platforms, expected in (
                (list(PLATFORMS), None, 'linux/amd64,linux/arm64'),
                (list(PLATFORMS), {'linux/amd64': both['linux/amd64']}, 'linux/amd64,linux/arm64'),
                (list(PLATFORMS), dict(both, **{'linux/arm64': 'sha256:' + 'd' * 64}), 'linux/amd64,linux/arm64'),
                (list(PLATFORMS), dict(both, **{'linux/arm/v7': 'sha256:' + '3' * 64}), 'linux/amd64,linux/arm64'),
                (list(PLATFORMS), both, 'linux/amd64'),
                (None, both, ''),
                (['linux/arm64'], both, 'linux/amd64,linux/arm64')):
            with self.subTest(plan=plan_platforms, receipt=receipt_platforms, expected=expected), self.assertRaises(ValueError):
                self.execute(plan_platforms, receipt_platforms, expected)


class BaseImage(unittest.TestCase):
    def test_fixed_parent_index_must_offer_each_platform_child(self):
        amd = {'mediaType': OCI_MANIFEST, 'digest': 'sha256:' + '1' * 64, 'platform': {'os': 'linux', 'architecture': 'amd64'}}
        arm = {'mediaType': OCI_MANIFEST, 'digest': 'sha256:' + '2' * 64, 'platform': {'os': 'linux', 'architecture': 'arm64', 'variant': 'v8'}}

        def run(manifests, configs):
            raw = json.dumps({'schemaVersion': 2, 'mediaType': OCI_INDEX, 'manifests': manifests}).encode()
            image = 'public.ecr.aws/docker/library/alpine:3.22.1@' + sha(raw)
            calls = []

            def command(source, stage, args, timeout, stream=None):
                calls.append(args)
                if '--raw' in args:
                    return raw + b'\n'
                return json.dumps(configs[args[-1].split('@')[1]]).encode()
            with patch.object(BASE, 'checked_command', side_effect=command), contextlib.redirect_stdout(io.StringIO()):
                BASE.verify_platforms(image, PLATFORMS)
            return calls
        good = {amd['digest']: {'os': 'linux', 'architecture': 'amd64'}, arm['digest']: {'os': 'linux', 'architecture': 'arm64'}}
        self.assertEqual(len(run([amd, arm], good)), 3)
        with self.assertRaisesRegex(ValueError, 'BASE_PLATFORM_CHILD_INVALID'):
            run([amd], good)
        with self.assertRaisesRegex(ValueError, 'BASE_PLATFORM_CHILD_INVALID'):
            run([amd, arm], dict(good, **{arm['digest']: {'os': 'linux', 'architecture': 'amd64'}}))
        with self.assertRaisesRegex(ValueError, 'BASE_PLATFORM_CHILD_INVALID'):
            run([amd, arm, dict(arm, digest='sha256:' + '3' * 64)], good)

    def test_parent_digest_mismatch_is_rejected(self):
        with patch.object(BASE, 'checked_command', return_value=b'{}'), self.assertRaisesRegex(ValueError, 'BASE_DIGEST_MISMATCH'):
            BASE.verify_platforms('public.ecr.aws/docker/library/alpine:3.22.1@sha256:' + 'a' * 64, PLATFORMS)
        with patch.object(BASE, 'checked_command', side_effect=RuntimeError('BASE_SOURCE_REQUEST_FAILED')), self.assertRaisesRegex(ValueError, 'BASE_INDEX_VERIFICATION_FAILED'):
            BASE.verify_platforms('public.ecr.aws/docker/library/alpine:3.22.1@sha256:' + 'a' * 64, PLATFORMS)


class Workflow(unittest.TestCase):
    def test_plan_platforms_reach_build_latest_and_receipts(self):
        content = (Path(__file__).parents[1] / '.github/workflows/full-version-build.yml').read_text()
        self.assertIn('platforms: ${{ steps.plan.outputs.platforms }}', content)
        self.assertEqual(content.count('EXPECTED_PLATFORMS: ${{ needs.plan.outputs.platforms }}'), 3)
        tests = (Path(__file__).parents[1] / '.github/workflows/full-build-tests.yml').read_text()
        self.assertIn('python3 ci/multiarch_test.py', tests)
        self.assertIn("'ci/multiarch_test.py'", tests)


if __name__ == '__main__':
    unittest.main()
