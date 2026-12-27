"""在公开 CI 中静默生成私库架构影响报告，并写回私有仓库；公开日志只有一行状态和计数。

用法：
  python3 -I -B automation/ci/arch-reports.py target   # 校验写入目标，未配置时跳过
  python3 -I -B automation/ci/arch-reports.py sync     # 读取私库主线，生成并推送报告

- 生成规则全部来自私库主线的 dev/architecture/publish_reports.py，本脚本只负责取源码、传令牌和过滤输出。
- 子进程的标准输出与标准错误都不进公开日志；只放行 PUBLIC_LINE，其余一律报 status=error。
- 不上传附件、不写缓存；源码与报告只在执行器临时目录。
- 令牌只经进程环境传递，不写入 Git 配置，也不出现在命令行参数中。
"""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

SOURCE = "sdbcbt/CloudLinkPOS"
PUBLIC_REPOSITORY = "cloudlinkpos-ci"
TARGET_NAME = re.compile(r"sdbcbt/([A-Za-z0-9][A-Za-z0-9._-]{0,99})")
PUBLIC_LINE = re.compile(
    r"arch-reports status=(ok|partial|offline|busy|refused|error)"
    r"( (generated|replaced|published|pending|failed|deferred)=\d+)*"
)
TIMEOUT = 900
# 每次补齐的主线提交数：多于后台展示的 30 个，连续合并或前几次失败时仍能补上。
COMMITS = "60"
# 单轮生成上限：60 个主线提交各 2 份，加上最多 30 个 PR 各 3 份，共 210 份，留少量余量。
MAX_NEW = "250"
# 不传给子进程的变量：令牌按用途单独传入；Runner 的文件命令通道（步骤摘要、输出、环境）会绕过日志过滤。
DROP_ENV = ("SOURCE_TOKEN", "REPORTS_TOKEN", "REPORTS_REPOSITORY",
            "GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE")


class Stop(Exception):
    """可预期的终止；说明为固定文字，不含私库内容。"""


def parse_target(raw):
    """返回报告仓库名；未配置返回空。格式：{"repository": "sdbcbt/<私有仓库>"}。"""
    if not raw.strip():
        return ""
    try:
        data = json.loads(raw)
    except ValueError:
        raise Stop("target") from None
    if not isinstance(data, dict) or set(data) != {"repository"} or not isinstance(data["repository"], str):
        raise Stop("target")
    match = TARGET_NAME.fullmatch(data["repository"])
    if not match or match.group(1).lower() == PUBLIC_REPOSITORY:
        raise Stop("target")
    return match.group(1)


def target():
    name = parse_target(os.environ.get("ARCH_REPORTS_TARGET", ""))
    if not name:
        print("arch-reports status=skip reason=unconfigured")
        return 0
    print(f"::add-mask::{name}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"repository={name}\n")
    return 0


def quiet(command, env, cwd=None, reason="source"):
    """运行子进程，输出全部截留；失败只报固定原因。"""
    try:
        result = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        raise Stop(reason) from None
    if result.returncode:
        raise Stop(reason)
    return result.stdout.decode("utf-8", "replace").strip()


def source_env(token):
    """读取私库用的环境：只读令牌经环境中的 Git 配置传入，去掉其他令牌和 Runner 文件命令通道。"""
    env = {k: v for k, v in os.environ.items() if k not in DROP_ENV}
    credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
               GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {credential}")
    return env


def public_result(stdout):
    """只接受恰好一行白名单状态；多出任何内容都不打印，按错误处理。"""
    lines = stdout.decode("utf-8", "replace").splitlines()
    if len(lines) != 1 or not PUBLIC_LINE.fullmatch(lines[0]):
        raise Stop("output")
    return lines[0]


def sync(url=f"https://github.com/{SOURCE}.git"):
    repository = parse_target(json.dumps({"repository": "sdbcbt/" + os.environ["REPORTS_REPOSITORY"]}))
    env = source_env(os.environ["SOURCE_TOKEN"])
    with tempfile.TemporaryDirectory(prefix="arch-reports-", dir=os.environ.get("RUNNER_TEMP")) as tmp:
        root = Path(tmp) / "source"
        quiet(["git", "clone", "--quiet", "--single-branch", "--branch", "main", "--no-tags", url, str(root)], env)
        commit = quiet(["git", "-C", str(root), "rev-parse", "HEAD"], env)
        # 分析器禁止联网取依赖，先按已合并的 go.mod 备好公开模块。此步不需要任何令牌。
        plain = {k: v for k, v in env.items() if not k.startswith("GIT_CONFIG_")}
        quiet(["go", "mod", "download"], {**plain, "GOTOOLCHAIN": "local"}, cwd=root / "apps/backend", reason="modules")
        run_env = {**env, "CLP_ARCH_REPORTS_CI": "1", "GH_TOKEN": os.environ["SOURCE_TOKEN"], "CLP_ARCH_REPORTS_TOKEN": os.environ["REPORTS_TOKEN"]}
        command = [sys.executable, "-I", "-B", str(root / "dev/architecture/publish_reports.py"), "--root", str(root), "sync", "--tool-commit", commit,
                   "--reports-remote", f"https://github.com/sdbcbt/{repository}.git", "--state-dir", str(Path(tmp) / "state"), "--limit", COMMITS, "--max-new", MAX_NEW]
        try:
            result = subprocess.run(command, cwd=tmp, env=run_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            raise Stop("timeout") from None
        line = public_result(result.stdout)
    print(line)
    return 0 if result.returncode == 0 and line.startswith("arch-reports status=ok") else 1


def main(argv):
    try:
        return {"target": target, "sync": sync}[argv[0]]() if len(argv) == 1 else 2
    except Stop as error:
        print(f"arch-reports status=error reason={error}")
    except Exception:  # noqa: BLE001 异常内容可能含私库路径，不能进公开日志
        print("arch-reports status=error reason=internal")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
