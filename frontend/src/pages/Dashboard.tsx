import { useState } from "react";
import { Chart, Source, State, useData } from "../components/Data";
import { queryString, type Dashboard as Stats } from "../api/production";
import { Link } from "react-router-dom";

function range(period: string) {
  const beijing = new Date(Date.now() + 8 * 3600000),
    day = beijing.toISOString().slice(0, 10);
  if (period === "month") return [day.slice(0, 8) + "01", day];
  if (period === "week")
    beijing.setUTCDate(beijing.getUTCDate() - ((beijing.getUTCDay() + 6) % 7));
  return [beijing.toISOString().slice(0, 10), day];
}
export default function Dashboard() {
  const [period, setPeriod] = useState("week"),
    [from, setFrom] = useState(""),
    [to, setTo] = useState(""),
    [order, setOrder] = useState("");
  const dates = period === "custom" ? [from, to] : range(period);
  const args = {
    from: dates[0] ? dates[0] + "T00:00:00+08:00" : "",
    to: dates[1] ? dates[1] + "T23:59:59.999999+08:00" : "",
    work_order: order,
  };
  const q = useData<Stats>("dashboard" + queryString(args)),
    orders = useData<{ items: { id: string; order_no: string }[] }>(
      "work-orders",
    );
  return (
    <>
      <div className="filters">
        <label>
          统计周期
          <select value={period} onChange={(e) => setPeriod(e.target.value)}>
            <option value="today">今天</option>
            <option value="week">本周</option>
            <option value="month">本月</option>
            <option value="custom">自定义</option>
          </select>
        </label>
        {period === "custom" && (
          <>
            <label>
              开始日期
              <input
                type="date"
                value={from}
                onChange={(e) => setFrom(e.target.value)}
              />
            </label>
            <label>
              结束日期
              <input
                type="date"
                value={to}
                onChange={(e) => setTo(e.target.value)}
              />
            </label>
          </>
        )}
        <label>
          工单
          <select value={order} onChange={(e) => setOrder(e.target.value)}>
            <option value="">全部工单</option>
            {orders.data?.items.map((o) => (
              <option key={o.id} value={o.id}>
                {o.order_no}
              </option>
            ))}
          </select>
        </label>
      </div>
      <State query={q}>
        {(s) => (
          <>
            <Source kind={s.includes_simulated ? "simulated" : ""} />
            <div className="metrics">
              {(
                [
                  ["下线整机", s.throughput, "/units"],
                  [
                    "直通率",
                    s.fpy.rate === null
                      ? "—"
                      : (100 * s.fpy.rate).toFixed(1) + "%",
                    "/units",
                  ],
                  [
                    "待审核",
                    s.pending_review,
                    "/units?summary_state=PENDING_REVIEW",
                  ],
                  [
                    "待放行",
                    s.pending_release,
                    "/units?release_state=RELEASE_PENDING",
                  ],
                  ["在线工位", s.online_stations, "/stations"],
                ] as const
              ).map(([t, n, url]) => (
                <Link
                  key={t}
                  to={url}
                  title={
                    t === "直通率"
                      ? "首次提交即通过的整机数占已完成整机数的比例"
                      : undefined
                  }
                >
                  <span>{t}</span>
                  <strong>{n}</strong>
                </Link>
              ))}
            </div>
            <div className="chart-grid">
              <Chart
                title="项目通过率（%）"
                labels={s.project_pass_rates.map((p) => p.case_code)}
                values={s.project_pass_rates.map((p) =>
                  p.total ? Math.round((p.passed / p.total) * 1000) / 10 : null,
                )}
              />
              <Chart
                horizontal
                title="不良项目分布"
                labels={s.top_defects.map((p) => p.original_id || p.case_code)}
                values={s.top_defects.map((p) => p.count)}
              />
              <Chart
                line
                title="每日下线整机"
                labels={(s.daily_throughput ?? []).map((p) => p.day)}
                values={(s.daily_throughput ?? []).map((p) => p.count)}
              />
            </div>
          </>
        )}
      </State>
    </>
  );
}
