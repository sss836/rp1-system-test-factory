import { NavLink, Route, Routes } from "react-router-dom";
import { Result } from "antd";
import "./layout.css";
import {
  Orders,
  OrderDetail,
  Defects,
  DefectDetail,
  Stations,
} from "./pages/Production";
import Roles from "./pages/Roles";
import Dashboard from "./pages/Dashboard";
import { UnitDetail, Units } from "./pages/Units";
import { ArchiveDetail, Evidence } from "./pages/Archives";
import type { User } from "./feishu/login";

export const entries = [
  ["/", "看板"],
  ["/work-orders", "工单"],
  ["/units", "整机"],
  ["/defects", "不良"],
  ["/stations", "工位"],
  ["/software", "软件发布"],
  ["/admin/roles", "角色授权"],
  ["/admin/integration", "集成状态"],
  ["/admin/audit", "审计"],
] as const;

export default function App({
  user,
  onLogout,
}: {
  user?: User;
  onLogout?: () => void;
}) {
  const admin = !!user?.mfg_roles.includes("MFG_ADMIN");
  const pages = entries.filter(
    ([path]) => !(path.startsWith("/admin/") || path === "/software") || admin,
  );
  const navigation = (path: string, title: string) => (
    <NavLink key={path} to={path} end={path === "/"}>
      {title}
    </NavLink>
  );
  return (
    <div className="shell">
      <header>
        <strong>RP1 量产测试系统</strong>
        <span>
          {user?.name}　{user?.mfg_roles.join("、")}　
          {onLogout && <button onClick={onLogout}>退出</button>}
        </span>
      </header>
      <nav className="wide-nav" aria-label="主导航">
        {pages.map(([p, t]) => navigation(p, t))}
      </nav>
      <nav className="compact-nav" aria-label="移动导航">
        {[
          ["/", "看板"],
          ["/units", "整机"],
          ["/defects", "不良"],
          ["/me", "我的"],
        ].map(([p, t]) => navigation(p, t))}
      </nav>
      <main>
        <Routes>
          <Route
            path="/"
            element={
              <>
                <h1>生产看板</h1>
                <Dashboard />
              </>
            }
          />
          <Route
            path="/units"
            element={
              <>
                <h1>整机</h1>
                <Units />
              </>
            }
          />
          <Route path="/units/:sn" element={<UnitDetail />} />
          <Route path="/archives/:id" element={<ArchiveDetail />} />
          <Route path="/archives/:id/evidence" element={<Evidence />} />
          <Route
            path="/work-orders"
            element={
              <Orders
                canEdit={admin || !!user?.mfg_roles.includes("MFG_PLANNER")}
              />
            }
          />
          <Route
            path="/work-orders/:id"
            element={
              <OrderDetail
                canEdit={admin || !!user?.mfg_roles.includes("MFG_PLANNER")}
              />
            }
          />
          <Route
            path="/defects"
            element={
              <Defects
                canEdit={admin || !!user?.mfg_roles.includes("MFG_QA")}
              />
            }
          />
          <Route
            path="/defects/:id"
            element={
              <DefectDetail
                canEdit={admin || !!user?.mfg_roles.includes("MFG_QA")}
              />
            }
          />
          <Route path="/stations" element={<Stations />} />
          {admin && (
            <Route
              path="/admin/roles"
              element={
                <>
                  <h1>角色授权</h1>
                  <Roles />
                </>
              }
            />
          )}
          {pages
            .filter(
              ([p]) =>
                ![
                  "/",
                  "/units",
                  "/admin/roles",
                  "/work-orders",
                  "/defects",
                  "/stations",
                ].includes(p),
            )
            .map(([p, t]) => (
              <Route
                path={p}
                key={p}
                element={
                  <>
                    <h1>{t}</h1>
                    <Result title="尚未加载业务数据" />
                  </>
                }
              />
            ))}
          <Route
            path="/me"
            element={
              <>
                <h1>{user?.name || "我的"}</h1>
                <div className="mobile-menu">
                  {pages.map(([p, t]) => navigation(p, t))}
                </div>
              </>
            }
          />
          <Route
            path="*"
            element={
              <Result status="404" title="页面不存在或当前账号没有权限" />
            }
          />
        </Routes>
      </main>
    </div>
  );
}
