"""核对原始仓库私有性及不可变版本失败闭锁。"""
import importlib.util
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('ghcr_publish', Path(__file__).with_name('ghcr-publish.py'))
GHCR = importlib.util.module_from_spec(spec)
spec.loader.exec_module(GHCR)


class Publication(unittest.TestCase):
    def test_public_package_and_unknown_privacy_fail_closed(self):
        for status, raw in ((200, b'{"visibility":"public"}'), (403, b'')):
            with patch.dict(GHCR.os.environ, {'GITHUB_TOKEN': 'test'}), patch.object(GHCR, 'request', return_value=(status, {}, raw)), self.assertRaises(ValueError):
                GHCR.Registry().check_private_existing()

    def test_existing_or_unverified_tag_is_never_overwritten(self):
        for status in (200, 401, 500):
            with patch.object(GHCR.Registry, 'authenticated', return_value=(status, {}, b'')), self.assertRaises(ValueError):
                GHCR.Registry().reject_existing_tags(['svc-v1.0.0'])

    def test_anonymous_proof_targets_this_digest_even_when_token_denied(self):
        digest = 'sha256:' + 'a' * 64
        with patch.object(GHCR.Registry, 'verify_image'), patch.object(GHCR, 'token', return_value=None), patch.object(GHCR, 'request', return_value=(401, {}, b'')) as request:
            self.assertEqual(GHCR.Registry().prove_private(digest)['image_digest'], digest)
            self.assertTrue(request.call_args.args[0].endswith('/manifests/' + digest))
        with patch.object(GHCR.Registry, 'verify_image'), patch.object(GHCR, 'token', return_value='test'), patch.object(GHCR, 'request', return_value=(200, {}, b'')), self.assertRaises(ValueError):
            GHCR.Registry().prove_private(digest)

    def test_public_read_stops_even_if_a_later_request_would_be_denied(self):
        digest = 'sha256:' + 'a' * 64
        for status, code in ((200, 'GHCR_ANONYMOUS_READ_NOT_DENIED'), (404, 'GHCR_ANONYMOUS_READ_NOT_DENIED'), (408, 'GHCR_ANONYMOUS_STATE_UNAVAILABLE'), (429, 'GHCR_ANONYMOUS_STATE_UNAVAILABLE'), (503, 'GHCR_ANONYMOUS_STATE_UNAVAILABLE')):
            with self.subTest(status=status), patch.object(GHCR.Registry, 'verify_image'), patch.object(GHCR, 'token', return_value=None), patch.object(GHCR, 'request', return_value=(status, {}, b'')), self.assertRaisesRegex(ValueError, code):
                GHCR.Registry().prove_private(digest)

    def test_manifest_read_separates_unavailable_from_denied(self):
        for status, code in ((404, 'GHCR_MANIFEST_UNAVAILABLE'), (502, 'GHCR_MANIFEST_UNAVAILABLE'), (403, 'GHCR_MANIFEST_READ_FAILED')):
            with self.subTest(status=status), patch.object(GHCR.Registry, 'authenticated', return_value=(status, {}, b'')), self.assertRaisesRegex(ValueError, code):
                GHCR.Registry().manifest('tag')

    @patch.object(GHCR.urllib.request, 'build_opener')
    def test_anonymous_success_does_not_wait_for_body(self, opener):
        open_url = opener.return_value.open
        response = open_url.return_value.__enter__.return_value
        response.status = 200
        response.read.side_effect = TimeoutError()
        with patch.object(GHCR.Registry, 'verify_image'), patch.object(GHCR, 'token', return_value='anonymous'), self.assertRaisesRegex(ValueError, 'GHCR_ANONYMOUS_READ_NOT_DENIED'):
            GHCR.Registry().prove_private('sha256:' + 'a' * 64)
        open_url.assert_called_once()
        response.read.assert_not_called()

    def test_wrong_manifest_digest_is_rejected(self):
        raw = json.dumps({'schemaVersion': 2, 'layers': []}).encode()
        with patch.object(GHCR.Registry, 'authenticated', return_value=(200, {}, raw)), self.assertRaises(ValueError):
            GHCR.Registry().verify_image('tag', 'sha256:' + 'a' * 64)


if __name__ == '__main__':
    unittest.main()
