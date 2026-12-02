import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { ShieldCheck, X } from "lucide-react";
import { api, errorText } from "../../api/client";
import type { ProjectInput } from "../../api/client";
import { Message } from "../../components/Message";
import { platformNames } from "../../platforms";

export function ProjectForm({
  close,
  saved,
}: {
  close: () => void;
  saved: (id: string) => Promise<void>;
}) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [slug, setSlug] = useState("");
  const [repo, setRepo] = useState("");
  const [key] = useState(() => crypto.randomUUID());
  useEffect(() => {
    function escape(e: KeyboardEvent) {
      if (e.key === "Escape" && !busy) close();
    }
    document.addEventListener("keydown", escape);
    return () => document.removeEventListener("keydown", escape);
  }, [busy, close]);
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    setBusy(true);
    setError("");
    const data = new FormData(e.currentTarget);
    const payload: ProjectInput = {
      name: String(data.get("name")),
      slug,
      owner: String(data.get("owner")),
      upstream_url: String(data.get("upstream_url")),
      repo_name: repo || null,
      adapter_id: "t3code",
      platforms: data.getAll("platforms") as ProjectInput["platforms"],
    };
    try {
      const result = await api<{ project_id: string }>("/projects", {
        method: "POST",
        body: payload,
        idempotencyKey: key,
      });
      await saved(result.project_id);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="modal-backdrop">
      <section
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="project-form-title"
      >
        <div className="modal-heading">
          <div>
            <h2 id="project-form-title">登记本地化项目</h2>
            <p>先保存项目资料，随后完成仓库连接。</p>
          </div>
          <button
            type="button"
            className="icon-button"
            aria-label="关闭"
            disabled={busy}
            onClick={close}
          >
            <X size={20} />
          </button>
        </div>
        <form onSubmit={submit}>
          {error && <Message>{error}</Message>}
          <div className="form-grid">
            <label>
              项目名称
              <input
                autoFocus
                name="name"
                required
                maxLength={120}
                placeholder="T3 Code"
              />
            </label>
            <label>
              项目标识
              <input
                value={slug}
                onChange={(e) => setSlug(e.target.value)}
                required
                maxLength={64}
                pattern="[a-z0-9]+(-[a-z0-9]+)*"
                placeholder="t3code"
              />
            </label>
          </div>
          <label>
            官方源码仓库
            <input
              name="upstream_url"
              type="url"
              required
              placeholder="https://github.com/pingdotgg/t3code"
            />
          </label>
          <div className="form-grid">
            <label>
              GitHub 用户或组织
              <input
                name="owner"
                required
                pattern="[A-Za-z0-9][A-Za-z0-9\-]*"
                placeholder="你的 GitHub owner"
              />
            </label>
            <label>
              汉化仓库名称
              <input
                value={repo}
                onChange={(e) => setRepo(e.target.value)}
                maxLength={100}
                pattern="[A-Za-z0-9_.\-]+"
                placeholder={
                  slug ? `${slug}-localization` : "项目标识-localization"
                }
              />
            </label>
          </div>
          <fieldset>
            <legend>目标平台</legend>
            <div className="checks">
              {Object.entries(platformNames).map(([value, label]) => (
                <label key={value}>
                  <input
                    type="checkbox"
                    name="platforms"
                    value={value}
                    defaultChecked={value === "web"}
                  />
                  {label}
                </label>
              ))}
            </div>
          </fieldset>
          <div className="notice">
            <ShieldCheck size={18} />
            <p>
              源码、制品和项目页均默认私有。当前仅登记项目；GitHub
              建仓和平台验证完成后才能启用。
            </p>
          </div>
          <div className="form-actions">
            <button type="button" disabled={busy} onClick={close}>
              取消
            </button>
            <button className="primary" disabled={busy}>
              {busy ? "正在登记…" : "登记项目"}
            </button>
          </div>
        </form>
      </section>
    </div>
  );
}

export function OnboardForm({
  close,
  saved,
}: {
  close: () => void;
  saved: (id: string) => Promise<void>;
}) {
  const [repository, setRepository] = useState("");
  const [locale, setLocale] = useState("");
  const [localeOptions, setLocaleOptions] = useState<{
    default_locale: string;
    t3_locale: string;
    locales: { code: string; label: string }[];
  } | null>(null);
  const [publish, setPublish] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [key, setKey] = useState(() => crypto.randomUUID());
  useEffect(() => {
    let active = true;
    api<{
      default_locale: string;
      t3_locale: string;
      locales: { code: string; label: string }[];
    }>("/projects/onboard/options")
      .then((data) => {
        if (!active) return;
        setLocaleOptions(data);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);
  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const result = await api<{ project_id: string }>("/projects/onboard", {
        method: "POST",
        body: { repository, ...(locale ? { locale } : {}), public: publish },
        idempotencyKey: key,
      });
      await saved(result.project_id);
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="modal-backdrop">
      <section
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="onboard-title"
      >
        <div className="modal-heading">
          <h2 id="onboard-title">一键托管仓库</h2>
          <button
            type="button"
            className="icon-button"
            onClick={close}
            disabled={busy}
            aria-label="关闭"
          >
            <X size={20} />
          </button>
        </div>
        <form onSubmit={submit}>
          {error && <Message>{error}</Message>}
          <div className="form-grid">
            <label>
              GitHub 仓库
              <input
                autoFocus
                required
                maxLength={250}
                value={repository}
                placeholder="owner/repo"
                disabled={busy}
                onChange={(event) => {
                  setRepository(event.target.value);
                  setKey(crypto.randomUUID());
                }}
              />
            </label>
            <label>
              目标语言
              <select
                aria-label="目标语言"
                value={locale}
                disabled={busy}
                onChange={(event) => {
                  setLocale(event.target.value);
                  setKey(crypto.randomUUID());
                }}
              >
                {!localeOptions ? (
                  <option value="">自动（按仓库类型）</option>
                ) : (
                  <>
                    <option value="">
                      自动（T3: {localeOptions.t3_locale} / 通用:{" "}
                      {localeOptions.default_locale}）
                    </option>
                    {localeOptions.locales.map((item) => (
                      <option key={item.code} value={item.code}>
                        {item.label}（{item.code}）
                      </option>
                    ))}
                  </>
                )}
              </select>
            </label>
          </div>
          <label>
            <input
              type="checkbox"
              checked={publish}
              disabled={busy}
              onChange={(event) => {
                setPublish(event.target.checked);
                setKey(crypto.randomUUID());
              }}
            />
            授权公开客户页、适用的构建仓及 Actions 制品
          </label>
          <button type="submit" className="primary" disabled={busy}>
            {busy ? "正在探测…" : "探测并开始托管"}
          </button>
        </form>
      </section>
    </div>
  );
}
