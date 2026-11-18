# M2 提取、译文记忆与多资源翻译

本阶段实现翻译核心的本地闭环：提取结果标准化、稳定文本身份、译文历史与当前指针、增量规划、条数/Token 分批、有序资源池、逐条验收、用量记录和原子写回。真实 Luna 调用与 T3/GT 原生工具链尚未验收；当前以合成供应商响应和隔离 fixture 验证行为。

## 数据与迁移

- `0004_m2` 增加供应商、模型、账号、凭据、资源池、资源健康、目录快照、文本身份、出现位置、译文、出处、当前指针、翻译任务、调用尝试和用量事件。
- `0005_m2_translation_key` 补齐译文父键唯一约束，满足出处表复合外键；不改写既有迁移。
- M2 引入时 head 为 `0005_m2_translation_key`；当前 head 见 [基础运维](operations.md)。升级前先做一致性备份。

## 资源管理 API

统一前缀 `/api/admin/v1`，需要管理员会话和 CSRF。

- `POST|GET /providers`：协议 `openai_chat`、`openai_responses`、`deepseek_chat`、`openai_compatible`；endpoint 必须是 HTTPS 基地址，可绑定网络 profile 修订。
- `POST|GET /models`：实际 API model ID、上下文/输出上限和能力（`json_mode`、`structured_output`）。模型 ID 必须按实际供应商核实，不能把网关别名当固定模型。
- `POST|GET /accounts`：`quota_group` 表示共享额度组；同一账号多 Key 不等于多份额度。
- `POST /credentials`：密钥经 TLS 管理会话提交，服务端用独立主密钥加密，响应只返回掩码指纹。`POST /credentials/{id}/rotate` 轮换并撤销旧密文；`DELETE` 立即停止新调用。
- `POST|GET /resource-pools`：有序 `routes[{priority, model_ref, account_refs}]`；`POST /resource-pools/{id}/revisions` 使用 If-Match 追加不可变修订。
- `GET /resource-health`：额度组、Key、供应商的隔离/冷却状态和到期时间，不返回密钥。

创建接口支持 `Idempotency-Key`；同名供应商/模型标签/账号标签冲突返回 409，不静默改名。

## 执行行为

1. 提取结果经 `extractor.v1` 桥接进入 catalog。文本身份由项目、语义上下文、规范化原文（仅 Unicode NFC 与换行归一）、格式和占位符结构组成；相同英文不同上下文分开存储。
2. 每次提取生成不可变 `CatalogSnapshot`。翻译默认只处理最新快照中的 unit，写回也只读取同一快照的 occurrence；旧快照保留历史，不会把已删除或旧版本的 key 混入本轮写回。CLI `--write` 始终使用本次翻译返回的 `snapshot_id`，即使未显式传 `--snapshot` 也不会在远程调用后漂移到新快照。
2. 已有译文按 `unit + locale + policy` 复用；校验规则或术语变更只影响相关文本，模型升级不会使已验收译文失效。
3. 缺失项按稳定顺序规划，按配置的条数、输入/输出 Token 上限和当前可用模型窗口的较小值分批；任何单条在进入批次前独立校验，超限阻断，不截断原文。
4. 资源池按 route priority、账号顺序、Key priority 选择首个健康资源。余额不足隔离共享额度组，鉴权失败隔离 Key，429/5xx 冷却供应商；每次尝试前重新检查隔离状态，不能用同组其他 Key 绕过额度隔离。成功只清除已到期或本次可确认的旧状态，迟到成功不能擦除仍在生效的隔离。有效输出上限（配置与模型上限的较小值）按协议写入 `max_tokens` / `max_output_tokens`。
5. 每条返回严格校验 ID 集合、JSON 结构、空值、占位符出现次数、标签开闭/顺序结构、反引号命令/URL、换行数量和控制字符。校验规则版本为 `validator-2`；复用时不仅比较版本，还会用当前规则重新校验缓存文本，旧规则下可接受的损坏译文会失效并经 CAS 重翻。合格项立即落库；失败项拆批重试，单条最多 3 次，之后 `QUALITY_BLOCKED`。
6. 合格译文追加历史版本，并以规划时读取的真实 head 版本做 CAS；术语/校验规则失效后的重翻能正确更新指针，并发写入不能覆盖已验收结果，也无法确认的并发冲突不会按成功计数。用量记录真实 Token；无 usage 时标 `UNKNOWN`，不编造费用。
7. 写回先按平台和运行时 key 聚合；同一 key 不同译文阻断。临时文件 fsync 后原子替换，并重读校验。

## 本地命令

```bash
# 对已有 catalog 运行增量翻译（需要资源池、网络出口和可用密钥）
.venv/bin/l10nflow translate --project <project-id> --pool <pool-id>

# 翻译成功后写回通用 JSON 资源（当前适配器）
.venv/bin/l10nflow translate --project <project-id> --pool <pool-id> --write web
```

`translate` 输出 `state`、复用数、新译数、拒绝规则和任务 ID。`NO_CHANGE` 表示全部命中已验收译文，没有发起模型调用。

## 运行编排

管理端项目详情页可以登记“提取 → 翻译 → 写回”运行；执行由独立 `l10nflow runner` 进程完成，不需要手工运行 `translate`。运行在登记时固定默认分支提交，从包含该提交的本地镜像生成新的 catalog snapshot，再调用同一翻译服务，并按项目平台写回 `workspace_root/<project>/generated/<platform>`。缺提取桥接时进入 `CONFIG_BLOCKED`，等待资源时进入 `WAITING_RESOURCE`，修复后按间隔自动继续；质量阻断需要重新登记运行。详见 [基础运维](operations.md)。

## 当前限制与未验证边界

- **T3/GT 原生工具链未接入**：已实现 `extractor.v1` stdin/stdout 桥接协议、超时/大小/路径校验；固定 Node/GT 版本、T3 的哈希 key 目录映射与回写仍需 T3 源码和实际工具链。当前写回是通用 JSON catalog，不是 T3 的 GT 目录。
- **真实 Luna 调用未验收**：没有实际供应商、模型 ID、账号和 Key。当前传输层按 OpenAI Chat/Responses、DeepSeek 和兼容网关实现参数与错误分类，仅用合成响应测试。
- **资源与运行界面已接入**：管理端提供资源池页面和项目运行入口；真实供应商、T3/GT 桥接仍需部署输入。
- **术语库**：使用内置 `builtin/glossaries/zh-CN.v1.json`；项目自定义术语修订表和 UI 尚未接入，术语依赖判定目前按“术语是否出现在原文”近似处理。
- 并发按配置执行独立批次；同一 unit 不会被两个批次同时处理。SQLite 写事务短小，外部调用不持有写锁。
- 未做真实浏览器、cn2 网络、GitHub 或生产部署验收；费用只记录 Token 与用量状态，不设费用封顶。

## 验证证据

`tests/unit/test_translation_core.py` 覆盖身份隔离、路径越界、重复 key、占位符/标签/命令/换行校验、分批上限和桥接协议；`tests/integration/test_translation_pipeline.py` 覆盖额度组切换（含同组 Key 不得绕过）、零重复翻译、单项失败只重试该项、质量阻断不写坏数据、凭据不回显、资源池校验、并发批次和原子写回。完整结果由 `scripts/verify.py` 写入 `docs/verification-m4-m7.json`。
