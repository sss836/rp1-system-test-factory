import { useEffect, useRef, useSyncExternalStore, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Empty, Spin, Tag } from "antd";
import { api } from "../api/client";

export function useData<T>(path: string, enabled = true) {
  return useQuery<T>({
    queryKey: [path],
    queryFn: () => api<T>("/api/v1/" + path),
    enabled,
    retry: false,
  });
}
export function State<T>({
  query,
  children,
}: {
  query: { data?: T; error: Error | null; isPending: boolean };
  children: (v: T) => ReactNode;
}) {
  if (query.error)
    return <Alert role="alert" type="error" message={query.error.message} />;
  if (query.isPending) return <Spin aria-label="正在读取" />;
  if (query.data === undefined) return <Empty description="暂无记录" />;
  return <>{children(query.data)}</>;
}
const states: Record<string, string> = {
  PENDING: "待审核",
  APPROVED: "已审核",
  REJECTED: "已驳回",
  SUPERSEDED: "已被新提交替代",
  NOT_RELEASED: "未放行",
  RELEASE_PENDING: "放行审批中",
  RELEASED: "已放行",
  NEEDS_RERELEASE: "需重新放行",
  ALL_PASS: "全部通过",
  HAS_FAIL: "存在不通过项",
  TESTING: "测试中",
  PENDING_REVIEW: "待审核",
  CONFLICT: "编号冲突",
  OK: "已绑定",
  UNBOUND: "未绑定",
  READY: "证据就绪",
  RECEIVING: "上传中",
  VALIDATING: "校验中",
  PENDING_CREATE: "等待创建",
  DRAFT: "草稿",
  OPEN: "进行中",
  CLOSED: "已关闭",
  FAILED: "失败",
  CANCELED: "已撤销",
  DISCARDED: "已放弃",
  CONFIRMED: "已确认",
};
export function StatusTag({ value }: { value?: string }) {
  const label = states[value ?? ""] ?? value ?? "未知";
  const color = [
    "已审核",
    "已放行",
    "全部通过",
    "通过",
    "已确认",
    "证据就绪",
  ].includes(label)
    ? "green"
    : ["已驳回", "不通过", "失败", "存在不通过项", "编号冲突"].includes(label)
      ? "red"
      : ["待审核", "待复核", "中断", "放行审批中", "需重新放行"].includes(label)
        ? "orange"
        : "default";
  return (
    <Tag color={color} data-status={value}>
      {label}
    </Tag>
  );
}
export function Source({
  kind,
  required,
}: {
  kind?: string | null;
  required?: boolean;
}) {
  if (kind === "simulated") return <Tag color="purple">模拟数据</Tag>;
  if (kind === "real") return <Tag>实机来源</Tag>;
  return required ? <Tag>{kind || "来源未知"}</Tag> : null;
}
export function When({ value }: { value?: string | null }) {
  if (!value || Number.isNaN(Date.parse(value))) return <>—</>;
  return (
    <time title={value} dateTime={value}>
      {new Date(value).toLocaleString("sv-SE", {
        timeZone: "Asia/Shanghai",
        hour12: false,
      })}
    </time>
  );
}
type Column<T> = { title: string; cell: (row: T) => ReactNode };
export function Grid<T>({
  rows,
  columns,
  identify,
}: {
  rows: T[];
  columns: Column<T>[];
  identify: (row: T, index: number) => string;
}) {
  if (!rows.length) return <Empty description="暂无记录" />;
  return (
    <div className="table-scroll">
      <table>
        <thead>
          <tr>
            {columns.map((c) => (
              <th key={c.title}>{c.title}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={identify(r, i)}>
              {columns.map((c) => (
                <td key={c.title} data-label={c.title}>
                  {c.cell(r)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
const mobileQuery = "(max-width: 767px)";
function listenToWidth(update: () => void) {
  const media = window.matchMedia?.(mobileQuery);
  media?.addEventListener("change", update);
  return () => media?.removeEventListener("change", update);
}
export function useMobile() {
  return useSyncExternalStore(
    listenToWidth,
    () => window.matchMedia?.(mobileQuery)?.matches ?? false,
  );
}

type RegionProps = { name: string; children: ReactNode };
export function UnitSection({ name, children }: RegionProps) {
  if (useMobile())
    return (
      <details className="panel mobile-section">
        <summary>{name}</summary>
        {children}
      </details>
    );
  return <Region name={name}>{children}</Region>;
}
export function Region({ name, children }: RegionProps) {
  return (
    <section className="panel">
      <h2>{name}</h2>
      {children}
    </section>
  );
}
export function Chart({
  title,
  labels,
  values,
  line = false,
  horizontal = false,
  elapsed = false,
}: {
  title: string;
  labels: string[];
  values: (number | null)[];
  line?: boolean;
  horizontal?: boolean;
  elapsed?: boolean;
}) {
  const div = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!div.current || !values.length) return;
    let disposed = false,
      cleanup: (() => void) | undefined;
    void import("./chartEngine").then(({ mount }) => {
      if (!disposed && div.current)
        cleanup = mount(
          div.current,
          title,
          labels,
          values,
          line,
          horizontal,
          elapsed,
        );
    });
    return () => {
      disposed = true;
      cleanup?.();
    };
  }, [labels, values, title, line, horizontal, elapsed]);
  return (
    <Region name={title}>
      {values.length ? (
        <>
          <div ref={div} className="chart" role="img" aria-label={title} />
          <details>
            <summary>查看图表数据</summary>
            <ul>
              {labels.map((v, i) => (
                <li key={i}>
                  {v}
                  {elapsed && " 秒"}　{values[i] ?? "缺失"}
                </li>
              ))}
            </ul>
          </details>
        </>
      ) : (
        <Empty description="当前范围暂无统计" />
      )}
    </Region>
  );
}
