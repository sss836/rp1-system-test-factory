import { useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { jsonWrite } from "../api/production";
import { Link, useParams } from "react-router-dom";
import {
  Grid,
  Region,
  Source,
  State,
  StatusTag,
  When,
  useData,
  useMobile,
} from "../components/Data";
import { TraceHistory, SegmentStatistics } from "./EvidenceData";
import type { Archive } from "../api/production";

const columns = [
  "记录编号",
  "上位机编号",
  "样品编号",
  "机型",
  "测试体系",
  "测试分类",
  "记录层级",
  "测试项目编号",
  "原始检查ID",
  "测试内容",
  "开始时间",
  "结束时间",
  "测试人员",
  "实际结果",
  "通过标准",
  "是否通过",
  "备注",
];
const apiBase = "factory/robot-result-archives/";
const reportLabels: Record<string,string> = {PENDING:"生成中", RENDERED:"已生成", FAILED:"生成失败"};
const messageLabels: Record<string,string> = {WAITING_REPORT:"等待报告",REPORT_FAILED:"报告失败，未发送",
  QUEUED:"排队中", SENDING:"发送中",SENT:"已送达", FAILED:"发送失败",UNCONFIGURED:"未配置群"};
const releaseLabels: Record<string,string> = {NOT_RELEASED:"未放行",RELEASE_PENDING:"放行待审",
  RELEASED:"已放行",NEEDS_RERELEASE:"需重新放行"};

function FrozenReport({row,canTrace}:{row: Archive; canTrace: boolean}) {
  if (!row.report_id) return null;
  const url = "/api/v1/factory/robot-ledgers/" + encodeURIComponent(row.serial_number)
    + "/reports/" + encodeURIComponent(row.report_id);
  return <Region name={"整机报告 · " + row.cycle_id + " · r" + row.report_revision}>
    <p>实际测试人 {row.tester_name} · 报告提交人 {row.report_uploader} · 提交账号 {row.submitter_name || row.submitted_by}</p>
    <p>测试结论 {row.overall} · PDF {reportLabels[row.report_state ?? ""] ?? "未知"} · 飞书 {messageLabels[row.notification?.state ?? ""] ?? "未知"}
      {" · "}{releaseLabels[row.release_state ?? ""] ?? "放行状态未知"}</p>
    {Object.entries(row.wireless_links ?? {}).map(([code, link]) =>
      <p key={code} title={link.measurement_id}>{code} · {link.verdict ?? link.reason} {link.saved}</p>)}
    {row.evidence_state === "READY" && <p>已冻结 {row.snapshot_count} 份原件快照</p>}
    {row.report_state === "RENDERED" && <div className="actions">
      <a download href={url + ".pdf"}>下载本次整机报告 PDF</a>
      {canTrace && <a download href={url + "/trace.zip"}>下载本次追溯包</a>}
    </div>}
  </Region>;
}

function RetryPdf({row}:{row:Archive}) {
  const cache = useQueryClient();
  const [reason, setReason] = useState("");
  const retry = useMutation({
    mutationFn: () => api("/api/v1/factory/robot-ledgers/reports/" + encodeURIComponent(row.report_id!) + "/retry-render",
      jsonWrite("POST", {reason: reason.trim()})),
    onSuccess: () => cache.invalidateQueries({queryKey: [apiBase + encodeURIComponent(row.id)]}),
  });
  return <form className="actions" onSubmit={e => { e.preventDefault(); retry.mutate(); }}>
    <label>重试原因 <input required minLength={2} maxLength={500} value={reason} onChange={e=>setReason(e.target.value)} /></label>
    <button disabled={retry.isPending || reason.trim().length<2}>用本次冻结记录重新生成 PDF</button>
    {retry.error && <span role="alert">{retry.error.message}</span>}
  </form>;
}

export function ArchiveDetail({canTrace=false,canRetry=false}={}) {
  const { id = "" } = useParams(),
    q = useData<Archive>(apiBase + encodeURIComponent(id));
  const [level, setLevel] = useState(""),
    [verdict, setVerdict] = useState(""),
    [onlyUploaded, setOnlyUploaded] = useState(false);
  return (
    <State query={q}>
      {(r) => (
        <>
          <h1>归档详情</h1>
          {r.submission_mode === "partial" && <p>本次上传 {r.rows.length} 行，审核快照共 {r.effective_rows?.length} 行。</p>}
          <p>
            <Link to={"/units/" + encodeURIComponent(r.serial_number)}>
              {r.serial_number}
            </Link>{" "}
            · {r.robot_id} · {r.model} · {r.source_id} <Source kind={r.source_kind} required />
          </p>
          <p>
            <StatusTag value={r.status} /> <When value={r.submitted_at} /> ·{" "}
            {r.trace_sha256 ? "已关联追溯清单" : "尚未关联追溯清单"}
          </p>
          <FrozenReport row={r} canTrace={canTrace} />
          {canRetry && r.report_id && r.report_state === "FAILED" && <RetryPdf row={r} />}
          {r.report_state === "PENDING" && <button disabled={q.isFetching} onClick={()=>void q.refetch()}>刷新报告状态</button>}
          {r.review && (
            <Region name="审核记录">
              <p>
                审批人 {r.review.approvers?.join("、") || "—"} · 意见{" "}
                {r.review.comments?.join("；") || "—"}{" "}
                <When value={r.review.decided_at} />
              </p>
              {r.review.applied === false && <p>此决定未生效</p>}
              <p>在飞书审批中查看</p>
            </Region>
          )}
          <div className="actions">
            <a
              download
              href={"/api/v1/" + apiBase + encodeURIComponent(id) + "/file"}
            >
              下载原始 CSV
            </a>
            {!r.report_id && <a download href={"/api/v1/" + apiBase + encodeURIComponent(id) + "/latest-report.pdf"}>
              下载该样品最新整机报告 PDF
            </a>}
            <Link to={"/archives/" + id + "/evidence"}>查看证据</Link>
          </div>
          <div className="filters">
            {r.effective_rows && <label>显示范围
              <select value={onlyUploaded ? "upload" : "snapshot"} onChange={e => setOnlyUploaded(e.target.value === "upload")}>
                <option value="snapshot">本次审核的合并快照</option>
                <option value="upload">仅本次上传的行</option>
              </select>
            </label>}
            {["记录层级", "结论"].map((name, i) => {
              const opts = i
                ? ["通过", "不通过", "中断", "待复核", "未测试", "不适用"]
                : ["项目", "子项"];
              return (
                <label key={name}>
                  {name}
                  <select
                    value={i ? verdict : level}
                    onChange={(e) =>
                      (i ? setVerdict : setLevel)(e.target.value)
                    }
                  >
                    <option value="">全部</option>
                    {opts.map((x) => (
                      <option key={x}>{x}</option>
                    ))}
                  </select>
                </label>
              );
            })}
          </div>
          <Grid
            rows={(r.effective_rows ?? r.rows).filter(
              (row) =>
                (!onlyUploaded || row.source_archive_id === id) &&
                (!level || row.level === level) &&
                (!verdict || row.verdict === verdict),
            )}
            identify={(row, i) => String(row.id ?? i)}
            columns={[...(r.effective_rows ? [{
              title: "行来源",
              cell: (row: Archive["rows"][number]) => <><Link to={"/archives/" + row.source_archive_id}>
                {row.source_archive_id === id ? "本次上传" : "原始归档"}
              </Link>{" · "}{row.submitter_name || row.submitted_by}</>,
            }] : []), ...columns.map((title, i) => ({
              title,
              cell: (row: Archive["rows"][number]) =>
                i === 15 ? (
                  <StatusTag value={row.verdict} />
                ) : (
                  row.cells[i] || "—"
                ),
            }))]}
          />
        </>
      )}
    </State>
  );
}
type FileItem = {
  path: string;
  kind: string;
  bytes: number;
  source_kind: string;
};
const kindNames: Record<string, string> = {
  report_pdf: "测试报告",
  trace: "修改历史",
  board_report: "主控自检",
  motor_receipt: "电机回执",
  soc_screenshot: "换电截图",
  dexhand_capture: "灵巧手",
  calibration_check: "标定检查",
  segment_manifest: "运动记录",
  segment_key_summary: "运动统计",
  segment_sqlite: "原始数据",
};
function JsonFile({ url, file }: { url: string; file: FileItem }) {
  const mobile = useMobile();
  const q = useQuery<unknown>({
    queryKey: ["preview", url],
    enabled: !mobile,
    retry: false,
    queryFn: async () => {
      if (file.bytes > 8 * 1024 * 1024)
        throw new Error("文件超过在线预览范围，请下载查看");
      const res = await fetch(url, { credentials: "include" });
      if (!res.ok) {
        const problem = await res.json().catch(() => ({}));
        throw new Error(
          [problem.error?.message || "读取失败", problem.error?.incident]
            .filter(Boolean)
            .join(" · "),
        );
      }
      return res.json();
    },
  });
  if (mobile) return <p>请在电脑上查看此类证据</p>;
  return (
    <State query={q}>
      {(v) => (
        <>
          {file.kind === "trace" && <TraceHistory value={v} />}
          {file.kind === "segment_key_summary" && (
            <SegmentStatistics value={v} />
          )}
          <details open={!["trace", "segment_key_summary"].includes(file.kind)}>
            <summary>JSON 原文</summary>
            <pre>{JSON.stringify(v, null, 2)}</pre>
          </details>
        </>
      )}
    </State>
  );
}
function Manifest({ eid }: { eid: string }) {
  const base = "factory/evidence/" + encodeURIComponent(eid),
    q = useData<{ files: FileItem[] }>(base + "/manifest"),
    [selected, select] = useState("");
  return (
    <State query={q}>
      {(m) => {
        const file = m.files.find((f) => f.path === selected) ?? m.files[0];
        if (!file) return <p>证据包中没有文件</p>;
        const url =
          "/api/v1/" +
          base +
          "/files/" +
          file.path.split("/").map(encodeURIComponent).join("/");
        return (
          <div className="evidence">
            <aside>
              {[...new Set(m.files.map((f) => f.kind))].map((k) => (
                <details key={k} open>
                  <summary>{kindNames[k] ?? k}</summary>
                  {m.files
                    .filter((f) => f.kind === k)
                    .map((f) => (
                      <button
                        key={f.path}
                        aria-pressed={f.path === file.path}
                        onClick={() => select(f.path)}
                      >
                        {f.path} <Source kind={f.source_kind} />
                      </button>
                    ))}
                </details>
              ))}
            </aside>
            <section>
              <p>
                {file.path} · {file.bytes.toLocaleString()} B　
                <Source kind={file.source_kind} required />{" "}
                <a href={url} download>
                  下载
                </a>
              </p>
              {file.path.toLowerCase().endsWith(".pdf") ? (
                <iframe title={file.path} src={url} />
              ) : file.path.toLowerCase().endsWith(".png") ? (
                <img src={url} alt={file.path} />
              ) : file.path.toLowerCase().endsWith(".json") ? (
                <JsonFile url={url} file={file} />
              ) : (
                <p>
                  <span className="desktop-json">下载后查看原始文件</span>
                  <span className="mobile-note">请在电脑上查看此类证据</span>
                </p>
              )}
            </section>
          </div>
        );
      }}
    </State>
  );
}
export function Evidence({canTrace=false}={}) {
  const { id = "" } = useParams(),
    q = useData<Archive>(apiBase + encodeURIComponent(id));
  return (
    <>
      <h1>归档证据</h1>
      <Link to={"/archives/" + id}>归档详情</Link>
      <State query={q}>
        {(r) => (
          <>
            <Source kind={r.source_kind} />
            <FrozenReport row={r} canTrace={canTrace} />
            {r.evidence.length ? (
              r.evidence.map((e) => (
                <Region key={e.id} name={"证据包 · " + e.id.slice(0, 8)}>
                  {e.state === "READY" ? (
                    <Manifest eid={e.id} />
                  ) : (
                    <p>
                      <StatusTag value={e.state} /> {e.received_bytes} /{" "}
                      {e.bundle_bytes} B
                    </p>
                  )}
                </Region>
              ))
            ) : (
              !r.report_id && <p>暂无证据包</p>
            )}
          </>
        )}
      </State>
    </>
  );
}
