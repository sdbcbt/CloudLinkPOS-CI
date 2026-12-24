"""核对公开收据的范围绑定、字段白名单和失败闭锁。"""
import base64
import importlib.util
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('publish_receipts', Path(__file__).with_name('publish-receipts.py'))
PUBLISH = importlib.util.module_from_spec(spec)
spec.loader.exec_module(PUBLISH)


class PolicyHistory(unittest.TestCase):
    parent = 'd' * 40
    reference = {'ref': 'refs/heads/' + PUBLISH.BRANCH, 'object': {'sha': parent}}

    @staticmethod
    def policy(generation, gray):
        return {'generation': generation, 'grayRequired': gray}

    def index(self, *policies):
        raw = json.dumps([{'publicationPolicy': self.policy(*p)} for p in policies]).encode()
        return {'encoding': 'base64', 'content': base64.encodebytes(raw).decode()}

    def test_highest_policy_is_not_necessarily_first(self):
        history = self.index((12, False), (14, True), (13, False), (10, True))
        for generation, gray in ((13, False), (14, False)):
            with self.subTest(generation=generation), patch.object(PUBLISH, 'api', side_effect=[self.reference, history]), \
                    self.assertRaisesRegex(ValueError, 'FLEET_POLICY_CONFLICT'):
                PUBLISH.checked_index(self.policy(generation, gray))
        for generation, gray in ((14, True), (15, False)):
            with patch.object(PUBLISH, 'api', side_effect=[self.reference, history]) as api:
                parent, index = PUBLISH.checked_index(self.policy(generation, gray))
                self.assertEqual(parent, self.parent)
                self.assertEqual(len(index), 4)
                api.assert_called_with('GET', '/contents/index.json?ref=' + self.parent)

    def test_history_is_required_and_cannot_lower_migration_floor(self):
        for history in ([None], [self.reference, None], [self.reference, self.index()],
                        [self.reference, self.index((14, True), (14, False))],
                        [self.reference, self.index((11, True))], [self.reference, self.index((True, False))],
                        [self.reference, self.index((14, 'false'))], [self.reference, {'encoding': 'base64', 'content': 'W3t9XQ=='}]):
            with self.subTest(history=history), patch.object(PUBLISH, 'api', side_effect=history), self.assertRaises(ValueError):
                PUBLISH.checked_index(self.policy(15, True))
        with patch.object(PUBLISH, 'api', side_effect=[self.reference, self.index((9, False))]), self.assertRaises(ValueError):
            PUBLISH.checked_index(self.policy(10, True))

    def test_history_can_advance_while_build_waits_for_serial_publication(self):
        planned = self.policy(13, False)
        target = {'branch': 'fleet-fixture-do-not-delete', 'manifestPath': 'deploy/helm/fixture/fleet/images.yaml'}
        target_id = PUBLISH.BUILD.target_id(PUBLISH.BUILD.fleet_target(json.dumps(target)), '123')
        env = {'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2', 'FLEET_RELEASE_TARGET': json.dumps(target),
               'EXPECTED_TARGET': target_id, 'EXPECTED_POLICY': json.dumps(planned), 'PUBLISH_RECEIPTS': 'true'}
        history = [self.reference, self.index((12, True)), self.reference, self.index((14, True))]
        with patch.object(PUBLISH, 'api', side_effect=history) as api, patch.dict(PUBLISH.os.environ, env), \
                patch.object(PUBLISH, 'build_batch', return_value={'publicationPolicy': planned}):
            PUBLISH.check_plan()
            with self.assertRaisesRegex(ValueError, 'FLEET_POLICY_CONFLICT'):
                PUBLISH.before_latest()
            self.assertTrue(all(call.args[0] == 'GET' for call in api.call_args_list))
            self.assertEqual(api.call_count, 4)

    def test_publish_only_retry_checks_target_and_downloaded_plan_before_latest(self):
        target = {'branch': 'fleet-fixture-do-not-delete', 'manifestPath': 'deploy/helm/fixture/fleet/images.yaml'}
        target_id = PUBLISH.BUILD.target_id(PUBLISH.BUILD.fleet_target(json.dumps(target)), '123')
        env = {'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2', 'EXPECTED_TARGET': target_id, 'PUBLISH_RECEIPTS': 'true',
               'EXPECTED_POLICY': json.dumps(self.policy(14, True)), 'FLEET_RELEASE_TARGET': json.dumps(target)}
        with patch.object(PUBLISH, 'api') as api, patch.object(PUBLISH, 'build_batch', return_value={'publicationPolicy': self.policy(13, False)}):
            changed = json.dumps(dict(target, branch='fleet-changed-do-not-delete'))
            with patch.dict(PUBLISH.os.environ, dict(env, FLEET_RELEASE_TARGET=changed)), self.assertRaisesRegex(ValueError, 'FLEET_TARGET_CHANGED'):
                PUBLISH.before_latest()
            with patch.dict(PUBLISH.os.environ, env), self.assertRaisesRegex(ValueError, 'FLEET_POLICY_CONFLICT'):
                PUBLISH.before_latest()
            api.assert_not_called()

    def test_no_receipt_flow_still_checks_history_before_latest(self):
        with patch.object(PUBLISH.BUILD, 'checked_target') as target, patch.object(PUBLISH, 'build_batch') as build, \
                patch.dict(PUBLISH.os.environ, {'PUBLISH_RECEIPTS': 'false', 'EXPECTED_POLICY': json.dumps(self.policy(13, False))}), \
                patch.object(PUBLISH, 'api', side_effect=[self.reference, self.index((14, True))]), \
                self.assertRaisesRegex(ValueError, 'FLEET_POLICY_CONFLICT'):
            PUBLISH.before_latest()
        build.assert_not_called()
        target.assert_called_once()

    def test_zero_service_batch_can_advance_policy_at_checked_parent(self):
        batch = {'sourceSHA': 'b' * 40, 'beforeSHA': 'c' * 40, 'workflowSHA': 'f' * 40, 'runID': '123',
                 'attempt': '1', 'publicationPolicy': self.policy(14, False), 'expectedServices': [], 'receipts': []}
        old = [{'path': 'old', 'publicationPolicy': self.policy(13, True)}]
        replies = [self.reference, {'encoding': 'base64', 'content': base64.b64encode(json.dumps(old).encode()).decode()},
                   None, {'tree': {'sha': 'prior-tree'}}, {'sha': 'new-tree'}, {'sha': 'commit'}, {}]
        with patch.dict(PUBLISH.os.environ, {'GITHUB_REPOSITORY': PUBLISH.REPO, 'GITHUB_REF': 'refs/heads/main'}), \
                patch.object(PUBLISH, 'build_batch', return_value=batch), patch.object(PUBLISH, 'partial_selection', return_value=False), \
                patch.object(PUBLISH, 'api', side_effect=replies) as api:
            PUBLISH.main()
        tree = api.call_args_list[-3].args[2]
        self.assertEqual(tree['base_tree'], 'prior-tree')
        index = json.loads(next(file['content'] for file in tree['tree'] if file['path'] == 'index.json'))
        self.assertEqual(index[0]['publicationPolicy'], self.policy(14, False))
        self.assertEqual(index[1:], old)
        self.assertEqual(api.call_args_list[-2].args[2]['parents'], [self.parent])
        self.assertEqual(api.call_args.args, ('PATCH', '/git/refs/heads/' + PUBLISH.BRANCH, {'sha': 'commit', 'force': False}))

    def test_saving_rechecks_parent_before_any_write(self):
        batch = {'sourceSHA': 'b' * 40, 'runID': '123', 'attempt': '2', 'publicationPolicy': self.policy(14, False)}
        with patch.dict(PUBLISH.os.environ, {'GITHUB_REPOSITORY': PUBLISH.REPO, 'GITHUB_REF': 'refs/heads/main'}), \
                patch.object(PUBLISH, 'build_batch', return_value=batch), \
                patch.object(PUBLISH, 'api', side_effect=[self.reference, self.index((14, True))]) as api, \
                self.assertRaisesRegex(ValueError, 'FLEET_POLICY_CONFLICT'):
            PUBLISH.main()
        self.assertTrue(all(call.args[0] == 'GET' for call in api.call_args_list))


class PublicReceipts(unittest.TestCase):
    def execute(self, mutate=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {'GITHUB_SHA': 'c' * 40, 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2', 'PLAN_ATTEMPT': '1'}
            plan = {'schema': 'cloudlinkpos.public-source-plan/v1', 'sourceSHA': 'b' * 40, 'beforeSHA': 'a' * 40, 'expectedServices': ['user-api'], 'publicationPolicy': {'grayRequired': False, 'generation': 1}}
            receipt = {'schema': 'cloudlinkpos.public-full-build/v1', 'sourceRepository': 'sdbcbt/CloudLinkPOS', 'sourceSHA': 'b' * 40, 'buildRepository': PUBLISH.REPO, 'workflowSHA': env['GITHUB_SHA'], 'runID': '123', 'attempt': '2', 'service': 'user-api', 'repository': PUBLISH.IMAGE, 'tag': 'user-api-v1.2.4', 'digest': 'sha256:' + 'd' * 64, 'tagPolicy': 'version-and-latest-v1', 'metadataSHA256': 'e' * 64, 'privateEvidence': {'authenticated_read': True, 'anonymous_pull_denied': True, 'image_digest': 'sha256:' + 'd' * 64, 'unexpected': 'private'}, 'unexpected': 'private'}
            receipt['origin'] = {'repository': 'ghcr.io/sdbcbt/cloudlinkpos', 'digest': receipt['digest'], 'privateEvidence': dict(receipt['privateEvidence'])}
            if mutate:
                mutate(plan, receipt)
            (root / 'source-build-plan.json').write_text(json.dumps(plan))
            (root / 'user-api.json').write_text(json.dumps(receipt))
            return PUBLISH.build_batch(root, env)

    def test_only_curated_metadata_is_published(self):
        batch = self.execute()
        self.assertNotIn('unexpected', batch['receipts'][0])
        self.assertNotIn('unexpected', batch['receipts'][0]['privateEvidence'])
        self.assertEqual(batch['publicationPolicy'], {'grayRequired': False, 'generation': 1})

    def test_wrong_source_attempt_tag_or_incomplete_batch_is_rejected(self):
        changes = [lambda p, r: r.update(sourceSHA='f' * 40), lambda p, r: r.update(attempt='3'), lambda p, r: r.update(runID='124'), lambda p, r: r.update(tag='user-api-latest'), lambda p, r: p['expectedServices'].append('user-rpc'), lambda p, r: p.update(publicationPolicy={'grayRequired': None, 'generation': 1}), lambda p, r: r['privateEvidence'].update(anonymous_pull_denied=False), lambda p, r: r['origin'].update(repository='public.example/repo'), lambda p, r: r['origin']['privateEvidence'].update(anonymous_pull_denied=False)]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.execute(change)

    def test_earlier_attempt_of_same_run_is_kept_with_its_own_attempt(self):
        batch = self.execute(lambda p, r: r.update(attempt='1'))
        self.assertEqual((batch['attempt'], batch['receipts'][0]['attempt']), ('2', '1'))

    def test_explicit_selection_is_partial_and_unknown_selection_rejected(self):
        for selection, partial in (('changed', False), ('all', False), ('explicit', True)):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'source-build-plan.json').write_text(json.dumps({'selection': selection}))
                self.assertIs(PUBLISH.partial_selection(root), partial)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'source-build-plan.json').write_text(json.dumps({}))
            self.assertIs(PUBLISH.partial_selection(root), False)
            (root / 'source-build-plan.json').write_text(json.dumps({'selection': 'other'}))
            with self.assertRaises(ValueError):
                PUBLISH.partial_selection(root)


if __name__ == '__main__':
    unittest.main()
