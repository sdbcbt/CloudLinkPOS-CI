"""架构影响报告：写入目标校验、公开输出过滤、令牌隔离与工作流契约。"""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("arch_reports", ROOT / "ci/arch-reports.py")
reports = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reports)

FILE_COMMANDS = ("GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE")
# 桩脚本代替私库的 publish_reports.py：把收到的环境写到文件，并按需输出内容。
STUB = '''import json, os, sys
json.dump({"argv": sys.argv[1:], "env": dict(os.environ)}, open(os.environ["STUB_LOG"], "w"))
print("payment-rpc apps/backend/secret.go", file=sys.stderr)
print(os.environ["STUB_OUT"])
sys.exit(int(os.environ["STUB_CODE"]))
'''


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)


class TargetTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(reports.parse_target("  "), "")
        self.assertEqual(reports.parse_target('{"repository": "sdbcbt/reports"}'), "reports")
        for raw in ("x", "[]", "{}", '{"repository": 1}', '{"repository": "other/reports"}', '{"repository": "sdbcbt/CloudLinkPOS-CI"}',
                    '{"repository": "sdbcbt/cloudlinkpos-ci"}', '{"repository": "sdbcbt/a/b"}', '{"repository": "sdbcbt/a\\nb"}',
                    '{"repository": "sdbcbt/reports", "token": "x"}'):
            with self.subTest(raw=raw), self.assertRaises(reports.Stop):
                reports.parse_target(raw)

    def run_target(self, raw):
        with tempfile.TemporaryDirectory() as tmp:
            output = pathlib.Path(tmp) / "output"
            output.touch()
            with mock.patch.dict(os.environ, {"ARCH_REPORTS_TARGET": raw, "GITHUB_OUTPUT": str(output)}), contextlib.redirect_stdout(io.StringIO()) as out:
                code = reports.main(["target"])
            return code, out.getvalue(), output.read_text()

    def test_command(self):
        self.assertEqual(self.run_target(""), (0, "arch-reports status=skip reason=unconfigured\n", ""))
        self.assertEqual(self.run_target('{"repository": "sdbcbt/reports"}'), (0, "::add-mask::reports\n", "repository=reports\n"))
        self.assertEqual(self.run_target('{"repository": "evil/x"}'), (1, "arch-reports status=error reason=target\n", ""))


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.source, self.log, bin_dir = base / "private", base / "log.json", base / "bin"
        (self.source / "dev/architecture").mkdir(parents=True)
        (self.source / "apps/backend").mkdir(parents=True)
        (self.source / "dev/architecture/publish_reports.py").write_text(STUB)
        (self.source / "apps/backend/go.mod").write_text("module x\n")
        git(self.source, "init", "-q", "-b", "main")
        git(self.source, "add", "-A")
        git(self.source, "commit", "-qm", "x")
        bin_dir.mkdir()
        self.go = bin_dir / "go"
        self.go.write_text('#!/bin/sh\necho "私库依赖" >&2\nenv > "$GO_LOG"\nexit ${GO_CODE:-0}\n')
        self.go.chmod(0o755)
        self.env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "RUNNER_TEMP": str(base), "STUB_LOG": str(self.log), "GO_LOG": str(base / "go.env"),
                    "SOURCE_TOKEN": "read-token", "REPORTS_TOKEN": "write-token", "REPORTS_REPOSITORY": "reports",
                    **{name: str(base / name) for name in FILE_COMMANDS}}

    def sync(self, out, code=0, **env):
        with mock.patch.dict(os.environ, {**self.env, "STUB_OUT": out, "STUB_CODE": str(code), **env}), \
                contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            with mock.patch.object(reports, "sync", lambda: SYNC(str(self.source))):
                result = reports.main(["sync"])
        self.assertEqual(stderr.getvalue(), "")
        return result, stdout.getvalue()

    def test_success_and_token_isolation(self):
        line = "arch-reports status=ok generated=2 published=2 failed=0"
        self.assertEqual(self.sync(line), (0, line + "\n"))
        call = json.loads(self.log.read_text())
        self.assertNotIn("write-token", " ".join(call["argv"]))
        self.assertNotIn("read-token", " ".join(call["argv"]))
        self.assertEqual(call["argv"][call["argv"].index("--reports-remote") + 1], "https://github.com/sdbcbt/reports.git")
        self.assertEqual((call["env"]["GH_TOKEN"], call["env"]["CLP_ARCH_REPORTS_TOKEN"], call["env"]["CLP_ARCH_REPORTS_CI"]), ("read-token", "write-token", "1"))
        self.assertFalse(set(FILE_COMMANDS) & set(call["env"]), "步骤摘要等文件命令通道不能交给私库脚本")
        go_env = pathlib.Path(self.env["GO_LOG"]).read_text()
        self.assertNotIn("-token", go_env)
        self.assertNotIn("GIT_CONFIG_", go_env)
        self.assertNotIn("GITHUB_STEP_SUMMARY", go_env)
        self.assertEqual([p.name for p in pathlib.Path(self.tmp.name).glob("arch-reports-*")], [], "临时源码与报告必须清理")

    def test_budget_covers_worst_case(self):
        # 主线每个提交 2 份（快照、差异），30 个 PR 各 3 份（差异及两端快照）；额度不足会让首次运行失败。
        self.assertGreaterEqual(int(reports.MAX_NEW), int(reports.COMMITS) * 2 + 30 * 3)

    def test_only_whitelisted_line_is_public(self):
        for out in ("payment-rpc", "arch-reports status=ok generated=1\npayment-rpc", "arch-reports status=ok path=apps/x", "arch-reports status=ok generated=a", ""):
            with self.subTest(out=out):
                self.assertEqual(self.sync(out), (1, "arch-reports status=error reason=output\n"))

    def test_failures_stay_red(self):
        partial = "arch-reports status=partial generated=1 failed=1"
        self.assertEqual(self.sync(partial, 1), (1, partial + "\n"))
        self.assertEqual(self.sync("arch-reports status=ok", 1)[0], 1)
        self.assertEqual(self.sync("arch-reports status=ok", GO_CODE="1"), (1, "arch-reports status=error reason=modules\n"))
        self.assertEqual(self.sync("arch-reports status=ok", REPORTS_REPOSITORY="CloudLinkPOS-CI"), (1, "arch-reports status=error reason=target\n"))


SYNC = reports.sync


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / ".github/workflows/architecture-reports.yml").read_text(encoding="utf-8")
        self.workflow = yaml.safe_load(self.text)

    def test_follows_bot_dispatched_main_build(self):
        main = yaml.safe_load((ROOT / ".github/workflows/private-main.yml").read_text(encoding="utf-8"))
        self.assertEqual(self.workflow["on"], {"workflow_run": {"workflows": [main["name"]], "types": ["requested"]}})
        first = self.workflow["jobs"]["sync"]["steps"][0]
        self.assertEqual(first["env"]["DISPATCH_ACTOR"], "${{ github.event.workflow_run.actor.login }}")
        self.assertIn('!= "cloudlinkpos-ci-notifier[bot]"', first["run"])
        self.assertIn("exit 1", first["run"])

    def test_no_public_output_channel(self):
        self.assertEqual(self.workflow["permissions"], {})
        self.assertNotIn("permissions", self.workflow["jobs"]["sync"])
        for word in ("upload-artifact", "actions/cache", "GITHUB_STEP_SUMMARY", "secrets: inherit"):
            self.assertNotIn(word, self.text)
        steps = {step.get("id"): step for step in self.workflow["jobs"]["sync"]["steps"] if step.get("id")}
        self.assertEqual(steps["setup-go"]["with"]["cache"], False)
        self.assertEqual(steps["source"]["with"]["permission-contents"], "read")
        self.assertEqual(steps["source"]["with"]["app-id"], "${{ vars.CI_APP_ID }}")
        self.assertEqual(steps["reports"]["with"]["app-id"], "${{ vars.ARCH_REPORTS_APP_ID }}")


if __name__ == "__main__":
    unittest.main()
