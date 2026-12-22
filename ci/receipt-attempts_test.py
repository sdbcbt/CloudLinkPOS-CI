"""核对只重跑失败任务时的收据选取：沿用本次计划内的成功收据，拒绝其他运行、未来尝试与重复收据。"""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('receipt_attempts', Path(__file__).with_name('receipt-attempts.py'))
ATTEMPTS = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ATTEMPTS)


class SelectReceipts(unittest.TestCase):
    def pick(self, entries, planned='1', current='3', run='9'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'source-build-plan.json').write_text('{}')
            for index, (service, attempt, run_id) in enumerate(entries):
                target = root / f'{index}-receipt-{service}-attempt-{attempt}'
                target.mkdir()
                (target / (service + '.json')).write_text(json.dumps({'service': service, 'attempt': attempt, 'runID': run_id}))
            env = {'GITHUB_RUN_ID': run, 'GITHUB_RUN_ATTEMPT': current, 'PLAN_ATTEMPT': planned}
            return {name: item['attempt'] for name, item in ATTEMPTS.select(root, env).items()}

    def test_successful_service_is_inherited_and_rerun_service_uses_latest(self):
        self.assertEqual(self.pick([('user-api', '1', '9'), ('file-api', '1', '9'), ('file-api', '3', '9')]), {'user-api': '1', 'file-api': '3'})

    def test_attempts_are_compared_as_numbers(self):
        self.assertEqual(self.pick([('user-api', '9', '9'), ('user-api', '10', '9')], current='11'), {'user-api': '10'})

    def test_receipts_before_full_rerun_plan_are_ignored(self):
        self.assertEqual(self.pick([('user-api', '1', '9'), ('file-api', '2', '9')], planned='2'), {'file-api': '2'})

    def test_foreign_run_future_duplicate_or_malformed_attempt_is_rejected(self):
        for entries, options in (
            ([('user-api', '1', '8')], {}),
            ([('user-api', '4', '9')], {}),
            ([('user-api', '1', '9'), ('user-api', '1', '9')], {}),
            ([('user-api', '3', '9'), ('user-api', '1', '9'), ('user-api', '1', '9')], {}),
            ([('user-api', '01', '9')], {}),
            ([], {'planned': ''}),
            ([], {'planned': '4'}),
        ):
            with self.subTest(entries=entries, options=options), self.assertRaises(ValueError):
                self.pick(entries, **options)


if __name__ == '__main__':
    unittest.main()
