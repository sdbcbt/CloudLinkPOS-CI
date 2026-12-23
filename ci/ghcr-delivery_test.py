"""覆盖只读代理的摘要、私有性和镜像层验证。"""
import os
import runpy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

SPEC = importlib.util.spec_from_file_location('delivery', Path(__file__).with_name('ghcr-delivery.py'))
DELIVERY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DELIVERY)
BLOB = 'sha256:' + 'a' * 64
DESCRIPTOR = {'size': 123, 'digest': BLOB}
MANIFEST = json.dumps({'config': DESCRIPTOR, 'layers': [DESCRIPTOR]}).encode()
DIGEST = 'sha256:' + hashlib.sha256(MANIFEST).hexdigest()
HEADERS = {'Docker-Content-Digest': DIGEST}


class DeliveryVerification(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, REGISTRY_HOST='registry.example.test', REGISTRY_ALLOWED_HOSTS='registry.example.test')
        env.start()
        self.addCleanup(env.stop)

    def test_switch_host_for_build_and_receipts(self):
        host = 'mirror.example.test'
        with patch.dict(os.environ, REGISTRY_HOST=host, REGISTRY_ALLOWED_HOSTS='registry.example.test,' + host):
            self.assertEqual(DELIVERY.registry_host(), host)
            for script in ('full-build.py', 'publish-receipts.py'):
                module = runpy.run_path(str(Path(__file__).with_name(script)))
                self.assertEqual(module['IMAGE'], host + '/sdbcbt/cloudlinkpos')

    @patch.object(DELIVERY.urllib.request, 'build_opener')
    def test_reject_missing_or_untrusted_registry_before_network(self, opener):
        del os.environ['REGISTRY_HOST']
        with self.assertRaisesRegex(ValueError, 'REGISTRY_HOST_MISSING'):
            DELIVERY.request('/manifests/test', token='test')
        for host in ('evil.test', 'registry.example.test.evil.test', 'registry.example.test@evil.test', 'https://registry.example.test'):
            os.environ['REGISTRY_HOST'] = host
            with self.assertRaisesRegex(ValueError, 'REGISTRY_HOST_INVALID'):
                DELIVERY.request('/manifests/test', token='test')
        opener.assert_not_called()

    @patch.object(DELIVERY.urllib.request, 'build_opener')
    def test_anonymous_success_does_not_wait_for_body(self, opener):
        open_url = opener.return_value.open
        response = open_url.return_value.__enter__.return_value
        response.status = 200
        response.headers = {'Docker-Content-Length': '123', 'Docker-Content-Digest': BLOB}
        response.read.side_effect = TimeoutError()
        open_url.side_effect = [open_url.return_value, open_url.return_value,
                                DELIVERY.urllib.error.HTTPError('test', 401, '', {}, None)]
        with patch.object(DELIVERY, 'verify_manifest'), patch.object(DELIVERY.SOURCE, 'pull_token', return_value='oidc'), patch.object(DELIVERY.time, 'sleep'), self.assertRaisesRegex(ValueError, 'OCI_ANONYMOUS_ACCESS_UNVERIFIED'):
            DELIVERY.verify('admin-v0.3.128', DIGEST, MANIFEST)
        self.assertEqual(open_url.call_count, 2)
        response.read.assert_not_called()

    @patch.object(DELIVERY.urllib.request, 'build_opener')
    def test_certificate_failure_is_final(self, opener):
        open_url = opener.return_value.open
        open_url.side_effect = DELIVERY.urllib.error.URLError(DELIVERY.ssl.SSLCertVerificationError())
        with self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_CERTIFICATE_INVALID'):
            DELIVERY.request('/manifests/test', token='test')
        open_url.assert_called_once()
        self.assertEqual(open_url.call_args.args[0].full_url,
                         'https://registry.example.test/v2/sdbcbt/cloudlinkpos/manifests/test')

    @patch.object(DELIVERY.SOURCE, 'pull_token', return_value='oidc')
    @patch.object(DELIVERY, 'request')
    def test_preflight_checks_exact_manifest(self, request, _token):
        request.return_value = (200, HEADERS, MANIFEST + b' ')
        with self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_ORIGIN_UNAVAILABLE'):
            DELIVERY.preflight()
        request.return_value = (200, HEADERS, MANIFEST)
        DELIVERY.preflight()

    @patch.object(DELIVERY.SOURCE, 'pull_token', return_value='oidc')
    @patch.object(DELIVERY, 'request')
    def test_read_only_proof_requires_digest_layers_and_anonymous_denial(self, request, _token):
        version = 'admin-v0.3.128'
        manifest_reply = (200, HEADERS, MANIFEST)
        head = {'Docker-Content-Length': '123', 'Docker-Content-Digest': BLOB}
        replies = [manifest_reply, manifest_reply, (200, head, b''), (401, {}, b'')]
        request.side_effect = replies
        self.assertTrue(DELIVERY.verify(version, DIGEST, MANIFEST)['anonymous_pull_denied'])
        self.assertEqual(request.call_args_list, [
            call('/manifests/' + DIGEST, token='oidc'),
            call('/manifests/' + version, token='oidc'),
            call('/blobs/' + BLOB, method='HEAD', token='oidc'),
            call('/manifests/' + DIGEST),
        ])
        request.side_effect = replies[:3] + [(200, HEADERS, MANIFEST)]
        with self.assertRaisesRegex(ValueError, 'OCI_ANONYMOUS_ACCESS_UNVERIFIED'):
            DELIVERY.verify(version, DIGEST, MANIFEST)
        request.side_effect = replies[:2] + [(200, dict(head, **{'Docker-Content-Digest': DIGEST}), b'')]
        with self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_BLOB_HEAD_FAILED'):
            DELIVERY.verify(version, DIGEST, MANIFEST)


    @patch.object(DELIVERY, 'request')
    def test_readback_separates_unavailable_from_mismatch(self, request):
        for reply, code in (((404, {}, b''), 'OCI_DELIVERY_READBACK_UNAVAILABLE'), ((503, {}, b''), 'OCI_DELIVERY_READBACK_UNAVAILABLE'),
                            ((401, {}, b''), 'OCI_DELIVERY_READBACK_FAILED'), ((200, HEADERS, b'other'), 'OCI_DELIVERY_READBACK_FAILED')):
            request.return_value = reply
            with self.subTest(reply=reply), self.assertRaisesRegex(ValueError, code):
                DELIVERY.verify_manifest('admin-v0.3.128', DIGEST, MANIFEST, 'oidc')

    @patch.object(DELIVERY.time, 'sleep')
    @patch.object(DELIVERY.SOURCE.GHCR, 'Registry')
    @patch.object(DELIVERY, 'verify_manifest')
    @patch.object(DELIVERY, 'latest_manifest')
    def test_ambiguous_alias_write_is_reconciled_or_restored(self, latest, verify, registry, _sleep):
        prior = 'sha256:' + '9' * 64
        entry = ('admin', DIGEST, MANIFEST, prior)
        latest.return_value = (DIGEST, MANIFEST)
        registry.return_value.update_latest.side_effect = TimeoutError
        self.assertEqual(DELIVERY.promote(entry, 'oidc'), 'admin')
        registry.return_value.update_latest.reset_mock(side_effect=True)
        latest.side_effect = [(DIGEST, MANIFEST), (prior, b'previous')]
        registry.return_value.update_latest.side_effect = [MANIFEST, TimeoutError]
        failed = ValueError('OCI_DELIVERY_READBACK_FAILED')
        verify.side_effect = [failed, failed, None]
        with self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_READBACK_FAILED'):
            DELIVERY.promote(entry, 'oidc')
        self.assertEqual(registry.return_value.update_latest.call_args_list, [
            call('admin', DIGEST), call('admin', prior),
        ])

    @patch.object(DELIVERY, 'request')
    @patch.object(DELIVERY, 'latest_manifest')
    @patch.object(DELIVERY.SOURCE.GHCR, 'Registry')
    def test_newer_latest_is_kept_without_failing_batch(self, registry, latest, request):
        config = json.dumps({'config': {'Labels': {'io.cloudlinkpos.release-tag': 'admin-v0.3.294'}}}).encode()
        config_digest = 'sha256:' + hashlib.sha256(config).hexdigest()
        prior_raw = json.dumps({'config': {'digest': config_digest}}).encode()
        prior = 'sha256:' + hashlib.sha256(prior_raw).hexdigest()
        registry.return_value.verify_image.return_value = MANIFEST
        latest.return_value = (prior, prior_raw)
        request.return_value = (200, {}, config)
        self.assertEqual(DELIVERY.prepare_promotion(('admin', 'admin-v0.3.293', DIGEST), 'oidc'),
                         ('admin', None, 'admin-v0.3.294', prior))
        # 本次版本更新时照常推进。
        self.assertEqual(DELIVERY.prepare_promotion(('admin', 'admin-v0.3.295', DIGEST), 'oidc'),
                         ('admin', DIGEST, MANIFEST, prior))

    @patch.object(DELIVERY, 'promote')
    @patch.object(DELIVERY, 'prepare_promotion')
    @patch.object(DELIVERY.SOURCE, 'pull_token', return_value='oidc')
    @patch.object(DELIVERY, 'verify_batch')
    def test_finalize_promotes_others_when_one_service_is_superseded(self, batch, _token, prepare, promote):
        batch.return_value = [('admin', 'admin-v0.3.293', DIGEST), ('payment-api', 'payment-api-v0.2.10', DIGEST)]
        prepare.side_effect = lambda entry, _token: (
            ('admin', None, 'admin-v0.3.294', 'sha256:' + '9' * 64) if entry[0] == 'admin'
            else (entry[0], DIGEST, MANIFEST, None))
        DELIVERY.finalize()
        promote.assert_called_once_with(('payment-api', DIGEST, MANIFEST, None), 'oidc')

    def test_batch_requires_all_receipts_since_plan_before_promotion(self):
        env = {'SOURCE_SHA': 's', 'GITHUB_SHA': 'w', 'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '2', 'PLAN_ATTEMPT': '2',
               'EXPECTED_MATRIX': json.dumps({'include': [{'service': 'admin'}, {'service': 'file-api'}]})}
        item = {'service': 'admin', 'tag': 'admin-v0.3.128', 'digest': DIGEST, 'sourceSHA': 's',
                'schema': 'cloudlinkpos.public-full-build/v1', 'runID': '1', 'attempt': '2', 'workflowSHA': 'w'}
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / 'admin.json').write_text(json.dumps(item))
            with self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_BATCH_INCOMPLETE'):
                DELIVERY.verify_batch(folder, env)
            file = dict(item, service='file-api', tag='file-api-v0.3.48')
            (folder / 'file-api.json').write_text(json.dumps(dict(file, attempt='1')))
            with self.assertRaisesRegex(ValueError, 'OCI_DELIVERY_BATCH_INCOMPLETE'):
                DELIVERY.verify_batch(folder, env)
            self.assertEqual(len(DELIVERY.verify_batch(folder, dict(env, PLAN_ATTEMPT='1'))), 2)
            (folder / 'file-api.json').write_text(json.dumps(file))
            self.assertEqual(set(DELIVERY.verify_batch(folder, env)), {
                ('admin', 'admin-v0.3.128', DIGEST), ('file-api', 'file-api-v0.3.48', DIGEST),
            })


if __name__ == '__main__':
    unittest.main()
