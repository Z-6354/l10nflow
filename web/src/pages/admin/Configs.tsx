import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Check, Globe2, Languages } from "lucide-react";
import { api, apiList, ApiError, errorText } from "../../api/client";
import type {
  Config,
  EffectiveItem,
  Kind,
  Project,
  ResourcePool,
} from "../../api/client";
import { Message } from "../../components/Message";
const kindNames: Record<Kind, string> = {
  translation: "翻译规则",
  network: "网络出口",
  schedule: "运行调度",
  template: "说明模板",
};

const defaultTranslation = {
  max_items: 40,
  max_input_tokens: 8192,
  max_output_tokens: 8192,
  concurrency: 8,
  quality_attempts: 3,
  locale: "zh-CN",
};
export function ConfigEditor({ project }: { project: Project | null }) {
  const [kind, setKind] = useState<Kind>("translation");
  const [config, setConfig] = useState<Config | null>(null);
  const [effective, setEffective] = useState<Record<string, EffectiveItem>>({});
  const [values, setValues] = useState<Record<string, unknown>>({});
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [conflict, setConflict] = useState(false);
  const [history, setHistory] = useState<Config[]>([]);
  const [pools, setPools] = useState<ResourcePool[]>([]);
  useEffect(() => {
    if (kind !== "schedule") return;
    const controller = new AbortController();
    apiList<ResourcePool>("/resource-pools", { signal: controller.signal })
      .then((rows) =>
        setPools(
          rows.filter(
            (row) => row.project_id === null || row.project_id === project?.id,
          ),
        ),
      )
      .catch((error) => {
        if (!controller.signal.aborted) setError(errorText(error));
      });
    return () => controller.abort();
  }, [kind, project?.id]);
  const historyRequest = useRef<AbortController | null>(null);
  async function loadHistory() {
    historyRequest.current?.abort();
    const controller = new AbortController();
    historyRequest.current = controller;
    try {
      const rows = await api<Config[]>(
        `/configs/${kind}/history${project ? `?project_id=${encodeURIComponent(project.id)}` : ""}`,
        { signal: controller.signal },
      );
      if (!controller.signal.aborted) setHistory(rows);
    } catch (error) {
      if (!controller.signal.aborted) setError(errorText(error));
    }
  }
  const query = `kind=${kind}${project ? `&project_id=${project.id}` : ""}`;
  useEffect(() => {
    let active = true;
    setLoading(true);
    setError("");
    setSuccess("");
    setConflict(false);
    setConfig(null);
    Promise.all([
      api<Config>(`/configs/export?${query}`),
      api<Record<string, EffectiveItem>>(
        project
          ? `/projects/${project.id}/configs/effective`
          : "/configs/effective",
      ),
      api<{ default_locale: string; t3_locale: string }>(
        "/projects/onboard/options",
      ).catch(() => null),
    ])
      .then(([head, eff, opts]) => {
        if (!active) return;
        const fallbackLocale =
          (project?.adapter_id === "t3code"
            ? opts?.t3_locale
            : opts?.default_locale) ??
          opts?.default_locale ??
          "";
        setConfig(head);
        setEffective(eff);
        setValues(
          head.content ??
            eff[kind]?.content ??
            (kind === "translation"
              ? {
                  ...defaultTranslation,
                  ...(fallbackLocale ? { locale: fallbackLocale } : {}),
                }
              : kind === "schedule"
                ? {
                    enabled: false,
                    discover_interval_seconds: 900,
                    lease_seconds: 120,
                    heartbeat_seconds: 30,
                  }
                : kind === "template"
                  ? { id: "localization-readme", version: "1.0.0" }
                  : {
                      github: { mode: "proxy_required", profile_refs: [] },
                      models: { mode: "proxy_required", profile_refs: [] },
                      build_deps: { mode: "proxy_required", profile_refs: [] },
                    }),
        );
      })
      .catch((e) => {
        if (active) setError(errorText(e));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      historyRequest.current?.abort();
    };
  }, [kind, project?.id, query]);
  async function save(e: FormEvent) {
    e.preventDefault();
    if (!config) return;
    historyRequest.current?.abort();
    setBusy(true);
    setError("");
    setSuccess("");
    try {
      const path = project
        ? `/projects/${project.id}/configs/${kind}/revisions`
        : `/configs/${kind}/revisions`;
      const next = await api<Config>(path, {
        method: "POST",
        revision: config.revision,
        body: { schema_version: 1, content: values },
        idempotencyKey: crypto.randomUUID(),
      });
      setConfig(next);
      setValues(next.content ?? {});
      setSuccess(`已保存修订 ${next.revision}`);
      setHistory([]);
    } catch (e) {
      setError(errorText(e));
      if (e instanceof ApiError && e.status === 412) setConflict(true);
    } finally {
      setBusy(false);
    }
  }
  async function reload() {
    setLoading(true);
    setError("");
    try {
      const head = await api<Config>(`/configs/export?${query}`);
      setConfig(head);
      setValues(head.content ?? effective[kind]?.content ?? values);
      setConflict(false);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }
  async function exportConfig() {
    if (!config?.content) return;
    const body = config;
    const url = URL.createObjectURL(
      new Blob([JSON.stringify(body, null, 2)], { type: "application/json" }),
    );
    const a = document.createElement("a");
    a.href = url;
    a.download = `${project?.slug ?? "global"}-${kind}-v${config.revision}.json`;
    a.click();
    URL.revokeObjectURL(url);
  }
  async function importConfig(file: File | undefined) {
    if (!file || !config) return;
    setError("");
    setSuccess("");
    try {
      if (file.size > 262144) throw new Error("配置文件不能超过 256 KB");
      const body = JSON.parse(await file.text());
      if (
        body.kind !== kind ||
        (body.project_id ?? null) !== (project?.id ?? null)
      )
        throw new Error("请选择与当前项目和配置类型一致的导出文件");
      historyRequest.current?.abort();
      setBusy(true);
      const next = await api<Config>("/configs/import", {
        method: "POST",
        revision: config.revision,
        body,
        idempotencyKey: crypto.randomUUID(),
      });
      setConfig(next);
      setValues(next.content ?? {});
      setSuccess(`已导入为修订 ${next.revision}`);
      setHistory([]);
    } catch (e) {
      setError(errorText(e));
      if (e instanceof ApiError && e.status === 412) setConflict(true);
    } finally {
      setBusy(false);
    }
  }
  function numberField(
    key: string,
    label: string,
    min: number,
    max: number,
    note?: string,
  ) {
    return (
      <label key={key}>
        {label}
        <input
          type="number"
          required
          min={min}
          max={max}
          value={String(values[key] ?? "")}
          onChange={(e) =>
            setValues((v) => ({
              ...v,
              [key]: e.target.value === "" ? "" : Number(e.target.value),
            }))
          }
        />
        {note && <small>{note}</small>}
      </label>
    );
  }
  return (
    <section className="config-section">
      {!project && (
        <div className="page-heading">
          <div>
            <h1>全局配置</h1>
            <p>作为所有项目的默认规则，项目可以单独设置覆盖。</p>
          </div>
        </div>
      )}
      <div className="config-header">
        <div className="tabs" role="tablist" aria-label="配置类型">
          {Object.entries(kindNames).map(([id, name]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={kind === id}
              className={kind === id ? "selected" : ""}
              disabled={busy}
              onClick={() => {
                historyRequest.current?.abort();
                setKind(id as Kind);
                setHistory([]);
              }}
            >
              {name}
            </button>
          ))}
        </div>
        <span className="revision">修订 {config?.revision ?? "—"}</span>
      </div>
      {loading ? (
        <p className="loading">正在读取配置…</p>
      ) : !config ? (
        <Message>{error || "配置加载失败，请刷新页面。"}</Message>
      ) : (
        <form onSubmit={save} className="config-body">
          <div className="config-description">
            <h2>{kindNames[kind]}</h2>
            <p>
              {project
                ? config.revision
                  ? "当前使用项目配置。保存后生成新修订。"
                  : "尚无项目配置。当前显示全局默认或建议值，保存后将建立项目配置。"
                : "每次保存都会保留历史，已运行任务的配置保持不变。"}
            </p>
          </div>
          {error && <Message>{error}</Message>}
          {success && (
            <Message good>
              <Check size={16} />
              {success}
            </Message>
          )}
          {conflict && (
            <button type="button" onClick={() => void reload()}>
              放弃当前编辑并加载最新修订
            </button>
          )}
          {kind === "translation" && (
            <>
              <div className="form-grid">
                {numberField("max_items", "每批最多文本条数", 1, 200)}
                {numberField("concurrency", "并行翻译任务", 1, 16)}
                {numberField(
                  "max_input_tokens",
                  "每批输入 Token 上限",
                  128,
                  2000000,
                )}
                {numberField(
                  "max_output_tokens",
                  "每批输出 Token 上限",
                  128,
                  2000000,
                )}
                {numberField(
                  "quality_attempts",
                  "单条质量重试次数",
                  1,
                  3,
                  "持续失败会阻断候选，保留已验收译文。",
                )}
                <label>
                  目标语言
                  <input value={String(values.locale || defaultTranslation.locale)} readOnly />
                </label>
              </div>
              <div className="notice">
                <Languages size={19} />
                <p>
                  批次与重试用于控制调用和质量。费用仅统计，不设预算封顶。资源池接入后再开始真实翻译。
                </p>
              </div>
            </>
          )}
          {kind === "schedule" && (
            <>
              <label className="check-line">
                <input
                  type="checkbox"
                  checked={!!values.enabled}
                  onChange={(e) =>
                    setValues((v) => ({ ...v, enabled: e.target.checked }))
                  }
                />
                启用自动发现策略
              </label>
              <div className="form-grid">
                <label>
                  自动翻译资源池
                  <select
                    value={String(values.localization_pool_id ?? "")}
                    onChange={(e) =>
                      setValues((v) => ({
                        ...v,
                        localization_pool_id: e.target.value || null,
                      }))
                    }
                  >
                    <option value="">仅发现，不自动翻译</option>
                    {pools.map((pool) => (
                      <option key={pool.id} value={pool.id}>
                        {pool.name}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  构建位置
                  <select
                    value={String(values.build_execution ?? "cloud")}
                    onChange={(e) =>
                      setValues((v) => ({
                        ...v,
                        build_execution: e.target.value,
                      }))
                    }
                  >
                    <option value="cloud">云端（默认）</option>
                    <option value="local">本地 runner</option>
                  </select>
                  <small>
                    云端 Windows、Web 和 Linux 使用 GitHub Actions，Android 使用
                    Kaggle。
                  </small>
                </label>
                <label>
                  发布方式
                  <select
                    value={String(values.release_publish_mode ?? "automatic")}
                    onChange={(e) =>
                      setValues((v) => ({
                        ...v,
                        release_publish_mode: e.target.value,
                      }))
                    }
                  >
                    <option value="automatic">自动发布（默认）</option>
                    <option value="manual">手动审核后发布</option>
                  </select>
                  <small>
                    手动审核控制客户页发布时间及 Web 部署。公开构建仓的 Actions
                    制品在构建完成后可由已登录 GitHub 的用户下载。
                  </small>
                </label>
                {numberField(
                  "discover_interval_seconds",
                  "上游检查间隔（秒）",
                  60,
                  86400,
                )}
                {numberField("lease_seconds", "任务租约（秒）", 30, 3600)}
                {numberField(
                  "heartbeat_seconds",
                  "心跳间隔（秒）",
                  5,
                  1200,
                  "心跳间隔不能超过租约的三分之一。",
                )}
              </div>
              <p className="muted">
                调度器按此间隔检查 GitHub
                最新稳定发行。发布方式不会切换客户端自动更新渠道。
              </p>
            </>
          )}
          {kind === "template" && (
            <>
              <label>
                说明模板
                <input value="localization-readme @ 1.0.0" readOnly />
              </label>
              <p className="muted">
                固定输出「汉化.md」。模板渲染、预览及真实修改清单在发行闭环阶段接入。
              </p>
            </>
          )}
          {kind === "network" && (
            <>
              <div className="notice">
                <Globe2 size={19} />
                <p>
                  先保存用途与出口引用。代理连接和实测在 GitHub
                  接入阶段完成；要求代理时不会自动切换直连。
                </p>
              </div>
              {[
                ["github", "GitHub"],
                ["models", "模型 API"],
                ["build_deps", "构建依赖"],
              ].map(([key, label]) => {
                const route = values[key] as
                  | { mode: string; profile_refs: string[] }
                  | undefined;
                return (
                  <div className="network-route" key={key}>
                    <h3>{label}</h3>
                    <div className="form-grid">
                      <label>
                        连接方式
                        <select
                          value={route?.mode ?? "proxy_required"}
                          onChange={(e) =>
                            setValues((v) => ({
                              ...v,
                              [key]: { ...route, mode: e.target.value },
                            }))
                          }
                        >
                          <option value="proxy_required">
                            必须使用已配置代理
                          </option>
                          <option value="direct">明确允许直连</option>
                        </select>
                      </label>
                      <label>
                        代理配置引用
                        <input
                          value={route?.profile_refs.join(", ") ?? ""}
                          onChange={(e) =>
                            setValues((v) => ({
                              ...v,
                              [key]: {
                                ...route,
                                profile_refs: e.target.value
                                  .split(",")
                                  .map((s) => s.trim())
                                  .filter(Boolean),
                              },
                            }))
                          }
                          placeholder="多个引用以英文逗号分隔"
                        />
                      </label>
                    </div>
                  </div>
                );
              })}
            </>
          )}
          <div className="config-footer">
            <div className="config-tools">
              <button
                type="button"
                className="quiet"
                disabled={busy || !config.content}
                onClick={() => void exportConfig()}
              >
                导出配置
              </button>
              <label
                className={`file-button ${busy || conflict ? "disabled" : ""}`}
              >
                导入配置
                <input
                  type="file"
                  accept=".json,application/json"
                  disabled={busy || conflict}
                  onChange={(e) => {
                    void importConfig(e.target.files?.[0]);
                    e.target.value = "";
                  }}
                />
              </label>
              <button
                type="button"
                className="quiet"
                disabled={busy}
                onClick={() => void loadHistory()}
              >
                查看历史
              </button>
            </div>
            <button className="primary" disabled={busy || conflict}>
              {busy ? "正在保存…" : "保存新修订"}
            </button>
          </div>
          {history.length > 0 && (
            <div className="history">
              <h3>最近配置历史</h3>
              {history.map((h) => (
                <details key={h.id}>
                  <summary>
                    修订 {h.revision}
                    <span>
                      {h.created_at
                        ? new Date(h.created_at * 1000).toLocaleString(
                            "zh-CN",
                            { timeZone: "Asia/Shanghai" },
                          )
                        : ""}
                    </span>
                  </summary>
                  <pre>{JSON.stringify(h.content, null, 2)}</pre>
                </details>
              ))}
            </div>
          )}
        </form>
      )}
    </section>
  );
}
