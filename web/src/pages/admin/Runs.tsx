import { useCallback, useEffect, useState } from "react";
import { Languages, Play, RefreshCw, XCircle } from "lucide-react";
import { api, apiList, errorText } from "../../api/client";
import type { Project, ResourcePool, RunStep, RunView } from "../../api/client";
import { RunStatistics } from "./RunStatistics";
import { Message } from "../../components/Message";

const ACTIVE = new Set([
  "PENDING",
  "RUNNING",
  "WAITING_RESOURCE",
  "WAITING_NETWORK",
  "CONFIG_BLOCKED",
]);

const stateLabels: Record<string, string> = {
  PENDING: "等待执行",
  RUNNING: "正在执行",
  WAITING_RESOURCE: "等待可用资源",
  WAITING_NETWORK: "等待网络恢复",
  CONFIG_BLOCKED: "等待配置修复",
  SUCCEEDED: "已完成",
  FAILED: "已失败",
  CANCELLED: "已取消",
};

const stepLabels: Record<string, string> = {
  EXTRACT: "提取源码文本",
  TRANSLATE: "增量翻译",
  WRITE: "准备译文",
  COMMIT: "生成汉化提交",
  ANDROID_BUILD: "Android APK 构建",
  WINDOWS_LOCAL_BUILD: "本地 Windows 构建",
  WEB_BUILD: "Web 构建与制品回收",
  LINUX_BUILD: "Linux AppImage 构建与制品回收",
  WEB_DEPLOY: "Web 原子部署",
  WINDOWS_BUILD: "Windows 打包与制品回收",
  PUBLISH: "发布到客户项目页",
};

const codes: Record<string, string> = {
  CAPABILITY_MISSING: "提取桥接或本地源码镜像尚未配置，请在部署侧提供后重试。",
  CONFIG_BLOCKED: "缺少网络出口或翻译配置，修复后会自动重试。",
  CONFIG_INVALID: "配置无效，修复后会自动重试。",
  CREDENTIAL_REVOKED: "模型凭据已撤销，请更新资源池。",
  QUALITY_BLOCKED: "译文未通过质量验收，请检查资源或术语后重新开始。",
  SOURCE_INVALID: "提取结果或源码快照无效。",
  SOURCE_CATALOG_UNAVAILABLE:
    "锁定的上游版本缺少目标平台所需的语言目录，请等待包含语言目录的新版本。",
  SOURCE_CONFLICT: "源码快照与运行记录冲突。",
  INTERNAL_ERROR: "运行发生内部错误，请按跟踪编号排查。",
  NO_AVAILABLE_RESOURCE: "资源池暂无可用的模型与凭据。",
  WINDOWS_BUILD_REPOSITORY_ACCESS:
    "专用构建仓已创建，请将该仓加入 GitHub App 安装授权范围。授权后系统会重试。",
  WINDOWS_RULESETS_UNAVAILABLE:
    "GitHub 构建仓未提供 Rulesets 访问权限。请检查仓库套餐和 GitHub App 的管理权限。",
  KAGGLE_BUILD_PENDING: "正在等待 Kaggle 构建。",
  KAGGLE_UNAVAILABLE: "Kaggle 请求失败，系统将查询原任务。",
  WEB_BUILD_PENDING: "Web 构建尚未完成，系统会自动重试回收。",
  LINUX_BUILD_PENDING: "Linux 构建尚未完成，系统会自动重试回收。",
  WEB_APPROVAL_PENDING: "请在发行管理批准 Web 制品后部署。",
  WINDOWS_BUILD_PENDING: "Windows 构建尚未完成，系统会自动重试回收。",
  BUILD_INVALID: "Windows 构建失败或制品未通过核验。",
};

function stepSummary(step: RunStep) {
  const result = step.result;
  if (!result) return "";
  if (step.name === "EXTRACT" && typeof result.units === "number")
    return `${result.units} 条文本`;
  if (step.name === "TRANSLATE") {
    const translated = Number(result.translated ?? 0);
    const reused = Number(result.reused ?? 0);
    return `新译 ${translated} 条 · 复用 ${reused} 条`;
  }
  if (step.name === "WRITE" && result.files && typeof result.files === "object")
    return Object.keys(result.files).join(" / ");
  if (step.name === "WRITE" && typeof result.entries === "number")
    return `已冻结 ${result.entries} 条译文`;
  if (step.name === "COMMIT" && typeof result.candidate_sha === "string")
    return result.candidate_sha.slice(0, 12);
  if (step.name === "PUBLISH" && typeof result.version === "string")
    return result.state === "AWAITING_APPROVAL"
      ? `${result.version} · 等待管理员发布`
      : `${result.version} · 已发布`;
  return "";
}

export function LocalizationRuns({ project }: { project: Project }) {
  const [pools, setPools] = useState<ResourcePool[]>([]);
  const [runs, setRuns] = useState<RunView[]>([]);
  const [pool, setPool] = useState("");
  const [selectedRun, setSelectedRun] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);

  const load = useCallback(
    async (signal?: AbortSignal) => {
      const [poolRows, runRows] = await Promise.all([
        apiList<ResourcePool>("/resource-pools", { signal }),
        api<RunView[]>(`/projects/${project.id}/runs`, { signal }),
      ]);
      const usable = poolRows.filter(
        (row) => row.project_id === null || row.project_id === project.id,
      );
      setPools(usable);
      setPool((current) =>
        usable.some((row) => row.id === current)
          ? current
          : (usable[0]?.id ?? ""),
      );
      setRuns(runRows);
    },
    [project.id],
  );

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    load(controller.signal)
      .catch((e) => {
        if (!controller.signal.aborted) setError(errorText(e));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => {
      controller.abort();
    };
  }, [load]);

  useEffect(() => {
    const active = runs.filter((run) => ACTIVE.has(run.state));
    if (active.length === 0) return;
    const fast = active.some(
      (run) => run.state === "PENDING" || run.state === "RUNNING",
    );
    const controller = new AbortController();
    const delay = fast ? 4000 : 30000;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        await load(controller.signal);
      } catch (failure) {
        if (controller.signal.aborted) return;
        setError(errorText(failure));
        timer = setTimeout(refresh, delay);
      }
    }
    timer = setTimeout(refresh, delay);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [runs, load]);

  async function start() {
    setBusy(true);
    setError("");
    try {
      await api(`/projects/${project.id}/runs`, {
        method: "POST",
        body: { pool_id: pool },
      });
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  async function cancel(run: RunView) {
    setBusy(true);
    setError("");
    try {
      await api(`/runs/${run.id}/cancel`, { method: "POST" });
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  const latest = runs.find((run) => run.id === selectedRun) ?? runs[0];
  const latestByPlatform = new Map<string, RunView>();
  for (const run of runs) {
    const platform = run.scheduled_platform ?? "未分平台";
    if (!latestByPlatform.has(platform)) latestByPlatform.set(platform, run);
  }
  return (
    <section className="config-body standalone">
      <div className="section-toolbar compact">
        <h2>
          <Languages size={18} />
          本地化运行
        </h2>
        <button
          className="quiet"
          disabled={busy}
          onClick={() => {
            setError("");
            void load().catch((e) => setError(errorText(e)));
          }}
        >
          <RefreshCw size={15} />
          刷新
        </button>
      </div>
      {error && <Message>{error}</Message>}
      <div className="notice">
        <Languages size={19} />
        <p>
          运行会锁定当前源码提交，提取文本、复用已验收译文并写回本地目录。执行由独立的
          <code>l10nflow runner</code> 进程完成，页面自动跟踪进度。
        </p>
      </div>
      <div className="run-controls">
        <label>
          翻译资源池
          <select
            value={pool}
            disabled={busy}
            onChange={(e) => setPool(e.target.value)}
          >
            {pools.length === 0 ? (
              <option value="">请先在资源池页面创建</option>
            ) : (
              pools.map((row) => (
                <option key={row.id} value={row.id}>
                  {row.name}
                  {row.project_id ? "（项目）" : "（全局）"}
                </option>
              ))
            )}
          </select>
        </label>
        <button
          className="primary"
          disabled={busy || !pool || runs.some((run) => ACTIVE.has(run.state))}
          onClick={() => void start()}
        >
          <Play size={16} />
          {runs.some((run) => ACTIVE.has(run.state))
            ? "已有运行在进行"
            : "开始提取与翻译"}
        </button>
      </div>
      {latestByPlatform.size > 0 && (
        <div className="stat-cards" aria-label="各平台最近运行">
          {[...latestByPlatform].map(([platform, run]) => (
            <div key={platform}>
              <small>{platform}</small>
              <button
                type="button"
                aria-pressed={latest?.id === run.id}
                onClick={() => setSelectedRun(run.id)}
              >
                {stateLabels[run.state] ?? run.state}
              </button>
              <small>
                {stepLabels[run.phase] ?? run.phase} ·{" "}
                {
                  (run.steps ?? []).filter((step) => step.state === "SUCCEEDED")
                    .length
                }
                /{run.steps?.length ?? 0} 步
              </small>
            </div>
          ))}
        </div>
      )}
      {loading ? (
        <p className="loading">正在读取运行记录…</p>
      ) : latest ? (
        <div className="run-card">
          {runs.length > 1 && (
            <label>
              选择运行
              <select
                value={latest.id}
                onChange={(event) => setSelectedRun(event.target.value)}
              >
                {runs.map((run) => (
                  <option key={run.id} value={run.id}>
                    {run.scheduled_platform ?? "项目运行"} ·{" "}
                    {stateLabels[run.state] ?? run.state} · {run.id.slice(0, 8)}
                  </option>
                ))}
              </select>
            </label>
          )}
          <div className="run-head">
            <div>
              <strong>
                {latest.scheduled_platform
                  ? `${latest.scheduled_platform} · `
                  : ""}
                {stateLabels[latest.state] ?? latest.state}
              </strong>
              <small>
                {new Date(latest.created_at * 1000).toLocaleString("zh-CN", {
                  timeZone: "Asia/Shanghai",
                })}
                {latest.attempts > 1 ? ` · 第 ${latest.attempts} 次尝试` : ""}
              </small>
            </div>
            {ACTIVE.has(latest.state) && (
              <button
                className="quiet"
                disabled={busy}
                onClick={() => void cancel(latest)}
              >
                <XCircle size={15} />
                取消
              </button>
            )}
          </div>
          <ol className="run-steps">
            {(latest.steps ?? []).map((step) => (
              <li
                key={step.name}
                className={`run-step ${step.state.toLowerCase()}`}
              >
                <span className="run-dot" />
                <div>
                  <strong>{stepLabels[step.name] ?? step.name}</strong>
                  <small>
                    {stateLabels[step.state] ?? step.state}
                    {stepSummary(step) ? ` · ${stepSummary(step)}` : ""}
                  </small>
                  {step.state === "SUCCEEDED" &&
                    typeof step.result?.artifact_id === "string" &&
                    (step.name === "ANDROID_BUILD" ||
                      step.name === "WINDOWS_LOCAL_BUILD") && (
                      <a
                        href={`/api/admin/v1/runs/${encodeURIComponent(latest.id)}/preview/${step.name === "ANDROID_BUILD" ? "android" : "windows"}`}
                      >
                        下载预览安装包
                      </a>
                    )}
                </div>
              </li>
            ))}
          </ol>
          <RunStatistics
            key={latest.id}
            projectId={project.id}
            runId={latest.id}
            refresh={runs}
          />
          {latest.error_code && (
            <Message>
              {codes[latest.error_code] ?? `运行未完成：${latest.error_code}`}
            </Message>
          )}
        </div>
      ) : (
        <p className="muted">尚未开始本地化运行。</p>
      )}
    </section>
  );
}
