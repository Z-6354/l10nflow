import { useEffect, useState } from "react";
import { api, apiPage, errorText } from "../../api/client";
import type { components } from "../../api/generated";
import { Message } from "../../components/Message";
import { statusLabel, summarizeUsage } from "../../stats";

export type UsageDimension = "project" | "run" | "platform" | "model";
type UsageRow = components["schemas"]["UsageDimensionView"];
type ReuseRow = components["schemas"]["ReuseStatView"];
type KaggleStats = components["schemas"]["KaggleStatView"];

const dimensions = {
  project: ["项目", "project_id"],
  run: ["运行", "run_id"],
  platform: ["平台", "platform"],
  model: ["模型", "model_id"],
} as const;
const phases = {
  dispatch: "派发确认",
  observed_queue: "观测到的排队",
  remote: "远端执行",
  collection: "回收与校验",
  total: "派发至入库",
} as const;
const number = (value: number) => value.toLocaleString("zh-CN");

export function RunStatistics({
  projectId,
  runId,
  refresh,
}: {
  projectId?: string;
  runId?: string;
  refresh?: readonly unknown[];
}) {
  const [group, setGroup] = useState<UsageDimension>("model");
  const [offsets, setOffsets] = useState([0]);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const offset = offsets[offsets.length - 1];
  const [usage, setUsage] = useState<UsageRow[] | null>(null);
  const [reuse, setReuse] = useState<ReuseRow[]>([]);
  const [kaggle, setKaggle] = useState<KaggleStats | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    const query = new URLSearchParams();
    if (projectId) query.set("project_id", projectId);
    if (runId) query.set("run_id", runId);
    const statsQuery = new URLSearchParams(query);
    statsQuery.set("offset", String(offset));
    const usageQuery = new URLSearchParams(statsQuery);
    usageQuery.set("group_by", group);
    Promise.all([
      apiPage<UsageRow[]>(`/stats/usage/breakdown?${usageQuery}`, options),
      apiPage<ReuseRow[]>(`/stats/reuse?${statsQuery}`, options),
      api<KaggleStats>(`/stats/kaggle?${query}`, options),
    ])
      .then(([rows, saved, times]) => {
        if (controller.signal.aborted) return;
        setUsage(rows.data);
        setReuse(saved.data);
        const next = rows.meta.next_cursor ?? saved.meta.next_cursor;
        setNextOffset(typeof next === "number" && next > offset ? next : null);
        setKaggle(times);
        setError("");
      })
      .catch((failure) => {
        if (!controller.signal.aborted) setError(errorText(failure));
      });
    return () => controller.abort();
  }, [projectId, runId, refresh, group, offset]);
  const rows = usage ?? [];
  const summary = summarizeUsage(rows);
  return (
    <section className="project-section" aria-label="翻译与构建统计">
      <div className="section-toolbar">
        <h2>翻译与构建统计</h2>
        <label>
          用量分组{" "}
          <select
            value={group}
            onChange={(event) => {
              setUsage(null);
              setGroup(event.target.value as UsageDimension);
              setOffsets([0]);
            }}
          >
            {Object.entries(dimensions).map(([key, [label]]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </select>
        </label>
      </div>
      {error && <Message>{error}</Message>}
      {usage === null && !error && <p className="loading">正在读取统计…</p>}
      {usage !== null && (
        <>
          <p className="muted">
            本页 {number(summary.calls)} 次调用，{number(summary.unknownCalls)}{" "}
            次用量未知。缓存命中计入输入 Token。
          </p>
          {rows.length > 0 && (
            <div className="statistics-scroll">
              <table>
                <caption>模型调用用量</caption>
                <thead>
                  <tr>
                    {[
                      dimensions[group][0],
                      "状态",
                      "调用",
                      "输入",
                      "输出",
                      "总 Token",
                      "缓存命中",
                    ].map((column) => (
                      <th key={column} scope="col">
                        {column}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {rows.map((row) => {
                    const key = row[dimensions[group][1]];
                    return (
                      <tr key={JSON.stringify([key, row.usage_status])}>
                        <th scope="row">{key ?? "无归属"}</th>
                        <td>{statusLabel(row.usage_status)}</td>
                        <td>{number(row.calls)}</td>
                        {[
                          row.input_tokens,
                          row.output_tokens,
                          row.total_tokens,
                          row.cached_tokens,
                        ].map((value, index) => (
                          <td key={index}>
                            {row.usage_status === "UNKNOWN"
                              ? "—"
                              : number(value)}
                          </td>
                        ))}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
          {reuse.length > 0 && (
            <div className="statistics-scroll">
              <table>
                <caption>已验收译文复用（Token 为估算）</caption>
                <thead>
                  <tr>
                    <th scope="col">运行</th>
                    <th scope="col">平台</th>
                    <th scope="col">复用条目</th>
                    <th scope="col">节省输入</th>
                    <th scope="col">节省输出</th>
                  </tr>
                </thead>
                <tbody>
                  {reuse.map((row) => (
                    <tr key={row.run_id}>
                      <th scope="row" title={row.run_id}>
                        {row.run_id.slice(0, 8)}
                      </th>
                      <td>{row.platform ?? "未分平台"}</td>
                      <td>{number(row.reuse_units)}</td>
                      <td>{number(row.estimated_saved_input_tokens)}</td>
                      <td>{number(row.estimated_saved_output_tokens)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {(offsets.length > 1 || nextOffset !== null) && (
            <div className="section-toolbar">
              <button
                type="button"
                disabled={offsets.length === 1}
                onClick={() => {
                  setUsage(null);
                  setOffsets(offsets.slice(0, -1));
                }}
              >
                上一页
              </button>
              <span>第 {offsets.length} 页</span>
              <button
                type="button"
                disabled={nextOffset === null}
                onClick={() => {
                  if (nextOffset === null) return;
                  setUsage(null);
                  setOffsets([...offsets, nextOffset]);
                }}
              >
                下一页
              </button>
            </div>
          )}
        </>
      )}
      {kaggle && (
        <div className="statistics-scroll">
          <table>
            <caption>Android · Kaggle 耗时</caption>
            <thead>
              <tr>
                <th scope="col">阶段</th>
                <th scope="col">平均秒数</th>
                <th scope="col">样本</th>
              </tr>
            </thead>
            <tbody>
              {(Object.keys(phases) as (keyof KaggleStats)[]).map((phase) => (
                <tr key={phase}>
                  <th scope="row">{phases[phase]}</th>
                  <td>{kaggle[phase].average_seconds?.toFixed(1) ?? "—"}</td>
                  <td>{kaggle[phase].samples}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
