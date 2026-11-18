import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Globe2, ShieldCheck } from "lucide-react";
import { api, errorText } from "../../api/client";
import type {
  Config,
  NetworkProfile,
  NetworkProfileInput,
  Probe,
} from "../../api/client";
import { Message } from "../../components/Message";

const healthNames: Record<string, string> = {
  UNTESTED: "未测试",
  HEALTHY: "检查通过",
  DEGRADED: "部分检查通过",
  UNAVAILABLE: "连接失败",
  DISABLED: "已停用",
};
export function Network() {
  const [profiles, setProfiles] = useState<NetworkProfile[]>([]);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [editing, setEditing] = useState<NetworkProfile | null>(null);
  const [type, setType] = useState<"http_connect" | "socks5">("http_connect");
  const [selected, setSelected] = useState("");
  const [policyRevision, setPolicyRevision] = useState(0);
  async function load() {
    try {
      const [rows, policy] = await Promise.all([
        api<NetworkProfile[]>("/network/profiles"),
        api<Config>("/configs/export?kind=network"),
      ]);
      setProfiles(rows);
      setPolicyRevision(policy.revision);
      const refs = (
        policy.content?.github as { profile_refs?: string[] } | undefined
      )?.profile_refs;
      setSelected(refs?.[0] ?? "");
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }
  useEffect(() => {
    void load();
  }, []);
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    setSuccess("");
    setBusy(true);
    const form = event.currentTarget;
    const values = new FormData(form);
    const username = String(values.get("username") ?? ""),
      password = String(values.get("password") ?? "");
    const body: NetworkProfileInput = {
      name: String(values.get("name")),
      type,
      endpoint: String(values.get("endpoint")),
      remote_dns: true,
      tls_verify: true,
      timeout_seconds: Number(values.get("timeout")),
      ...(username || password ? { auth: { username, password } } : {}),
    };
    try {
      await api(
        editing
          ? `/network/profiles/${editing.id}/revisions`
          : "/network/profiles",
        {
          method: "POST",
          body,
          ...(editing
            ? { revision: editing.revision }
            : { idempotencyKey: crypto.randomUUID() }),
        },
      );
      form.reset();
      setEditing(null);
      setType("http_connect");
      setSuccess("网络出口已保存，尚未通过实际连接测试。");
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  async function action(row: NetworkProfile, operation: string) {
    setBusy(true);
    setError("");
    setSuccess("");
    try {
      if (operation === "probe") {
        const report = await api<Probe>(`/network/profiles/${row.id}/probe`, {
          method: "POST",
        });
        setSuccess(
          `测试结果：${healthNames[report.state] ?? report.state}。GitHub API：${report.checks.github_api ? "通过" : "未通过"}；下载：${report.checks.download ? "通过" : "未通过"}；Range：${report.checks.range ? "通过" : "未确认"}。`,
        );
      } else
        await api(`/network/profiles/${row.id}/${operation}`, {
          method: "POST",
        });
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  async function bindPolicy() {
    setError("");
    setSuccess("");
    setBusy(true);
    try {
      const head = await api<Config>("/configs/export?kind=network");
      if (head.revision !== policyRevision)
        throw new Error("出口策略已更新，请刷新页面后重新选择。");
      const route = { mode: "proxy_required", profile_refs: [selected] };
      const content = {
        github: route,
        models: head.content?.models ?? route,
        build_deps: head.content?.build_deps ?? route,
      };
      await api("/configs/network/revisions", {
        method: "POST",
        revision: policyRevision,
        body: { schema_version: 1, content },
        idempotencyKey: crypto.randomUUID(),
      });
      setSuccess("GitHub 默认出口已保存为必须使用代理。项目显式配置仍优先。");
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>网络出口</h1>
          <p>登记可信的外部代理，为 GitHub API 和 Git 使用相同出口规则。</p>
        </div>
        <Globe2 size={27} />
      </div>
      {error && <Message>{error}</Message>}
      {success && <Message good>{success}</Message>}
      <div className="notice">
        <ShieldCheck size={19} />
        <p>
          仅使用已批准的 HTTP CONNECT 或 SOCKS5
          出口。连接失败不会回落直连。代理服务本身由部署环境维护，平台不接受自定义启动命令。
        </p>
      </div>
      <section className="config-body standalone">
        <h2>{editing ? `修改 ${editing.name}` : "登记网络出口"}</h2>
        <form
          key={editing?.ref ?? "new"}
          onSubmit={save}
          className="spaced-form"
        >
          <fieldset disabled={busy}>
            <div className="form-grid">
              <label>
                出口名称
                <input
                  name="name"
                  required
                  maxLength={80}
                  defaultValue={editing?.name}
                  placeholder="例如 cn2-github"
                />
              </label>
              <label>
                代理协议
                <select
                  value={type}
                  onChange={(e) => setType(e.target.value as typeof type)}
                >
                  <option value="http_connect">HTTP CONNECT</option>
                  <option value="socks5">SOCKS5（远端 DNS）</option>
                </select>
              </label>
            </div>
            <div className="form-grid">
              <label>
                代理地址
                <input
                  name="endpoint"
                  required
                  defaultValue={editing?.endpoint}
                  placeholder={
                    type === "socks5"
                      ? "socks5h://127.0.0.1:7890"
                      : "http://127.0.0.1:7890"
                  }
                />
                <small>不在地址中填写用户名或密码。</small>
              </label>
              <label>
                请求超时（秒）
                <input
                  name="timeout"
                  type="number"
                  min={5}
                  max={120}
                  defaultValue={editing?.timeout_seconds ?? 20}
                  required
                />
              </label>
              <label>
                认证用户名（可选）
                <input name="username" autoComplete="off" />
              </label>
              <label>
                认证密码（可选）
                <input
                  name="password"
                  type="password"
                  autoComplete="new-password"
                />
              </label>
            </div>
            {editing?.authenticated && (
              <p className="muted">
                此出口已配置认证。保存新修订时请重新填写认证；留空将保存不带认证的新修订，旧任务仍使用原修订。
              </p>
            )}
            <div className="form-actions">
              {editing && (
                <button
                  type="button"
                  onClick={() => {
                    setEditing(null);
                    setType("http_connect");
                  }}
                >
                  取消修改
                </button>
              )}
              <button className="primary">
                {busy ? "正在保存…" : editing ? "保存新修订" : "保存出口"}
              </button>
            </div>
          </fieldset>
        </form>
      </section>
      <section className="project-section m1-section">
        <div className="section-toolbar">
          <h2>已登记出口</h2>
          <button className="quiet" disabled={busy} onClick={() => void load()}>
            刷新
          </button>
        </div>
        {loading ? (
          <p className="loading">正在读取出口…</p>
        ) : profiles.length === 0 ? (
          <p className="loading">先登记一个代理出口，再完成 GitHub 连接。</p>
        ) : (
          profiles.map((row) => (
            <div className="connection-row" key={row.id}>
              <div>
                <h3>
                  {row.name}
                  <span className="pill">
                    {healthNames[row.health] ?? row.health}
                  </span>
                </h3>
                <p>
                  {row.endpoint} {row.authenticated ? "（已配置认证）" : ""}
                </p>
                <small>
                  修订 {row.revision} / {row.ref}
                </small>
                {row.last_code && <p>最近诊断：{row.last_code}</p>}
              </div>
              <div className="row-actions">
                <button
                  disabled={busy || !row.enabled}
                  onClick={() => void action(row, "probe")}
                >
                  测试连接
                </button>
                <button
                  disabled={busy}
                  onClick={() =>
                    void action(row, row.enabled ? "disable" : "enable")
                  }
                >
                  {row.enabled ? "停用" : "启用"}
                </button>
                <button
                  disabled={busy}
                  onClick={() => {
                    setEditing(row);
                    setType(row.type as typeof type);
                  }}
                >
                  修改
                </button>
              </div>
            </div>
          ))
        )}
      </section>
      <section className="config-body standalone m1-section">
        <h2>GitHub 默认出口</h2>
        <p className="muted">
          选择一个修订作为默认出口。多个备用出口及项目覆盖可在配置页设置。
        </p>
        <label>
          批准的代理修订
          <select
            value={selected}
            onChange={(e) => setSelected(e.target.value)}
          >
            <option value="">请选择出口</option>
            {profiles
              .filter((p) => p.enabled)
              .map((p) => (
                <option value={p.ref} key={p.ref}>
                  {p.name} / 修订 {p.revision}
                </option>
              ))}
          </select>
        </label>
        <button
          className="primary"
          disabled={busy || !selected}
          onClick={() => void bindPolicy()}
        >
          保存 GitHub 默认出口
        </button>
      </section>
    </>
  );
}
