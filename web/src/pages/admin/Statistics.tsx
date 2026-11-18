import { useEffect, useState } from "react";
import { BarChart3 } from "lucide-react";
import { api, errorText } from "../../api/client";
import type { DownloadStat, UsageStat } from "../../api/client";
import { Message } from "../../components/Message";
import { formatBytes, shortSha } from "../../format";
import { statusLabel, summarizeUsage } from "../../stats";

export function Statistics() {
  const [usage, setUsage] = useState<UsageStat[]>([]);
  const [downloads, setDownloads] = useState<DownloadStat[]>([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    Promise.all([
      api<UsageStat[]>("/stats/usage"),
      api<DownloadStat[]>("/stats/downloads"),
    ])
      .then(([u, d]) => {
        setUsage(u);
        setDownloads(d);
      })
      .catch((e) => setError(errorText(e)))
      .finally(() => setLoading(false));
  }, []);
  const summary = summarizeUsage(usage);
  const bytes = downloads.reduce((sum, row) => sum + row.bytes, 0);
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>用量与下载统计</h1>
          <p>按模型与制品聚合。费用仅记录用量状态，不设预算封顶。</p>
        </div>
        <BarChart3 size={27} />
      </div>
      {error && <Message>{error}</Message>}
      {loading ? (
        <p className="loading">正在读取统计…</p>
      ) : (
        <>
          <section className="stat-cards">
            <div>
              <small>翻译调用</small>
              <strong>{summary.calls}</strong>
              {summary.hasUnknown && (
                <span className="stat-note">
                  其中 {summary.unknownCalls} 次用量未知
                </span>
              )}
            </div>
            <div>
              <small>输入 Token（已知）</small>
              <strong>{summary.knownInput.toLocaleString("zh-CN")}</strong>
              {summary.hasUnknown && (
                <span className="stat-note">未包含未知用量调用</span>
              )}
            </div>
            <div>
              <small>输出 Token（已知）</small>
              <strong>{summary.knownOutput.toLocaleString("zh-CN")}</strong>
              {summary.hasUnknown && (
                <span className="stat-note">未包含未知用量调用</span>
              )}
            </div>
            <div>
              <small>下载字节</small>
              <strong>{formatBytes(bytes)}</strong>
            </div>
          </section>
          <section className="project-section">
            <div className="section-toolbar">
              <h2>模型用量</h2>
              <span className="muted">未知用量不按 0 计</span>
            </div>
            {usage.length === 0 ? (
              <p className="loading">暂无用量记录。</p>
            ) : (
              <div className="stat-rows">
                {usage.map((row) => {
                  const unknown = row.usage_status === "UNKNOWN";
                  return (
                    <div
                      className={unknown ? "stat-row unknown" : "stat-row"}
                      key={`${row.model_id}-${row.usage_status}`}
                    >
                      <div className="stat-label">
                        <strong>{row.model_id ?? "未知模型"}</strong>
                        <small>{statusLabel(row.usage_status)}</small>
                      </div>
                      {unknown ? (
                        <div className="stat-values">
                          {row.calls} 次 · Token 用量未知
                        </div>
                      ) : (
                        <>
                          <div className="stat-bar">
                            <span
                              style={{
                                width: `${Math.max(4, ((row.input_tokens + row.output_tokens) / summary.maxTokens) * 100)}%`,
                              }}
                            />
                          </div>
                          <div className="stat-values">
                            {row.calls} 次 ·{" "}
                            {row.input_tokens.toLocaleString("zh-CN")} 输入 /{" "}
                            {row.output_tokens.toLocaleString("zh-CN")} 输出
                          </div>
                        </>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </section>
          <section className="project-section">
            <div className="section-toolbar">
              <h2>下载</h2>
              <span className="muted">按制品与结果聚合</span>
            </div>
            {downloads.length === 0 ? (
              <p className="loading">暂无下载记录。</p>
            ) : (
              <div className="stat-rows">
                {downloads.map((row) => (
                  <div
                    className="stat-row compact"
                    key={`${row.artifact_id}-${row.outcome}`}
                  >
                    <div className="stat-label">
                      <strong>{shortSha(row.artifact_id)}</strong>
                      <small>
                        {row.outcome === "full"
                          ? "完整下载"
                          : row.outcome === "range"
                            ? "分段请求"
                            : row.outcome}
                      </small>
                    </div>
                    <div className="stat-values">
                      {row.requests} 次 · {formatBytes(row.bytes)}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>
        </>
      )}
    </>
  );
}
