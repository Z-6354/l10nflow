import { useEffect, useState } from "react";
import { BarChart3 } from "lucide-react";
import { api, errorText } from "../../api/client";
import type { DownloadStat } from "../../api/client";
import { Message } from "../../components/Message";
import { formatBytes, shortSha } from "../../format";
import { RunStatistics } from "./RunStatistics";

export function Statistics() {
  const [downloads, setDownloads] = useState<DownloadStat[]>([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    api<DownloadStat[]>("/stats/downloads")
      .then(setDownloads)
      .catch((e) => setError(errorText(e)))
      .finally(() => setLoading(false));
  }, []);
  const bytes = downloads.reduce((sum, row) => sum + row.bytes, 0);
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>用量与下载统计</h1>
          <p>查看各项目和平台的模型调用、译文复用、构建耗时与下载。</p>
        </div>
        <BarChart3 size={27} />
      </div>
      {error && <Message>{error}</Message>}
      {loading ? (
        <p className="loading">正在读取统计…</p>
      ) : (
        <>
          <RunStatistics />
          <section className="stat-cards">
            <div>
              <small>下载字节</small>
              <strong>{formatBytes(bytes)}</strong>
            </div>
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
