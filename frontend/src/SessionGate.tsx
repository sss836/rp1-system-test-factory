import { useEffect, useRef, useState, type FormEvent } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Navigate, useLocation } from "react-router-dom";
import { Alert, Button, Spin } from "antd";
import { api, ApiError, sendCredentials } from "./api/client";
import { login, type Session } from "./feishu/login";
import App from "./App";

function destination(search: string) {
  const value = new URLSearchParams(search).get("redirect");
  if (!value?.startsWith("/") || value.startsWith("//") || value.includes("\\")) return "/";
  const url = new URL(value, location.origin);
  if (url.origin !== location.origin || url.pathname === "/login" || url.pathname.startsWith("/api/")) return "/";
  return url.pathname + url.search + url.hash;
}

function SignIn({ signedIn }: { signedIn: (session: Session) => void }) {
  const formRef = useRef<HTMLFormElement>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");

  async function personal(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const form = event.currentTarget;
    const data = new FormData(form);
    const password = form.elements.namedItem("password") as HTMLInputElement;
    password.value = "";
    setPending(true);
    setError("");
    try {
      const session = await sendCredentials<Session>("/api/v1/auth/login", "POST", {
        username: String(data.get("username")).trim(), password: data.get("password"), client: "web",
      });
      signedIn(session);
    } catch (err) {
      const message = err instanceof ApiError && err.code === "https_required" ? err.message
        : err instanceof ApiError && err.status === 401 ? "账号或密码错误"
        : err instanceof ApiError && err.status === 429 ? "尝试次数过多，请稍后重试"
        : "无法登录，请核对账号状态和网络后重试";
      setError(message + (err instanceof ApiError && err.incident ? "（诊断编号 " + err.incident + "）" : ""));
    } finally {
      setPending(false);
    }
  }

  async function feishu() {
    formRef.current?.reset();
    setPending(true);
    setError("");
    try {
      const next = await login();
      if (next) signedIn(next);
    } catch {
      setError("飞书登录未完成，请重试。");
    } finally {
      setPending(false);
    }
  }

  return <main className="login-page"><section className="panel" aria-labelledby="signin-title">
    <h1 id="signin-title">登录量产测试系统</h1>
    <p>使用管理员分配的个人账号。测试审核与出厂放行在飞书审批中办理。</p>
    <form className="form-stack" ref={formRef} onSubmit={personal}>
      <label className="form-field">个人账号<input name="username" autoComplete="username" maxLength={64} required/></label>
      <label className="form-field">密码<input name="password" type="password" autoComplete="current-password" maxLength={128} required/></label>
      {error && <Alert role="alert" type="error" message={error}/>}
      <div className="actions">
        <Button type="primary" htmlType="submit" loading={pending}>账号登录</Button>
        <Button disabled={pending} onClick={feishu}>使用飞书登录</Button>
      </div>
    </form>
  </section></main>;
}

export default function SessionGate() {
  const [session, setSession] = useState<Session | null>();
  const [error, setError] = useState("");
  const [generation, retry] = useState(0);
  const cache = useQueryClient();
  const route = useLocation();
  useEffect(() => {
    let live = true;
    const requireLogin = () => {
      if (live) { cache.clear(); setError(""); setSession(null); }
    };
    api<Session>("/api/v1/auth/me").then(current => {
      if (live) setSession(current);
    }).catch(err => {
      if (!live) return;
      if (err instanceof ApiError && err.status === 401) requireLogin();
      else setError("无法读取登录状态，请检查公司网络后重试");
    });
    window.addEventListener("mfg:login-required", requireLogin);
    return () => { live = false; window.removeEventListener("mfg:login-required", requireLogin); };
  }, [cache, generation]);

  async function logout() {
    try {
      await api("/api/v1/auth/logout", {method: "POST"});
      cache.clear();
      setSession(null);
    } catch {
      setError("退出未完成，请检查连接后重试");
    }
  }

  if (error) return <main><Alert role="alert" type="error" message={error}/>
    <Button onClick={() => { setError(""); setSession(undefined); retry(n => n + 1); }}>重新连接</Button></main>;
  if (session === undefined) return <main><Spin aria-label="正在连接量产系统"/></main>;
  if (session === null) {
    if (route.pathname !== "/login") {
      const query = new URLSearchParams({redirect: route.pathname + route.search + route.hash});
      return <Navigate replace to={"/login?" + query}/>;
    }
    return <SignIn signedIn={setSession}/>;
  }
  if (route.pathname === "/login") return <Navigate replace to={destination(route.search)}/>;
  if (!session.user.mfg_roles.length) return <main><h1>{session.user.name}，已登录</h1><p>等待管理员授权</p><Button onClick={logout}>退出</Button></main>;
  return <App user={session.user} onLogout={logout}/>;
}
