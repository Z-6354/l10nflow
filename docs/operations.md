# 基础平台本地运维

M1 的网络、GitHub App、建仓控制器与真实验收边界，见 [M1 运维说明](m1-operations.md)。当前 schema head 为 `0020_cloud_build_repositories`；下文标明 M0 的内容描述基础能力。

本阶段为独立平台工作区，不连接 SkillGit/T3 业务数据库。仓库中的 `state/`、`.env`、虚拟环境和 node_modules 均不提交。

## 服务启动与迁移

先按 README 预检依赖源并安装锁定依赖，再运行 `l10nflow init-db` 和 Web 构建。应用启动只核对数据库版本，不自动迁移；未迁移或版本不匹配时启动失败，避免部署意外改变状态库。

默认数据库 `sqlite:///state/platform.sqlite` 位于本地磁盘。目录以 0700 创建；现有目录权限由运维人员管理。SQLite 启用 WAL、外键和 10 秒 busy timeout。本版写请求使用 BEGIN IMMEDIATE 串行事务，适用于单节点小规模控制面。不要把同一个文件用于多控制节点或网络共享盘。

## 公共流量与指标

- 匿名 `/api/public/` 与 `/downloads/` 使用进程内固定窗口限流，默认每 IP 每分钟 600 / 240 次；`0` 关闭。超限返回 429、`Retry-After` 和问题响应。限流是单进程内存计数，与单节点 SQLite 范围一致；多进程部署时每个进程独立计数。
- 默认使用直连地址作为客户端 IP；uvicorn 的代理头处理被显式关闭，避免 ASGI 层提前重写 peer。只有部署在受控反向代理后时才启用 `L10NFLOW_TRUST_PROXY_HEADERS=true`，且只有直连 peer 属于 `L10NFLOW_TRUSTED_PROXIES` 时才解析 `X-Forwarded-For`：整条链必须不超过 20 项且每一项都是合法 IP，否则整体回退直连地址；校验通过后从右向左跳过受信任代理，取第一个非受信任地址。头过长、空项或 peer 不受信任同样回退直连地址。
- 公开项目与版本列表有分页上限（项目页 20、版本列表 50，最大 100/200），并通过 `meta.next_cursor` 提供后续页；管理端版本列表默认 100、最大 500，同样返回游标。公开页与发行操作界面提供“加载更多”入口，旧版本不再被静默截断。游标必须是 ASCII 十进制时间戳（不超过 64 位有符号范围）加 UUID；Unicode 数字、越界时间戳或非法 ID 统一返回 422。
- 限流器状态只保留当前分钟窗口，身份数超过 `L10NFLOW_RATE_LIMIT_MAX_IDENTITIES` 时淘汰最旧条目，避免同窗口无界增长。
- `GET /metrics` 输出 Prometheus 文本：运行/步骤/构建/部署状态计数、到期运行数、运行租约剩余秒数、制品数量与字节、内容寻址磁盘占用、下载事件与字节、按状态与类别的 Token 用量。设置 `L10NFLOW_METRICS_TOKEN` 后必须携带 `Authorization: Bearer`。
- 制品写入、提升、平台 feed 生成和部署都按块流式读取与哈希，不再把整个安装包载入内存；制品仍受 2 GiB 单件上限约束。
- `L10NFLOW_ARTIFACT_MIN_FREE_BYTES` 设置写入前的最低可用空间，低于该值返回 503 并保留可重试语义；默认 0 表示不检查。
- `l10nflow artifacts` 输出制品行数、去重 blob、磁盘占用、孤儿 blob 与暂存文件；`l10nflow artifacts --prune` 只演练，`--prune --apply --older-than-hours 24` 才删除未被任何制品行引用且超过时限的 blob/暂存文件。`--older-than-hours 0` 表示立即处理全部未引用项，仍必须显式 `--apply`；负数会被拒绝。清理不删除已引用内容，仍需配合外部备份与保留策略。
- `--prune --apply` 在 SQLite 写事务内重新读取引用并删除文件，与制品写入使用同一把写锁：写入方提交前清理会等待，提交后能看到新引用。扫描与删除先以 `O_NOFOLLOW` 打开配置的 `artifact_root`，再相对根目录句柄以 `O_NOFOLLOW` 打开 `sha256` 与 `.staging`；根或子目录为符号链接时拒绝执行。`ArtifactStore` 构造同样拒绝符号链接根。暂存文件只识别本系统命名的 32 位十六进制 `.tmp`，其他文件不会入选。
- 发行保留：`L10NFLOW_RELEASE_RETENTION_COUNT` 默认 5。每次发布成功后只保留该项目最新的 N 个 `PUBLISHED` 版本；超出的旧版本在同一发布事务内转为 `ARCHIVED`，并删除其制品行与下载事件，随后可由 `artifacts --prune` 回收 blob。迁移 `0015_retention` 会把升级前的当前渠道 head 回填进历史；推进旧渠道时也会在覆盖前补写旧 head。当前或未过期的历史渠道清单引用的版本、存在在途构建、部署回执（含 `DEPLOYING`）或已开始下载的版本，以及本次正在发布的版本不会被归档。下载开始时先写入 `started` 事件再读取字节，保留期按 1 小时计算，进程崩溃留下的 `started` 事件到期后不再保护。`0` 表示不限制。归档保留发行行与 `release_lock` 供审计，不保留制品字节。
- 日志默认文本输出，`L10NFLOW_LOG_JSON=true` 改为逐行 JSON；`L10NFLOW_LOG_LEVEL` 控制级别。请求日志只记录方法、路径、状态、耗时与跟踪编号，不记录请求体、Cookie、Authorization 或查询字符串。健康检查不记录。未处理异常同样生成一条状态 500 的请求日志，并在响应中保留 `X-Request-ID`。

## 本地化运行进程

管理端登记运行后，需要独立运行 `l10nflow runner`（可加 `--once` 做受控检查）。API 进程不会在后台自动执行翻译。运行按 `EXTRACT → TRANSLATE → WRITE` 顺序推进，每一步的完成结果单独持久化；进程崩溃或重启后，租约到期即可从失败步骤继续。runner 每次只领取一个运行并立即执行，长步骤由心跳线程续租；租约令牌和到期时间在每次状态写入、快照提交、译文落库和文件发布前校验，取消后的旧结果不会写回。多个 runner 可同时运行。

- 登记运行时固定当时的默认分支提交（`repositories.head_sha`，缺失时回退到最近成功建仓的 `source_snapshot`），写入运行规格；提取只读取该提交，不依赖镜像 HEAD，也不接受其他分支。
- 提取读取 `workspace_root/<project>/mirrors` 中实际包含该提交的本地镜像，解包到 `sources/<sha>`；归档生成阶段即按字节上限流式截断，解包阶段再按文件数与总字节限流，拒绝绝对路径、越界路径、链接和设备文件。中途崩溃留下的无标记目录会在下次运行自动替换。
- 未配置 `L10NFLOW_EXTRACTOR_BRIDGE` 时，运行进入 `CONFIG_BLOCKED`，每 5 分钟重试；配置桥接后无需重新登记运行。
- 翻译等待资源时进入 `WAITING_RESOURCE`，冷却/隔离到期后自动重试；质量阻断为终止状态，需要重新登记运行。
- 写回按平台隔离到 `workspace_root/<project>/generated/<platform>`，不会自动提交到汉化仓库；仓库推送与构建仍需后续适配器。
- 翻译任务记录所属运行，任务身份包含运行；同一输入不会让 CLI 与运行共享活动任务行。取消只终止该运行创建的任务，独立 CLI 翻译不受影响。取消会递增租约令牌，正在执行的步骤结果不会写回。
- 运行记录、步骤和错误码可在项目详情页查询；心跳只在运行仍为 `RUNNING` 且租约未过期时续租，不能复活已过期租约。到期判断在取得写锁后读取时钟。

迁移 `0001_initial` 创建管理员、会话、限流、项目、操作、配置历史与指针、幂等记录和审计表。配置指针通过作用域 CHECK 和复合外键保证不串项目。数据库触发器禁止更新或删除历史修订。未来变更用新迁移；不要直接修改已应用的生产迁移。

## 管理员初始化

通过受控本机终端运行 `l10nflow serve --bootstrap`。该证明以高熵随机值临时生成，只在本机终端显示，默认 15 分钟到期，不放在 URL 或源码里。需保管终端输出，勿将其转发到共享日志。也可通过部署安全通道注入 `L10NFLOW_BOOTSTRAP_TOKEN`，不可写入 Git。

初始化通过事务更新单例状态，多个并发请求仅一个能成功。完成后证明不再赋予权限。M0 尚无密码找回界面或密码恢复命令，不要删除管理员或清空数据库来重新开放初始化。管理员恢复能力需要单独实现并验证后才能用于生产交接。

本地 HTTP 开发必须显式设置 `L10NFLOW_SECURE_COOKIES=false`；生产 HTTPS 保留 true。会话 Cookie 为 HttpOnly/SameSite=strict，写接口校验独立 CSRF Token。前端仅在内存中保存 CSRF 值，不在 localStorage 中保存密码或令牌。

## 配置与审计

普通管理员只管理本平台项目，不等同于拥有 GitHub 权限。项目默认私有且停用，M1 未完成之前无法启用。

配置按类型完整覆盖：项目配置存在时取该类型的项目版本，否则取全局版本；不做难以追踪的字段级隐式合并。保存生成新版本，历史不可变。If-Match 失效时读取最新版本并人工合并编辑内容，服务端不静默覆盖。未来 run 将保存固定有效输入快照，不读取不断变化的当前 head。

导出只提供配置及来源信息，不包含密码、Cookie 或模型密钥。Schema 不接受任意 shell、prompt、callback URL 或明文凭据。网络配置在 M0 仅保存用途和 profile 引用；引用真实性与出站访问在 M1 实现。不应因保存了 profile 名称便认定网络就绪。

审计记录事件、actor、project、target、修订和摘要，不记录原始请求/Authorization。日志只记录意外错误类型与跟踪编号，不输出供应商原始响应。

## 备份与隔离恢复验证

`l10nflow backup /safe/location/new.sqlite` 使用 SQLite 在线备份 API，包含一致性状态，不手工复制 WAL 中的主文件。目标文件须不存在，默认权限 0600。将备份放在受控存储，不放在源码仓库；备份也包含密码哈希与会话记录，必须限制访问。

可以在独立目录通过 SQLite `PRAGMA integrity_check` 核对备份，并用 `L10NFLOW_DATABASE_URL=sqlite:////absolute/isolated-copy.sqlite l10nflow doctor` 检查 schema。检查备份副本之前不要覆盖运行库。

M0 没有生产发布者或真实资源密钥，备份恢复测试仅在临时命名空间进行。生产恢复必须等 M7 完成撤销高水位、旧会话失效、签名/渠道/远端状态协调等流程；不将复制旧数据库当作完整恢复保证。

## 验证与已知限制

`scripts/verify.py` 运行测试、静态检查、后端契约检查、TS 契约比较和前端生产构建，并生成当前版本的 `docs/verification-m4-m7.json`；更早回执仅为历史记录。回执记录 UTC 时间、基线 Git HEAD 与实现文件摘要；未经提交的代码不冒称拥有新的 commit SHA。

测试依赖中 Starlette 对 anyio BlockingPortal 别名存在一条上游弃用警告。当前测试正常通过，不过滤该警告。未进行生产负载、安全渗透、真实浏览器操作、cn2 网络或各客户端平台测试。M0 不应直接被标作完整生产发行平台。

## Phase 4.2 本地更新与回收

Android 源码适配器 `android_source.patch_android_source` 注入 HTTPS 渠道地址、可选 Ed25519 公钥、APK 摘要校验入口、FileProvider 和 `REQUEST_INSTALL_PACKAGES` 声明。渠道配置拒绝 HTTP、凭据 URL 和超过 2 GiB 的下载上限。

`l10nflow updater` 的 `--retain-history` 控制本地版本目录保留数，默认保留当前版本和一份历史版本。Linux 与 Web 更新使用版本化目录和原子软链切换。运行进入成功、失败或取消终态后，清理器只删除标记为 `.incomplete-*` 或 `.tmp` 的源码暂存项，跳过镜像、正式部署目录和活跃运行。runner 每 60 秒以及 `--once` 启动时执行受数据库引用和宽限期保护的 artifact prune。
