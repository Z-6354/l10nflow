import { useState } from "react";
import type { FormEvent } from "react";
import { Languages, ShieldCheck } from "lucide-react";
import { api, errorText } from "../../api/client";
import type { Identity } from "../../api/client";
import { Message } from "../../components/Message";

export function Auth({
  setup,
  available,
  onSuccess,
}: {
  setup: boolean;
  available: boolean;
  onSuccess: (identity: Identity) => void;
}) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    setBusy(true);
    const data = new FormData(event.currentTarget);
    try {
      const body = {
        login: data.get("login"),
        password: data.get("password"),
        ...(setup ? { bootstrap_token: data.get("bootstrap_token") } : {}),
      };
      onSuccess(
        await api<Identity>(setup ? "/setup" : "/sessions", {
          method: "POST",
          body,
        }),
      );
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <main className="auth-layout">
      <section className="auth-intro">
        <span className="brand">
          <span className="brand-mark">
            <Languages size={25} />
          </span>
          L10nFlow
        </span>
        <div>
          <h1>
            让每一次更新，
            <br />
            都有中文同行。
          </h1>
          <p>连接上游，积累译文，构建属于你的本地化发行。</p>
          <div className="intro-flow">
            <span>官方源码</span>
            <span>增量翻译</span>
            <span>本地化发行</span>
          </div>
        </div>
        <small>本地化与发行控制平台</small>
      </section>
      <section className="auth-panel">
        <form onSubmit={submit}>
          <span className="form-symbol">
            <ShieldCheck size={28} />
          </span>
          <h2>{setup ? "建立你的工作台" : "欢迎回来"}</h2>
          <p>
            {setup
              ? "创建首位管理员。初始化成功后，此入口自动关闭。"
              : "使用管理员账号登录 L10nFlow。"}
          </p>
          {error && <Message>{error}</Message>}
          {setup && !available && (
            <Message>
              初始化证明尚未配置或已经过期。请在服务端使用 --bootstrap
              重新启动引导。
            </Message>
          )}
          <label>
            管理员用户名
            <input
              name="login"
              autoComplete="username"
              required
              minLength={3}
              maxLength={64}
              pattern="[a-zA-Z0-9_.\-]+"
              placeholder="例如 admin"
            />
          </label>
          <label>
            密码
            <input
              name="password"
              type="password"
              autoComplete={setup ? "new-password" : "current-password"}
              required
              minLength={setup ? 12 : 1}
              maxLength={256}
              placeholder={setup ? "至少 12 个字符" : "输入密码"}
            />
          </label>
          {setup && (
            <label>
              一次性初始化证明
              <input
                name="bootstrap_token"
                type="password"
                autoComplete="off"
                required
                minLength={24}
                maxLength={256}
                placeholder="从服务端启动终端获取"
              />
              <small>证明仅用于本次初始化，有效期 15 分钟。</small>
            </label>
          )}
          <button
            className="primary wide"
            disabled={busy || (setup && !available)}
          >
            {busy ? "正在验证…" : setup ? "创建管理员并进入" : "登录工作台"}
          </button>
        </form>
      </section>
    </main>
  );
}
