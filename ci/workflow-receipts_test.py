"""核对重跑制品：按计划所属尝试读取计划，各轮收据分目录取回后再选取。"""
from pathlib import Path
import unittest


class WorkflowReceipts(unittest.TestCase):
    def test_plan_attempt_is_pinned_and_receipts_of_all_attempts_are_downloaded_separately(self):
        content = (Path(__file__).parents[1] / '.github/workflows/full-version-build.yml').read_text()
        self.assertEqual(content.count('name: source-build-plan-${{ github.run_attempt }}'), 1)
        self.assertEqual(content.count('name: source-build-plan-${{ needs.plan.outputs.attempt }}'), 1)
        self.assertEqual(content.count('PLAN_ATTEMPT: ${{ needs.plan.outputs.attempt }}'), 2)
        self.assertIn('name: receipt-${{ matrix.service }}-attempt-${{ github.run_attempt }}', content)
        self.assertIn("gh run download \"$GITHUB_RUN_ID\" --repo \"$GITHUB_REPOSITORY\" --pattern 'receipt-*-attempt-*' --dir input/receipts >/dev/null 2>&1; then", content)
        self.assertEqual(content.count('uses: actions/download-artifact@'), 1)
        self.assertNotIn('merge-multiple', content)
        self.assertNotIn('  distribute:', content)
        self.assertIn("needs.build.result == 'success'", content)
        self.assertNotIn('pattern: receipt-*\n', content)
        self.assertIn('Re-run failed jobs', content)
        self.assertIn('  queue: max', content)


if __name__ == '__main__':
    unittest.main()
