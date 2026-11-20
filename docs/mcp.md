# L10nFlow MCP 接入

在 Agent 所在环境安装锁定的 L10nFlow 依赖，然后把 `l10nflow mcp` 配置为 stdio MCP 服务。MCP 进程通过 HTTPS 访问已经初始化的 L10nFlow 管理 API，沿用管理员会话、CSRF 校验和操作锁。隔离测试可使用 `http://127.0.0.1:<port>`，服务端需允许非安全 Cookie。

在 MCP 客户端的环境变量或密钥管理器中设置以下值。

| 环境变量 | 值 |
| --- | --- |
| `L10NFLOW_MCP_API_URL` | 管理 API 的 HTTPS origin，例如 `https://l10nflow.example.com` |
| `L10NFLOW_MCP_LOGIN` | 管理员登录名 |
| `L10NFLOW_MCP_PASSWORD` | 由客户端密钥管理器注入的密码 |

工具读取和写入均使用该管理员的权限。将 MCP 进程交给可信的 Agent，按管理员凭据保护运行环境。工具返回 `data` 和 `meta`，列表游标位于 `meta.next_cursor`。

- `list_projects`、`get_project`、`register_project` 管理项目登记。重试登记时复用原 UUID 幂等键。
- `list_resource_pools`、`start_run`、`list_runs`、`get_run` 选择资源池、排队并查询进度。项目需要先在管理端完成 GitHub 仓库绑定。`start_run` 使用现有手动本地化运行语义，自动发行仍由调度器发现上游发行后派发。
- `usage_stats`、`kaggle_stats` 支持按项目或运行读取统计。`usage_stats` 也支持按平台和模型筛选。
- `list_releases`、`list_builds`、`list_deployments` 读取发行与制品回执。

管理员网页的项目工作区约每 10 秒刷新已加载项目的各平台最新运行、已知 Token 和未知用量调用数。

## 多项目执行

`L10NFLOW_RUNNER_CONCURRENCY` 和 `L10NFLOW_DISCOVERY_CONCURRENCY` 默认均为 4，控制单进程工作槽。`L10NFLOW_RUNNER_PROJECT_CONCURRENCY` 默认 1，限制同一 SQLite 数据库下单项目同时持有的运行租约。多个 runner 进程应使用一致的项目并发设置。模型调用沿用供应商限流、账号配额组冷却和凭据隔离。每个配额组最多 4 个同时请求，每个项目在同一组最多占 2 个请求槽。统计仍按实际请求计量，供应商配额策略继续由账号和资源池配置决定。
