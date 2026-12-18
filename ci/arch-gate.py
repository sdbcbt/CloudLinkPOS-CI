"""从可信基线运行私库服务治理门禁，公开日志只输出白名单计数。

用法（在 scope 作业中、任何候选代码执行之前）：
  python3 -I -B automation/ci/arch-gate.py trusted --source source
  python3 -I -B automation/ci/arch-gate.py selftest --source source   # 候选分析器自测，须在 trusted 之后

trusted 的信任根：
- 基线只取 context 已验证的提交：PR 为本地合并提交的第一父（当前主线 base），推送为通知的 before
  （须在 HEAD 首父链上）。候选提交里的分析器、选服脚本与治理清单都不执行、不作为规则来源。
- 从基线 `git archive` 出 dev/architecture 与选服脚本，只展开普通文件到临时目录，
  以隔离 Python（-I -B）、最小环境（无令牌、PATH 只含 git、不启用 Go）、临时目录为 cwd 运行。
- 子进程标准错误全部丢弃；标准输出逐行过本文件的白名单，任何不匹配行都不打印并判为错误。
- 无法核定（缺历史、浅克隆、上下文不符、基线分析器不可用、输出与退出码不一致）一律失败，不以空结果当通过；
  只有主线首次推送（before 全零）与推送基线尚无分析器两种情形如实标为 skip。
"""
import argparse
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

ANALYZER = "dev/architecture/clp_arch.py"
CI_CONTEXT = "deploy/scripts/prepare-service-ci-context.py"
ARCHIVE_PATHS = ("dev/architecture", CI_CONTEXT)
ZERO = "0" * 40
SHA = re.compile(r"[0-9a-f]{40}")
TIMEOUT = 900

# 与私库 clp_arch.py 的 PUBLIC_LINE（v1 与 v2 的并集）一致，由公开仓库自己持有：
# 即使基线或候选分析器输出了别的内容，这里也只放行计数与枚举，不含服务名、路径、拓扑或配置原文。
ANALYZER_LINE = re.compile(
    r"^arch-shadow (status=(ok|unknown|error) analyzer=\d+ files=\d+"
    r"|rule=G0[1-7] level=(violation|risk|info|unknown) count=\d+"
    r"|rebuild total=\d+ core=\d+ fallback=(yes|no)"
    r"|edges added=\d+ removed=\d+"
    r"|unknown=\d+"
    r"|ci-semantics=(verified|unverified)"
    r"|selftest ran=\d+ failures=\d+ errors=\d+ skipped=\d+"
    r"|refused output=(report|markdown)"
    r"|dropped lines=\d+"
    r"|mode=shadow blocking=no"
    r"|mode=(enforce|legacy) blocking=yes)$"
    r"|^arch-gate status=(pass|fail|error) mode=(enforce|shadow|legacy) blocking=\d+ excepted=\d+ ungated=\d+ suspect=\d+ unverified=\d+$"
    r"|^arch-gate gate=(registration|forbidden|production_config|split_backflow|analyzer_guard) count=\d+$"
    r"|^arch-(diff|selftest) status=(error|refused)$"
)
REASONS = (
    "ok", "violation", "no-base", "base-without-analyzer", "bad-input", "no-source", "shallow",
    "missing-history", "not-ancestor", "context-mismatch", "unsupported-analyzer", "archive",
    "analyzer-error", "timeout", "output", "inconsistent", "internal", "absent",
)
# 本脚本自己的行：状态、原因、分析器版本与模式都是固定枚举。
OWN_LINE = re.compile(
    r"^arch-trust (status=(pass|fail|error|skip) reason=(" + "|".join(map(re.escape, REASONS)) + r")"
    r" analyzer=(v1|v2|none) mode=(enforce|legacy|none)"
    r"|selftest status=(pass|fail|error|skip) reason=(" + "|".join(map(re.escape, REASONS)) + r")"
    r"|dropped lines=\d+)$"
)


def public_line(line):
    return bool(ANALYZER_LINE.match(line) or OWN_LINE.match(line))


class Stop(Exception):
    """可预期的终止：status 为 pass/fail/error/skip，reason 为 REASONS 中的枚举。"""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


def safe_env(home):
    """子进程最小环境：不继承令牌、GitHub 运行变量、PYTHON*、GIT_* 与 Go 设置；PATH 只含 git。"""
    git = shutil.which("git")
    if not git:
        raise Stop("error", "internal")
    bin_dir = Path(home) / "bin"
    bin_dir.mkdir(exist_ok=True)
    link = bin_dir / "git"
    if not link.exists():
        link.symlink_to(os.path.realpath(git))
    return {
        "PATH": str(bin_dir),
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "CLP_ARCH_PUBLIC": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GOTOOLCHAIN": "local",
        "GOPROXY": "off",
        "GOFLAGS": "-mod=readonly",
    }


class Git:
    def __init__(self, root, env):
        self.root, self.env = root, env

    def run(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], env=self.env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120)

    def out(self, *args):
        result = self.run(*args)
        return result.stdout.decode("utf-8", "replace").strip() if result.returncode == 0 else None


def resolve(git, event, source_base, check_context):
    """返回 (base, head)。所有输入都按 context 已验证的结果交叉核对，任何不符都失败。"""
    if git.out("rev-parse", "--is-inside-work-tree") != "true":
        raise Stop("error", "no-source")
    if git.out("rev-parse", "--is-shallow-repository") != "false":
        raise Stop("error", "shallow")
    head = git.out("rev-parse", "--verify", "HEAD^{commit}")
    try:
        ctx = json.loads(check_context or "")
    except ValueError:
        raise Stop("error", "bad-input") from None
    if not isinstance(ctx, dict) or not head:
        raise Stop("error", "bad-input")
    if event == "pr":
        base, candidate = ctx.get("base"), ctx.get("head")
        if not (isinstance(base, str) and isinstance(candidate, str) and SHA.fullmatch(base) and SHA.fullmatch(candidate)):
            raise Stop("error", "bad-input")
        if git.run("cat-file", "-e", base + "^{commit}").returncode != 0:
            raise Stop("error", "missing-history")
        # checkout 在已验证的 base 上本地合并候选 head：第一父必须是 base，第二父必须是候选。
        if git.out("rev-parse", "--verify", "HEAD^1") != base or git.out("rev-parse", "--verify", "HEAD^2") != candidate:
            raise Stop("error", "context-mismatch")
    elif event == "push":
        base = source_base or ""
        if not SHA.fullmatch(base):
            raise Stop("error", "bad-input")
        if ctx.get("head") != head or ctx.get("base") != base:
            raise Stop("error", "context-mismatch")
        if base == ZERO:
            raise Stop("skip", "no-base")
        if git.run("cat-file", "-e", base + "^{commit}").returncode != 0:
            raise Stop("error", "missing-history")
        first_parents = (git.out("rev-list", "--first-parent", head) or "").splitlines()
        if base == head or base not in first_parents:
            raise Stop("error", "not-ancestor")
    else:
        raise Stop("error", "bad-input")
    if git.run("merge-base", "--is-ancestor", base, head).returncode != 0:
        raise Stop("error", "not-ancestor")
    return base, head


def extract_trusted(git, base, target):
    """只从基线提交取分析器与选服脚本，丢弃链接、设备与越界路径，展开后设为只读。"""
    present = [p for p in ARCHIVE_PATHS if git.out("ls-tree", "--name-only", base, "--", p)]
    if ANALYZER not in (git.out("ls-tree", "-r", "--name-only", base, "--", "dev/architecture") or "").splitlines():
        return False
    archive = git.run("archive", "--format=tar", base, "--", *present)
    if archive.returncode != 0:
        raise Stop("error", "archive")
    target = Path(target)
    try:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            for member in tar.getmembers():
                parts = PurePosixPath(member.name).parts
                if not parts or member.name.startswith("/") or ".." in parts:
                    raise Stop("error", "archive")
                name = "/".join(parts)
                inside = any(name == p or name.startswith(p + "/") for p in ARCHIVE_PATHS)
                ancestor = member.isdir() and any(p.startswith(name + "/") for p in ARCHIVE_PATHS)
                if not (inside or ancestor):
                    raise Stop("error", "archive")
                path = target.joinpath(*parts)
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                elif member.isreg():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(tar.extractfile(member).read())
                # 符号链接、硬链接、设备等一律不展开。
    except tarfile.TarError:
        raise Stop("error", "archive") from None
    for dirpath, dirnames, filenames in os.walk(target, topdown=False):
        for name in filenames:
            os.chmod(os.path.join(dirpath, name), stat.S_IRUSR)
        os.chmod(dirpath, stat.S_IRUSR | stat.S_IXUSR)
    return (target / ANALYZER).is_file()


def capabilities(source):
    """只读文本判断基线分析器支持的参数（不执行）：必须支持 --root 与 --public，否则无法安全运行。"""
    if '"--root"' not in source or '"--public"' not in source or "PUBLIC_LINE" not in source:
        raise Stop("error", "unsupported-analyzer")
    return ('"--enforce"' in source), ('"--go-graph"' in source)


def filter_output(raw):
    lines = [line for line in raw.decode("utf-8", "replace").splitlines() if line.strip()]
    kept = [line for line in lines if ANALYZER_LINE.match(line)]
    return kept, len(lines) - len(kept)


def run_trusted(source_dir, event, source_base, check_context, emit):
    work = Path(tempfile.mkdtemp(prefix="clp-arch-trusted-"))
    try:
        env = safe_env(work)
        root = Path(source_dir).resolve()
        git = Git(root, env)
        base, head = resolve(git, event, source_base, check_context)
        trusted = work / "trusted"
        trusted.mkdir()
        if not extract_trusted(git, base, trusted):
            # PR 的 base 是当前主线，主线已有分析器，缺失说明上下文异常，按失败处理；推送只如实标注。
            raise Stop("skip" if event == "push" else "error", "base-without-analyzer")
        enforce, go_graph = capabilities((trusted / ANALYZER).read_text(encoding="utf-8", errors="replace"))
        version, mode = ("v2", "enforce") if enforce else ("v1", "legacy")
        command = [sys.executable, "-I", "-B", str(trusted / ANALYZER), "--root", str(root), "diff",
                   "--base", base, "--head", head, "--public"]
        if enforce:
            command.append("--enforce")
        if go_graph:
            command += ["--go-graph", "off"]
        try:
            result = subprocess.run(command, cwd=str(work), env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Stop("error", "timeout") from None
        kept, dropped = filter_output(result.stdout)
        for line in kept:
            emit(line)
        if dropped:
            emit(f"arch-trust dropped lines={dropped}")
            return finish(emit, "error", "output", version, mode)
        if result.returncode not in (0, 1):
            return finish(emit, "error", "analyzer-error", version, mode)
        # 退出码必须与分析器自己的汇总行一致，防止崩溃或截断被当成通过。
        if enforce:
            summary = [line for line in kept if line.startswith("arch-gate status=")]
            expected = "arch-gate status=pass mode=enforce " if result.returncode == 0 else "arch-gate status=fail mode=enforce "
            consistent = len(summary) == 1 and summary[0].startswith(expected) and "arch-shadow mode=enforce blocking=yes" in kept
        else:
            consistent = any(re.match(r"^arch-shadow status=(ok|unknown) ", line) for line in kept)
        if not consistent:
            return finish(emit, "error", "inconsistent", version, mode)
        if result.returncode == 1:
            return finish(emit, "fail", "violation", version, mode)
        return finish(emit, "pass", "ok", version, mode)
    except Stop as stop:
        return finish(emit, stop.status, stop.reason, "none", "none")
    finally:
        for dirpath, dirnames, filenames in os.walk(work):
            os.chmod(dirpath, stat.S_IRWXU)
        shutil.rmtree(work, ignore_errors=True)


def finish(emit, status, reason, version, mode):
    emit(f"arch-trust status={status} reason={reason} analyzer={version} mode={mode}")
    if status in ("fail", "error"):
        emit("::error::架构治理门禁（可信基线）未通过，请在私库本地运行 clp_arch.py diff --enforce 查看详情。")
    elif status == "skip":
        emit("::notice::架构治理门禁（可信基线）无可用基线，本次只标注跳过。")
    return 0 if status in ("pass", "skip") else 1


def run_selftest(source_dir, emit):
    """候选分析器自测：属于候选代码，只能在 trusted 之后运行，不作为信任依据；失败同样阻断。输出过白名单只防误输出，不防有意绕过。"""
    work = Path(tempfile.mkdtemp(prefix="clp-arch-selftest-"))
    try:
        env = safe_env(work)
        root = Path(source_dir).resolve()
        analyzer = root / ANALYZER
        if not analyzer.is_file():
            return selftest_finish(emit, "skip", "absent")
        try:
            result = subprocess.run([sys.executable, "-I", "-B", str(analyzer), "selftest", "--public"], cwd=str(work),
                                    env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            return selftest_finish(emit, "error", "timeout")
        lines = [line for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        kept = [line for line in lines if re.match(r"^arch-shadow selftest ran=\d+ failures=\d+ errors=\d+ skipped=\d+$|^arch-selftest status=error$", line)]
        for line in kept:
            emit(line)
        if len(kept) != len(lines):
            emit(f"arch-trust dropped lines={len(lines) - len(kept)}")
            return selftest_finish(emit, "error", "output")
        if result.returncode == 0 and any(line.startswith("arch-shadow selftest ") for line in kept):
            return selftest_finish(emit, "pass", "ok")
        return selftest_finish(emit, "fail", "analyzer-error")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def selftest_finish(emit, status, reason):
    emit(f"arch-trust selftest status={status} reason={reason}")
    if status in ("fail", "error"):
        emit("::error::候选分析器自测未通过，请在私库本地运行 clp_arch.py selftest。")
    return 0 if status in ("pass", "skip") else 1


def emit_public(line):
    """最终出口：只打印白名单行或本脚本固定的注解文本。"""
    if public_line(line) or line.startswith(("::error::架构治理门禁", "::notice::架构治理门禁", "::error::候选分析器自测")):
        print(line, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("command", choices=("trusted", "selftest"))
    parser.add_argument("--source", default="source")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        emit_public("arch-trust status=error reason=bad-input analyzer=none mode=none")
        return 1
    if args.command == "trusted":
        return run_trusted(args.source, os.environ.get("SOURCE_EVENT", ""), os.environ.get("SOURCE_BASE", ""),
                           os.environ.get("CHECK_CONTEXT", ""), emit_public)
    return run_selftest(args.source, emit_public)


if __name__ == "__main__":
    # 标准错误不进公开日志（argparse 用法、意外异常等都可能带出参数或路径）。
    sys.stderr = open(os.devnull, "w")
    try:
        code = main()
    except Exception:  # noqa: BLE001 — 公开日志不回显异常类型、路径与原文
        emit_public("arch-trust status=error reason=internal analyzer=none mode=none")
        code = 1
    sys.exit(code)
