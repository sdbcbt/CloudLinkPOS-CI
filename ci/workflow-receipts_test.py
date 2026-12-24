"""核对重跑制品：按计划所属尝试读取计划，各轮收据分目录取回后再选取。"""
from pathlib import Path
import unittest

import yaml


class WorkflowReceipts(unittest.TestCase):
    def test_only_fleet_reads_receive_the_deployment_target(self):
        workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/full-version-build.yml').read_text())
        jobs = workflow['jobs']
        self.assertNotIn('FLEET_RELEASE_TARGET', workflow.get('env', {}))
        self.assertEqual(jobs['plan']['outputs']['policy'], '${{ steps.plan.outputs.policy }}')
        self.assertEqual(jobs['plan']['outputs']['target'], '${{ steps.fleet.outputs.target }}')
        commands = []
        for name, job in jobs.items():
            self.assertNotIn('FLEET_RELEASE_TARGET', job.get('env', {}))
            for step in job['steps']:
                env = step.get('env', {})
                if 'FLEET_RELEASE_TARGET' in env:
                    self.assertEqual(env['FLEET_RELEASE_TARGET'], '${{ secrets.FLEET_RELEASE_TARGET }}')
                    commands.append((name, step['run']))
                    if name in ('build', 'publish-receipts'):
                        self.assertEqual(env['EXPECTED_TARGET'], '${{ needs.plan.outputs.target }}')
                        self.assertEqual(env['EXPECTED_POLICY'], '${{ needs.plan.outputs.policy }}')
        self.assertEqual(commands, [('plan', 'python3 automation/ci/full-build.py checkout-fleet'),
                                    ('build', 'python3 automation/ci/full-build.py build'),
                                    ('publish-receipts', 'python3 automation/ci/publish-receipts.py --before-latest')])

    def test_policy_check_precedes_build_and_serial_latest(self):
        jobs = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/full-version-build.yml').read_text())['jobs']
        plan = jobs['plan']['steps']
        guard = next(step for step in plan if step.get('run', '').endswith('--check-plan'))
        self.assertNotIn('if', guard)
        self.assertEqual(guard['env']['EXPECTED_POLICY'], '${{ steps.plan.outputs.policy }}')
        publish = jobs['publish-receipts']
        self.assertEqual(publish['concurrency']['group'], 'full-version-receipts')
        steps = publish['steps']
        latest = next(i for i, step in enumerate(steps) if step.get('run', '').endswith('--finalize'))
        self.assertNotIn('if', steps[latest - 1])
        self.assertTrue(steps[latest - 1]['run'].endswith('--before-latest'))
        self.assertEqual(steps[latest - 1]['id'], 'preflight')
        for step in steps[latest:latest + 2]:
            self.assertIn("success() && steps.preflight.outcome == 'success'", step['if'])
        self.assertEqual(steps[latest - 1]['env']['PUBLISH_RECEIPTS'], '${{ inputs.publish_receipts }}')

    def test_plan_attempt_is_pinned_and_receipts_of_all_attempts_are_downloaded_separately(self):
        content = (Path(__file__).parents[1] / '.github/workflows/full-version-build.yml').read_text()
        self.assertEqual(content.count('name: source-build-plan-${{ github.run_attempt }}'), 1)
        self.assertEqual(content.count('name: source-build-plan-${{ needs.plan.outputs.attempt }}'), 1)
        self.assertEqual(content.count('PLAN_ATTEMPT: ${{ needs.plan.outputs.attempt }}'), 3)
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
