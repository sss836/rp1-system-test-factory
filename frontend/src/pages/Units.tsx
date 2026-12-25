import { useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import {
  Grid,
  UnitSection,
  Source,
  State,
  StatusTag,
  When,
  useData,
} from "../components/Data";
import {
  queryString,
  type Unit,
  type Listing,
  type Project,
  type Archive,
} from "../api/production";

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
            ["robot_id", "机器人编号"],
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
                      {Object.entries(u.latest ?? {})
                        .filter(
                          ([code]) =>
                            !(u.model === "24轴" && code === "SYS-013") &&
                            !(u.model === "28轴" && code === "SYS-011"),
                        )
                        .sort(([a], [b]) => a.localeCompare(b))
                        .map(([code, p]) => (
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
function Measurements({ project }: { project: Project }) {
  const [expanded, setExpanded] = useState(false);
  const q = useData<Archive>(
    "factory/robot-result-archives/" + project.archive_id,
    expanded,
  );
  return (
    <div className="measurements">
      <button aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        实测摘要与子项
      </button>
      {expanded && (
        <State query={q}>
          {(archive) => (
            <>
              <Source kind={archive.source_kind} required />
              <Grid
                rows={(archive.effective_rows ?? archive.rows).filter(
                  (row) => row.case_code === project.case_code,
                )}
                identify={(row) => row.record_id}
                columns={[
                  { title: "内容", cell: (row) => row.test_name },
                  { title: "记录编号", cell: (row) => row.record_id },
                  { title: "实测", cell: (row) => row.actual_result || "缺失" },
                  {
                    title: "结论",
                    cell: (row) => <StatusTag value={row.verdict} />,
                  },
                ]}
              />
            </>
          )}
        </State>
      )}
    </div>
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
                u.simulated ||
                u.archives?.some((a) => a.source_kind === "simulated")
                  ? "simulated"
                  : u.source_kind
              }
            />
          </div>
          <p>{[u.model, u.order_no, u.robot_id].filter(Boolean).join(" · ")}</p>
          {u.binding_state === "CONFLICT" && <p role="alert">样品绑定冲突，请按来源归档核对机器人编号、SN 和机型。</p>}
          {u.archives?.length && u.binding_state !== "CONFLICT" ? (
            <a download href={"/api/v1/factory/robot-result-archives/" + encodeURIComponent(
              u.archives.find(a => a.source_kind === "real")?.id ?? u.archives[0].id
            ) + "/latest-report.pdf"}>下载最新整机报告 PDF</a>
          ) : null}
          <UnitSection name="项目进度">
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
                      <>
                        <Link to={"/archives/" + r.archive_id}>
                          来源归档 {r.archive_id}
                        </Link>{" "}
                        <Source
                          kind={
                            u.archives?.find((a) => a.id === r.archive_id)
                              ?.source_kind
                          }
                          required
                        />
                        <Measurements project={r} />
                      </>
                    ) : (
                      "—"
                    ),
                },
                { title: "测试时间", cell: (r) => <When value={r.ended_at} /> },
              ]}
            />
          </UnitSection>
          <UnitSection name="提交历史">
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
                  title: "整机报告",
                  cell: (r) => r.report_id ? <>
                    <Link to={"/archives/" + r.id}>r{r.report_revision} · {r.overall}</Link>
                    <div>实际测试人 {r.tester_name}</div>
                    <div>报告提交人 {r.report_uploader}</div>
                  </> : "—",
                },
                {
                  title: "提交账号",
                  cell: (r) => (
                    <span title={r.submitted_by}>
                      {r.submitter_name || r.submitted_by || "未知"}
                    </span>
                  ),
                },
                {
                  title: "审核状态",
                  cell: (r) => <StatusTag value={r.status} />,
                },
                {
                  title: "审批人",
                  cell: (r) => r.review?.approvers?.join("、") || "—",
                },
                {
                  title: "审批意见",
                  cell: (r) => (
                    <>
                      {r.review?.comments?.join("；") || "—"}{" "}
                      {r.review?.applied === false && <span>此决定未生效</span>}
                    </>
                  ),
                },
                {
                  title: "决定时间",
                  cell: (r) => <When value={r.review?.decided_at} />,
                },
                {
                  title: "归档",
                  cell: (r) => (
                    <>
                      <Link to={"/archives/" + r.id}>归档详情</Link> ·{" "}
                      <a
                        download
                        href={
                          "/api/v1/factory/robot-result-archives/" +
                          r.id +
                          "/file"
                        }
                      >
                        查看原始 CSV
                      </a>{" "}
                      ·{" "}
                      <Link to={"/archives/" + r.id + "/evidence"}>
                        查看证据
                      </Link>
                      <p>在飞书审批中查看</p>
                    </>
                  ),
                },
              ]}
            />
          </UnitSection>
          <UnitSection name="关联不良">
            <Grid
              rows={u.defects ?? []}
              identify={(r) => r.id}
              columns={[
                {
                  title: "现象",
                  cell: (r) => (
                    <>
                      <Link to={"/defects/" + r.id}>{r.phenomenon}</Link>{" "}
                      <Source kind={r.source_kind} />
                    </>
                  ),
                },
                { title: "状态", cell: (r) => <StatusTag value={r.state} /> },
              ]}
            />
          </UnitSection>
          <UnitSection name="放行记录">
            <Grid
              rows={u.releases ?? []}
              identify={(r) => r.id}
              columns={[
                {
                  title: "放行时间",
                  cell: (r) => <When value={r.decided_at} />,
                },
                { title: "审批人", cell: (r) => r.approvers.join("、") || "—" },
                {
                  title: "放行依据",
                  cell: (r) =>
                    r.basis.map((b) => (
                      <p key={b.id}>
                        <Link to={"/archives/" + b.id}>
                          {b.id} · 修订 {b.revision}
                        </Link>{" "}
                        <Source
                          kind={
                            u.archives?.find((a) => a.id === b.id)?.source_kind
                          }
                          required
                        />
                      </p>
                    )),
                },
              ]}
            />
          </UnitSection>
        </>
      )}
    </State>
  );
}
