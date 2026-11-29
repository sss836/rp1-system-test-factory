import { useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import {
  Grid,
  Region,
  Source,
  State,
  StatusTag,
  When,
  useData,
} from "../components/Data";
import { queryString, type Unit, type Listing } from "../api/production";

export function Units() {
  const [params, setParams] = useSearchParams(),
    [cursor, setCursor] = useState("");
  const filters = Object.fromEntries(params),
    query = queryString({ ...filters, cursor });
  const result = useData<Listing<Unit>>("units" + query);
  function update(key: string, v: string) {
    const next = new URLSearchParams(params);
    if (v) next.set(key, v);
    else next.delete(key);
    setCursor("");
    setParams(next, { replace: true });
  }
  return (
    <>
      <div className="filters">
        {(
          [
            ["q", "SN"],
            ["work_order", "工单"],
            ["source_id", "工位"],
            ["model", "机型"],
            ["summary_state", "汇总状态"],
            ["release_state", "放行状态"],
            ["from", "开始日期"],
            ["to", "结束日期"],
          ] as const
        ).map(([k, title]) => (
          <label key={k}>
            {title}
            {["model", "summary_state", "release_state"].includes(k) ? (
              <select
                value={filters[k] ?? ""}
                onChange={(e) => update(k, e.target.value)}
              >
                <option value="">全部</option>
                {(k === "model"
                  ? [
                      ["24轴", "24轴"],
                      ["28轴", "28轴"],
                    ]
                  : k === "summary_state"
                    ? [
                        ["TESTING", "测试中"],
                        ["PENDING_REVIEW", "待审核"],
                        ["HAS_FAIL", "存在不通过项"],
                        ["ALL_PASS", "全部通过"],
                      ]
                    : [
                        ["NOT_RELEASED", "未放行"],
                        ["RELEASE_PENDING", "放行审批中"],
                        ["RELEASED", "已放行"],
                        ["NEEDS_RERELEASE", "需重新放行"],
                      ]
                ).map(([v, n]) => (
                  <option value={v} key={v}>
                    {n}
                  </option>
                ))}
              </select>
            ) : (
              <input
                type={["from", "to"].includes(k) ? "date" : "search"}
                value={
                  filters[k]?.slice(
                    0,
                    ["from", "to"].includes(k) ? 10 : undefined,
                  ) ?? ""
                }
                onChange={(e) =>
                  update(
                    k,
                    e.target.value && ["from", "to"].includes(k)
                      ? e.target.value +
                          (k === "from"
                            ? "T00:00:00+08:00"
                            : "T23:59:59.999999+08:00")
                      : e.target.value,
                  )
                }
              />
            )}
          </label>
        ))}
        <a href={"/api/v1/units/export.csv" + queryString(filters)} download>
          导出 CSV
        </a>
      </div>
      <State query={result}>
        {(data) => (
          <>
            <Grid
              rows={data.items}
              identify={(u) => u.sn}
              columns={[
                {
                  title: "整机 SN",
                  cell: (u) => (
                    <>
                      <Link to={"/units/" + encodeURIComponent(u.sn)}>
                        {u.sn}
                      </Link>{" "}
                      <Source
                        kind={
                          u.simulated || u.includes_simulated
                            ? "simulated"
                            : u.source_kind
                        }
                      />
                    </>
                  ),
                },
                {
                  title: "机型 / 工单",
                  cell: (u) =>
                    [u.model, u.order_no].filter(Boolean).join(" · "),
                },
                {
                  title: "机器人",
                  cell: (u) => (
                    <>
                      {u.robot_id}{" "}
                      {u.binding_state === "CONFLICT" && (
                        <StatusTag value="CONFLICT" />
                      )}
                    </>
                  ),
                },
                {
                  title: "项目进度",
                  cell: (u) => (
                    <div className="segments">
                      {Object.entries(u.latest ?? {}).map(([code, p]) => (
                        <span
                          key={code}
                          title={code + " · " + p.verdict}
                          aria-label={code + " " + p.verdict}
                          data-verdict={p.verdict}
                        />
                      ))}
                    </div>
                  ),
                },
                {
                  title: "汇总",
                  cell: (u) => <StatusTag value={u.summary_state} />,
                },
                {
                  title: "放行",
                  cell: (u) => <StatusTag value={u.release_state} />,
                },
                {
                  title: "最近测试",
                  cell: (u) => <When value={u.last_tested_at} />,
                },
              ]}
            />
            <div className="actions">
              {cursor && (
                <button onClick={() => setCursor("")}>回到首页</button>
              )}
              {data.next_cursor && (
                <button onClick={() => setCursor(data.next_cursor!)}>
                  下一页
                </button>
              )}
            </div>
          </>
        )}
      </State>
    </>
  );
}
export function UnitDetail() {
  const { sn = "" } = useParams(),
    q = useData<Unit>("units/" + encodeURIComponent(sn));
  return (
    <State query={q}>
      {(u) => (
        <>
          <div className="detail-head">
            <h1>{u.sn}</h1>
            <StatusTag value={u.summary_state} />
            <StatusTag value={u.release_state} />
            <Source
              kind={
                u.archives?.some((a) => a.source_kind === "simulated")
                  ? "simulated"
                  : u.source_kind
              }
            />
          </div>
          <p>{[u.model, u.order_no, u.robot_id].filter(Boolean).join(" · ")}</p>
          <Region name="项目进度">
            <Grid
              rows={u.projects ?? []}
              identify={(r) => r.case_code}
              columns={[
                {
                  title: "项目",
                  cell: (r) => r.case_code + " · " + r.test_name,
                },
                { title: "结果", cell: (r) => <StatusTag value={r.verdict} /> },
                {
                  title: "记录",
                  cell: (r) =>
                    r.archive_id ? (
                      <Link to={"/archives/" + r.archive_id}>
                        查看实测与子项
                      </Link>
                    ) : (
                      "—"
                    ),
                },
                { title: "测试时间", cell: (r) => <When value={r.ended_at} /> },
              ]}
            />
          </Region>
          <Region name="提交历史">
            <Grid
              rows={u.archives ?? []}
              identify={(r) => r.id}
              columns={[
                {
                  title: "提交时间",
                  cell: (r) => <When value={r.submitted_at} />,
                },
                {
                  title: "工位",
                  cell: (r) => (
                    <>
                      {r.source_id} <Source kind={r.source_kind} />
                    </>
                  ),
                },
                {
                  title: "审核状态",
                  cell: (r) => <StatusTag value={r.status} />,
                },
                {
                  title: "归档",
                  cell: (r) => (
                    <>
                      <Link to={"/archives/" + r.id}>归档详情</Link> ·{" "}
                      <Link to={"/archives/" + r.id + "/evidence"}>
                        查看证据
                      </Link>
                    </>
                  ),
                },
              ]}
            />
          </Region>
          <Region name="关联不良">
            <Grid
              rows={u.defects ?? []}
              identify={(r) => r.id}
              columns={[
                {
                  title: "现象",
                  cell: (r) => (
                    <Link to={"/defects/" + r.id}>{r.phenomenon}</Link>
                  ),
                },
                { title: "状态", cell: (r) => <StatusTag value={r.state} /> },
              ]}
            />
          </Region>
          <Region name="放行记录">
            <Grid
              rows={u.releases ?? []}
              identify={(r) => r.id}
              columns={[
                { title: "状态", cell: (r) => <StatusTag value={r.status} /> },
                { title: "时间", cell: (r) => <When value={r.created_at} /> },
              ]}
            />
          </Region>
        </>
      )}
    </State>
  );
}
