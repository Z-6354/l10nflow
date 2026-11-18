import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Boxes, KeyRound, Plus, Trash2 } from "lucide-react";
import { api, apiPage, errorText } from "../../api/client";
import type {
  Account,
  Credential,
  Health,
  ModelSpec,
  NetworkProfile,
  Project,
  Provider,
  ResourcePool,
} from "../../api/client";
import { Message } from "../../components/Message";
import { collectPages, PageLimitError } from "../../pagination";
import { accountLabel, modelLabel } from "../../resourceLabels";
import { buildPoolRoutes } from "../../resourceRoutes";
import type { RouteRow } from "../../resourceRoutes";

const protocols = {
  openai_chat: "OpenAI Chat",
  openai_responses: "OpenAI Responses",
  deepseek_chat: "DeepSeek Chat",
  openai_compatible: "兼容网关",
};

export function Resources() {
  const [providers, setProviders] = useState<Provider[]>([]);
  const [models, setModels] = useState<ModelSpec[]>([]);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [credentials, setCredentials] = useState<Credential[]>([]);
  const [pools, setPools] = useState<ResourcePool[]>([]);
  const [profiles, setProfiles] = useState<NetworkProfile[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [health, setHealth] = useState<Health[]>([]);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [busy, setBusy] = useState(false);
  const [routes, setRoutes] = useState<RouteRow[]>([
    { priority: "1", model: "", account: "" },
  ]);
  const [projectCursor, setProjectCursor] = useState<string | null>(null);

  async function loadAllProjects(): Promise<{
    items: Project[];
    cursor: string | null;
  }> {
    try {
      return {
        items: await collectPages<Project>((cursor) =>
          apiPage<Project[]>(
            `/projects?limit=200${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
          ),
        ),
        cursor: null,
      };
    } catch (error) {
      if (error instanceof PageLimitError) {
        return { items: error.items, cursor: error.nextCursor };
      }
      throw error;
    }
  }

  async function loadMoreProjects() {
    if (!projectCursor) return;
    setBusy(true);
    setError("");
    try {
      const page = await apiPage<Project[]>(
        `/projects?limit=200&cursor=${encodeURIComponent(projectCursor)}`,
      );
      setProjects((current) => {
        const seen = new Set(current.map((row) => row.id));
        return [...current, ...page.data.filter((row) => !seen.has(row.id))];
      });
      const next = page.meta.next_cursor;
      setProjectCursor(typeof next === "string" && next ? next : null);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  async function load() {
    try {
      const [p, m, a, c, pool, prof, proj, h] = await Promise.all([
        api<Provider[]>("/providers"),
        api<ModelSpec[]>("/models"),
        api<Account[]>("/accounts"),
        api<Credential[]>("/credentials"),
        api<ResourcePool[]>("/resource-pools"),
        api<NetworkProfile[]>("/network/profiles"),
        loadAllProjects(),
        api<Health[]>("/resource-health"),
      ]);
      setProviders(p);
      setModels(m);
      setAccounts(a);
      setCredentials(c);
      setPools(pool);
      setProfiles(prof);
      setProjects(proj.items);
      setProjectCursor(proj.cursor);
      setHealth(h);
    } catch (e) {
      setError(errorText(e));
    }
  }
  useEffect(() => {
    void load();
  }, []);

  async function submit(
    event: FormEvent<HTMLFormElement>,
    path: string,
    body: (data: FormData) => unknown,
  ) {
    event.preventDefault();
    const form = event.currentTarget;
    setBusy(true);
    setError("");
    setSuccess("");
    try {
      await api(path, {
        method: "POST",
        body: body(new FormData(form)),
        idempotencyKey: crypto.randomUUID(),
      });
      form.reset();
      if (path === "/resource-pools")
        setRoutes([{ priority: "1", model: "", account: "" }]);
      setSuccess("已保存");
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  async function revoke(identity: string) {
    setBusy(true);
    setError("");
    setSuccess("");
    try {
      await api(`/credentials/${identity}`, { method: "DELETE" });
      setSuccess("密钥已撤销，新调用将不再使用");
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  function updateRoute(index: number, field: keyof RouteRow, value: string) {
    setRoutes((current) =>
      current.map((row, i) => (i === index ? { ...row, [field]: value } : row)),
    );
  }

  const providerName = (id: string) =>
    providers.find((row) => row.id === id)?.name ?? id;
  const modelName = (id: string) => {
    const model = models.find((row) => row.id === id);
    return model ? modelLabel(providers, model) : id;
  };
  const accountName = (id: string) => {
    const account = accounts.find((row) => row.id === id);
    return account ? accountLabel(providers, account) : id;
  };

  return (
    <>
      <div className="page-heading">
        <div>
          <h1>模型资源池</h1>
          <p>供应商、模型、账号与密钥分开管理；资源池决定翻译时的尝试顺序。</p>
        </div>
        <Boxes size={27} />
      </div>
      {error && <Message>{error}</Message>}
      {success && <Message good>{success}</Message>}
      <div className="resource-grid">
        <section className="config-body standalone">
          <h2>供应商</h2>
          <form
            className="resource-form"
            onSubmit={(e) =>
              void submit(e, "/providers", (data) => ({
                name: String(data.get("name")),
                protocol: String(data.get("protocol")),
                endpoint: String(data.get("endpoint")),
                network_profile_ref:
                  String(data.get("network_profile_ref")) || null,
                timeout_seconds: Number(data.get("timeout")),
              }))
            }
          >
            <label>
              名称
              <input
                name="name"
                required
                maxLength={80}
                placeholder="OpenAI 主账号"
              />
            </label>
            <label>
              协议
              <select name="protocol">
                {Object.entries(protocols).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              HTTPS 基地址
              <input
                name="endpoint"
                required
                placeholder="https://api.example.com/v1"
              />
            </label>
            <label>
              网络出口
              <select name="network_profile_ref">
                <option value="">使用全局模型出口</option>
                {profiles
                  .filter((row) => row.enabled)
                  .map((row) => (
                    <option key={row.ref} value={row.ref}>
                      {row.name} / 修订 {row.revision}
                    </option>
                  ))}
              </select>
            </label>
            <label>
              超时（秒）
              <input
                name="timeout"
                type="number"
                min={10}
                max={600}
                defaultValue={180}
                required
              />
            </label>
            <button className="primary" disabled={busy}>
              添加供应商
            </button>
          </form>
          <div className="resource-list">
            {providers.map((row) => (
              <div key={row.id}>
                <strong>{row.name}</strong>
                <small>
                  {protocols[row.protocol as keyof typeof protocols] ??
                    row.protocol}{" "}
                  · {row.endpoint}
                </small>
              </div>
            ))}
            {providers.length === 0 && (
              <p className="muted">尚未登记供应商。</p>
            )}
          </div>
        </section>

        <section className="config-body standalone">
          <h2>模型</h2>
          <form
            className="resource-form"
            onSubmit={(e) =>
              void submit(e, "/models", (data) => ({
                provider_id: String(data.get("provider_id")),
                label: String(data.get("label")),
                api_model_id: String(data.get("api_model_id")),
                context_tokens: Number(data.get("context")),
                max_output_tokens: Number(data.get("output")),
                capabilities: data.get("json_mode") ? { json_mode: true } : {},
              }))
            }
          >
            <label>
              供应商
              <select name="provider_id" required>
                {providers.map((row) => (
                  <option key={row.id} value={row.id}>
                    {row.name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              标签
              <input
                name="label"
                required
                maxLength={80}
                placeholder="luna-primary"
              />
            </label>
            <label>
              实际模型 ID
              <input
                name="api_model_id"
                required
                maxLength={200}
                placeholder="按供应商核实"
              />
            </label>
            <label>
              上下文 Token
              <input
                name="context"
                type="number"
                min={512}
                max={2000000}
                defaultValue={8192}
                required
              />
            </label>
            <label>
              输出上限
              <input
                name="output"
                type="number"
                min={64}
                max={200000}
                defaultValue={2048}
                required
              />
            </label>
            <label className="check-line">
              <input type="checkbox" name="json_mode" />
              支持 JSON 输出
            </label>
            <button
              className="primary"
              disabled={busy || providers.length === 0}
            >
              添加模型
            </button>
          </form>
          <div className="resource-list">
            {models.map((row) => (
              <div key={row.id}>
                <strong>{row.label}</strong>
                <small>
                  {providerName(row.provider_id)} · {row.api_model_id} ·{" "}
                  {row.context_tokens} 上下文
                </small>
              </div>
            ))}
            {models.length === 0 && <p className="muted">尚未登记模型。</p>}
          </div>
        </section>

        <section className="config-body standalone">
          <h2>账号与共享额度组</h2>
          <form
            className="resource-form"
            onSubmit={(e) =>
              void submit(e, "/accounts", (data) => ({
                provider_id: String(data.get("provider_id")),
                label: String(data.get("label")),
                quota_group: String(data.get("quota_group")),
              }))
            }
          >
            <label>
              供应商
              <select name="provider_id" required>
                {providers.map((row) => (
                  <option key={row.id} value={row.id}>
                    {row.name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              账号标签
              <input
                name="label"
                required
                maxLength={80}
                placeholder="primary"
              />
            </label>
            <label>
              共享额度组
              <input
                name="quota_group"
                required
                maxLength={80}
                placeholder="同一余额的多把 Key 填同一组"
              />
            </label>
            <button
              className="primary"
              disabled={busy || providers.length === 0}
            >
              添加账号
            </button>
          </form>
          <div className="resource-list">
            {accounts.map((row) => (
              <div key={row.id}>
                <strong>{row.label}</strong>
                <small>
                  {providerName(row.provider_id)} · 额度组 {row.quota_group}
                </small>
              </div>
            ))}
            {accounts.length === 0 && <p className="muted">尚未登记账号。</p>}
          </div>
        </section>

        <section className="config-body standalone">
          <h2>
            <KeyRound size={17} /> 密钥
          </h2>
          <form
            className="resource-form"
            onSubmit={(e) =>
              void submit(e, "/credentials", (data) => ({
                account_id: String(data.get("account_id")),
                secret: String(data.get("secret")),
                priority: Number(data.get("priority")),
              }))
            }
          >
            <label>
              所属账号
              <select name="account_id" required>
                {accounts.map((row) => (
                  <option key={row.id} value={row.id}>
                    {accountLabel(providers, row)}
                  </option>
                ))}
              </select>
            </label>
            <label>
              API Key
              <input
                name="secret"
                type="password"
                required
                minLength={8}
                maxLength={4096}
                autoComplete="new-password"
                placeholder="只加密保存，读回仅掩码"
              />
            </label>
            <label>
              优先级
              <input
                name="priority"
                type="number"
                min={1}
                max={100}
                defaultValue={1}
                required
              />
            </label>
            <button
              className="primary"
              disabled={busy || accounts.length === 0}
            >
              保存密钥
            </button>
          </form>
          <div className="resource-list">
            {credentials.map((row) => (
              <div key={row.id} className="credential-row">
                <span>
                  <strong>{accountName(row.account_id)}</strong>
                  <small>
                    优先级 {row.priority} · 指纹 {row.fingerprint} ·{" "}
                    {row.enabled ? "可用" : "已撤销"}
                  </small>
                </span>
                {row.enabled && (
                  <button
                    className="quiet"
                    disabled={busy}
                    onClick={() => void revoke(row.id)}
                  >
                    <Trash2 size={14} />
                    撤销
                  </button>
                )}
              </div>
            ))}
            {credentials.length === 0 && (
              <p className="muted">尚未保存密钥。</p>
            )}
          </div>
        </section>
      </div>

      <section className="config-body standalone resource-pool-section">
        <h2>有序资源池</h2>
        <p className="muted">
          按优先级从低到高尝试；账号顺序与密钥优先级决定同一路由内的候选。余额不足会隔离整个共享额度组。
        </p>
        <form
          onSubmit={(e) =>
            void submit(e, "/resource-pools", (data) => ({
              name: String(data.get("name")),
              project_id: String(data.get("project_id")) || null,
              routes: buildPoolRoutes(routes),
            }))
          }
        >
          <div className="form-grid">
            <label>
              资源池名称
              <input
                name="name"
                required
                maxLength={80}
                placeholder="default"
              />
            </label>
            <label>
              适用项目
              <select name="project_id">
                <option value="">全局</option>
                {projects.map((row) => (
                  <option key={row.id} value={row.id}>
                    {row.name}
                  </option>
                ))}
              </select>
            </label>
          </div>
          {projectCursor && (
            <div className="project-more">
              <small>已加载 {projects.length} 个项目，仍有更多</small>
              <button
                type="button"
                disabled={busy}
                onClick={() => void loadMoreProjects()}
              >
                加载更多项目
              </button>
            </div>
          )}
          <div className="route-list">
            {routes.map((row, index) => (
              <div className="route-row" key={index}>
                <label>
                  优先级
                  <input
                    type="number"
                    min={1}
                    max={1000}
                    value={row.priority}
                    onChange={(e) =>
                      updateRoute(index, "priority", e.target.value)
                    }
                    required
                  />
                </label>
                <label>
                  模型
                  <select
                    value={row.model}
                    onChange={(e) =>
                      updateRoute(index, "model", e.target.value)
                    }
                    required
                  >
                    <option value="">选择模型</option>
                    {models.map((model) => (
                      <option key={model.id} value={model.id}>
                        {modelLabel(providers, model)}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  账号
                  <select
                    value={row.account}
                    onChange={(e) =>
                      updateRoute(index, "account", e.target.value)
                    }
                    required
                  >
                    <option value="">选择账号</option>
                    {accounts.map((account) => (
                      <option key={account.id} value={account.id}>
                        {accountLabel(providers, account)}
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  type="button"
                  className="icon-button"
                  aria-label="删除路由"
                  disabled={routes.length === 1}
                  onClick={() =>
                    setRoutes((current) =>
                      current.filter((_, i) => i !== index),
                    )
                  }
                >
                  <Trash2 size={16} />
                </button>
              </div>
            ))}
          </div>
          <div className="form-actions">
            <button
              type="button"
              onClick={() =>
                setRoutes((current) => [
                  ...current,
                  {
                    priority: String(current.length + 1),
                    model: "",
                    account: "",
                  },
                ])
              }
            >
              <Plus size={15} />
              添加路由
            </button>
            <button
              className="primary"
              disabled={busy || models.length === 0 || accounts.length === 0}
            >
              创建资源池
            </button>
          </div>
        </form>
        <div className="resource-list">
          {pools.map((pool) => (
            <div key={pool.id}>
              <strong>
                {pool.name}
                <span className="pill">
                  {pool.project_id ? "项目" : "全局"}
                </span>
              </strong>
              <small>
                修订 {pool.revision} ·{" "}
                {pool.routes
                  .map(
                    (route) =>
                      `${route.priority}. ${modelName(route.model_ref)} → ${route.account_refs.map(accountName).join(" / ")}`,
                  )
                  .join("；")}
              </small>
            </div>
          ))}
          {pools.length === 0 && <p className="muted">尚未创建资源池。</p>}
        </div>
      </section>

      <section className="project-section">
        <div className="section-toolbar">
          <h2>资源健康</h2>
          <span className="muted">隔离/冷却到期后自动重新参与调度</span>
        </div>
        {health.length === 0 ? (
          <p className="loading">当前没有隔离或冷却记录。</p>
        ) : (
          <div className="stat-rows">
            {health.map((row) => (
              <div className="stat-row compact" key={row.resource_key}>
                <div className="stat-label">
                  <strong>
                    {row.scope_type} · {row.scope_id}
                  </strong>
                  <small>
                    {row.reason ?? "—"} · 更新{" "}
                    {new Date(row.updated_at * 1000).toLocaleString("zh-CN", {
                      timeZone: "Asia/Shanghai",
                    })}
                  </small>
                </div>
                <div className="stat-values">
                  {row.state}
                  {row.cooldown_until > Date.now() / 1000
                    ? ` · 冷却至 ${new Date(row.cooldown_until * 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })}`
                    : ""}
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
    </>
  );
}
