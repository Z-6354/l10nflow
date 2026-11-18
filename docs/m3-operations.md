# M3 模板、发行、渠道与公开下载

本阶段实现可本地验证的发行核心：受限 Markdown 模板与真实变更清单、稳定版本预留、内容寻址制品、Ed25519 签名渠道清单、渠道序号 CAS、公开项目/版本/渠道接口、支持 ETag/Range 的下载服务、构建任务验收、Web 原子部署回执、用量/下载统计接口，以及公开项目页 `/p/{slug}` 与管理端统计页面。真实构建 runner、GitHub Release 与生产部署目标尚未接入。

## 数据与迁移

- `0006_m3` 增加模板版本、发行、制品、渠道当前指针和下载事件。
- `0007_m3_release_state` 允许发行状态推进，同时保留发行记录删除保护和模板正文不可变。
- M3 引入时 head 为 `0007_m3_release_state`；当前 head 见 [基础运维](operations.md)。升级前先做一致性备份。

## 模板

- 内置 `localization-readme@1.0.0`：受限 Markdown，支持 `{{ path }}`、`{{#if}}`、`{{#unless}}`、`{{#each}}` 和 `{{else}}`；不允许函数调用、文件读取、网络访问或任意代码。
- 必填字段：项目名称/ID/slug、官方 URL、汉化仓库 URL、上游版本、发行版本、语言代码与展示名。缺失时渲染失败。
- 文本按 Markdown 转义；已批准的 `https://` URL 原样输出。循环最多 1000 项，输出与模板大小有上限，嵌套深度最多 10。
- 相同模板 + 相同上下文逐字节一致，摘要进入渲染结果。
- `GET /api/admin/v1/templates` 列出内置模板；`POST /api/admin/v1/templates/{id}/{version}/preview` 使用项目数据预览，不声称已发布。
- 变更清单来自锁定基线与候选提交的真实 `git diff`，排除 `汉化.md` 自身，按路径排序并生成确定性摘要；未知状态或越界路径阻断。

## 发行与制品

- `POST /api/admin/v1/projects/{id}/releases` 原子预留下一个稳定版本 `1.0.N`；失败留下空号，不复用。上游版本只作为元数据。
- 制品由内容寻址存储保存：`state/artifacts/sha256/<digest>`；写入前计算 SHA256，临时文件 fsync 后原子替换，读取时重新校验。
- 制品带 `kind`、大小、阶段、可见性、构建候选提交和所属发行；同内容自动复用存储文件。
- `GET /projects/{id}/artifacts` 列出制品；`POST /projects/{id}/artifacts/{id}/promote` 把未签名制品提升为最终制品。提升是幂等的：同一内容、类型、候选提交、发行和可见性复用同一个最终制品 ID；已公开的最终制品不可降级。
- `POST /projects/{id}/releases/{version}/publish` 发布版本：来源提交必须属于已核验来源锁或该版本已验收构建；至少一个最终制品必须带有与来源一致的构建候选提交；发布时固定 `artifact_ids`，之后更换来源或制品返回 409，等价重试返回原结果。
- 公开下载只服务已 `PUBLISHED` 发行下的公开制品；仅提升但未发布的制品不可下载。公开页只列出发布时选定的制品（以及派生 feed）。
- 本版没有面向浏览器的制品上传接口，也没有构建 runner；真实构建产物接入属于后续构建阶段。

## 渠道清单

- `POST /api/admin/v1/projects/{id}/channels/{platform}/{arch}/{channel}` 发布签名清单，请求包含 `release_version`、`artifact_ids`、`compatibility`、`expected_sequence`。制品必须属于该发行且为公开最终制品；发布时固定过制品集合的版本只允许签入该集合中的制品，派生 `update_feed` 例外。
- 外层 `{schema_version:1, signed, signatures}`；签名为 Ed25519，覆盖规范化 `signed`（键排序、无多余空格、UTF-8）。清单含项目/平台/架构/渠道、单调序号、签发与过期时间、发行来源、制品 URL/大小/SHA256 与兼容条件。
- 渠道序号使用数据库 CAS：期望序号与当前不一致返回 412，失败不推进。成功后才更新当前指针。
- 客户端应校验签名、过期和序号；服务端 `GET` 返回已签名清单，公开接口只在项目页公开时提供。
- 签名密钥独立于数据备份：`.venv/bin/l10nflow init-signing-key` 生成 0600 Ed25519 私钥，拒绝覆盖。公钥由客户端内置或经可信渠道分发；本版不提供在线信任根更新。

## 公开接口与下载

- `GET /api/public/v1/projects/{slug}`、`/releases`、`/releases/{version}`：仅项目页公开、已启用且版本状态为 `PUBLISHED` 时可见；私有或未知均 404。
- `GET /api/public/v1/projects/{slug}/channels/{platform}/{arch}/{channel}.json`：返回已签名渠道清单。
- `GET|HEAD /downloads/{artifact_id}/{filename}`：仅已发布发行下的公开制品可匿名下载；私有、未发布或未归属发行的制品 404。发行有固定制品集合时，未选中的制品即使公开也返回 404；派生 `update_feed` 例外。返回成功、304 或 206 之前，先打开同一文件句柄并以有界内存复核完整 SHA256 与大小，摘要不符返回 409，不向客户端发送损坏内容。支持 `ETag`（SHA256）、`If-None-Match` 304、单段 `bytes=` 与后缀 Range、206/Content-Range、416/`bytes */size`；缺少连字符、非数字或超长数字端点、多段或越界 Range 均返回 416。每次请求记录下载事件（来源、Range、字节数、结果）。
- 公开基地址必须配置为绝对 HTTPS URL，且不含凭据、query 或 fragment；设置加载与渠道发布两处都会校验，不合规时发布返回 CONFIG_BLOCKED 且不推进渠道序号。下载 URL 不使用用户提交的地址。

## 构建任务

- `POST /api/admin/v1/projects/{id}/builds` 登记构建任务：发行版本、平台、架构、候选 SHA、工具链摘要与制品类型；候选 SHA 与工具链摘要格式严格校验。
- `POST /api/admin/v1/builds/{id}/run` 由配置的 runner 执行。默认 runner 未配置时返回 `CAPABILITY_MISSING`；本地测试使用注入的确定性 runner。
- 构建结果必须匹配 job、候选 SHA、工具链摘要，并声明制品逻辑名、SHA256、大小；服务端逐项校验条目类型与字段格式，复核后以 `unsigned` 阶段写入内容寻址存储。畸形结果、摘要不一致或 runner 异常均返回 409 并持久 `FAILED`，不留下永久 `RUNNING`。
- 真实隔离构建、签名/封装与 runner 证明尚未接入；本阶段不执行上游脚本。

## Web 部署

- `POST /api/admin/v1/projects/{id}/deployments` 仅允许状态为 `PUBLISHED` 的版本与 final `web_bundle` 制品，部署到本机配置目录；未发布版本在任何文件副作用前阻断。
- 解包前校验制品 SHA；zip 条目禁止绝对路径、`..`、符号链接，限制文件数与解压大小；缺少入口文件则不切换。
- 版本目录按制品摘要隔离；`current` 指针通过临时符号链接 + 原子 rename 切换；切换后任何健康检查失败（含 I/O/权限异常）都在同一项目锁内回退旧指针，并携带原始 previous 与回退后 current。切换、健康检查、回退与回执读取在项目级文件锁内串行，避免迟到失败回退覆盖后继成功部署；解包在锁外执行，不持有 SQLite 全库写锁。
- 成功与失败都记录独立回执，失败回执保存真实操作前指针与回退后指针；制品摘要复核或解包失败同样记录。不迁移业务数据库。
- 仅支持本地目录目标；远程部署、Nginx/服务重启与生产域名属于部署输入。

## 统计接口

- `GET /api/admin/v1/stats/usage?project_id=&since=&until=`：按模型与用量状态聚合调用数、输入/输出/缓存 Token；时间过滤为 Unix 秒。
- `GET /api/admin/v1/stats/downloads?artifact_id=&since=&until=`：按制品与结果聚合请求数与字节数；时间过滤为 Unix 秒。
- 统计为原始事件聚合，不推断独立用户；费用仍只记录 Token 与用量状态。

## 公开页面与管理统计界面

- `/p/{slug}` 是独立公开项目页，不要求管理员会话：展示项目名称、上游归属、非官方发行声明、当前与历史版本、文件类型/大小/完整 64 位 SHA256（可折行选择）和下载按钮；私有或未知项目显示不可用。
- 管理端“用量统计”页面按模型与用量状态展示调用数、输入/输出 Token 与相对条形，按制品与结果展示下载请求和字节。未知用量调用单独标注“Token 用量未知”，不进入已知 Token 汇总与条形；存在未知调用时总卡注明“已知小计/另有未知调用”。
- 前端通过同源公开 API 读取数据；下载按钮直接指向 `/downloads/...`。未做真实浏览器交互验收，仅通过 TypeScript 构建与 Node API/格式化测试。
- 资源池管理界面已接入供应商/模型/账号/密钥/有序资源池与健康状态；项目选择器消费全部游标分页，达到自动加载上限时显式提示并可继续加载，账号/模型选项显示供应商上下文，避免同名歧义。
- 项目详情页已接入“发行、构建与部署”区域：预留版本、提升最终制品、发布版本、发布渠道、构建、Web 部署；渠道回退仍无界面。

## 本地命令

```bash
.venv/bin/l10nflow init-signing-key
# 配置 L10NFLOW_PUBLIC_BASE_URL 后启动服务
```

真实发行流程还需要：隔离构建 runner、签名/封装阶段、GitHub draft 上传与匿名核验、远程 Web 部署目标。公开页面、统计界面和发行操作界面已接入，但这些外部能力均未在本阶段验收。

## 验证证据

`tests/unit/test_templates.py` 覆盖确定性、转义、必填缺失、非法语法、循环/条件、Git 变更清单排除自身；`tests/integration/test_release_pipeline.py` 覆盖内容寻址与篡改检测、版本单调预留、签名/序号 CAS/过期/篡改、公开可见性、ETag/Range/HEAD/416/下载事件、管理端发行/渠道/模板预览，以及制品提升、版本发布与渠道列表；`tests/integration/test_build_deploy.py` 覆盖构建结果复核、篡改拒绝、未配置 runner 阻断、原子部署切换与失败回执、统计聚合。完整结果由 `scripts/verify.py` 写入 `docs/verification-m4-m7.json`。

## 未验证边界

- 真实构建、签名封装、GitHub Release、Web 部署、cn2、浏览器与生产环境未验收。
- 渠道回退操作界面尚未接入；下载统计已按制品与结果聚合，但不推断独立用户。
- 渠道清单中的制品 URL 指向平台下载；GitHub 双下载与 CDN 尚未接入。
- 模板上传/自定义版本、项目模板选择和手工改动冲突处理尚未接入。
