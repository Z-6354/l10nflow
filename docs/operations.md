# 基础平台本地运维

M1 的网络、GitHub App、建仓控制器与真实验收边界，见 [M1 运维说明](m1-operations.md)。当前 schema head 为 `0013_release_lock`；下文标明 M0 的内容描述基础能力。

本阶段为独立平台工作区，不连接 SkillGit/T3 业务数据库。仓库中的 `state/`、`.env`、虚拟环境和 node_modules 均不提交。

## 服务启动与迁移

先按 README 预检依赖源并安装锁定依赖，再运行 `l10nflow init-db` 和 Web 构建。应用启动只核对数据库版本，不自动迁移；未迁移或版本不匹配时启动失败，避免部署意外改变状态库。

默认数据库 `sqlite:///state/platform.sqlite` 位于本地磁盘。目录以 0700 创建；现有目录权限由运维人员管理。SQLite 启用 WAL、外键和 10 秒 busy timeout。本版写请求使用 BEGIN IMMEDIATE 串行事务，适用于单节点小规模控制面。不要把同一个文件用于多控制节点或网络共享盘。

## 本地化运行进程

管理端登记运行后，需要独立运行 `l10nflow runner`（可加 `--once` 做受控检查）。API 进程不会在后台自动执行翻译。运行按 `EXTRACT → TRANSLATE → WRITE` 顺序推进，每一步的完成结果单独持久化；进程崩溃或重启后，租约到期即可从失败步骤继续。runner 每次只领取一个运行并立即执行，长步骤由心跳线程续租；租约令牌和到期时间在每次状态写入、快照提交、译文落库和文件发布前校验，取消后的旧结果不会写回。多个 runner 可同时运行。

- 登记运行时固定当时的默认分支提交（`repositories.head_sha`，缺失时回退到最近成功建仓的 `source_snapshot`），写入运行规格；提取只读取该提交，不依赖镜像 HEAD，也不接受其他分支。
- 提取读取 `workspace_root/<project>/mirrors` 中实际包含该提交的本地镜像，解包到 `sources/<sha>`；归档在解包过程中按文件数与总字节限流，拒绝绝对路径、越界路径、链接和设备文件。中途崩溃留下的无标记目录会在下次运行自动替换。
- 未配置 `L10NFLOW_EXTRACTOR_BRIDGE` 时，运行进入 `CONFIG_BLOCKED`，每 5 分钟重试；配置桥接后无需重新登记运行。
- 翻译等待资源时进入 `WAITING_RESOURCE`，冷却/隔离到期后自动重试；质量阻断为终止状态，需要重新登记运行。
- 写回按平台隔离到 `workspace_root/<project>/generated/<platform>`，不会自动提交到汉化仓库；仓库推送与构建仍需后续适配器。
- 运行记录、步骤和错误码可在项目详情页查询；取消会递增租约令牌，正在执行的步骤结果不会写回。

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
