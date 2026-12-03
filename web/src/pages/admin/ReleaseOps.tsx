import { useCallback, useEffect, useState } from "react";
import {
  ArrowUpCircle,
  Boxes,
  PackageCheck,
  RefreshCw,
  Rocket,
  UploadCloud,
} from "lucide-react";
import { api, apiList, errorText } from "../../api/client";
import type {
  Artifact,
  Build,
  Channel,
  Deployment,
  Project,
  Release,
} from "../../api/client";
import { Message } from "../../components/Message";
import { formatBytes, shortSha } from "../../format";
import { platformNames } from "../../platforms";

const releaseStates: Record<string, string> = {
  RESERVED: "已预留",
  PUBLISHED: "已发布",
};

const buildStates: Record<string, string> = {
  PENDING: "等待执行",
  RUNNING: "正在构建",
  VERIFIED: "构建已验收",
  FAILED: "构建失败",
};

function headSha(project: Project) {
  const refs = project.operation?.repository?.verified_refs ?? {};
  const entries = Object.entries(refs);
  const main = entries.find(([name]) => name === "refs/heads/main");
  return (main ?? entries[0])?.[1] ?? "";
}

export function ReleaseOps({ project }: { project: Project }) {
  const [releases, setReleases] = useState<Release[]>([]);
  const [artifacts, setArtifacts] = useState<Artifact[]>([]);
  const [builds, setBuilds] = useState<Build[]>([]);
  const [channels, setChannels] = useState<Channel[]>([]);
  const [deployments, setDeployments] = useState<Deployment[]>([]);
  const [releaseId, setReleaseId] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  const [source, setSource] = useState(() => headSha(project));
  const [platform, setPlatform] = useState(project.platforms[0] ?? "web");
  const [arch, setArch] = useState("x64");
  const [channel, setChannel] = useState("stable");
  const [sequence, setSequence] = useState("0");
  const [toolchain, setToolchain] = useState("sha256:" + "0".repeat(64));
  const [entry, setEntry] = useState("index.html");
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    const [releaseRows, artifactRows, buildRows, channelRows, deploymentRows] =
      await Promise.all([
        apiList<Release>(`/projects/${project.id}/releases`),
        api<Artifact[]>(`/projects/${project.id}/artifacts`),
        apiList<Build>(`/projects/${project.id}/builds`),
        api<Channel[]>(`/projects/${project.id}/channels`),
        apiList<Deployment>(`/projects/${project.id}/deployments`),
      ]);
    setReleases(releaseRows);
    setArtifacts(artifactRows);
    setBuilds(buildRows);
    setChannels(channelRows);
    setDeployments(deploymentRows);
    setReleaseId((current) =>
      releaseRows.some((row) => row.id === current)
        ? current
        : (releaseRows[0]?.id ?? ""),
    );
    setSelected((current) =>
      current.filter((id) => artifactRows.some((row) => row.id === id)),
    );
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

  const current = releases.find((row) => row.id === releaseId);
  const selectedLegacyPlatform = project.platforms.includes(platform)
    ? platform
    : (project.platforms[0] ?? "web");
  const targetPlatform =
    current?.platform && current.platform !== "legacy"
      ? current.platform
      : selectedLegacyPlatform;
  const platformOptions =
    current?.platform &&
    current.platform !== "legacy" &&
    !project.platforms.includes(current.platform)
      ? [current.platform, ...project.platforms]
      : project.platforms;

  useEffect(() => {
    const match = channels.find(
      (row) =>
        row.platform === targetPlatform &&
        row.arch === arch &&
        row.channel === channel,
    );
    setSequence(String(match?.sequence ?? 0));
  }, [channels, targetPlatform, arch, channel]);

  useEffect(() => {
    if (
      current?.platform &&
      current.platform !== "legacy" &&
      project.platforms.includes(current.platform)
    ) {
      setPlatform(current.platform);
    }
  }, [current?.id, current?.platform, project.platforms]);

  useEffect(() => {
    if (source) return;
    const value = headSha(project);
    if (value) setSource(value);
  }, [project, source]);

  const releaseArtifacts = current
    ? artifacts.filter((row) => row.release_id === current.id)
    : [];
  const finalArtifacts = releaseArtifacts.filter(
    (row) => row.stage === "final",
  );
  const webBundles = finalArtifacts.filter((row) => row.kind === "web_bundle");

  async function act(action: () => Promise<unknown>, note: string) {
    setBusy(true);
    setError("");
    setSuccess("");
    try {
      await action();
      setSuccess(note);
    } catch (e) {
      setError(errorText(e));
    } finally {
      try {
        await load();
      } catch {
        // Keep the action error visible; a later refresh can recover the list.
      }
      setBusy(false);
    }
  }

  async function reserve() {
    await act(
      () => api(`/projects/${project.id}/releases`, { method: "POST" }),
      "已预留新的发行版本。",
    );
  }

  async function promote(artifact: Artifact) {
    await act(
      () =>
        api(`/projects/${project.id}/artifacts/${artifact.id}/promote`, {
          method: "POST",
          body: { visibility: "public" },
        }),
      "制品已提升为公开最终制品。",
    );
  }

  async function publish() {
    if (!current) return;
    const ids = selected.filter((id) =>
      finalArtifacts.some((row) => row.id === id),
    );
    await act(
      () =>
        api(`/projects/${project.id}/releases/${current.version}/publish`, {
          method: "POST",
          body: {
            platform: current.platform,
            artifact_ids: ids,
            source_sha: current.website_download_only
              ? current.source_sha
              : source || undefined,
          },
        }),
      "发行版本已发布。",
    );
  }

  async function createBuild() {
    if (!current) return;
    await act(async () => {
      const created = await api<Build>(`/projects/${project.id}/builds`, {
        method: "POST",
        body: {
          release_id: current.id,
          release_version: current.version,
          platform: targetPlatform,
          arch,
          candidate_sha: source,
          toolchain_digest: toolchain,
          kind: "web_bundle",
        },
      });
      await api(`/builds/${created.id}/run`, { method: "POST" });
    }, "构建任务已提交并执行。");
  }

  async function publishChannel() {
    if (!current) return;
    await act(
      () =>
        api(
          `/projects/${project.id}/channels/${targetPlatform}/${arch}/${channel}`,
          {
            method: "POST",
            body: {
              release_id: current.id,
              release_version: current.version,
              artifact_ids: selected.filter((id) =>
                finalArtifacts.some((row) => row.id === id),
              ),
              compatibility: {},
              expected_sequence: Number(sequence),
            },
          },
        ),
      "渠道清单已更新。",
    );
  }

  async function deploy() {
    if (!current) return;
    const artifactId = selected.find((id) =>
      webBundles.some((row) => row.id === id),
    );
    if (!artifactId) return;
    await act(
      () =>
        api(`/projects/${project.id}/deployments`, {
          method: "POST",
          body: {
            release_version: current.version,
            artifact_id: artifactId,
            entry,
          },
        }),
      "Web 部署已完成。",
    );
  }

  function toggle(id: string) {
    setSelected((current) =>
      current.includes(id)
        ? current.filter((value) => value !== id)
        : [...current, id],
    );
  }

  return (
    <section className="config-body standalone">
      <div className="section-toolbar compact">
        <h2>
          <Rocket size={18} />
          发行、构建与部署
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
      {success && <Message good>{success}</Message>}
      {loading ? (
        <p className="loading">正在读取发行记录…</p>
      ) : (
        <>
          <div className="ops-grid">
            <div className="ops-block">
              <div className="section-toolbar compact">
                <h3>发行版本</h3>
                <button
                  className="quiet"
                  disabled={busy}
                  onClick={() => void reserve()}
                >
                  <PackageCheck size={15} />
                  预留新版本
                </button>
              </div>
              {releases.length === 0 ? (
                <p className="muted">尚未预留发行版本。</p>
              ) : (
                <>
                  <label>
                    当前版本
                    <select
                      value={releaseId}
                      onChange={(e) => {
                        const nextId = e.target.value;
                        setReleaseId(nextId);
                        const match = releases.find((row) => row.id === nextId);
                        if (
                          match?.platform &&
                          match.platform !== "legacy" &&
                          project.platforms.includes(match.platform)
                        ) {
                          setPlatform(match.platform);
                        }
                      }}
                    >
                      {releases.map((row) => (
                        <option key={row.id} value={row.id}>
                          {row.version} · {row.platform} ·{" "}
                          {releaseStates[row.state] ?? row.state}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label>
                    来源提交
                    <input
                      value={source}
                      maxLength={40}
                      onChange={(e) => setSource(e.target.value)}
                      placeholder="40 位 Git 提交"
                    />
                  </label>
                  <div className="artifact-list">
                    {releaseArtifacts.length === 0 ? (
                      <p className="muted">
                        此版本还没有制品。构建产物会出现在这里。
                      </p>
                    ) : (
                      releaseArtifacts.map((artifact) => (
                        <label className="artifact-row" key={artifact.id}>
                          <input
                            type="checkbox"
                            checked={selected.includes(artifact.id)}
                            onChange={() => toggle(artifact.id)}
                          />
                          <span>
                            <strong>{artifact.kind}</strong>
                            <small>
                              {artifact.stage === "final" ? "最终" : "未签名"} ·{" "}
                              {artifact.visibility === "public"
                                ? "公开"
                                : "私有"}{" "}
                              · {formatBytes(artifact.size)} ·{" "}
                              {shortSha(artifact.sha256)}
                            </small>
                          </span>
                          {artifact.stage !== "final" && (
                            <button
                              className="quiet"
                              disabled={busy}
                              onClick={(event) => {
                                event.preventDefault();
                                void promote(artifact);
                              }}
                            >
                              <ArrowUpCircle size={15} />
                              提升
                            </button>
                          )}
                        </label>
                      ))
                    )}
                  </div>
                  <div className="form-actions">
                    <button
                      className="primary"
                      disabled={
                        busy ||
                        !current ||
                        current.state !== "RESERVED" ||
                        selected.filter((id) =>
                          finalArtifacts.some((row) => row.id === id),
                        ).length === 0
                      }
                      onClick={() => void publish()}
                    >
                      发布版本
                    </button>
                  </div>
                </>
              )}
            </div>

            <div className="ops-block">
              <div className="section-toolbar compact">
                <h3>构建</h3>
              </div>
              <div className="form-grid">
                <label>
                  平台
                  <select
                    value={targetPlatform}
                    disabled={Boolean(current && current.platform !== "legacy")}
                    onChange={(e) => setPlatform(e.target.value)}
                  >
                    {platformOptions.map((value) => (
                      <option key={value} value={value}>
                        {platformNames[value] ?? value}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  架构
                  <input
                    value={arch}
                    onChange={(e) => setArch(e.target.value)}
                  />
                </label>
              </div>
              <label>
                工具链摘要
                <input
                  value={toolchain}
                  onChange={(e) => setToolchain(e.target.value)}
                />
              </label>
              <div className="form-actions">
                <button
                  className="primary"
                  disabled={busy || !current || source.length !== 40}
                  onClick={() => void createBuild()}
                >
                  <Boxes size={16} />
                  构建并验收
                </button>
              </div>
              {builds.length === 0 ? (
                <p className="muted">
                  尚无构建任务。真实 runner 需在部署侧配置。
                </p>
              ) : (
                <div className="compact-list">
                  {builds.slice(0, 8).map((row) => (
                    <p key={row.id}>
                      <span>
                        {platformNames[row.platform] ?? row.platform} /{" "}
                        {row.arch}
                      </span>
                      <span>{buildStates[row.state] ?? row.state}</span>
                    </p>
                  ))}
                </div>
              )}
            </div>
          </div>

          <details className="ops-details">
            <summary>
              <UploadCloud size={16} /> 渠道发布
            </summary>
            <div className="form-grid">
              <label>
                平台
                <select
                  value={targetPlatform}
                  disabled={Boolean(current && current.platform !== "legacy")}
                  onChange={(e) => setPlatform(e.target.value)}
                >
                  {platformOptions.map((value) => (
                    <option key={value} value={value}>
                      {platformNames[value] ?? value}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                架构
                <input value={arch} onChange={(e) => setArch(e.target.value)} />
              </label>
              <label>
                渠道
                <input
                  value={channel}
                  onChange={(e) => setChannel(e.target.value)}
                />
              </label>
              <label>
                期望序号
                <input
                  value={sequence}
                  inputMode="numeric"
                  onChange={(e) => setSequence(e.target.value)}
                />
              </label>
            </div>
            <p className="muted">
              渠道清单会为选中制品生成签名 URL。序号冲突时刷新后重试。
            </p>
            <div className="form-actions">
              <button
                className="primary"
                disabled={
                  busy ||
                  !current ||
                  current.state !== "PUBLISHED" ||
                  selected.filter((id) =>
                    finalArtifacts.some((row) => row.id === id),
                  ).length === 0
                }
                onClick={() => void publishChannel()}
              >
                发布渠道
              </button>
            </div>
            {channels.length > 0 && (
              <div className="compact-list">
                {channels.map((row) => (
                  <p key={`${row.platform}/${row.arch}/${row.channel}`}>
                    <span>
                      {platformNames[row.platform] ?? row.platform} / {row.arch}{" "}
                      / {row.channel}
                    </span>
                    <span>
                      序号 {row.sequence} · {row.version ?? "—"}
                    </span>
                  </p>
                ))}
              </div>
            )}
          </details>

          <details className="ops-details">
            <summary>
              <Rocket size={16} /> Web 部署
            </summary>
            <div className="form-grid">
              <label>
                入口文件
                <input
                  value={entry}
                  onChange={(e) => setEntry(e.target.value)}
                />
              </label>
            </div>
            <p className="muted">
              部署使用选中的 web_bundle 最终制品；仅 PUBLISHED 版本可部署。
            </p>
            <div className="form-actions">
              <button
                className="primary"
                disabled={
                  busy ||
                  !current ||
                  current.state !== "PUBLISHED" ||
                  !selected.some((id) =>
                    webBundles.some((row) => row.id === id),
                  )
                }
                onClick={() => void deploy()}
              >
                部署到本地目录
              </button>
            </div>
            {deployments.length > 0 && (
              <div className="compact-list">
                {deployments.slice(0, 8).map((row) => (
                  <p key={row.id}>
                    <span>{row.state}</span>
                    <span>
                      {row.current_ref ?? row.receipt_digest.slice(0, 16)}
                    </span>
                  </p>
                ))}
              </div>
            )}
          </details>
        </>
      )}
    </section>
  );
}
