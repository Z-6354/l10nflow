import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  BarChart3,
  Boxes,
  ChevronRight,
  FolderGit2,
  GitBranch,
  Github,
  Globe2,
  Languages,
  LogOut,
  Plus,
  RefreshCw,
  Settings2,
  ShieldCheck,
} from "lucide-react";
import {
  api,
  apiPage,
  ApiError,
  errorText,
  onSessionExpired,
  setIdentity,
} from "./api/client";
import type { components } from "./api/generated";
import type { Identity, Project, SetupStatus } from "./api/client";
import { Message } from "./components/Message";
import { Auth } from "./pages/admin/Setup";
import { OnboardForm, ProjectForm } from "./pages/admin/Projects";
import { ProjectDetail } from "./pages/admin/ProjectDetail";
import { ConfigEditor } from "./pages/admin/Configs";
import { Network } from "./pages/admin/Network";
import { GitHub } from "./pages/admin/GitHub";
import { Resources } from "./pages/admin/Resources";
import { Statistics } from "./pages/admin/Statistics";
import { PublicProject } from "./pages/public/Project";
import { platformNames } from "./platforms";
import "./style.css";
import "./m1.css";
import "./m3.css";
import "./ops.css";

function App() {
  const [status, setStatus] = useState<SetupStatus | null>(null);
  const [identity, updateIdentity] = useState<Identity | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [page, setPage] = useState<
    "projects" | "config" | "network" | "github" | "stats" | "resources"
  >(() =>
    new URLSearchParams(window.location.search).has("github")
      ? "github"
      : "projects",
  );
  const pageNames = {
    projects: "项目工作区",
    config: "全局配置",
    network: "网络出口",
    github: "GitHub 连接",
    stats: "用量与下载统计",
    resources: "模型资源池",
  };
  const [project, selectProject] = useState<Project | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [listBusy, setListBusy] = useState(false);
  const projectsRequest = useRef(0);
  const [overview, setOverview] = useState<
    Record<string, components["schemas"]["ProjectOverview"]>
  >({});
  const [creating, setCreating] = useState(false);
  const [onboarding, setOnboarding] = useState(false);
  const [refreshError, setRefreshError] = useState("");

  function signedIn(value: Identity | null) {
    setIdentity(value);
    updateIdentity(value);
  }
  async function initialize() {
    setError("");
    setLoading(true);
    try {
      const setup = await api<SetupStatus>("/setup/status");
      setStatus(setup);
      if (setup.initialized) {
        try {
          signedIn(await api<Identity>("/session"));
        } catch (e) {
          if (!(e instanceof ApiError && e.status === 401)) throw e;
        }
      }
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }
  useEffect(() => {
    onSessionExpired(() => signedIn(null));
    void initialize();
  }, []);
  async function loadProjects(append = false) {
    const generation = ++projectsRequest.current;
    setRefreshError("");
    setListBusy(true);
    try {
      const cursor =
        append && nextCursor ? `&cursor=${encodeURIComponent(nextCursor)}` : "";
      const response = await apiPage<Project[]>(`/projects?limit=50${cursor}`);
      if (generation !== projectsRequest.current) return;
      setProjects((current) =>
        append
          ? [
              ...current,
              ...response.data.filter(
                (row) => !current.some((existing) => existing.id === row.id),
              ),
            ]
          : response.data,
      );
      setNextCursor(
        typeof response.meta.next_cursor === "string"
          ? response.meta.next_cursor
          : null,
      );
    } catch (e) {
      if (generation === projectsRequest.current) setRefreshError(errorText(e));
    } finally {
      if (generation === projectsRequest.current) setListBusy(false);
    }
  }
  useEffect(() => {
    if (identity) void loadProjects();
  }, [identity]);

  useEffect(() => {
    if (!identity || page !== "projects" || project || projects.length === 0)
      return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function refreshOverview() {
      try {
        let cursor = "";
        const rows: typeof overview = {};
        do {
          const response = await apiPage<
            components["schemas"]["ProjectOverview"][]
          >(
            `/projects/overview?limit=50&cursor=${encodeURIComponent(cursor)}`,
            { signal: controller.signal },
          );
          for (const row of response.data) rows[row.project_id] = row;
          cursor =
            typeof response.meta.next_cursor === "string"
              ? response.meta.next_cursor
              : "";
        } while (cursor && Object.keys(rows).length < projects.length);
        if (!controller.signal.aborted) setOverview(rows);
      } catch (failure) {
        if (!controller.signal.aborted) setRefreshError(errorText(failure));
      } finally {
        if (!controller.signal.aborted)
          timer = setTimeout(refreshOverview, 10000);
      }
    }
    void refreshOverview();
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [identity, page, project, projects.length]);

  if (loading)
    return (
      <main className="boot">
        <Languages size={34} />
        <p>正在连接 L10nFlow…</p>
      </main>
    );
  if (error)
    return (
      <main className="boot">
        <Message>{error}</Message>
        <button onClick={() => void initialize()}>重新连接</button>
      </main>
    );
  if (!identity)
    return (
      <Auth
        setup={!status?.initialized}
        available={!!status?.bootstrap_available}
        onSuccess={(value) => {
          signedIn(value);
          setStatus({ initialized: true, bootstrap_available: false });
        }}
      />
    );

  return (
    <div className="shell">
      <aside className="sidebar">
        <a className="brand" href="/admin">
          <span className="brand-mark">
            <Languages size={23} />
          </span>
          <span>
            L10nFlow<small>本地化发行工作台</small>
          </span>
        </a>
        <div className="workspace">
          <span className="workspace-dot" />
          单节点控制台<span className="workspace-label">M7 本地</span>
        </div>
        <nav aria-label="主导航">
          <button
            className={page === "projects" ? "nav active" : "nav"}
            onClick={() => {
              setPage("projects");
              selectProject(null);
            }}
          >
            <FolderGit2 size={19} />
            项目工作区
          </button>
          <button
            className={page === "config" ? "nav active" : "nav"}
            onClick={() => {
              setPage("config");
              selectProject(null);
            }}
          >
            <Settings2 size={19} />
            全局配置
          </button>
          <button
            className={page === "network" ? "nav active" : "nav"}
            onClick={() => {
              setPage("network");
              selectProject(null);
            }}
          >
            <Globe2 size={19} />
            网络出口
          </button>
          <button
            className={page === "github" ? "nav active" : "nav"}
            onClick={() => {
              setPage("github");
              selectProject(null);
            }}
          >
            <Github size={19} />
            GitHub 连接
          </button>
          <button
            className={page === "resources" ? "nav active" : "nav"}
            onClick={() => {
              setPage("resources");
              selectProject(null);
            }}
          >
            <Boxes size={19} />
            资源池
          </button>
          <button
            className={page === "stats" ? "nav active" : "nav"}
            onClick={() => {
              setPage("stats");
              selectProject(null);
            }}
          >
            <BarChart3 size={19} />
            用量统计
          </button>
        </nav>
        <div className="sidebar-note">
          <GitBranch size={19} />
          <p>
            从上游更新到本地化发行<small>固定流程，保留每次变更。</small>
          </p>
        </div>
        <div className="account">
          <span className="avatar">
            {identity.login.slice(0, 1).toUpperCase()}
          </span>
          <span>
            {identity.login}
            <small>管理员</small>
          </span>
          <button
            className="icon-button"
            aria-label="退出登录"
            onClick={async () => {
              try {
                await api("/session", { method: "DELETE" });
                signedIn(null);
              } catch (e) {
                setRefreshError(errorText(e));
              }
            }}
          >
            <LogOut size={18} />
          </button>
        </div>
      </aside>
      <main className="workspace-main">
        <header className="topbar">
          <span>
            工作台 <ChevronRight size={14} />
            {project?.name ?? pageNames[page]}
          </span>
          <span className="secure-note">
            <ShieldCheck size={15} />
            管理员会话
          </span>
        </header>
        <div className="content">
          {refreshError && <Message>{refreshError}</Message>}
          {page === "network" ? (
            <Network />
          ) : page === "github" ? (
            <GitHub />
          ) : page === "stats" ? (
            <Statistics />
          ) : page === "resources" ? (
            <Resources />
          ) : page === "config" ? (
            <ConfigEditor key="global" project={null} />
          ) : project ? (
            <ProjectDetail project={project} back={() => selectProject(null)} />
          ) : (
            <>
              <div className="page-heading">
                <div>
                  <h1>项目工作区</h1>
                  <p>管理本地化项目，为每一次发行保留来源。</p>
                </div>
                <button className="primary" onClick={() => setOnboarding(true)}>
                  一键托管仓库
                </button>
                <button className="primary" onClick={() => setCreating(true)}>
                  <Plus size={17} />
                  新建项目
                </button>
              </div>
              <div className="stage-banner">
                <span className="stage-icon">
                  <GitBranch size={22} />
                </span>
                <div>
                  <strong>先配置，再开始第一轮本地化</strong>
                  <p>
                    完成项目登记与翻译规则配置后，连接 GitHub 以创建汉化仓库。
                  </p>
                </div>
                <span className="pill">基础配置阶段</span>
              </div>
              <section className="project-section">
                <div className="section-toolbar">
                  <h2>
                    全部项目{" "}
                    <span>
                      {nextCursor
                        ? `已加载 ${projects.length}`
                        : projects.length}
                    </span>
                  </h2>
                  <button
                    className="quiet"
                    disabled={listBusy}
                    onClick={() => void loadProjects()}
                  >
                    <RefreshCw size={15} />
                    刷新
                  </button>
                </div>
                {listBusy && projects.length === 0 ? (
                  <p className="loading">正在读取项目…</p>
                ) : projects.length === 0 ? (
                  <div className="empty">
                    <div className="empty-art">
                      <FolderGit2 size={39} strokeWidth={1.25} />
                      <Languages size={24} />
                    </div>
                    <h3>从第一个项目开始</h3>
                    <p>
                      登记官方仓库和目标平台。源码默认私有，
                      <br />
                      公开发行在后续独立配置。
                    </p>
                    <button
                      className="primary"
                      onClick={() => setCreating(true)}
                    >
                      <Plus size={16} />
                      登记本地化项目
                    </button>
                  </div>
                ) : (
                  <div className="project-list">
                    {projects.map((p) => (
                      <button
                        className="project-row"
                        key={p.id}
                        onClick={() => selectProject(p)}
                      >
                        <span className="project-symbol">
                          <FolderGit2 size={23} />
                        </span>
                        <span className="project-title">
                          <strong>{p.name}</strong>
                          <small>
                            {p.owner}/{p.repo_name}
                          </small>
                          {overview[p.id] && (
                            <small>
                              {overview[p.id].known_tokens.toLocaleString(
                                "zh-CN",
                              )}{" "}
                              已知 Token · {overview[p.id].unknown_calls} 次未知
                            </small>
                          )}
                          {overview[p.id]?.runs.map((run) => (
                            <small key={run.id}>
                              {platformNames[run.platform ?? ""] ??
                                run.platform ??
                                "未分平台"}{" "}
                              · {run.state} / {run.phase}
                            </small>
                          ))}
                        </span>
                        <span className="platforms">
                          {p.platforms.map((x) => (
                            <span key={x}>{platformNames[x]}</span>
                          ))}
                        </span>
                        <span className="pill">
                          {p.enabled ? "已启用" : "待配置"}
                        </span>
                        <ChevronRight size={18} />
                      </button>
                    ))}
                  </div>
                )}
                {nextCursor && (
                  <div className="section-toolbar">
                    <span className="muted">还有更多项目</span>
                    <button
                      disabled={listBusy}
                      onClick={() => void loadProjects(true)}
                    >
                      {listBusy ? "正在读取…" : "加载更多项目"}
                    </button>
                  </div>
                )}
              </section>
              <div className="footnote">
                <ShieldCheck size={16} />
                <p>项目独立保存配置历史。修改配置只影响后续任务。</p>
              </div>
            </>
          )}
        </div>
      </main>
      {onboarding && (
        <OnboardForm
          close={() => setOnboarding(false)}
          saved={async (id) => {
            setOnboarding(false);
            await loadProjects();
            selectProject(await api<Project>(`/projects/${id}`));
          }}
        />
      )}
      {creating && (
        <ProjectForm
          close={() => setCreating(false)}
          saved={async (id) => {
            setCreating(false);
            await loadProjects();
            selectProject(await api<Project>(`/projects/${id}`));
          }}
        />
      )}
    </div>
  );
}

const publicMatch = window.location.pathname.match(/^\/p\/([a-z0-9-]+)\/?$/);
createRoot(document.getElementById("root")!).render(
  publicMatch ? <PublicProject slug={publicMatch[1]} /> : <App />,
);
