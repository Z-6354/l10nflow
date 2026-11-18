import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Github, ShieldCheck } from "lucide-react";
import { api, errorText } from "../../api/client";
import type {
  GithubAuthorize,
  GithubConnection,
  GithubStatus,
  Preflight,
} from "../../api/client";
import { Message } from "../../components/Message";

const missingNames: Record<string, string> = {
  github_app_id: "GitHub App ID",
  github_client_id: "OAuth Client ID",
  github_client_secret: "OAuth Client Secret",
  github_private_key_file: "App 私钥文件",
  github_callback_url: "HTTPS 回调地址",
  valid_callback_url: "有效的 HTTPS 回调地址",
  readable_app_private_key: "可读取的 App 私钥文件",
};
const permissions: Record<string, string> = {
  administration: "仓库管理",
  contents: "源码与发行",
  actions: "Actions",
  workflows: "工作流文件",
  installation_owner: "安装所属 owner",
  user_installation_access: "用户访问此安装",
  organization_membership: "组织成员身份",
  repository_creation_owner: "建仓 owner 身份",
  installation_suspended: "App 安装被停用",
};
export function GitHub() {
  const [status, setStatus] = useState<GithubStatus | null>(null);
  const [connections, setConnections] = useState<GithubConnection[]>([]);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [reports, setReports] = useState<Record<string, Preflight>>({});
  async function load() {
    try {
      const [setup, rows] = await Promise.all([
        api<GithubStatus>("/github/status"),
        api<GithubConnection[]>("/github/connections"),
      ]);
      setStatus(setup);
      setConnections(rows);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }
  useEffect(() => {
    void load();
    if (
      new URLSearchParams(window.location.search).get("github") === "connected"
    ) {
      setSuccess("GitHub 授权已保存。继续预检指定 owner 的能力。");
      window.history.replaceState(null, "", "/admin");
    }
  }, []);
  async function authorize(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    setBusy(true);
    const data = new FormData(event.currentTarget);
    try {
      const value = await api<GithubAuthorize>("/github/authorize", {
        method: "POST",
        body: { installation_id: Number(data.get("installation_id")) },
      });
      const url = new URL(value.url);
      if (
        url.origin !== "https://github.com" ||
        url.pathname !== "/login/oauth/authorize"
      )
        throw new Error("授权地址不在批准范围。");
      window.location.assign(value.url);
    } catch (e) {
      setError(errorText(e));
      setBusy(false);
    }
  }
  async function preflight(row: GithubConnection) {
    setBusy(true);
    setError("");
    setSuccess("");
    try {
      const report = await api<Preflight>(
        `/github/connections/${row.id}/preflight`,
        { method: "POST", body: { owner: row.owner } },
      );
      setReports((v) => ({ ...v, [row.id]: report }));
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  async function revoke(row: GithubConnection) {
    setBusy(true);
    setError("");
    setSuccess("");
    try {
      await api(`/github/connections/${row.id}`, { method: "DELETE" });
      setSuccess(
        "本地授权已撤销，相关未完成任务已停止派发；远端仓库保持原状。",
      );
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
          <h1>GitHub 连接</h1>
          <p>使用自己的 GitHub App，核验实际 owner、安装范围与仓库权限。</p>
        </div>
        <Github size={27} />
      </div>
      {error && <Message>{error}</Message>}
      {success && <Message good>{success}</Message>}
      {loading ? (
        <p className="loading">正在读取 GitHub 配置…</p>
      ) : (
        <>
          <div className="notice">
            <ShieldCheck size={19} />
            <p>
              登录 GitHub 不代表已具备建仓权限。系统会分别核验用户身份、App
              安装、仓库私有性和实际推送能力。
            </p>
          </div>
          <section className="config-body standalone">
            <h2>连接前准备</h2>
            {status?.configured && status.secrets_ready ? (
              <Message good>App 配置和独立主密钥已就绪，可以发起授权。</Message>
            ) : (
              <div className="setup-checklist">
                <p>请先在服务端完成以下配置，再刷新此页：</p>
                <ul>
                  {status?.missing.map((key) => (
                    <li key={key}>{missingNames[key] ?? key}</li>
                  ))}
                  {!status?.secrets_ready && (
                    <li>独立主密钥文件（运行 l10nflow init-secrets）</li>
                  )}
                </ul>
                <p className="muted">
                  App 需对 Administration、Contents、Actions、Workflows
                  授予写权限，并安装到实际建仓 owner。私钥和 Client Secret
                  通过服务端配置提供。
                </p>
              </div>
            )}
            {status?.callback_url && (
              <p className="endpoint-text">回调地址：{status.callback_url}</p>
            )}
            <form onSubmit={authorize} className="spaced-form">
              <label>
                App Installation ID
                <input
                  name="installation_id"
                  type="number"
                  required
                  min={1}
                  max={Number.MAX_SAFE_INTEGER}
                  placeholder="从 GitHub App 安装设置页获取"
                />
              </label>
              <button
                className="primary"
                disabled={busy || !status?.configured || !status.secrets_ready}
              >
                {busy ? "正在准备授权…" : "前往 GitHub 授权"}
              </button>
            </form>
          </section>
          <section className="project-section m1-section">
            <div className="section-toolbar">
              <h2>已连接身份</h2>
              <button
                className="quiet"
                disabled={busy}
                onClick={() => void load()}
              >
                刷新
              </button>
            </div>
            {connections.length === 0 ? (
              <p className="loading">
                尚无 GitHub 连接。完成 App 配置后发起授权。
              </p>
            ) : (
              connections.map((row) => {
                const report = reports[row.id];
                return (
                  <div className="connection-row" key={row.id}>
                    <div>
                      <h3>
                        {row.login}
                        <span className="pill">
                          {row.enabled ? "已授权" : "已撤销"}
                        </span>
                      </h3>
                      <p>
                        Owner：{row.owner} / Installation：{row.installation_id}
                      </p>
                      <small>
                        {row.expires_at
                          ? `用户令牌有效期至 ${new Date(row.expires_at * 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })}，到期前自动刷新`
                          : "GitHub 未提供用户令牌到期时间"}
                      </small>
                      {report && (
                        <p
                          className={
                            report.ready
                              ? "capability-good"
                              : "capability-missing"
                          }
                        >
                          {report.ready
                            ? "基础权限预检通过；建仓后仍会核验新 repo ID 与推送权限。"
                            : `缺少能力：${report.missing.map((name) => permissions[name] ?? name).join("、")}`}
                        </p>
                      )}
                    </div>
                    <div className="row-actions">
                      <button
                        disabled={busy || !row.enabled}
                        onClick={() => void preflight(row)}
                      >
                        能力预检
                      </button>
                      <button
                        disabled={busy || !row.enabled}
                        onClick={() => void revoke(row)}
                      >
                        撤销本地授权
                      </button>
                    </div>
                  </div>
                );
              })
            )}
          </section>
        </>
      )}
    </>
  );
}
