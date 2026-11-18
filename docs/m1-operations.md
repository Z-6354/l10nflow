# M1 网络、GitHub 与首次建仓

本阶段代码与隔离测试覆盖网络出口、GitHub App 用户授权、权限预检、私有仓库创建与完整 Git 历史导入。**真实 GitHub / cn2 验收尚未完成**；没有真实 App、installation、owner、回调域名或代理配置时，界面返回待配置，不能据此宣称生产 ready。

## 启动顺序

1. 按全局规则预检依赖源，再使用锁文件安装。M1 增加 httpx SOCKS、cryptography 和 PyJWT，仍固定在 `uv.lock`。
2. 对已有状态库先运行在线备份，再执行 `.venv/bin/l10nflow init-db`。M1 通过 `0002_m1` 和 `0003_resource_leases` 增量迁移保留 M0 数据，不改写既有迁移；当前 head 为 `0003_resource_leases`。`doctor` 核对当前 head。
3. 使用受限服务账号执行 `.venv/bin/l10nflow init-secrets`。默认主密钥位于该账号 `~/.local/share/l10nflow/keys/master.key`，不是状态库备份目录。可通过 `L10NFLOW_MASTER_KEY_FILE` 指定独立受控位置。文件要求当前进程用户所有、0600、非符号链接；命令拒绝覆盖现有密钥。
4. 配置 GitHub App，构建 Web 并启动 API；登录后先登记和测试出口，再保存 GitHub 默认策略，随后发起 GitHub 授权与预检。
5. 启动独立控制器 `.venv/bin/l10nflow controller`，再在项目详情选择对应 owner 的连接，登记建仓任务。`controller --once` 只执行一次到期任务扫描，可用于受控检查。

API 不自行启动后台定时器。控制器只处理数据库中已登记的建仓操作；本阶段不会发现上游发行、翻译、构建、发布或部署。

## 部署输入

| 环境配置 | 用途 |
| --- | --- |
| `L10NFLOW_MASTER_KEY_FILE` | 独立 32 字节主密钥文件，默认使用当前服务账号的密钥目录 |
| `L10NFLOW_WORKSPACE_ROOT` | 独立源码镜像目录，默认 `state/projects` |
| `L10NFLOW_GITHUB_APP_ID` | 实际 GitHub App ID |
| `L10NFLOW_GITHUB_CLIENT_ID` | GitHub App OAuth Client ID |
| `L10NFLOW_GITHUB_CLIENT_SECRET` | 经受控环境注入的 OAuth Client Secret |
| `L10NFLOW_GITHUB_PRIVATE_KEY_FILE` | GitHub App PEM 私钥的受限文件路径，建议 0600、独立于源码与 DB 备份 |
| `L10NFLOW_GITHUB_CALLBACK_URL` | 已登记的 HTTPS 回调地址，路径必须为 `/api/admin/v1/github/callback` |
| `L10NFLOW_GITHUB_PROXY_REQUIRED` | 默认 true，拒绝以 direct 策略运行 GitHub 操作；cn2 保持 true |
| `L10NFLOW_OPERATION_LEASE_SECONDS` | 默认 900 秒，建仓租约；至少为 Git 单命令超时的两倍，各阶段与命令前续约 |
| `L10NFLOW_GIT_TIMEOUT_SECONDS` | 默认单条 Git 命令 300 秒，上限 1800 秒；大仓库需按实际情况配置 |

真实秘密不要填入文档、URL、Git remote 或聊天正文。使用受控部署环境或秘密输入；不要提交 `.env`。GitHub App 和代理需要的具体 owner、安装 ID、域名及地址是部署输入，不能由平台猜测。

## 网络出口与支持矩阵

- 支持外部 HTTP CONNECT（`http://host:port` 或 `https://host:port`）和 SOCKS5 远端 DNS（`socks5h://host:port`）。代理地址禁止 userinfo、路径、query 或 fragment；认证独立录入并加密。
- 每次编辑追加不可变修订。任务快照绑定具体修订，即使默认值更新也不改变在途任务。停用 profile 后，新请求不再使用任何历史修订。
- 用途策略为 `github/models/build_deps`；M1 实际只执行 GitHub 用途。GitHub 默认策略必须显式保存；项目配置优先于全局配置。
- 代理失败只尝试批准列表中的后续 profile，不读取 `HTTP_PROXY`/`HTTPS_PROXY`，不静默直连。写 HTTP 请求发生网络错误后不立刻换出口重发，由建仓 saga 核实结果。
- HTTP 请求保留 TLS 校验，不跟随携带凭据的重定向；服务端固定 GitHub 来源白名单。Git 也禁止重定向和非 HTTPS 协议。
- 手工探测只访问内置 GitHub API 和固定公开下载样本；返回 API、下载、Range 三项结果。仅收到 206 和正确 Content-Range 才记录 Range 通过；服务器返回完整 200 不冒称支持 Range。探测不能替代真实 push/upload 验收。
- 探测并发有短时限流，旧修订的迟到探测结果不会把新修订标为 healthy。状态代表最近一次检查，不是持续可用性保证。
- 本版不启动、停止或下载代理软件，不接受 shell 命令。`managed` 代理进程适配器尚未实现；外部代理服务需由部署环境保证常驻。任务在出口恢复后按持久重试时间继续。

## GitHub App 与 OAuth

App 需要 Administration、Contents、Actions、Workflows 写权限，并实际安装到目标 owner。用户也必须能够访问该 installation；组织 owner 还需有效组织成员身份。预检读取实际 GitHub 身份、installation 权限、用户可访问的安装列表和必要组织成员状态。基础预检通过不代表组织政策一定允许建仓，实际 POST 仍有独立错误处理。

GitHub 用户令牌负责用户身份和建仓；App JWT 与短时 installation token 用于核验安装覆盖和受限仓库 Git 推送。推送令牌限于该 repo ID。不能借另一个未登记的 gh/PAT 身份绕过不足的权限。

OAuth state 随机、短时、单次并绑定原管理员会话。另有独立的 HttpOnly/Secure/SameSite=Lax 回调 Cookie 绑定发起浏览器，使跨站返回不依赖 SameSite=Strict 的管理员 Cookie。PKCE 使用 S256，verifier 加密保存。原会话注销、过期、state 重放或浏览器不匹配时，不能创建连接。回调只返回固定管理页面，不接受任意 callback URL。

用户 access/refresh token 用 AES-GCM 加密保存，AAD 绑定 secret ID、purpose、target、revision。主密钥不放数据库。临近过期时通过持久的连接级资源租约避免重复刷新：短事务领取租约，释放 SQLite 写锁后访问远程 OAuth，再以 owner/token/到期时间/原凭据指针和当前 enabled 状态做最终提交校验。刷新期间其他登录、配置或撤销写入不受远程等待阻塞；同一连接的其他调用等待刷新，其他连接可独立刷新。旧凭据撤销且新值继续加密；撤销或租约接管后的迟到刷新结果只审计、不保存或重新启用授权。网络失败的未知结果保留审计；过期而无有效刷新条件时要求重新连接。API 只读回身份、owner、安装和能力，不提供明文令牌或 SecretRef。

撤销本地连接会立即禁止新调用，使相关未完成建仓租约失效并停止派发。已经发出的外部请求不能假称撤回，远端仓库也不会被删除。重新授权后可对未冲突操作明确登记恢复 generation。

## 持久建仓与恢复

1. API 登记任务并冻结有效网络修订，返回 202；同一项目沿用既有 operation。
2. 控制器原子领取租约，递增 fencing token，记录 attempt。
3. 核验实际用户/App/owner 权限，查询同名仓库。没有本操作创建意图而已存在的仓库直接冲突，不自动接管或改名。
4. 在本地事务先写 outbox 创建意图，再发起创建默认 private、无初始提交的空仓库；description 包含一次性 operation 标识。
5. 发生超时或中断，先按 owner/name 查询，核对操作标识、完整名称、私有性和 repo ID，再保存绑定。不创建额外副本；已绑定 repo ID 丢失时不重建替代品。
6. 创建后读回 installation 覆盖、新 repo ID、私有性和推送权限。选择性安装尚未覆盖新库时进入 CONFIG_BLOCKED，保留已有仓库，等待首次授权配置修复。
7. 无浅克隆地读取官方 Git 历史，固定 heads/tags/default HEAD；先保存来源快照，再推送精确 SHA 引用。工作区包含 project/operation/fencing token，不执行上游脚本。
8. 目标已有不同或额外引用时阻断；禁止 force/mirror push、删历史或覆盖 tag。推送完成后读回所有 refs，设置并核实默认分支、repo ID 和私有性后，才把 operation 标为 SUCCEEDED。

每个状态更新和 Git 命令前检查租约与连接是否仍有效。等待 Git 命令期间约每两秒重新校验，撤销、租约失效或超时会终止本地 Git 进程组。已被 GitHub 接受的推送需要在重试时核对远端引用。控制器串行处理建仓任务，发行发现由独立的 `l10nflow scheduler` 进程处理。旧 token 或过期租约的结果只记审计，不覆盖后继状态。每次失败保留审计、attempt 和下一次重试时间。网络/5xx 有退避；真实 Retry-After / rate-limit reset 影响重试时间；一般 403 不当作额度耗尽。

若历史已推送而本地完成落库中断，恢复仍使用原 source snapshot。先核验同操作的既有本地镜像及完整对象图；本地缓存丢失时，使用已经验证并绑定 repo ID 的目标仓库及受限 installation token 恢复；最后才尝试上游。即使官方分支已经改写并清理旧对象，只要本地或已推送目标仍有锁定历史，就不依赖上游重克隆。不会把新上游默认为同一次导入的输入。

SQLite 的授权/租约读取与状态写入统一置于 `BEGIN IMMEDIATE` 事务中，关闭“检查后撤销、再迟到写成功”的窗口；外部调用不持有该写事务。启动时拒绝租约短于 Git 单命令超时两倍的组合，配置错误不回显 SecretStr 输入。

仅 `t3code` 适配器的官方上游 `pingdotgg/t3code` 可对 `.repos/alchemy-effect/submodules/distilled` 和 `.repos/alchemy-effect/submodules/floci` 保留 gitlink，不递归拉取内容。默认提交树中的其他 gitlink 会阻断来源校验。尚未实现项目级子模块下载策略；接入真实构建时需要核验实际依赖的源码是否齐备。LFS 内容对象仍返回 CAPABILITY_MISSING，不把指针文件视作对象导入完成。仓库建仓通过也不等于客户端或翻译已 ready。

## 本地验收与尚缺证据

本轮测试使用合成 GitHub HTTP 响应及临时真实 Git 仓库；只有测试注入的 runner 将固定 GitHub URL 替换为隔离 file transport，生产没有该配置入口。测试实际比较提交、分支、tag、许可证和远端 SHA，不把模拟 API 200 当作真实 GitHub 验收。

覆盖：建仓成功回执丢失、推送成功后中断和上游变化、安装范围不足后恢复、同名冲突、并发领取、撤销与迟到结果、OAuth Cookie/session/state/PKCE、refresh、加密篡改、批准代理回落、禁止环境代理/直连/跨源凭据、修订探测竞态、M0 升级保留数据，以及 M0 管理端分页/导出/历史竞态修正。

运行 `.venv/bin/python scripts/verify.py` 生成当前 `docs/verification-m1.json`，其中记录工作树文件摘要与基线 commit。`verification-m0.json` 保留为历史回执，不代表 M1 当前文件。回执排除其他回执自身，避免摘要自引用。

仍需提供部署输入并完成：实际 cn2 代理 API/fetch/push/upload 测试、真实 GitHub App OAuth 与权限、专用私有测试仓库创建及重启恢复、浏览器交互验收。官方 GitHub 文档抓取在本环境失败/超时，OAuth 与权限兼容性不能仅凭合成测试宣称已实测。Windows/Android/Linux、模型调用、制品发行与生产部署均不在 M1 当前验收范围。
