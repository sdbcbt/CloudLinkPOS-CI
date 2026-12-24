"""取消双架构后的单架构正式镜像：新构建只发 linux/amd64，历史多架构索引仍可读取、比较版本并被更新版本替换。"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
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
OCI_MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
OCI_INDEX = 'application/vnd.oci.image.index.v1+json'
BOTH = ('linux/amd64', 'linux/arm64')


def sha(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


def config(platform, version):
    os_name, architecture = platform.split('/')
    return json.dumps({'os': os_name, 'architecture': architecture, 'config': {'Labels': {'io.cloudlinkpos.release-tag': version}}}).encode()


def single(version, platform='linux/amd64'):
    raw_config = config(platform, version)
    raw = json.dumps({'schemaVersion': 2, 'mediaType': OCI_MANIFEST, 'config': {'digest': sha(raw_config), 'size': len(raw_config)}, 'layers': [{'digest': 'sha256:' + '1' * 64, 'size': 10}]}).encode()
    return raw, raw_config


def historical_index(version):
    """2026-12-13 双架构期间发布的历史索引。"""
    children = {platform: single(version, platform) for platform in BOTH}
    entries = [{'mediaType': OCI_MANIFEST, 'digest': sha(raw), 'size': len(raw), 'platform': {'os': 'linux', 'architecture': platform.split('/')[1]}} for platform, (raw, _) in children.items()]
    return json.dumps({'schemaVersion': 2, 'mediaType': OCI_INDEX, 'manifests': entries}).encode(), children


class SingleArchitecturePlan(unittest.TestCase):
    def test_sources_with_or_without_old_declaration_build_amd64_only(self):
        for catalog in (SimpleNamespace(), SimpleNamespace(CI_IMAGE_PLATFORMS=BOTH, parse_platforms=str), SimpleNamespace(CI_IMAGE_PLATFORMS=('linux/amd64',))):
            with self.subTest(catalog=catalog):
                self.assertEqual(BUILD.source_platforms(catalog), ('linux/amd64',))

    def test_build_job_stops_on_multiarch_or_missing_plan_output(self):
        for expected in ('linux/amd64,linux/arm64', ''):
            with self.subTest(expected=expected), patch.dict(os.environ, {'EXPECTED_PLATFORMS': expected}), self.assertRaisesRegex(ValueError, 'PLATFORM_PLAN_MISMATCH'):
                BUILD.planned_platforms(SimpleNamespace(CI_IMAGE_PLATFORMS=BOTH))
        with patch.dict(os.environ, {'EXPECTED_PLATFORMS': 'linux/amd64'}):
            self.assertEqual(BUILD.planned_platforms(SimpleNamespace(CI_IMAGE_PLATFORMS=BOTH)), ('linux/amd64',))

    def test_plan_outputs_amd64_and_never_records_image_platforms(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = SimpleNamespace(SERVICES={'user-api': 'api/user'}, CI_IMAGE_PLATFORMS=BOTH, parse_platforms=str)
            output = Path(directory) / 'out'
            snapshot = Path(directory) / 'manifest.yaml'
            snapshot.write_text(json.dumps({'releasePolicy': {'grayRequired': True, 'generation': 12, 'extra': 'internal'}}))
            env = {'GITHUB_OUTPUT': str(output), 'GITHUB_RUN_ATTEMPT': '1', 'SOURCE_SERVICES': 'user-api', 'SOURCE_SHA': 'b' * 40, 'PUBLISH_RECEIPTS': 'true'}
            cwd = os.getcwd()
            os.chdir(directory)
            try:
                with patch.dict(os.environ, env), patch.object(BUILD, 'module', return_value=catalog), patch.object(BUILD.sys, 'argv', ['full-build.py', 'plan']), patch.object(BUILD, 'ROOT', Path(directory)), patch.object(BUILD, 'DEPLOY_MANIFEST', snapshot):
                    BUILD.main()
                plan = json.loads((Path(directory) / 'source-build-plan.json').read_text())
            finally:
                os.chdir(cwd)
            self.assertIn('platforms=linux/amd64\n', output.read_text())
            self.assertNotIn('imagePlatforms', plan)
            self.assertEqual(plan['publicationPolicy'], {'grayRequired': True, 'generation': 12})
            outputs = dict(row.split('=', 1) for row in output.read_text().splitlines())
            self.assertEqual(json.loads(outputs['policy']), plan['publicationPolicy'])

    def test_build_uses_single_platform_docker_build_without_multiarch_tooling(self):
        source = Path(BUILD.__file__).read_text()
        self.assertIn("'docker', 'build', '--platform', 'linux/amd64'", source)
        for removed in ('--platforms', 'buildx', 'binfmt', 'linux/arm64'):
            self.assertNotIn(removed, source)


class HistoricalIndex(unittest.TestCase):
    def test_accept_still_covers_index_so_published_versions_are_never_overwritten(self):
        for media in GHCR.INDEX_TYPES + GHCR.MANIFEST_TYPES:
            self.assertIn(media, GHCR.ACCEPT)

    def test_latest_config_reads_single_manifest_or_amd64_child_of_historical_index(self):
        legacy, _ = single('user-api-v1.2.3')
        self.assertEqual(GHCR.config_digest(None, legacy), json.loads(legacy)['config']['digest'])
        raw, children = historical_index('user-api-v1.2.3')
        amd64 = children['linux/amd64'][0]
        client = SimpleNamespace(verify_image=lambda reference, digest: amd64 if reference == digest == sha(amd64) else None)
        self.assertEqual(GHCR.config_digest(client, raw), json.loads(amd64)['config']['digest'])

    def promote(self, new_version, latest_version):
        new_raw, _ = single(new_version)
        latest_raw, children = historical_index(latest_version)
        amd64_raw, amd64_config = children['linux/amd64']
        client = SimpleNamespace(verify_image=lambda reference, digest: amd64_raw if reference == digest == sha(amd64_raw) else new_raw)
        with patch.object(DELIVERY.SOURCE.GHCR, 'Registry', return_value=client), patch.object(DELIVERY, 'latest_manifest', return_value=(sha(latest_raw), latest_raw)), patch.object(DELIVERY, 'request', return_value=(200, {}, amd64_config)):
            return DELIVERY.prepare_promotion(('user-api', new_version, sha(new_raw)), 'oidc'), sha(new_raw), new_raw, sha(latest_raw)

    def test_newer_amd64_version_replaces_historical_multiarch_latest(self):
        result, digest, raw, previous = self.promote('user-api-v1.2.5', 'user-api-v1.2.4')
        self.assertEqual(result, ('user-api', digest, raw, previous))

    def test_older_or_same_version_never_overwrites_newer_latest(self):
        for latest in ('user-api-v1.2.5', 'user-api-v1.2.9'):
            with self.subTest(latest=latest):
                result, _, _, previous = self.promote('user-api-v1.2.5', latest)
                self.assertEqual(result, ('user-api', None, latest, previous))

    def test_failed_promotion_restores_historical_index_latest_with_index_media_type(self):
        previous_raw, _ = historical_index('user-api-v1.2.4')
        new_raw, _ = single('user-api-v1.2.5')
        stored = {sha(previous_raw): previous_raw, sha(new_raw): new_raw}
        writes = []

        def authenticated(path, data=None, method='GET', extra=None):
            reference = path.rsplit('/', 1)[1]
            if method == 'PUT':
                writes.append((reference, json.loads(data)['mediaType'], (extra or {}).get('Content-Type')))
                stored[reference] = data
                return 201, {}, b''
            return 200, {}, stored[reference]
        client = GHCR.Registry()
        with patch.object(client, 'authenticated', side_effect=authenticated), patch.object(DELIVERY.SOURCE.GHCR, 'Registry', return_value=client), \
                patch.object(DELIVERY, 'verify_manifest', side_effect=[ValueError('OCI_DELIVERY_READBACK_FAILED'), ValueError('OCI_DELIVERY_READBACK_FAILED'), None]), patch.object(DELIVERY.time, 'sleep'):
            with self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_READBACK_FAILED'):
                DELIVERY.promote(('user-api', sha(new_raw), new_raw, sha(previous_raw)), 'oidc')
        self.assertEqual(writes, [('user-api-latest', OCI_MANIFEST, OCI_MANIFEST), ('user-api-latest', OCI_INDEX, OCI_INDEX)])
        self.assertEqual(stored['user-api-latest'], previous_raw)

    def test_new_receipts_reject_index_and_platform_fields(self):
        raw, _ = historical_index('user-api-v1.2.4')

        def request(path, method='GET', token=None):
            return 200, {'Docker-Content-Digest': sha(raw)}, raw
        with patch.object(DELIVERY.SOURCE, 'pull_token', return_value='oidc'), patch.object(DELIVERY, 'request', side_effect=request), self.assertRaisesRegex(ValueError, 'OCI_PLATFORM_INDEX_UNEXPECTED'):
            DELIVERY.verify('user-api-v1.2.4', sha(raw), raw)
        env = {'SOURCE_SHA': 's', 'GITHUB_SHA': 'w', 'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '1', 'PLAN_ATTEMPT': '1', 'EXPECTED_MATRIX': json.dumps({'include': [{'service': 'user-api'}]})}
        item = {'service': 'user-api', 'tag': 'user-api-v1.2.4', 'digest': 'sha256:' + 'd' * 64, 'sourceSHA': 's', 'schema': 'cloudlinkpos.public-full-build/v1', 'runID': '1', 'attempt': '1', 'workflowSHA': 'w'}
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'user-api.json').write_text(json.dumps(item))
            self.assertEqual(len(list(DELIVERY.verify_batch(folder, dict(env, EXPECTED_PLATFORMS='linux/amd64')))), 1)
            self.assertEqual(len(list(DELIVERY.verify_batch(folder, env))), 1)
            with self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_PLATFORMS_INVALID'):
                DELIVERY.verify_batch(folder, dict(env, EXPECTED_PLATFORMS='linux/amd64,linux/arm64'))
            (folder / 'user-api.json').write_text(json.dumps(dict(item, platforms={'linux/amd64': 'sha256:' + '1' * 64})))
            with self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_BATCH_INVALID'):
                DELIVERY.verify_batch(folder, env)


class Receipts(unittest.TestCase):
    def execute(self, plan_extra=None, receipt_extra=None, expected='linux/amd64'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {'GITHUB_SHA': 'c' * 40, 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2', 'PLAN_ATTEMPT': '2', 'EXPECTED_PLATFORMS': expected}
            plan = {'schema': 'cloudlinkpos.public-source-plan/v1', 'sourceSHA': 'b' * 40, 'beforeSHA': 'a' * 40, 'expectedServices': ['user-api'], 'publicationPolicy': {'grayRequired': False, 'generation': 1}, **(plan_extra or {})}
            digest = 'sha256:' + 'd' * 64
            evidence = {'authenticated_read': True, 'anonymous_pull_denied': True, 'image_digest': digest}
            receipt = {'schema': 'cloudlinkpos.public-full-build/v1', 'sourceRepository': 'sdbcbt/CloudLinkPOS', 'sourceSHA': 'b' * 40, 'buildRepository': PUBLISH.REPO, 'workflowSHA': env['GITHUB_SHA'], 'runID': '123', 'attempt': '2', 'service': 'user-api', 'repository': PUBLISH.IMAGE, 'tag': 'user-api-v1.2.4', 'digest': digest, 'tagPolicy': 'version-and-latest-v1', 'metadataSHA256': 'e' * 64, 'privateEvidence': evidence, 'origin': {'repository': 'ghcr.io/sdbcbt/cloudlinkpos', 'digest': digest, 'privateEvidence': evidence}, **(receipt_extra or {})}
            (root / 'source-build-plan.json').write_text(json.dumps(plan))
            (root / 'user-api.json').write_text(json.dumps(receipt))
            return PUBLISH.build_batch(root, env)

    def test_single_platform_receipts_keep_original_format(self):
        for expected in ('linux/amd64', ''):
            batch = self.execute(expected=expected)
            self.assertNotIn('imagePlatforms', batch)
            self.assertNotIn('platforms', batch['receipts'][0])
        for plan_extra, receipt_extra, expected in (
                ({'imagePlatforms': list(BOTH)}, None, 'linux/amd64'),
                (None, {'platforms': {'linux/amd64': 'sha256:' + '1' * 64}}, 'linux/amd64'),
                (None, None, 'linux/amd64,linux/arm64')):
            with self.subTest(plan=plan_extra, receipt=receipt_extra, expected=expected), self.assertRaises(ValueError):
                self.execute(plan_extra, receipt_extra, expected)


class Workflow(unittest.TestCase):
    def test_plan_platforms_reach_build_latest_and_receipts(self):
        content = (Path(__file__).parents[1] / '.github/workflows/full-version-build.yml').read_text()
        self.assertIn('platforms: ${{ steps.plan.outputs.platforms }}', content)
        self.assertEqual(content.count('EXPECTED_PLATFORMS: ${{ needs.plan.outputs.platforms }}'), 4)
        tests = (Path(__file__).parents[1] / '.github/workflows/full-build-tests.yml').read_text()
        self.assertIn('python3 ci/platform_test.py', tests)
        self.assertIn("'ci/platform_test.py'", tests)


if __name__ == '__main__':
    unittest.main()
