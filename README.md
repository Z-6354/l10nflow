<img src="assets/icon.svg" width="64" height="64" alt="">

# L10nFlow

按固定规则执行上游发现、增量翻译、构建、发行和部署的本地化平台。通用控制面与项目适配器分离，T3 Code 为首个计划适配项目。

**当前交付：M0—M7 的本地实现，以及把提取、翻译、发行、构建、渠道和部署接成可操作流程的 P0 增量。真实外部环境验收待配置。** 已接入 GitHub App OAuth、代理出口、持久建仓与历史导入、可恢复的本地化运行、发行发布与制品提升；真实 App、owner、cn2 代理、提取桥接、模型 Key、构建 runner 和部署目标尚未提供。当前只在合成 GitHub 响应、隔离 Git 仓库和模拟模型响应中验证，没有创建实际 GitHub 仓库、调用真实模型或部署生产环境。

- [阶段实施计划与真实进度](docs/implementation-plan.md)
- [详细设计原件](docs/specifications/项目实施计划与详细设计.md)
- [流程图原件](docs/specifications/本地化发行与更新系统.drawio)
- [运维与安全边界](docs/operations.md)
- [M1 配置、建仓恢复与实际支持矩阵](docs/m1-operations.md)
- [M2 翻译资源、增量复用与写回](docs/m2-operations.md)
- [M3 模板、发行、渠道与公开下载](docs/m3-operations.md)
- [M4—M7 平台 feed、调度与恢复边界](docs/m4-m7-operations.md)
- [单节点部署：nginx、systemd、us1 出口与保留策略](docs/deployment.md)

## 环境与依赖

Python **3.13.17**、Node **22.12+ 或 24 LTS**、uv、Corepack / pnpm **10.24.0**。Python 和 Node 的精确依赖分别锁在 `uv.lock` 与 `web/pnpm-lock.yaml`。

下载前先短时检查官方软件源连通性和响应速度；官方源缓慢或不可达时，比较可信镜像后选用。不要关闭 TLS 验证或安装 latest。以下安装命令使用已有锁文件：

```bash
uv sync --frozen
corepack pnpm --dir web install --frozen-lockfile
```

本次 Python 锁文件的下载来源为清华 PyPI 镜像，Node 安装使用 npm 镜像；版本和完整性摘要均被锁定。需要另选源时，先预检该源并使用显式参数，不修改系统全局代理或软件源。

## 本机启动

```bash
# 显式应用数据库迁移
.venv/bin/l10nflow init-db

# 编译管理端（同源生产静态资源）
corepack pnpm --dir web build

# 仅本机 HTTP 开发允许关闭 Secure Cookie
L10NFLOW_SECURE_COOKIES=false .venv/bin/l10nflow serve --bootstrap
```

访问 `http://127.0.0.1:8000/admin`。从本机服务启动终端获取短时初始化证明，填写用户名与至少 12 位密码。证明不放 URL；初始化成功后入口在数据库中关闭。首次启动不预设管理员密码。

生产 HTTPS 必须保留 `L10NFLOW_SECURE_COOKIES=true`，通过受控反向代理访问。开发时可另开 `corepack pnpm --dir web dev`，Vite 将 `/api` 转发到本机 API。默认不开放跨域接口。更多环境变量见 `.env.example`，真实秘密不写入示例或 Git。

## M0 能力

- 单次管理员初始化、Argon2id 密码、哈希会话令牌、安全 Cookie、CSRF、过期与注销、持久登录限流。
- 项目登记、操作状态、默认私有与停用、项目变更 CAS 和幂等创建。
- 四类配置：翻译规则、网络用途、调度策略、说明模板；全局默认与项目覆盖。
- 不可变配置历史，数据库触发器防改写，If-Match 并发控制，稳定摘要与幂等重放。
- 严格配置 Schema；拒绝未知字段、明文凭据和常见秘密模式，不提供费用封顶字段或通用聊天接口。
- 中文管理界面、配置导入导出、冲突提示和历史查询。
- 文件型 SQLite WAL、复合外键与作用域约束、审计记录、在线备份。
- 从 Python 类型生成 OpenAPI / JSON Schema / TypeScript，不手写两套协议。

## M1 能力与启动

- 不可变 HTTP CONNECT / SOCKS5 出口修订、固定目标探测、代理认证加密、停用与受控备用，不回落直连。
- GitHub App 用户 OAuth、独立回调浏览器绑定、单次 state、PKCE、用户令牌刷新、installation 与 owner 能力预检和本地撤销。
- 默认私有建仓 saga、创建意图 outbox、超时按操作标识和 repo ID 核实、独立控制器、租约与迟到结果阻断。
- 完整 Git heads/tags/history 与许可证导入、来源锁、禁止强推、远端 refs/HEAD/私有性读回核验。
- 中文网络/GitHub 页面、项目建仓与恢复状态。任务排队并不代表仓库就绪。

```bash
# 首次生成独立主密钥；已有文件会拒绝覆盖
.venv/bin/l10nflow init-secrets
# 配置 App 与代理、完成授权后，另开终端运行控制器
.venv/bin/l10nflow controller
# 仅扫描一次到期建仓任务
.venv/bin/l10nflow controller --once
```

具体部署输入、授权配置、恢复行为和未支持能力见 [M1 运维说明](docs/m1-operations.md)。默认要求 GitHub 使用代理；managed 代理进程和 LFS 对象导入尚未实现。目前仅允许官方 T3 Code 上游中已核实的两个参考目录 gitlink 随历史保留，不拉取其内容；其他 gitlink 阻断。真实 cn2/GitHub 和浏览器验收待完成。

## M2 能力与启动

- 供应商/模型/账号/凭据/有序资源池管理；密钥加密、掩码、轮换和撤销。
- 稳定文本身份与上下文隔离、已验收译文复用、条数/Token 分批、多资源有序切换与共享额度组隔离。
- 逐条校验（ID、JSON、占位符、标签、命令/URL、换行）与 CAS 译文历史；用量记录真实 Token。
- 原子写回通用 JSON 资源，同 key 冲突阻断；`extractor.v1` 桥接协议与路径校验。
- 配置的批次并发真实生效；外部调用不持有数据库写锁。

```bash
.venv/bin/l10nflow translate --project <project-id> --pool <pool-id>
.venv/bin/l10nflow translate --project <project-id> --pool <pool-id> --write web
```

资源 API、支持矩阵和限制见 [M2 运维说明](docs/m2-operations.md)。T3/GT 固定工具链、真实 Luna 调用和资源管理界面尚未接入。

## M3 能力与启动

- 受限 Markdown 模板与真实 Git 变更清单，内置 `localization-readme@1.0.0`。
- 稳定版本预留、内容寻址制品、Ed25519 签名渠道清单与序号 CAS。
- 公开项目/版本/渠道接口；下载支持 ETag、Range、HEAD 与下载事件。
- 私有/未发布数据返回 404；模板注入、越界路径与制品篡改均阻断。
- 构建结果逐项复核后入库；本地 Web 原子部署与失败回执；用量/下载统计接口。
- 公开项目页 `/p/{slug}`（含完整 SHA256）与管理端“用量统计”页面（未知用量不计入已知 Token 汇总）。
- 资源池管理界面：供应商、模型、账号、加密密钥、有序资源池与健康状态。

```bash
.venv/bin/l10nflow init-signing-key
# 设置 L10NFLOW_PUBLIC_BASE_URL=https://downloads.example.com 后启动
```

真实构建 runner、GitHub Release、远程 Web 部署仍待部署输入，详见 [M3 运维说明](docs/m3-operations.md)。保存配置不代表对应外部能力已通过验证。

## 本地化运行与发行操作

- 项目详情页可启动“提取 → 翻译 → 写回”运行；运行记录、步骤状态和错误码可查询，失败步骤可重试或取消。
- 运行由独立 `l10nflow runner` 进程执行，使用租约令牌防止迟到结果覆盖；服务重启后可继续。
- 发行版本预留、制品提升为最终制品、版本发布、渠道清单、构建与本地 Web 部署均有管理端操作入口和对应 API。
- 提取只读取已锁定提交的本地镜像副本；归档中的绝对路径、越界路径和链接会被拒绝。

```bash
# 另开终端执行本地化运行
.venv/bin/l10nflow runner
.venv/bin/l10nflow runner --once

# 仓库内置 T3 Code 提取桥接（读取 apps/*/src/i18n/translations/en.json）
# L10NFLOW_EXTRACTOR_BRIDGE=/srv/l10nflow/adapters/extractor/extractor.v1.mjs
```

本地发行按平台保留最新版本，`L10NFLOW_RELEASE_RETENTION_COUNT` 默认为 3。项目 `schedule` 配置可覆盖此值。当前渠道引用的版本仍受保护。

缺少提取桥接时运行会进入 `CONFIG_BLOCKED` 并按间隔重试，不会静默成功。真实 T3/GT 桥接、模型调用和平台构建仍需对应部署输入。

## 验证

```bash
.venv/bin/pytest -q
.venv/bin/ruff check src tests scripts
.venv/bin/ruff format --check src tests scripts
.venv/bin/python scripts/export_contracts.py --check
corepack pnpm --dir web build
corepack pnpm --dir web test

# 执行上述检查，并核对 TS 契约、生成当前文件摘要回执
.venv/bin/python scripts/verify.py
```

测试使用临时数据库；认证客户端使用 HTTPS 以验证 Secure Cookie。并发测试真实提交多个初始化/配置写入，断言仅一个成功。备份测试检查恢复副本的 SQLite 完整性及管理员记录，不接触 SkillGit/T3 的业务数据库。

目前没有浏览器交互/视觉验收证据。前端已做严格 TypeScript 检查和生产构建，静态页面由后端集成测试验证响应。

变更后重新生成契约：

```bash
.venv/bin/python scripts/export_contracts.py
corepack pnpm --dir web generate
```

## API 示例

管理 API 位于 `/api/admin/v1`，需要管理员 Cookie；写请求同时携带登录响应中的 `X-CSRF-Token`。正常响应为 `{data,meta}`，错误为 `application/problem+json`，不回显敏感输入。

- `POST /setup`、`POST /sessions`、`GET|DELETE /session`。
- `POST|GET /projects`、`GET|PATCH /projects/{id}`、`GET /operations/{id}`。
- `POST /configs/validate`、`GET /configs/schemas`。
- `POST /configs/{kind}/revisions`、`POST /projects/{id}/configs/{kind}/revisions`。
- `GET /configs/effective`、`GET /projects/{id}/configs/effective`。
- `GET /configs/export?kind=translation&project_id=...`、`POST /configs/import`。
- `GET /configs/{kind}/history?project_id=...&before=...&limit=50`。

修订写入必须使用 `If-Match: "0"`（尚无配置）或当前版本；旧版本返回 412，缺少版本返回 428。创建和配置写入支持 `Idempotency-Key`，同键不同内容返回 409。导出响应的 `data` 可直接作为导入请求；导入元数据仅作来源信息，新修订由服务端生成。

OpenAPI 静态契约位于 `openapi/admin-v1.json`。服务端不暴露匿名 Swagger 页面。`/health/live` 检查进程；`/health/ready` 检查数据库和迁移版本。

## 运维入口

```bash
.venv/bin/l10nflow doctor
.venv/bin/l10nflow backup /safe-backup/location/platform.sqlite
```

在线备份通过 SQLite backup API 生成一致性快照，目标权限为 0600，拒绝覆盖已有文件。M1 已接入独立主密钥与用途绑定加密；平台签名、生产恢复和跨机器部署在后续阶段按详细设计接入。当前验证回执为 `docs/verification-m2.json`；M0/M1 回执是历史记录，不代表当前源码。
