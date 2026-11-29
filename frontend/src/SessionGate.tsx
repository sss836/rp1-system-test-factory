import { useEffect, useState } from "react";
import { Alert, Button, Spin } from "antd";
import { api, ApiError } from "./api/client";
import { login, type Session } from "./feishu/login";
import App from "./App";

export default function SessionGate() {
  const [session,setSession]=useState<Session>(), [error,setError]=useState(""), [generation,retry]=useState(0),[loggedOut,setLoggedOut]=useState(false);
  useEffect(()=>{
    if(loggedOut)return;
    let live=true, redirecting=false;
    async function authenticate(){
      if(redirecting)return;
      redirecting=true;
      try { const next=await login(); if(live && next) setSession(next) }
      catch(err){if(live)setError(String(err))}
    }
    async function start(){
      try{const current=await api<Session>("/api/v1/auth/me");if(live)setSession(current)}
      catch(err){if(!live)return;if(err instanceof ApiError&&err.status===401) await authenticate();else setError(String(err))}
    }
    void start();
    const required=()=>{if(live){setSession(undefined);void authenticate()}};
    window.addEventListener("mfg:login-required",required);
    return ()=>{ live=false;window.removeEventListener("mfg:login-required",required) };
  },[generation,loggedOut]);
  function restart(){setLoggedOut(false);setError("");retry(n=>n+1)}
  async function logout(){try{await api("/api/v1/auth/logout",{method:"POST"});setLoggedOut(true);setSession(undefined)}catch(err){setError(String(err))}}
  if(error) return <main><Alert type="error" message={error}/><Button onClick={restart}>重新连接</Button></main>;
  if(!session) return <main>{loggedOut?<Button onClick={restart}>使用飞书登录</Button>:<Spin aria-label="正在连接量产系统"/>}</main>;
  if(!session.user.mfg_roles.length) return <main><h1>{session.user.name}，已登录</h1><p>等待管理员授权</p><Button onClick={logout}>退出</Button></main>;
  return <App user={session.user} onLogout={logout}/>;
}
