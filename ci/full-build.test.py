"""核对版本递增及仓库分页失败保护。"""
import importlib.util
import json
import hashlib
import subprocess
import sys
import tempfile
from unittest.mock import patch
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('full_build', Path(__file__).with_name('full-build.py'))
BUILD = importlib.util.module_from_spec(spec)
spec.loader.exec_module(BUILD)


def manifest(generation, gray, comment=True):
    body = json.dumps({'releasePolicy': {'grayRequired': gray, 'generation': generation}, 'flagger': {}})
    return ('# 受管清单\n' if comment else '') + body + '\n'


class Policy(unittest.TestCase):
    def test_uses_deployed_policy_and_rejects_regression_or_conflict(self):
        self.assertEqual(BUILD.release_policy(manifest(11, False)), {'grayRequired': False, 'generation': 11})
        self.assertEqual(BUILD.release_policy(manifest(13, True, False)), {'grayRequired': True, 'generation': 13})
        for generation, gray in ((10, False), (11, True)):
            with self.subTest(generation=generation), self.assertRaisesRegex(ValueError, 'FLEET_POLICY_CONFLICT'):
                BUILD.release_policy(manifest(generation, gray))

    def test_missing_invalid_or_ambiguous_policy_is_rejected(self):
        for raw in ('{}', '[]', '{"releasePolicy":null}', manifest(True, True), manifest(12, 'yes'),
                    '{"releasePolicy":{"generation":13,"grayRequired":true,"grayRequired":false}}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                BUILD.release_policy(raw)

    def test_policy_exposes_only_public_fields(self):
        policy = {'generation': 14, 'grayRequired': True}
        raw = json.dumps({'releasePolicy': dict(policy, extra='internal')})
        self.assertEqual(BUILD.release_policy(raw), policy)


class DeployFetch(unittest.TestCase):
    target = {'branch': 'fleet-fixture-do-not-delete', 'manifestPath': 'deploy/helm/fixture/fleet/images.yaml'}
    ref = ('a' * 40 + '\trefs/heads/' + target['branch'] + '\n').encode()

    def test_target_requires_restricted_branch_and_path(self):
        for raw in ('', 'bad', '{}', '[]', '{"branch":42}', json.dumps(dict(self.target, branch='main')),
                    json.dumps(dict(self.target, branch='fleet-*-do-not-delete')),
                    json.dumps(dict(self.target, manifestPath='deploy/helm/../fleet/images.yaml')),
                    json.dumps(dict(self.target, manifestPath='other.yaml'))):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, '^FLEET_TARGET_INVALID$'):
                BUILD.fleet_target(raw)

    def test_checkout_caches_only_policy_and_does_not_forward_target(self):
        policy = {'generation': 14, 'grayRequired': True}
        content = json.dumps({'releasePolicy': dict(policy, extra='private'), 'flagger': {'data': 'private'}})

        def fetch(target):
            self.assertNotIn('FLEET_RELEASE_TARGET', BUILD.os.environ)
            self.assertEqual(target, (self.target['branch'], self.target['manifestPath']))
            return content

        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / 'policy.json'
            with patch.object(BUILD, 'DEPLOY_MANIFEST', snapshot), patch.object(BUILD, 'checkout'), \
                    patch.object(BUILD.sys, 'argv', ['full-build.py', 'checkout-fleet']), \
                    patch.dict(BUILD.os.environ, {'FLEET_RELEASE_TARGET': json.dumps(self.target), 'GITHUB_RUN_ID': '123',
                                                  'GITHUB_OUTPUT': str(Path(directory) / 'out')}), \
                    patch.object(BUILD, 'fetch_deploy_manifest', fetch):
                BUILD.main()
            self.assertEqual(json.loads(snapshot.read_text()), {'releasePolicy': policy})
            output = (Path(directory) / 'out').read_text()
            self.assertRegex(output, '^target=[0-9a-f]{64}\n$')
            self.assertNotIn(self.target['branch'], output)
            self.assertNotIn(self.target['manifestPath'], output)

    def test_build_requires_plan_and_passes_target_with_policy(self):
        policy = {'generation': 14, 'grayRequired': True}
        target_id = BUILD.target_id(BUILD.fleet_target(json.dumps(self.target)), '123')
        env = {'FLEET_RELEASE_TARGET': json.dumps(self.target, sort_keys=True), 'BUILD_SERVICE': 'svc',
               'EXPECTED_POLICY': json.dumps(policy), 'GITHUB_RUN_ID': '123', 'EXPECTED_TARGET': target_id}
        with patch.object(BUILD.sys, 'argv', ['full-build.py', 'build']), patch.object(BUILD, 'build') as build:
            with patch.dict(BUILD.os.environ, dict(env, EXPECTED_POLICY='{}')), self.assertRaises(ValueError):
                BUILD.main()
            build.assert_not_called()
            with patch.dict(BUILD.os.environ, env):
                BUILD.main()
                self.assertNotIn('FLEET_RELEASE_TARGET', BUILD.os.environ)
            build.assert_called_once_with('svc', (self.target['branch'], self.target['manifestPath']), policy)

    def test_retry_rejects_changed_branch_or_path_even_for_identical_policy(self):
        original = BUILD.fleet_target(json.dumps(self.target))
        expected = BUILD.target_id(original, '123')
        self.assertNotEqual(expected, BUILD.target_id(original, '124'))
        env = {'EXPECTED_TARGET': expected, 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2',
               'BUILD_SERVICE': 'svc', 'EXPECTED_POLICY': json.dumps({'generation': 14, 'grayRequired': True})}
        with patch.object(BUILD.sys, 'argv', ['full-build.py', 'build']), patch.object(BUILD, 'build') as build:
            for change in ({'branch': 'fleet-other-do-not-delete'}, {'manifestPath': 'deploy/helm/other/fleet/images.yaml'}):
                with self.subTest(change=change), patch.dict(BUILD.os.environ, env,
                        FLEET_RELEASE_TARGET=json.dumps(dict(self.target, **change))), self.assertRaisesRegex(ValueError, 'FLEET_TARGET_CHANGED'):
                    BUILD.main()
            build.assert_not_called()

    def test_cli_never_reports_target_or_credentials_on_failure(self):
        env = {'FLEET_RELEASE_TARGET': json.dumps(dict(self.target, extra='hidden')), 'SOURCE_TOKEN': 'test-only'}
        result = subprocess.run([sys.executable, '-B', BUILD.__file__, 'checkout-fleet'], capture_output=True, env=env, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('FLEET_TARGET_INVALID', result.stderr)
        for private in (*self.target.values(), 'test-only', 'hidden'):
            self.assertNotIn(private, result.stderr + result.stdout)

    def run_fetch(self, outputs):
        calls = []

        def fake(args, cwd=None, env=None, data=None):
            calls.append(args)
            value = outputs.get(args[1])
            if isinstance(value, Exception):
                raise value
            return value or b''
        with patch.object(BUILD, 'run', fake), patch.dict(BUILD.os.environ, {'SOURCE_TOKEN': 'fixture'}):
            content = BUILD.fetch_deploy_manifest(BUILD.fleet_target(json.dumps(self.target)))
        return calls, content

    def test_absent_mismatched_or_multiple_refs_stop(self):
        for ref in (b'', self.ref.replace(b'fixture', b'other'), self.ref * 2):
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, 'FLEET_DEPLOY_BRANCH_REQUIRED'):
                self.run_fetch({'ls-remote': ref})

    def test_read_failure_stops_instead_of_falling_back(self):
        for action in ('ls-remote', 'fetch', 'show'):
            with self.subTest(action=action), self.assertRaises(RuntimeError):
                self.run_fetch({'ls-remote': self.ref, action: RuntimeError('阶段失败')})

    def test_branch_is_fetched_in_separate_repository(self):
        calls, saved = self.run_fetch({'ls-remote': self.ref, 'show': manifest(15, True).encode()})
        self.assertEqual(BUILD.release_policy(saved)['generation'], 15)
        self.assertEqual(calls[0][-1], 'refs/heads/' + self.target['branch'])
        self.assertEqual(calls[-1][-1], 'FETCH_HEAD:' + self.target['manifestPath'])
        fetch = next(c for c in calls if c[1] == 'fetch')
        self.assertIn('a' * 40, fetch)
        self.assertNotIn(str(BUILD.ROOT), fetch)

    def test_version_floor_rereads_target_and_checks_planned_policy(self):
        target = BUILD.fleet_target(json.dumps(self.target))
        image = {'repository': 'fixture', 'tag': 'svc-v1.2.3', 'digest': 'sha256:' + 'a' * 64}
        raw = json.dumps({'releasePolicy': {'generation': 15, 'grayRequired': False}, 'flagger': {'images': {'svc': image}}})
        with patch.object(BUILD, 'fetch_deploy_manifest', return_value=raw) as fetch:
            records = BUILD.fresh_fleet_records(target, {'generation': 14, 'grayRequired': True})
            fetch.assert_called_once_with(target)
            self.assertEqual(BUILD.next_version('svc', [], [record['tag'] for record in records]), 'svc-v1.2.4')
        for raw in (manifest(13, True), manifest(14, False), '{}'):
            with self.subTest(raw=raw), patch.object(BUILD, 'fetch_deploy_manifest', return_value=raw), self.assertRaises(ValueError):
                BUILD.fresh_fleet_records(target, {'generation': 14, 'grayRequired': True})


class Versions(unittest.TestCase):
    def test_next_version_uses_highest_service_version_and_excludes_other_aliases(self):
        tags = ['user-api-v0.1.99', 'user-api-v1.2.3', 'user-api-v1.2.4-rc1', 'user-api-v01.2.9', 'other-v9.0.0', 'user-api-sha-' + 'a' * 64, 'user-api-latest']
        self.assertEqual(BUILD.next_version('user-api', tags), 'user-api-v1.2.4')
        self.assertEqual(BUILD.next_version('new-rpc', tags), 'new-rpc-v0.1.1')

    def test_registry_pagination_cannot_silently_loop(self):
        class Client:
            repository = 'sdbcbt/cloudlinkpos'
            def authenticated(self, path):
                return 200, {}, json.dumps({'name': self.repository, 'tags': ['same'] * 1000}).encode()
        with self.assertRaisesRegex(ValueError, '分页停滞'):
            BUILD.all_tags(Client())

    def test_short_pages_are_read_until_empty_instead_of_truncating_versions(self):
        class Client:
            repository = 'sdbcbt/cloudlinkpos'
            pages = [['service-v0.1.1'], ['service-v1.0.2'], []]
            def authenticated(self, path):
                return 200, {}, json.dumps({'name': self.repository, 'tags': self.pages.pop(0)}).encode()
        self.assertEqual(BUILD.next_version('service', BUILD.all_tags(Client())), 'service-v1.0.3')

    def test_registry_error_and_wrong_repository_are_rejected(self):
        class Client:
            repository = 'sdbcbt/cloudlinkpos'
            def authenticated(self, path):
                return 403, {}, b'{"name":"other","tags":[]}'
        with self.assertRaisesRegex(ValueError, '未核验'):
            BUILD.all_tags(Client())


class AdminContext(unittest.TestCase):
    def test_registry_version_preserves_manual_source_and_refreshes_archive_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'context/artifacts').mkdir(parents=True)
            (root / 'context/Dockerfile').write_text('FROM fixture\nLABEL io.cloudlinkpos.release-tag="admin-v0.1.12"\n')
            (root / 'release.json').write_text(json.dumps({'release_tag': 'admin-v0.1.12', 'release_source': 'manual', 'git_tag': '', 'context_sha256': 'old'}))
            with patch.object(BUILD, 'run', return_value=b'new-normalized-archive'):
                BUILD.stamp_admin_version(root, 'admin-v0.3.5')
            metadata = json.loads((root / 'release.json').read_text())
            self.assertEqual(metadata['git_tag'], '')
            self.assertEqual(metadata['release_source'], 'manual')
            self.assertEqual(metadata['release_tag'], 'admin-v0.3.5')
            self.assertEqual(metadata['context_sha256'], hashlib.sha256((root / 'context.tar').read_bytes()).hexdigest())
            self.assertEqual(metadata['aliases'], [BUILD.IMAGE + ':admin-v0.3.5'])
            self.assertIn('release-tag="admin-v0.3.5"', (root / 'context/Dockerfile').read_text())


class Retry(unittest.TestCase):
    def test_retries_once_then_succeeds_and_waits(self):
        waits, calls = [], []

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('网络')
            return 'ok'
        with patch.object(BUILD, 'SLEEP', waits.append):
            self.assertEqual(BUILD.retry('阶段', flaky), 'ok')
        self.assertEqual(len(calls), 2)
        self.assertEqual(waits, [BUILD.RETRY_WAIT_SECONDS])

    def test_gives_up_after_limit(self):
        calls = []

        def broken():
            calls.append(1)
            raise RuntimeError('网络')
        with patch.object(BUILD, 'SLEEP', lambda _: None), self.assertRaises(RuntimeError):
            BUILD.retry('阶段', broken)
        self.assertEqual(len(calls), BUILD.RETRY_ATTEMPTS)
        self.assertLessEqual(BUILD.RETRY_ATTEMPTS, 2)

    def test_non_retryable_error_stops_immediately(self):
        calls = []

        def wrong():
            calls.append(1)
            raise ValueError('提交不属于主线')
        with patch.object(BUILD, 'SLEEP', lambda _: None), self.assertRaises(ValueError):
            BUILD.retry('读取私库源码', wrong, (RuntimeError,))
        self.assertEqual(len(calls), 1)

    def test_checkout_cleans_partial_directory_before_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'source'
            seen = []

            def once():
                seen.append(root.exists())
                root.mkdir()
                if len(seen) == 1:
                    raise RuntimeError('网络')
            with patch.object(BUILD, 'ROOT', root), patch.object(BUILD, 'DEPLOY_MANIFEST', Path(directory) / 'm.yaml'), \
                    patch.object(BUILD, 'checkout_once', once), patch.object(BUILD, 'SLEEP', lambda _: None), \
                    patch.dict(BUILD.os.environ, {'SOURCE_SHA': 'a' * 40}):
                BUILD.checkout()
            self.assertEqual(seen, [False, False])


class VerifyPublished(unittest.TestCase):
    def attempt(self, *results):
        calls = []

        def action():
            result = results[len(calls)]
            calls.append(1)
            if isinstance(result, Exception):
                raise result
            return result
        with patch.object(BUILD, 'SLEEP', lambda _: None):
            try:
                return BUILD.verify_published('核验', action), len(calls)
            except Exception as error:
                return error, len(calls)

    def test_transient_failure_recovers_and_is_bounded(self):
        for error in (TimeoutError(), ConnectionResetError(), BUILD.urllib.error.URLError('断开'), ValueError('GHCR_MANIFEST_UNAVAILABLE'), ValueError('OCI_DELIVERY_NETWORK_FAILED'), ValueError('OIDC_HTTP_408'), ValueError('OIDC_HTTP_503')):
            with self.subTest(error=error):
                self.assertEqual(self.attempt(error, 'ok'), ('ok', 2))
        self.assertEqual(self.attempt(*[TimeoutError()] * 5)[1], BUILD.VERIFY_ATTEMPTS)

    def test_certificate_failure_is_final(self):
        error = BUILD.urllib.error.URLError(BUILD.ssl.SSLCertVerificationError())
        self.assertEqual(self.attempt(error, 'ok'), (error, 1))

    def test_confirmed_failure_is_never_retried(self):
        for code in ('GHCR_ANONYMOUS_READ_NOT_DENIED', 'OCI_ANONYMOUS_ACCESS_UNVERIFIED', 'GHCR_DIGEST_MISMATCH', 'OCI_DELIVERY_READBACK_FAILED', 'OCI_PLATFORM_INDEX_UNEXPECTED', 'OIDC_HTTP_403', 'OIDC_CLAIMS_INVALID'):
            with self.subTest(code=code):
                error, calls = self.attempt(ValueError(code), 'ok')
                self.assertEqual((str(error), calls), (code, 1))


class Push(unittest.TestCase):
    def test_timeout_becomes_retryable_stage_failure(self):
        import subprocess
        with patch.object(BUILD.subprocess, 'run', side_effect=subprocess.TimeoutExpired('docker', 1)):
            with self.assertRaises(RuntimeError):
                BUILD.run(['docker', 'push', 'x'], timeout=1)

    def test_ghcr_push_checks_local_repo_digest_without_acr_fallback(self):
        commands = []
        digest = 'sha256:' + 'a' * 64

        def fake(args, **kwargs):
            commands.append(args)
            if args[:3] == ['docker', 'image', 'inspect']:
                return json.dumps([BUILD.ORIGIN_IMAGE + '@' + digest]).encode()
            return b''
        with patch.object(BUILD, 'run', fake):
            self.assertEqual(BUILD.push_image(None, 'svc-v1.0.1', Path('/tmp'), {}), digest)
        self.assertEqual(commands[1], ['docker', 'push', 'ghcr.io/sdbcbt/cloudlinkpos:svc-v1.0.1'])

    def push_with_failures(self, failures):
        digest = 'sha256:' + 'b' * 64
        pushes, waits = [], []

        def fake(args, **kwargs):
            if args[1] == 'push':
                pushes.append(args)
                if len(pushes) <= failures:
                    raise RuntimeError('阶段失败')
            if args[1:3] == ['image', 'inspect']:
                return json.dumps([BUILD.ORIGIN_IMAGE + '@' + digest]).encode()
            return b''
        with patch.object(BUILD, 'run', fake), patch.object(BUILD, 'SLEEP', waits.append):
            try:
                result = BUILD.push_image(None, 'svc-v1.0.1', Path('/tmp'), {})
            except RuntimeError:
                result = None
        return result == digest, pushes, waits

    def test_push_retries_same_version_after_transient_failures(self):
        ok, pushes, waits = self.push_with_failures(2)
        self.assertTrue(ok)
        self.assertEqual(pushes, [['docker', 'push', 'ghcr.io/sdbcbt/cloudlinkpos:svc-v1.0.1']] * 3)
        self.assertEqual(waits, [30, 60])

    def test_push_stops_after_limit(self):
        ok, pushes, _ = self.push_with_failures(9)
        self.assertFalse(ok)
        self.assertEqual(len(pushes), BUILD.PUSH_ATTEMPTS)

    def test_fleet_floor_prevents_empty_ghcr_reset(self):
        self.assertEqual(BUILD.next_version('svc', [], ['svc-v2.3.99']), 'svc-v2.3.100')
        self.assertEqual(BUILD.next_version('svc', ['svc-v2.4.1'], ['svc-v2.3.99']), 'svc-v2.4.2')

    def test_fleet_records_include_stable_and_candidate_and_reject_invalid_digest(self):
        row = {'tag': 'svc-v2.0.0', 'digest': 'sha256:' + 'a' * 64, 'repository': BUILD.IMAGE}
        self.assertEqual(BUILD.fleet_records(json.dumps({'stable': {'services': {'svc': row}}, 'canary': {'svc': row}})), [row, row])
        with self.assertRaises(ValueError):
            BUILD.fleet_records('{}')
        row['digest'] = 'invalid'
        with self.assertRaises(ValueError):
            BUILD.fleet_records(json.dumps({'stable': row}))


class FirstDeployHistory(unittest.TestCase):
    """自动全量计划首发成员：仅 previous 精确位置允许完整的空历史，所有数据均为合成夹具。"""

    EMPTY = {'repository': '', 'tag': '', 'digest': '', 'sourceSHA': ''}

    @staticmethod
    def image(tag, char='a'):
        return {'repository': 'ghcr.io/example/app', 'tag': tag, 'digest': 'sha256:' + char * 64, 'sourceSHA': char * 40}

    def manifest(self, members, stable=None, canary=None):
        stable = stable or {'svc': self.image('svc-v1.2.3')}
        flagger = {'images': stable, 'management': {'automatic': {'members': members}}}
        if canary is not None:
            flagger['batch'] = {'images': canary}
        return json.dumps({'releasePolicy': {'grayRequired': False, 'generation': 1}, 'flagger': flagger})

    def member(self, service, target, previous):
        return {'service': service, 'batch': 1, 'target': target, 'previous': previous, 'attempt': 0, 'retries': 0, 'startedAt': 0, 'done': False}

    def test_stable_and_canary_records_are_collected(self):
        stable, canary = self.image('svc-v1.2.3'), self.image('svc-v1.2.4', 'b')
        target = self.image('svc-v1.2.5', 'c')
        records = BUILD.fleet_records(self.manifest([self.member('svc', target, stable)], {'svc': stable}, {'svc': canary}))
        self.assertEqual(sorted(record['tag'] for record in records), ['svc-v1.2.3', 'svc-v1.2.3', 'svc-v1.2.4', 'svc-v1.2.5'])

    def test_first_deploy_empty_previous_is_skipped(self):
        target = self.image('new-v0.1.1', 'd')
        members = [self.member('new', target, dict(self.EMPTY)), self.member('svc', self.image('svc-v1.2.4', 'e'), self.image('svc-v1.2.3'))]
        records = BUILD.fleet_records(self.manifest(members))
        self.assertNotIn('', [record['tag'] for record in records])
        self.assertIn('new-v0.1.1', [record['tag'] for record in records])
        self.assertEqual(len(records), 4)

    def test_first_deploy_real_previous_still_checks_digest(self):
        broken = self.image('svc-v1.2.3')
        broken['digest'] = 'sha256:' + 'A' * 64
        with self.assertRaisesRegex(ValueError, 'FLEET_DIGEST_INVALID'):
            BUILD.fleet_records(self.manifest([self.member('svc', self.image('svc-v1.2.4'), broken)]))

    def test_partial_empty_previous_is_rejected(self):
        for field in ('repository', 'tag', 'digest', 'sourceSHA'):
            previous = self.image('svc-v1.2.3')
            previous[field] = ''
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'FLEET_FIRST_DEPLOY_HISTORY_PARTIAL'):
                BUILD.fleet_records(self.manifest([self.member('svc', self.image('svc-v1.2.4'), previous)]))

    def test_malformed_empty_previous_is_rejected(self):
        missing = dict(self.EMPTY)
        del missing['sourceSHA']
        extra = dict(self.EMPTY, note='')
        cases = {'missing': missing, 'extra': extra, 'null': dict(self.EMPTY, digest=None), 'zero': dict(self.EMPTY, tag=0)}
        for name, previous in cases.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'FLEET_FIRST_DEPLOY_HISTORY_INVALID'):
                BUILD.fleet_records(self.manifest([self.member('svc', self.image('svc-v1.2.4'), previous)]))

    def test_invalid_digest_outside_first_deploy_slot_is_rejected(self):
        bad = dict(self.image('svc-v1.2.4'), digest='sha256:' + 'z' * 64)
        cases = {
            'stable-empty': self.manifest([], {'svc': dict(self.EMPTY)}),
            'canary-empty': self.manifest([], canary={'svc': dict(self.EMPTY)}),
            'target-empty': self.manifest([self.member('svc', dict(self.EMPTY), self.image('svc-v1.2.3'))]),
            'canary-corrupt': self.manifest([], canary={'svc': bad}),
            'target-corrupt': self.manifest([self.member('svc', bad, self.image('svc-v1.2.3'))]),
            'non-string': self.manifest([], {'svc': dict(self.image('svc-v1.2.3'), digest=123)}),
            'previous-elsewhere': json.dumps({'flagger': {'images': {'svc': self.image('svc-v1.2.3')}, 'automatic': {'members': [{'previous': dict(self.EMPTY)}]}}}),
            'members-not-list': json.dumps({'flagger': {'images': {'svc': self.image('svc-v1.2.3')}, 'management': {'automatic': {'members': {'x': {'previous': dict(self.EMPTY)}}}}}}),
        }
        for name, content in cases.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'FLEET_DIGEST_INVALID'):
                BUILD.fleet_records(content)

    def test_only_first_deploy_history_is_not_a_record(self):
        content = json.dumps({'flagger': {'images': {}, 'management': {'automatic': {'members': [{'previous': dict(self.EMPTY)}]}}}})
        with self.assertRaisesRegex(ValueError, 'FLEET_DEPLOYMENT_RECORDS_MISSING'):
            BUILD.fleet_records(content)


class Baseline(unittest.TestCase):
    def execute(self, value, sha='a' * 40):
        calls = []
        path = 'deploy/ci/registry-version-baseline.json'
        def run(args, cwd=None):
            calls.append(args)
            if args[1] == 'ls-tree':
                return (path + '\n').encode() if value is not None else b''
            return json.dumps(value).encode()
        with patch.dict(BUILD.os.environ, {'SOURCE_SHA': sha}), patch.object(BUILD, 'run', side_effect=run):
            return BUILD.baseline_floors(), calls

    def test_baseline_is_read_from_input_sha_not_head_or_working_copy(self):
        value = {'schema': 'cloudlinkpos.registry-baseline/v1', 'services': {'applyment-api': 'applyment-api-v0.3.88'}}
        floors, calls = self.execute(value)
        self.assertEqual(floors, value['services'])
        self.assertEqual(calls[-1], ['git', 'show', 'a' * 40 + ':deploy/ci/registry-version-baseline.json'])
        self.assertEqual(BUILD.next_version('applyment-api', ['applyment-api-v0.3.90'], floors.values()), 'applyment-api-v0.3.91')

    def test_missing_optional_baseline_returns_no_floor(self):
        self.assertEqual(self.execute(None)[0], {})

    def test_wrong_schema_cross_service_tag_and_invalid_sha_are_rejected(self):
        for value in ({'schema': 'other', 'services': {}}, {'schema': 'cloudlinkpos.registry-baseline/v1', 'services': {'applyment-api': 'other-v9.0.0'}}):
            with self.assertRaises(ValueError):
                self.execute(value)
        with self.assertRaises(ValueError):
            self.execute(None, 'main')


class Concurrency(unittest.TestCase):
    def test_queue_is_per_service_not_whole_workflow(self):
        import yaml
        workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/full-version-build.yml').read_text())
        self.assertNotIn('concurrency', workflow)
        build = workflow['jobs']['build']['concurrency']
        self.assertEqual(build['group'], 'full-version-publication-${{ matrix.service }}')
        self.assertFalse(build['cancel-in-progress'])
        self.assertEqual(build['queue'], 'max')
        receipts = workflow['jobs']['publish-receipts']['concurrency']
        self.assertEqual(receipts['group'], 'full-version-receipts')
        self.assertEqual(receipts['queue'], 'max')
        self.assertNotIn('concurrency', workflow['jobs']['plan'])
        self.assertEqual(workflow['jobs']['build']['timeout-minutes'], 120)


if __name__ == '__main__':
    unittest.main()
