# M4—M7 本地实现与验收边界

本文件记录 Windows、Android、Linux 更新 feed 与无人值守调度的**本地实现**。真实平台验收需要对应 runner、签名证书/keystore、设备与部署环境；在这些条件具备前，任何平台都**不标 ready**。

## 平台发布与更新 feed

`POST /api/admin/v1/projects/{id}/platform-releases` 接收发行版本、平台、架构、渠道、final installer 制品、兼容性与期望渠道序号。要求发行状态为 `PUBLISHED`，installer 为公开 final 制品；生成 feed、保存为公开 `update_feed` 制品，并把 installer 与 feed 一起写入 Ed25519 签名渠道清单。

- **Windows（M4）**：生成版本化 `latest.yml`，包含稳定版本、installer 绝对 URL、SHA512（Base64）、大小与发布时间；`url` 与签名清单中的 installer URL 一致。未生成 blockmap，差分更新暂不实现；客户端应失败回完整包。
- **Android（M5）**：生成 JSON feed，包含 `version_name`、单调递增的 `version_code`、APK URL、SHA256、大小与渠道。`version_code` 在独立短事务中持久预留，后续渠道 CAS/签名失败会留下空号、不回收。真实 APK 签名、keystore、设备安装与原生依赖替换未接入。
- **Linux（M6）**：生成 JSON feed，包含版本、URL、SHA256、大小、渠道与发布时间。AppImage 等实际安装格式、桌面集成与更新器未接入。
- **Web**：不生成原生 feed；使用 M3 的 Web bundle 与原子部署。
- 所有 feed 只引用平台下载 URL；私有制品不能进入平台发布。同一 installer 在 feed 与签名清单中的下载 URL 使用同一平台后缀（`.exe`/`.apk`/`.AppImage`），逐字一致。签名清单序号 CAS、过期与签名校验沿用 M3。

当前能力声明：Windows/Android/Linux 的 feed 生成与版本计数为本地实现并通过合成测试；真实构建、签名、安装与升级**未验收**，能力应视为未就绪。

## 版本与计数

- 稳定版本仍为 `1.0.N`，失败留空号。
- Android `version_code` 使用 `version_counters` 表按项目单调递增；与 `version_name` 的映射记录在 feed 与渠道清单中。
- Windows 数值版本直接使用稳定版本；上游版本只作元数据。

## 无人值守调度（M7）

- `l10nflow scheduler` 运行调度循环：对启用且开启调度策略的项目做到期发现。建仓由独立的 `l10nflow controller` 进程处理。
- 到期项目在短写事务中领取：记录 `RUNNING`、递增 `lease_token` 并推进 `next_discovery_at`；发现调用在事务外执行，完成时只有仍持有该令牌才写回，迟到结果不得覆盖后继领取。失败记录 `CONFIG_BLOCKED`/`WAITING`/`FAILED` 与原因，下一周期自动重试；崩溃的 `RUNNING` 在间隔到期后可重新领取。
- 默认发现适配器未配置时返回 `CAPABILITY_MISSING`，调度状态为 `CONFIG_BLOCKED`，不会静默成功或无限快速重试。
- `l10nflow scheduler --once` 只执行一次，用于受控检查。
- 本地化运行已可持久登记并由 `l10nflow runner` 执行提取/翻译/写回；调度器尚未自动创建运行，完整“发现→翻译→构建→发布→部署”自动闭环与全池恢复探测仍未实现。启用调度后，`l10nflow scheduler` 按周期查询已配置的公开上游 GitHub 稳定发行。发行 Webhook 可提前触发查询。

GitHub App 的 Webhook URL 设为 `https://l10nflow.example.com/api/webhooks/github`，订阅 Release 事件，并把同一个 Webhook secret 放入 API 的 `L10NFLOW_GITHUB_WEBHOOK_SECRET` 受控配置。接收端先校验原始请求体的 `X-Hub-Signature-256`，再按仓库全名唤醒已启用且开启调度的项目。配置的仓库地址可带 `.git` 后缀。查询期间收到的唤醒会持久合并，当前查询完成 60 秒后再查一次。`scheduler` 根据项目配置走受控出口访问 GitHub 查询稳定发行。定时发现仍会处理没有收到 Webhook 的更新。

GitHub App 只会收到获授权仓库的事件。若第三方上游没有安装该 App 或配置 Webhook，仍可通过定时查询公开上游的发行。App 的 OAuth callback 与首次安装授权继续用于建仓权限预检。M7 验收门槛未满足。

## 备份恢复

- `l10nflow backup <new.sqlite>` 生成一致性备份（0600，拒绝覆盖）。
- `l10nflow restore <backup> <new-destination>` 先以 `O_EXCL|O_NOFOLLOW` 原子独占创建 0600 目标，再校验 SQLite 完整性/schema 并恢复；目标已存在或竞争方先创建时拒绝覆盖，失败只清理本次创建的文件，不会直接替换运行库。
- 尚未实现：就地恢复、撤销凭据高水位、恢复后渠道/GitHub 状态协调与只读启动检查。生产恢复必须等这些能力完成。

## 验证证据

- `tests/integration/test_platform_feeds.py`：Windows SHA512/大小/绝对 URL 与签名清单一致、Android versionCode 单调、Linux 摘要、未发布/错误制品阻断、feed 内容寻址。
- `tests/integration/test_m7_ops.py`：调度间隔、禁用、缺失发现器的阻断与下一周期、备份恢复校验与拒绝覆盖/损坏/错误 schema。
- 完整结果由 `scripts/verify.py` 写入 `docs/verification-m4-m7.json`。

## 未验证边界

真实 Windows runner 与代码签名、NSIS 安装/升级、Android keystore/设备/OTA、Linux 安装格式与更新器、GitHub Release、远程 Web 部署、cn2、浏览器与生产环境均未验收。当前结论仅为本地实现与隔离测试。
