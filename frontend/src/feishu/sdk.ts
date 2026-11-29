type AuthReply = {code?: string; errno?: number};
export type NativeSdk = {
  requestAccess: (options: {appID:string;scopeList:string[];success:(v:AuthReply)=>void;fail:(v:AuthReply)=>void})=>void;
  requestAuthCode: (options:{appId:string;success:(v:AuthReply)=>void;fail:(v:AuthReply)=>void})=>void;
};
declare global { interface Window { h5sdk?: {ready:(fn:()=>void)=>void}; tt?: NativeSdk } }

export async function loadSdk(url:string):Promise<void> {
  if (window.h5sdk && window.tt) return;
  if (!url.startsWith("https://")) throw new Error("飞书 SDK 地址无效");
  return new Promise((resolve,reject)=>{
    const script=document.createElement("script");
    const timer=window.setTimeout(()=>{script.remove();reject(new Error("飞书 SDK 加载超时"))},5000);
    script.onload=()=>{clearTimeout(timer);resolve()};
    script.onerror=()=>{clearTimeout(timer);script.remove();reject(new Error("飞书 SDK 加载失败"))};
    script.src=url; document.head.appendChild(script);
  });
}

export function requestCode(sdk:NativeSdk,appID:string):Promise<string> {
  return new Promise((resolve,reject)=>{
    const timer=window.setTimeout(()=>reject(new Error("飞书授权超时")),15000);
    const fail=()=>{clearTimeout(timer);reject(new Error("飞书授权失败"))};
    const success=(reply:AuthReply)=>{if(!reply.code) return fail();clearTimeout(timer);resolve(reply.code)};
    sdk.requestAccess({appID,scopeList:[],success,fail:(reply)=>{
      if (Number(reply.errno)===103) sdk.requestAuthCode({appId:appID,success,fail});
      else fail();
    }});
  });
}
