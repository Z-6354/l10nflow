import { useEffect, useState } from "react";
import { ArrowLeft, GitBranch, RefreshCw } from "lucide-react";
import { api, errorText } from "../../api/client";
import type { GithubConnection, Project } from "../../api/client";
import { Message } from "../../components/Message";
import { ConfigEditor } from "./Configs";
import { RunStatistics } from "./RunStatistics";
import { LocalizationRuns } from "./Runs";
import { ReleaseOps } from "./ReleaseOps";
import { platformNames } from "../../platforms";

const states: Record<string, string> = {
  PENDING: "等待控制器",
  RUNNING: "正在执行",
  CONFIG_BLOCKED: "等待配置恢复",
  WAITING_NETWORK: "等待网络恢复",
  WAITING_RESOURCE: "等待令牌刷新",
  SUCCEEDED: "仓库已就绪",
  FAILED: "冲突已阻断",
  CANCELLED: "已取消",
};
const stages: Record<string, string> = {
  QUEUED: "任务已登记",
  GITHUB_PREFLIGHT: "核验 GitHub 能力",
  REPOSITORY_RECONCILING: "核对远端仓库",
  REPOSITORY_CREATING: "创建私有仓库",
  INSTALLATION_VERIFYING: "核验新仓库安装授权",
  SOURCE_LOCKING: "锁定官方来源",
  HISTORY_IMPORTING: "导入完整 Git 历史",
  REFS_VERIFYING: "读回引用和 HEAD",
  HISTORY_VERIFIED: "历史与引用已核验",
  BUILD_WORKFLOWS_VERIFYING: "核验共享仓库与构建工作流",
  BUILD_BRANCH_BOUND: "已登记共享构建分支",
};
const codes: Record<string, string> = {
  CAPABILITY_MISSING:
    "GitHub 安装覆盖或写权限不足。请检查 App 权限、owner 和新仓库安装范围。",
  CREDENTIAL_REVOKED: "授权已撤销或过期，请重新连接并选择有效身份。",
  NETWORK_UNAVAILABLE: "批准的网络出口连接失败，系统等待恢复，不会回落直连。",
  REPOSITORY_CONFLICT: "同名仓库已存在，系统已停止，未接管现有仓库。",
  SOURCE_CONFLICT: "远端身份或引用与预期不符，系统已停止，未强推覆盖。",
  GIT_OPERATION_FAILED: "Git 传输失败，请核对出口、安装授权与网络状态。",
  RATE_LIMITED: "GitHub 请求限流，等待到下次重试时间。",
  GITHUB_UNAVAILABLE: "GitHub 暂不可用，系统保留进度并等待恢复。",
};

export function ProjectDetail({
  project: initial,
  back,
}: {
  project: Project;
  back: () => void;
}) {
  const [project, setProject] = useState(initial);
  const [connections, setConnections] = useState<GithubConnection[]>([]);
  const [connection, setConnection] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [requestKey, setRequestKey] = useState(() => crypto.randomUUID());
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let delay = 3000;
    async function load() {
      try {
        const value = await api<Project>(`/projects/${initial.id}`);
        if (!active) return;
        setProject(value);
        const state = value.operation?.state;
        if (state && !["SUCCEEDED", "FAILED", "CANCELLED"].includes(state)) {
          timer = setTimeout(() => void load(), delay);
          delay = Math.min(state === "RUNNING" ? 10000 : 30000, delay * 1.5);
        }
      } catch (e) {
        if (active) setError(errorText(e));
      }
    }
    void load();
    api<GithubConnection[]>("/github/connections")
      .then((rows) => {
        if (!active) return;
        const choices = rows.filter(
          (row) =>
            row.enabled &&
            row.owner.toLowerCase() === initial.owner.toLowerCase(),
        );
        setConnections(choices);
        setConnection((current) =>
          choices.some((row) => row.id === current)
            ? current
            : (choices[0]?.id ?? ""),
        );
      })
      .catch((e) => {
        if (active) setError(errorText(e));
      });
    return () => {
      active = false;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [initial.id, initial.owner, refresh]);
  async function start() {
    setBusy(true);
    setError("");
    try {
      await api(`/projects/${project.id}/repository`, {
        method: "POST",
        body: { connection_id: connection },
        idempotencyKey: requestKey,
      });
      setRequestKey(crypto.randomUUID());
      setRefresh((v) => v + 1);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  async function changePageVisibility() {
    const page_visibility =
      project.page_visibility === "public" ? "private" : "public";
    if (
      page_visibility === "public" &&
      !window.confirm("公开客户项目页及已发布的下载？")
    )
      return;
    setBusy(true);
    setError("");
    try {
      setProject(
        await api<Project>(`/projects/${project.id}`, {
          method: "PATCH",
          revision: project.row_version,
          body: { page_visibility },
        }),
      );
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  const operation = project.operation;
  const ready = operation?.state === "SUCCEEDED";
  const canBindShared =
    ready &&
    operation.phase === "HISTORY_VERIFIED" &&
    project.page_visibility === "public";
  const bindingShared =
    canBindShared || operation?.phase === "BUILD_WORKFLOWS_VERIFYING";
  const running = operation?.state === "RUNNING";
  const failed = operation?.state === "FAILED";
  return (
    <>
      <button className="quiet back" onClick={back}>
        <ArrowLeft size={16} />
        全部项目
      </button>
      <div className="page-heading">
        <div>
          <h1>{project.name}</h1>
          <p>
            {project.owner}/{project.repo_name}
          </p>
        </div>
        <span className="pill">
          {operation ? (states[operation.state] ?? operation.state) : "待配置"}
        </span>
      </div>
      {error && <Message>{error}</Message>}
      <div className="detail-strip">
        <div>
          <small>官方仓库</small>
          <a href={project.upstream_url} rel="noreferrer" target="_blank">
            {project.upstream_url.replace("https://github.com/", "")}
          </a>
        </div>
        <div>
          <small>目标平台</small>
          {project.platforms.map((p) => platformNames[p]).join(" / ")}
        </div>
        <div>
          <small>源码 / 制品 / 项目页</small>
          {[
            project.source_visibility,
            project.artifact_visibility,
            project.page_visibility,
          ]
            .map((v) => (v === "private" ? "私有" : "公开"))
            .join(" / ")}
        </div>
      </div>
      <button
        className="quiet"
        disabled={busy}
        onClick={() => void changePageVisibility()}
      >
        {project.page_visibility === "public"
          ? "关闭客户项目页"
          : "公开客户项目页"}
      </button>
      <section className="config-body standalone">
        <div className="section-toolbar compact">
          <h2>
            <GitBranch size={18} />
            汉化源码仓库
          </h2>
          <button
            className="quiet"
            onClick={() => {
              setError("");
              setRefresh((v) => v + 1);
            }}
          >
            <RefreshCw size={15} />
            刷新状态
          </button>
        </div>
        {operation && (
          <>
            <div className="detail-strip">
              <div>
                <small>当前阶段</small>
                {stages[operation.phase] ?? operation.phase}
              </div>
              <div>
                <small>执行尝试</small>
                {operation.attempts}
              </div>
              {operation.next_retry_at ? (
                <div>
                  <small>下次重试</small>
                  {new Date(operation.next_retry_at * 1000).toLocaleString(
                    "zh-CN",
                    { timeZone: "Asia/Shanghai" },
                  )}
                </div>
              ) : null}
            </div>
            {operation.code && (
              <Message>
                {codes[operation.code] ?? `操作尚未完成：${operation.code}`}
              </Message>
            )}
          </>
        )}
        {ready && !canBindShared ? (
          <Message good>
            {operation.phase === "BUILD_BRANCH_BOUND"
              ? `已绑定共享构建仓库，项目分支为 projects/${project.slug}。`
              : "私有仓库、安装授权和远端 Git 引用已核验。后续提取、翻译与构建发行尚未接入。"}
          </Message>
        ) : (
          <>
            <div className="notice">
              <GitBranch size={19} />
              <p>
                {bindingShared
                  ? "站点配置共享构建仓库后，选择与项目 owner 一致的 GitHub 连接即可登记共享构建分支。"
                  : "选择与项目 owner 一致的 GitHub 连接，创建默认私有仓库并导入官方完整历史。独立控制器执行任务，页面自动跟踪进度。"}
              </p>
            </div>
            <label>
              GitHub 连接
              <select
                value={connection}
                disabled={busy || running || failed}
                onChange={(e) => {
                  setConnection(e.target.value);
                  setRequestKey(crypto.randomUUID());
                }}
              >
                <option value="">请先在 GitHub 连接页完成授权</option>
                {connections.map((row) => (
                  <option key={row.id} value={row.id}>
                    {row.login} / {row.owner} / 安装 {row.installation_id}
                  </option>
                ))}
              </select>
            </label>
            <button
              className="primary"
              disabled={busy || running || failed || !connection}
              onClick={() => void start()}
            >
              {busy
                ? "正在登记任务…"
                : running
                  ? "控制器正在执行"
                  : bindingShared
                    ? "绑定共享构建仓库"
                    : operation?.attempts
                      ? "使用当前配置继续"
                      : "创建并核验私有仓库"}
            </button>
            <p className="muted spaced-note">
              任务排队后，请确保服务端已运行 l10nflow
              controller。重试沿用同一操作与已绑定仓库，不另建副本。
            </p>
          </>
        )}
        {operation?.repository && (
          <details className="history">
            <summary>仓库与来源核验记录</summary>
            <p>仓库 ID：{operation.repository.github_repo_id}</p>
            <p>
              <a
                href={operation.repository.url}
                target="_blank"
                rel="noreferrer"
              >
                {operation.repository.url}
              </a>
            </p>
            <p className="endpoint-text">
              来源摘要：{operation.repository.source_digest ?? "尚未完成导入"}
            </p>
            <pre>
              {JSON.stringify(operation.repository.verified_refs, null, 2)}
            </pre>
          </details>
        )}
      </section>
      {ready && <LocalizationRuns project={project} />}
      {ready && <RunStatistics key={project.id} projectId={project.id} />}
      {ready && <ReleaseOps project={project} />}
      <ConfigEditor key={project.id} project={project} />
    </>
  );
}
