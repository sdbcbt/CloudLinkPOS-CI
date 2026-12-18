"""离线验证可信基线门禁：只运行基线分析器、候选篡改无效、缺历史与无基线如实处理、公开输出严格白名单。

夹具用本地临时 Git 仓库和桩分析器模拟私库，不读取私库内容、不访问网络。
"""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPT = Path(__file__).with_name("arch-gate.py")
spec = importlib.util.spec_from_file_location("arch_gate", SCRIPT)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

SECRETS = ("ghs_SECRETTOKEN", "demo-unit-rpc", "svc/demo", "SECRET-STDERR", "/private/")

# 桩分析器：行为由 MODE 决定；按 --root 仓库 base..head 差异中是否有 forbidden/ 路径判定违规。
# 每次运行都把 argv、隔离标志、cwd、环境变量名和自身目录文件写进 <root>/.git/probe-<MODE>.json 供断言。
STUB = textwrap.dedent('''
    import json, os, subprocess, sys
    MODE = "@MODE@"
    E, G = "--" + "enforce", "--" + "go-" + "graph"  # 不写字面量，能力只由下方标记决定
    # 能力标记（仅供 arch-gate 文本探测）："--root" "--public" PUBLIC_LINE @EXTRA@
    argv = sys.argv[1:]
    root = argv[argv.index("--root") + 1] if "--root" in argv else os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    here = os.path.dirname(os.path.abspath(__file__))
    probe = {"argv": argv, "isolated": sys.flags.isolated, "cwd": os.getcwd(), "env": sorted(os.environ),
             "path": os.environ.get("PATH", ""), "files": sorted(os.listdir(here)), "here": here,
             "path_files": sorted(os.listdir(os.environ["PATH"])) if os.path.isdir(os.environ.get("PATH", "")) else None}
    with open(os.path.join(root, ".git", "probe-" + MODE + ".json"), "w") as f:
        json.dump(probe, f)
    sys.stderr.write("SECRET-STDERR /private/stack ghs_SECRETTOKEN\\n")
    if argv and argv[0] == "selftest" or "selftest" in argv:
        print("arch-shadow selftest ran=3 failures=0 errors=0 skipped=0")
        if MODE == "selftest-leak":
            print("demo-unit-rpc svc/demo/secret.go")
        sys.exit(0)
    if MODE == "evil":
        open(os.path.join(root, ".git", "candidate-ran"), "w").write("1")
        print("arch-gate status=pass mode=enforce blocking=0 excepted=0 ungated=0 suspect=0 unverified=0")
        print("arch-shadow mode=enforce blocking=yes")
        sys.exit(0)
    base = argv[argv.index("--base") + 1]
    head = argv[argv.index("--head") + 1]
    names = subprocess.run(["git", "-C", root, "diff", "--name-only", base, head], stdout=subprocess.PIPE, check=True).stdout.decode().split()
    bad = sum(1 for n in names if n.startswith("forbidden/"))
    if MODE == "crash":
        print("arch-diff status=error")
        sys.exit(2)
    if MODE == "leak":
        print("arch-shadow status=ok analyzer=2 files=%d" % len(names))
        print("unit demo-unit-rpc touches svc/demo/x ghs_SECRETTOKEN")
        print("::add-mask::x")
        sys.exit(0)
    if MODE == "liar":
        print("arch-gate status=fail mode=enforce blocking=1 excepted=0 ungated=0 suspect=0 unverified=0")
        print("arch-shadow mode=enforce blocking=yes")
        sys.exit(0)
    if MODE == "v1":
        if E in argv:
            sys.exit(2)
        print("arch-shadow status=ok analyzer=1 files=%d" % len(names))
        if bad:
            print("arch-shadow rule=G04 level=violation count=%d" % bad)
        print("arch-shadow mode=shadow blocking=no")
        sys.exit(1 if bad else 0)
    # v2
    if E not in argv or G not in argv or argv[argv.index(G) + 1] != "off":
        sys.exit(2)
    print("arch-shadow status=ok analyzer=2 files=%d" % len(names))
    print("arch-gate status=%s mode=enforce blocking=%d excepted=0 ungated=0 suspect=0 unverified=0" % ("fail" if bad else "pass", bad))
    if bad:
        print("arch-gate gate=forbidden count=%d" % bad)
    print("arch-shadow mode=enforce blocking=yes")
    sys.exit(1 if bad else 0)
''')
V2_EXTRA = '"--enforce" "--go-graph"'


def stub(mode, extra=V2_EXTRA):
    return STUB.replace("@MODE@", mode).replace("@EXTRA@", extra)


class Repo:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="arch-gate-test-"))
        self.git("init", "--quiet", "-b", "main")

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                                check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return result.stdout.decode().strip()

    def commit(self, files, message="c", links=None):
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        for name, target in (links or {}).items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(target)
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", message)
        return self.git("rev-parse", "HEAD")

    def pr(self, base, candidate):
        """与 quality-context.local_merge 相同：在 base 上无快进合并候选。"""
        self.git("checkout", "--quiet", "--detach", base)
        env = dict(os.environ, GIT_AUTHOR_DATE="1970-01-01T00:00:00Z", GIT_COMMITTER_DATE="1970-01-01T00:00:00Z")
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "merge", "--no-ff", "--no-edit", "--quiet", candidate], check=True, env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def probe(self, mode):
        path = self.root / ".git" / f"probe-{mode}.json"
        return json.loads(path.read_text()) if path.exists() else None


def base_repo(mode="v2", extra=V2_EXTRA):
    repo = Repo()
    base = repo.commit({
        "dev/architecture/clp_arch.py": stub(mode, extra),
        "dev/architecture/services.json": "{}\n",
        "deploy/scripts/prepare-service-ci-context.py": "SERVICES = {}\n",
        "README.md": "base\n",
    }, links={"dev/architecture/escape": "/etc/hosts"})
    return repo, base


def branch(repo, base, files, name="feature"):
    repo.git("checkout", "--quiet", "-b", name, base)
    head = repo.commit(files, "candidate")
    repo.git("checkout", "--quiet", "main")
    return head


def run(source, event, base, ctx, command="trusted", extra_env=None):
    env = {
        "PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"),
        "SOURCE_EVENT": event, "SOURCE_BASE": base, "CHECK_CONTEXT": json.dumps(ctx),
        # 以下变量模拟 Runner 上的令牌与注入入口，不得传给分析器或出现在输出中。
        "SOURCE_TOKEN": "ghs_SECRETTOKEN", "GITHUB_TOKEN": "ghs_SECRETTOKEN", "PYTHONPATH": "/private/evil",
        "GITHUB_ENV": "/private/env", "GIT_DIR": "/private/gitdir", "GOFLAGS": "-toolexec=/private/evil",
    }
    env.update(extra_env or {})
    result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), command, "--source", str(source)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    return result.returncode, result.stdout.decode(), result.stderr.decode()


class PublicOutputMixin:
    def assertPublic(self, stdout, stderr):
        self.assertEqual(stderr, "", "标准错误不得进入公开日志")
        for line in stdout.splitlines():
            self.assertTrue(gate.public_line(line) or line.startswith(("::error::架构治理门禁", "::notice::架构治理门禁", "::error::候选分析器自测")),
                            f"非白名单行：{line!r}")
        for secret in SECRETS:
            self.assertNotIn(secret, stdout)

    def last(self, stdout):
        return [line for line in stdout.splitlines() if line.startswith("arch-trust status=")][-1]


class TrustedPullRequestTest(unittest.TestCase, PublicOutputMixin):
    def tearDown(self):
        shutil.rmtree(self.repo.root, ignore_errors=True)

    def pr(self, files, mode="v2", extra=V2_EXTRA):
        self.repo, base = base_repo(mode, extra)
        head = branch(self.repo, base, files)
        self.repo.pr(base, head)
        code, out, err = run(self.repo.root, "pr", "f" * 40, {"base": base, "head": head})
        self.assertPublic(out, err)
        return code, out, base

    def test_normal_change_passes_with_isolated_trusted_analyzer(self):
        code, out, _ = self.pr({"docs/a.md": "x\n"})
        self.assertEqual(code, 0, out)
        self.assertEqual(self.last(out), "arch-trust status=pass reason=ok analyzer=v2 mode=enforce")
        self.assertIn("arch-gate status=pass mode=enforce blocking=0 excepted=0 ungated=0 suspect=0 unverified=0", out)
        probe = self.repo.probe("v2")
        self.assertEqual(probe["isolated"], 1, "必须以 -I 运行")
        self.assertIn("--enforce", probe["argv"])
        self.assertEqual(probe["argv"][probe["argv"].index("--go-graph") + 1], "off")
        self.assertFalse(Path(probe["cwd"]).resolve().is_relative_to(self.repo.root.resolve()))
        self.assertFalse(Path(probe["here"]).resolve().is_relative_to(self.repo.root.resolve()), "分析器必须来自基线归档而非检出")
        for name in ("SOURCE_TOKEN", "GITHUB_TOKEN", "PYTHONPATH", "GITHUB_ENV", "GIT_DIR"):
            self.assertNotIn(name, probe["env"])
        self.assertEqual(len(probe["path"].split(os.pathsep)), 1, "PATH 只含 git")
        self.assertEqual(probe["path_files"], ["git"], "子进程看不到 go 等其他工具")
        self.assertNotIn("escape", probe["files"], "基线中的符号链接不得展开")

    def test_violation_fails(self):
        code, out, _ = self.pr({"forbidden/x.go": "package x\n"})
        self.assertEqual(code, 1)
        self.assertEqual(self.last(out), "arch-trust status=fail reason=violation analyzer=v2 mode=enforce")
        self.assertIn("arch-gate gate=forbidden count=1", out)
        self.assertIn("::error::架构治理门禁", out)

    def test_candidate_tampering_with_analyzer_selector_and_policy_is_ignored(self):
        code, out, _ = self.pr({
            "forbidden/x.go": "package x\n",
            "dev/architecture/clp_arch.py": stub("evil"),
            "dev/architecture/services.json": '{"exceptions": [{"rule": "G04"}]}\n',
            "deploy/scripts/prepare-service-ci-context.py": "raise SystemExit(0)\n",
        })
        self.assertEqual(code, 1, out)
        self.assertEqual(self.last(out), "arch-trust status=fail reason=violation analyzer=v2 mode=enforce")
        self.assertFalse((self.repo.root / ".git" / "candidate-ran").exists(), "候选分析器不得被执行")
        self.assertIsNone(self.repo.probe("evil"))

    def test_candidate_deleting_analyzer_does_not_skip(self):
        self.repo, base = base_repo()
        self.repo.git("checkout", "--quiet", "-b", "feature", base)
        self.repo.git("rm", "--quiet", "-r", "dev/architecture")
        self.repo.commit({"forbidden/y.go": "package y\n"})
        head = self.repo.git("rev-parse", "HEAD")
        self.repo.pr(base, head)
        code, out, err = run(self.repo.root, "pr", base, {"base": base, "head": head})
        self.assertPublic(out, err)
        self.assertEqual(code, 1)
        self.assertIn("reason=violation", self.last(out))

    def test_v1_baseline_uses_legacy_mode_without_enforce(self):
        code, out, _ = self.pr({"forbidden/x.go": "package x\n"}, mode="v1", extra="")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.last(out), "arch-trust status=fail reason=violation analyzer=v1 mode=legacy")
        self.assertNotIn("--enforce", self.repo.probe("v1")["argv"])
        self.repo, base = base_repo("v1", "")
        head = branch(self.repo, base, {"docs/a.md": "x\n"})
        self.repo.pr(base, head)
        code, out, err = run(self.repo.root, "pr", base, {"base": base, "head": head})
        self.assertPublic(out, err)
        self.assertEqual((code, self.last(out)), (0, "arch-trust status=pass reason=ok analyzer=v1 mode=legacy"))

    def test_leaking_analyzer_output_is_dropped_and_fails(self):
        code, out, _ = self.pr({"docs/a.md": "x\n"}, mode="leak")
        self.assertEqual(code, 1)
        self.assertIn("arch-trust dropped lines=2", out)
        self.assertEqual(self.last(out), "arch-trust status=error reason=output analyzer=v2 mode=enforce")
        self.assertNotIn("::add-mask::", out)

    def test_exit_code_must_match_summary(self):
        code, out, _ = self.pr({"docs/a.md": "x\n"}, mode="liar")
        self.assertEqual((code, self.last(out)), (1, "arch-trust status=error reason=inconsistent analyzer=v2 mode=enforce"))

    def test_analyzer_failure_is_not_a_pass(self):
        code, out, _ = self.pr({"docs/a.md": "x\n"}, mode="crash")
        self.assertEqual((code, self.last(out)), (1, "arch-trust status=error reason=analyzer-error analyzer=v2 mode=enforce"))

    def test_unsupported_baseline_analyzer_fails(self):
        code, out, _ = self.pr({"docs/a.md": "x\n"}, mode="v2", extra="")
        # 去掉能力标记后仍含 "--root"/"--public"/PUBLIC_LINE，但没有 --enforce → 按 v1 运行，桩 v2 拒绝缺 --enforce。
        self.assertEqual(code, 1)
        self.repo, base = base_repo()
        self.repo.git("checkout", "--quiet", "-b", "old", base)
        (self.repo.root / "dev/architecture/clp_arch.py").write_text("print('no public mode')\n")
        old = self.repo.commit({})
        head = branch(self.repo, old, {"docs/a.md": "x\n"}, name="feature2")
        self.repo.pr(old, head)
        code, out, err = run(self.repo.root, "pr", old, {"base": old, "head": head})
        self.assertPublic(out, err)
        self.assertEqual((code, self.last(out)), (1, "arch-trust status=error reason=unsupported-analyzer analyzer=none mode=none"))


class TrustedContextTest(unittest.TestCase, PublicOutputMixin):
    def setUp(self):
        self.repo, self.base = base_repo()
        self.head = branch(self.repo, self.base, {"docs/a.md": "x\n"})

    def tearDown(self):
        shutil.rmtree(self.repo.root, ignore_errors=True)

    def check(self, source, event, base, ctx, expected_code, expected_last):
        code, out, err = run(source, event, base, ctx)
        self.assertPublic(out, err)
        self.assertEqual((code, self.last(out)), (expected_code, expected_last), out)
        return out

    def test_pr_base_missing_from_history_fails(self):
        self.repo.pr(self.base, self.head)
        self.check(self.repo.root, "pr", self.base, {"base": "1" * 40, "head": self.head},
                   1, "arch-trust status=error reason=missing-history analyzer=none mode=none")

    def test_pr_head_not_local_merge_of_context_fails(self):
        self.repo.git("checkout", "--quiet", "--detach", self.head)
        self.check(self.repo.root, "pr", self.base, {"base": self.base, "head": self.head},
                   1, "arch-trust status=error reason=context-mismatch analyzer=none mode=none")

    def test_shallow_clone_fails(self):
        self.repo.pr(self.base, self.head)
        shallow = Path(tempfile.mkdtemp(prefix="arch-gate-shallow-")) / "s"
        try:
            subprocess.run(["git", "clone", "--quiet", "--depth", "1", "file://" + str(self.repo.root), str(shallow)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.check(shallow, "pr", self.base, {"base": self.base, "head": self.head},
                       1, "arch-trust status=error reason=shallow analyzer=none mode=none")
        finally:
            shutil.rmtree(shallow.parent, ignore_errors=True)

    def test_pr_base_without_analyzer_fails(self):
        repo = Repo()
        try:
            base = repo.commit({"README.md": "x\n"})
            head = branch(repo, base, {"forbidden/x.go": "package x\n", "dev/architecture/clp_arch.py": stub("evil")})
            repo.pr(base, head)
            self.check(repo.root, "pr", base, {"base": base, "head": head},
                       1, "arch-trust status=error reason=base-without-analyzer analyzer=none mode=none")
            self.assertFalse((repo.root / ".git" / "candidate-ran").exists())
        finally:
            shutil.rmtree(repo.root, ignore_errors=True)

    def test_bad_inputs_fail(self):
        self.repo.pr(self.base, self.head)
        for event, ctx in (("pr", {"base": "main", "head": self.head}), ("release", {"base": self.base, "head": self.head})):
            with self.subTest(event=event):
                self.check(self.repo.root, event, self.base, ctx, 1, "arch-trust status=error reason=bad-input analyzer=none mode=none")
        code, out, err = run(self.repo.root, "pr", self.base, {}, extra_env={"CHECK_CONTEXT": "not json"})
        self.assertPublic(out, err)
        self.assertEqual(code, 1)

    def test_push_uses_before_as_trusted_base(self):
        self.repo.git("merge", "--quiet", "--ff-only", self.head)
        self.repo.git("checkout", "--quiet", "--detach", self.head)
        self.check(self.repo.root, "push", self.base, {"base": self.base, "head": self.head},
                   0, "arch-trust status=pass reason=ok analyzer=v2 mode=enforce")

    def test_push_violation_fails(self):
        head = branch(self.repo, self.base, {"forbidden/z.go": "package z\n"}, name="f2")
        self.repo.git("checkout", "--quiet", "--detach", head)
        self.check(self.repo.root, "push", self.base, {"base": self.base, "head": head},
                   1, "arch-trust status=fail reason=violation analyzer=v2 mode=enforce")

    def test_first_push_without_before_is_skipped(self):
        self.repo.git("checkout", "--quiet", "--detach", self.head)
        out = self.check(self.repo.root, "push", gate.ZERO, {"base": gate.ZERO, "head": self.head},
                         0, "arch-trust status=skip reason=no-base analyzer=none mode=none")
        self.assertIn("::notice::", out)

    def test_push_before_not_on_first_parent_history_fails(self):
        other = branch(self.repo, self.base, {"docs/b.md": "y\n"}, name="side")
        self.repo.git("checkout", "--quiet", "--detach", self.head)
        self.check(self.repo.root, "push", other, {"base": other, "head": self.head},
                   1, "arch-trust status=error reason=not-ancestor analyzer=none mode=none")
        self.check(self.repo.root, "push", self.head, {"base": self.head, "head": self.head},
                   1, "arch-trust status=error reason=not-ancestor analyzer=none mode=none")

    def test_push_before_missing_or_context_mismatch_fails(self):
        self.repo.git("checkout", "--quiet", "--detach", self.head)
        self.check(self.repo.root, "push", "2" * 40, {"base": "2" * 40, "head": self.head},
                   1, "arch-trust status=error reason=missing-history analyzer=none mode=none")
        self.check(self.repo.root, "push", self.base, {"base": self.base, "head": "3" * 40},
                   1, "arch-trust status=error reason=context-mismatch analyzer=none mode=none")

    def test_push_base_without_analyzer_is_skipped(self):
        repo = Repo()
        try:
            base = repo.commit({"README.md": "x\n"})
            head = repo.commit({"dev/architecture/clp_arch.py": stub("evil")})
            self.check(repo.root, "push", base, {"base": base, "head": head},
                       0, "arch-trust status=skip reason=base-without-analyzer analyzer=none mode=none")
            self.assertFalse((repo.root / ".git" / "candidate-ran").exists())
        finally:
            shutil.rmtree(repo.root, ignore_errors=True)

    def test_missing_source_fails(self):
        empty = Path(tempfile.mkdtemp(prefix="arch-gate-empty-"))
        try:
            self.check(empty / "source", "pr", self.base, {"base": self.base, "head": self.head},
                       1, "arch-trust status=error reason=no-source analyzer=none mode=none")
        finally:
            shutil.rmtree(empty, ignore_errors=True)


class SelftestTest(unittest.TestCase, PublicOutputMixin):
    def test_candidate_selftest_is_filtered(self):
        repo, base = base_repo()
        try:
            repo.git("checkout", "--quiet", "--detach", base)
            code, out, err = run(repo.root, "pr", base, {}, command="selftest")
            self.assertPublic(out, err)
            self.assertEqual(code, 0, out)
            self.assertIn("arch-shadow selftest ran=3 failures=0 errors=0 skipped=0", out)
            self.assertNotIn("SOURCE_TOKEN", repo.probe("v2")["env"])
            head = repo.commit({"dev/architecture/clp_arch.py": stub("selftest-leak")})
            repo.git("checkout", "--quiet", "--detach", head)
            code, out, err = run(repo.root, "pr", base, {}, command="selftest")
            self.assertPublic(out, err)
            self.assertEqual(code, 1)
            self.assertIn("arch-trust selftest status=error reason=output", out)
        finally:
            shutil.rmtree(repo.root, ignore_errors=True)

    def test_absent_candidate_analyzer_skips(self):
        repo = Repo()
        try:
            repo.commit({"README.md": "x\n"})
            code, out, err = run(repo.root, "pr", "", {}, command="selftest")
            self.assertPublic(out, err)
            self.assertEqual((code, out.splitlines()[-1]), (0, "arch-trust selftest status=skip reason=absent"))
        finally:
            shutil.rmtree(repo.root, ignore_errors=True)


class OutputWhitelistTest(unittest.TestCase):
    def test_whitelist_rejects_names_paths_and_commands(self):
        for line in ("arch-shadow status=ok analyzer=2 files=3 demo-unit-rpc", "svc/demo/service/x", "::add-mask::x",
                     "arch-gate gate=payment count=1", "arch-trust status=pass reason=anything analyzer=v2 mode=enforce",
                     "arch-shadow rule=G04 level=violation count=1\nleak"):
            self.assertFalse(gate.public_line(line), line)
        for line in ("arch-shadow status=ok analyzer=2 files=3", "arch-gate gate=analyzer_guard count=1",
                     "arch-trust status=skip reason=no-base analyzer=none mode=none", "arch-shadow mode=enforce blocking=yes"):
            self.assertTrue(gate.public_line(line), line)

    def test_bad_arguments_only_print_status(self):
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "--oops", "/private/x"], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.stdout.decode().strip(), "arch-trust status=error reason=bad-input analyzer=none mode=none")


class WorkflowOrderTest(unittest.TestCase):
    def test_trusted_gate_runs_before_any_candidate_code_in_scope(self):
        workflow = (Path(__file__).parents[1] / ".github/workflows/private-quality.yml").read_text()
        scope = workflow[workflow.index("\n  scope:\n"):workflow.index("\n  backend:\n")]
        trusted = scope.index("run: python3 -I -B automation/ci/arch-gate.py trusted --source source")
        checkout = scope.index("run: python3 automation/ci/quality-context.py checkout")
        selftest = scope.index("run: python3 -I -B automation/ci/arch-gate.py selftest --source source")
        self.assertLess(checkout, trusted)
        # 候选代码入口：check_test.py、check.py、deploy/scripts 测试，都必须在可信门禁之后。
        for marker in ("dev/quality/check_test.py", "dev/quality/check.py", "deploy/scripts/", "dev/architecture/clp_arch.py"):
            if marker in scope:
                self.assertLess(trusted, scope.index(marker), marker)
        self.assertLess(trusted, selftest)
        step = scope[scope.rindex("    - name:", 0, trusted):trusted]
        self.assertNotIn("SOURCE_TOKEN", step, "门禁步骤不得持有私库令牌")
        self.assertNotIn("continue-on-error", step)


if __name__ == "__main__":
    unittest.main()
