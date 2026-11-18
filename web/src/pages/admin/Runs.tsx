import { useCallback, useEffect, useState } from "react";
import { Languages, Play, RefreshCw, XCircle } from "lucide-react";
import { api, errorText } from "../../api/client";
import type { Project, ResourcePool, RunStep, RunView } from "../../api/client";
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
  WRITE: "写回译文",
};

const codes: Record<string, string> = {
  CAPABILITY_MISSING: "提取桥接或本地源码镜像尚未配置，请在部署侧提供后重试。",
  CONFIG_BLOCKED: "缺少网络出口或翻译配置，修复后会自动重试。",
  CONFIG_INVALID: "配置无效，修复后会自动重试。",
  CREDENTIAL_REVOKED: "模型凭据已撤销，请更新资源池。",
  QUALITY_BLOCKED: "译文未通过质量验收，请检查资源或术语后重新开始。",
  SOURCE_INVALID: "提取结果或源码快照无效。",
  SOURCE_CONFLICT: "源码快照与运行记录冲突。",
  INTERNAL_ERROR: "运行发生内部错误，请按跟踪编号排查。",
  NO_AVAILABLE_RESOURCE: "资源池暂无可用的模型与凭据。",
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
  return "";
}

export function LocalizationRuns({ project }: { project: Project }) {
  const [pools, setPools] = useState<ResourcePool[]>([]);
  const [runs, setRuns] = useState<RunView[]>([]);
  const [pool, setPool] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    const [poolRows, runRows] = await Promise.all([
      api<ResourcePool[]>("/resource-pools"),
      api<RunView[]>(`/projects/${project.id}/runs`),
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
  }, [project.id]);

  useEffect(() => {
    let active = true;
    setLoading(true);
    load()
      .catch((e) => {
        if (active) setError(errorText(e));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [load]);

  useEffect(() => {
    const active = runs.filter((run) => ACTIVE.has(run.state));
    if (active.length === 0) return;
    const fast = active.some(
      (run) => run.state === "PENDING" || run.state === "RUNNING",
    );
    const timer = setTimeout(
      () => {
        void load().catch((e) => setError(errorText(e)));
      },
      fast ? 4000 : 30000,
    );
    return () => clearTimeout(timer);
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

  const latest = runs[0];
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
      {loading ? (
        <p className="loading">正在读取运行记录…</p>
      ) : latest ? (
        <div className="run-card">
          <div className="run-head">
            <div>
              <strong>{stateLabels[latest.state] ?? latest.state}</strong>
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
                </div>
              </li>
            ))}
          </ol>
          {latest.error_code && (
            <Message>
              {codes[latest.error_code] ?? `运行未完成：${latest.error_code}`}
            </Message>
          )}
          {runs.length > 1 && (
            <details className="history">
              <summary>历史运行（{runs.length - 1}）</summary>
              {runs.slice(1).map((run) => (
                <p key={run.id} className="run-history-row">
                  <span>{stateLabels[run.state] ?? run.state}</span>
                  <span>
                    {new Date(run.created_at * 1000).toLocaleString("zh-CN", {
                      timeZone: "Asia/Shanghai",
                    })}
                  </span>
                  <span>{run.error_code ?? "—"}</span>
                </p>
              ))}
            </details>
          )}
        </div>
      ) : (
        <p className="muted">尚未开始本地化运行。</p>
      )}
    </section>
  );
}
