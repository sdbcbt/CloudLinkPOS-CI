# ⚠️ source-build-receipts —— 构建收据分支，禁止删除

本分支是 **生产发布的唯一镜像来源证明**。删除或强推会让生产自动上线、版本列表、按 PR 导入版本全部停止。

## 作用

公开 CI 每次构建完镜像后，在这里记录“源码提交 → 服务版本 → 镜像指纹（sha256）”以及私有镜像核验结果。
生产发布服务 grayconfig-api **只认这里登记过的镜像**，用它决定上线哪个版本、回滚到哪个版本。

## 谁在写、谁在读

- **写入**：只有本仓库 `main` 上的 `ci/publish-receipts.py`（github-actions 机器人），每次在原有文件基础上追加提交，不强推。人不手改。
- **读取**：私库 `sdbcbt/CloudLinkPOS` 的 `apps/backend/api/grayConfig`（`internal/service/releasepublicbuild.go`）。

## 文件说明

| 路径 | 内容 |
|---|---|
| `index.json` | 总索引，自动发布扫描新收据用 |
| `catalog.json` | 版本目录，每服务保留最近两个版本，发布页选版本、回滚用 |
| `sources/<合并提交>.json` | 按 PR 合并提交查询这次构建出的服务与版本 |
| `builds/<合并提交>/<运行号>-<重试号>.json` | 每次构建运行的完整记录 |

## 保护

规则集“保护主线与收据分支”禁止删除和强推（2026-12-10 设置）；本仓库已开启 PR 合并后自动删除分支。
私库旧收据分支 `codex/service-release-receipts` 已于 2026-12-10 停用，现在只有本分支有效。
