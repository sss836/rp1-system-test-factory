import { NavLink, Route, Routes } from "react-router-dom";
import { Result } from "antd";
import "./layout.css";
import Roles from "./pages/Roles";
import type {User} from "./feishu/login";

export const entries = [
  ["/", "看板"], ["/work-orders", "工单"], ["/units", "整机"], ["/defects", "不良"],
  ["/stations", "工位"], ["/software", "软件发布"], ["/admin/roles", "角色授权"],
  ["/admin/integration", "集成状态"], ["/admin/audit", "审计"]
] as const;

export default function App({user,onLogout}:{user?:User;onLogout?:()=>void}) {
  const pages=entries.filter(([path])=>!(path.startsWith("/admin/")||path==="/software")||user?.mfg_roles.includes("MFG_ADMIN"));
  return <div className="shell"><header><strong>RP1 量产测试系统</strong><span>{user?.name} {user?.mfg_roles.join("、")} {onLogout&&<button onClick={onLogout}>退出</button>}</span></header>
    <nav aria-label="主导航">{pages.map(([path,name]) =>
      <NavLink key={path} to={path} end={path==="/"}>{name}</NavLink>)}</nav>
    <main><Routes>{pages.map(([path,name]) => <Route key={path} path={path} element={
      <section><h1>{name}</h1>{path==="/admin/roles"?<Roles/>:<Result title="尚未加载业务数据" />}</section>
    }/>)}<Route path="*" element={<Result status="404" title="页面不存在"/>}/></Routes></main></div>;
}
