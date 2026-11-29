import { api } from "../api/client";
import { loadSdk, requestCode } from "./sdk";

export type User = {id:string;name:string;role:string;system:"MFG";mfg_roles:string[]};
export type Session = {user:User;expires_at:string};

export function webLogin() {
  const target=location.pathname+location.search+location.hash;
  location.assign("/api/v1/auth/feishu/login?next="+encodeURIComponent(target));
}

export async function login():Promise<Session|undefined> {
  if (!window.h5sdk && !/Feishu|Lark\//i.test(navigator.userAgent)) { webLogin(); return }
  const cfg=await api<{app_id:string;jssdk_url:string}>("/api/v1/auth/config");
  await loadSdk(cfg.jssdk_url);
  if (!window.h5sdk || !window.tt) throw new Error("无法取得飞书环境");
  const sdk=window.h5sdk;
  await new Promise<void>((resolve,reject)=>{
    const timer=window.setTimeout(()=>reject(new Error("等待飞书环境超时")),5000);
    sdk.ready(()=>{clearTimeout(timer);resolve()});
  });
  const code=await requestCode(window.tt,cfg.app_id);
  return api<Session>("/api/v1/auth/feishu/h5",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({code})});
}
