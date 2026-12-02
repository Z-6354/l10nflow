import { useEffect, useState } from "react";
import { ArrowUpRight, Download, Languages, ShieldCheck } from "lucide-react";
import { errorText, publicApiPage } from "../../api/client";
import type { PublicProject, PublicRelease } from "../../api/client";
import { formatBytes, formatDate, kindLabels, shortSha } from "../../format";
import { platformNames } from "../../platforms";

function releaseKey(release: PublicRelease) {
  return `${release.platform}:${release.version}`;
}

export function PublicProject({ slug }: { slug: string }) {
  const [project, setProject] = useState<PublicProject | null>(null);
  const [older, setOlder] = useState<PublicRelease[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [moreBusy, setMoreBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    publicApiPage<PublicProject>(`/projects/${encodeURIComponent(slug)}`)
      .then(({ data, meta }) => {
        if (!active) return;
        setProject(data);
        setNextCursor(
          typeof meta.next_cursor === "string" ? meta.next_cursor : null,
        );
      })
      .catch((e) => {
        if (active) setError(errorText(e));
      });
    return () => {
      active = false;
    };
  }, [slug]);

  async function loadMore() {
    if (!nextCursor) return;
    setMoreBusy(true);
    try {
      const page = await publicApiPage<PublicRelease[]>(
        `/projects/${encodeURIComponent(slug)}/releases?cursor=${encodeURIComponent(nextCursor)}`,
      );
      setOlder((current) => [...current, ...page.data]);
      setNextCursor(
        typeof page.meta.next_cursor === "string"
          ? page.meta.next_cursor
          : null,
      );
    } catch (e) {
      setError(errorText(e));
    } finally {
      setMoreBusy(false);
    }
  }

  if (error) {
    return (
      <main className="public-shell">
        <header className="public-top">
          <span className="public-brand">
            <span className="brand-mark">
              <Languages size={20} />
            </span>
            L10nFlow
          </span>
        </header>
        <section className="public-empty">
          <h1>项目不可用</h1>
          <p>该项目未公开或不存在。</p>
        </section>
      </main>
    );
  }
  if (!project) {
    return (
      <main className="public-shell">
        <p className="public-loading">正在读取项目发行信息…</p>
      </main>
    );
  }
  const current = new Map<string, PublicRelease>();
  const history = new Map<string, PublicRelease>();
  // Both API pages list newest releases first, including older platform versions.
  for (const release of [...project.current_releases, ...older]) {
    const latest = current.get(release.platform);
    if (!latest) {
      current.set(release.platform, release);
    } else if (latest.version !== release.version) {
      const key = releaseKey(release);
      if (!history.has(key)) history.set(key, release);
    }
  }
  return (
    <div className="public-shell">
      <header className="public-top">
        <a className="public-brand" href="/">
          <span className="brand-mark">
            <Languages size={20} />
          </span>
          L10nFlow<span>项目发行页</span>
        </a>
        <span className="pill">非官方中文发行</span>
      </header>
      <main className="public-main">
        <section className="public-hero">
          <p className="public-eyebrow">本地化发行</p>
          <h1>{project.name}</h1>
          <p>
            由本地化发行与更新系统维护，非上游官方发行。保留上游许可证与版权声明。
          </p>
          <div className="public-links">
            <a href={project.upstream_url} target="_blank" rel="noreferrer">
              官方项目
              <ArrowUpRight size={14} />
            </a>
            {project.localization_repo_url && (
              <a
                href={project.localization_repo_url}
                target="_blank"
                rel="noreferrer"
              >
                汉化仓库
                <ArrowUpRight size={14} />
              </a>
            )}
          </div>
        </section>
        {current.size > 0 ? (
          [...current.values()].map((release) => (
            <section className="public-release" key={releaseKey(release)}>
              <div className="release-heading">
                <div>
                  <small>
                    当前发行 ·{" "}
                    {platformNames[release.platform] ?? release.platform}
                  </small>
                  <h2>{release.version}</h2>
                </div>
                <span>{formatDate(release.published_at)}</span>
              </div>
              <p className="muted">上游提交 {shortSha(release.source_sha)}</p>
              {release.files.length === 0 ? (
                <p className="muted">当前版本暂无公开文件。</p>
              ) : (
                <div className="download-list">
                  {release.files.map((file) => (
                    <div className="download-row" key={file.id}>
                      <span className="download-icon">
                        <Download size={18} />
                      </span>
                      <div>
                        <strong>
                          {file.url.endsWith("-x64.exe")
                            ? "Windows x64 安装包（手动安装）"
                            : (kindLabels[file.kind] ?? file.kind)}
                        </strong>
                        <small className="sha-line">
                          {formatBytes(file.size)} · SHA256{" "}
                          <code>{file.sha256}</code>
                        </small>
                      </div>
                      <a className="primary" href={file.url}>
                        下载
                      </a>
                    </div>
                  ))}
                </div>
              )}
            </section>
          ))
        ) : (
          <section className="public-release">
            <h2>暂无公开发行</h2>
            <p className="muted">项目尚未发布可用版本，请稍后再来。</p>
          </section>
        )}
        {(history.size > 0 || nextCursor) && (
          <section className="public-history">
            <h2>历史版本</h2>
            {[...history.values()].map((release) => (
              <details key={releaseKey(release)}>
                <summary>
                  {release.version} ·{" "}
                  {platformNames[release.platform] ?? release.platform}
                  <span>{formatDate(release.published_at)}</span>
                </summary>
                <div className="download-list">
                  {release.files.map((file) => (
                    <div className="download-row" key={file.id}>
                      <span className="download-icon">
                        <Download size={16} />
                      </span>
                      <div>
                        <strong>
                          {file.url.endsWith("-x64.exe")
                            ? "Windows x64 安装包（手动安装）"
                            : (kindLabels[file.kind] ?? file.kind)}
                        </strong>
                        <small className="sha-line">
                          {formatBytes(file.size)} · SHA256{" "}
                          <code>{file.sha256}</code>
                        </small>
                      </div>
                      <a href={file.url}>下载</a>
                    </div>
                  ))}
                </div>
              </details>
            ))}
            {nextCursor && (
              <button
                className="quiet"
                disabled={moreBusy}
                onClick={() => void loadMore()}
              >
                {moreBusy ? "正在读取…" : "加载更多历史版本"}
              </button>
            )}
          </section>
        )}
        <footer className="public-footer">
          <ShieldCheck size={16} />
          <p>
            下载文件均带 SHA256
            校验；更新请使用项目配置的发行渠道。许可证与版权归上游项目所有。
          </p>
        </footer>
      </main>
    </div>
  );
}
