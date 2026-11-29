import { useState, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { Alert, Button, Modal } from "antd";
import { api } from "../api/client";
import {
  jsonWrite,
  queryString,
  type Defect,
  type Listing,
} from "../api/production";
import {
  Grid,
  Region,
  Source,
  State,
  StatusTag,
  When,
  useData,
} from "../components/Data";

type Order = {
  id: string;
  order_no: string;
  model: string;
  status: string;
  planned_qty: number;
  planned_date?: string;
  note?: string;
  progress?: {
    planned: number;
    tested: number;
    reviewed: number;
    released: number;
  };
  plan_sns?: { sn: string; model: string; imported_at: string }[];
};
type Preview = {
  id: string;
  total: number;
  accepted: number;
  preview: { row: number; sn: string; accepted: boolean; reason?: string }[];
};
function formValues(e: FormEvent<HTMLFormElement>) {
  e.preventDefault();
  return Object.fromEntries(new FormData(e.currentTarget)) as Record<
    string,
    string
  >;
}
function Failure({ error }: { error: Error | null }) {
  return error ? (
    <Alert role="alert" type="error" message={error.message} />
  ) : null;
}

export function Orders({ canEdit }: { canEdit: boolean }) {
  const q = useData<Listing<Order>>("work-orders"),
    cache = useQueryClient(),
    [adding, open] = useState(false);
  const create = useMutation({
    mutationFn: (values: Record<string, string>) =>
      api(
        "/api/v1/work-orders",
        jsonWrite("POST", {
          ...values,
          planned_qty: Number(values.planned_qty),
          planned_date: values.planned_date || null,
        }),
      ),
    onSuccess: () => {
      open(false);
      void cache.invalidateQueries({ queryKey: ["work-orders"] });
    },
  });
  return (
    <>
      <div className="detail-head">
        <h1>工单</h1>
        {canEdit && (
          <Button type="primary" onClick={() => open(true)}>
            新建工单
          </Button>
        )}
      </div>
      <State query={q}>
        {(v) => (
          <Grid
            rows={v.items}
            identify={(r) => r.id}
            columns={[
              {
                title: "工单编号",
                cell: (r) => (
                  <Link to={"/work-orders/" + r.id}>{r.order_no}</Link>
                ),
              },
              { title: "机型", cell: (r) => r.model },
              { title: "计划数", cell: (r) => r.planned_qty },
              { title: "计划日期", cell: (r) => r.planned_date || "—" },
              { title: "状态", cell: (r) => <StatusTag value={r.status} /> },
            ]}
          />
        )}
      </State>
      <Modal
        title="新建工单"
        open={adding}
        footer={null}
        onCancel={() => open(false)}
      >
        <form
          onSubmit={(e) => create.mutate(formValues(e))}
          className="form-stack"
        >
          <label className="form-field">
            工单编号
            <input required name="order_no" maxLength={100} />
          </label>
          <label className="form-field">
            机型
            <select name="model">
              <option>24轴</option>
              <option>28轴</option>
            </select>
          </label>
          <label className="form-field">
            计划数
            <input
              required
              name="planned_qty"
              type="number"
              min={1}
              max={10000000}
            />
          </label>
          <label className="form-field">
            计划日期
            <input type="date" name="planned_date" />
          </label>
          <label className="form-field">
            备注
            <textarea name="note" />
          </label>
          <Failure error={create.error} />
          <Button htmlType="submit" type="primary" loading={create.isPending}>
            保存工单
          </Button>
        </form>
      </Modal>
    </>
  );
}
function Import({ id }: { id: string }) {
  const [file, select] = useState<File>(),
    [batch, setBatch] = useState<Preview>(),
    [msg, notice] = useState(""),
    cache = useQueryClient();
  const preview = useMutation({
    mutationFn: () => {
      const data = new FormData();
      data.append("file", file!);
      return api<Preview>("/api/v1/work-orders/" + id + "/sn-import", {
        method: "POST",
        headers: { "Idempotency-Key": crypto.randomUUID() },
        body: data,
      });
    },
    onSuccess: (b) => {
      setBatch(b);
      notice("");
    },
  });
  const finish = useMutation({
    mutationFn: (action: "confirm" | "discard") =>
      api(
        "/api/v1/sn-import-batches/" + batch!.id + "/" + action,
        jsonWrite("POST", {}),
      ),
    onSuccess: (_, action) => {
      notice(action === "confirm" ? "导入已确认" : "已放弃此批次");
      setBatch(undefined);
      void cache.invalidateQueries({ queryKey: ["work-orders/" + id] });
    },
  });
  return (
    <Region name="SN 计划导入">
      <div className="filters">
        <label>
          选择 CSV 或 XLSX
          <input
            type="file"
            accept=".csv,.xlsx"
            disabled={!!batch || preview.isPending}
            onChange={(e) => select(e.target.files?.[0])}
          />
        </label>
        <Button
          disabled={!file || !!batch}
          loading={preview.isPending}
          onClick={() => preview.mutate()}
        >
          预览导入
        </Button>
      </div>
      <Failure error={preview.error || finish.error} />
      {msg && <p role="status">{msg}</p>}
      {batch && (
        <>
          <p>
            共 {batch.total} 行，可导入 {batch.accepted} 行
          </p>
          <Grid
            rows={batch.preview}
            identify={(r) => String(r.row)}
            columns={[
              { title: "行", cell: (r) => r.row },
              { title: "SN", cell: (r) => r.sn },
              {
                title: "校验结果",
                cell: (r) => (r.accepted ? "接受" : r.reason || "拒绝"),
              },
            ]}
          />
          <div className="actions">
            <Button
              type="primary"
              disabled={!batch.accepted}
              loading={finish.isPending}
              onClick={() => finish.mutate("confirm")}
            >
              确认导入
            </Button>
            <Button
              disabled={finish.isPending}
              onClick={() => finish.mutate("discard")}
            >
              放弃本批次
            </Button>
          </div>
        </>
      )}
    </Region>
  );
}
export function OrderDetail({ canEdit }: { canEdit: boolean }) {
  const { id = "" } = useParams(),
    q = useData<Order>("work-orders/" + encodeURIComponent(id));
  return (
    <State query={q}>
      {(o) => (
        <>
          <h1>{o.order_no}</h1>
          <p>
            {o.model} · 目标 {o.planned_qty} 台 · {o.note}{" "}
            <StatusTag value={o.status} />
          </p>
          <div className="metrics">
            {[
              ["已排产", o.progress?.planned],
              ["已测", o.progress?.tested],
              ["已审", o.progress?.reviewed],
              ["已放行", o.progress?.released],
            ].map(([t, n]) => (
              <div className="panel" key={t}>
                <small>{t}</small>
                <h2>{n ?? "—"}</h2>
              </div>
            ))}
          </div>
          {canEdit && o.status === "OPEN" && <Import key={id} id={id} />}
          <Region name="已导入计划">
            <Grid
              rows={o.plan_sns ?? []}
              identify={(r) => r.sn}
              columns={[
                { title: "SN", cell: (r) => r.sn },
                { title: "机型", cell: (r) => r.model },
                {
                  title: "导入时间",
                  cell: (r) => <When value={r.imported_at} />,
                },
              ]}
            />
          </Region>
        </>
      )}
    </State>
  );
}
const choices: Record<string, string> = {
  REWORK: "返工",
  RETEST: "复测",
  SCRAP: "报废",
  CONCESSION: "让步接收",
};
export function Defects({ canEdit }: { canEdit: boolean }) {
  const [sn, setSn] = useState(""),
    [dept, setDept] = useState(""),
    [state, setState] = useState(""),
    [adding, open] = useState(false),
    cache = useQueryClient();
  const path = "defects" + queryString({ sn, owner_dept: dept, state }),
    q = useData<Listing<Defect>>(path);
  const create = useMutation({
    mutationFn: (data: Record<string, string>) =>
      api("/api/v1/defects", jsonWrite("POST", data)),
    onSuccess: () => {
      open(false);
      void cache.invalidateQueries({ queryKey: [path] });
    },
  });
  return (
    <>
      <div className="detail-head">
        <h1>不良管理</h1>
        {canEdit && <Button onClick={() => open(true)}>新建不良单</Button>}
      </div>
      <div className="filters">
        <label>
          SN
          <input value={sn} onChange={(e) => setSn(e.target.value)} />
        </label>
        <label>
          责任部门
          <input value={dept} onChange={(e) => setDept(e.target.value)} />
        </label>
        <label>
          状态
          <select value={state} onChange={(e) => setState(e.target.value)}>
            <option value="">全部</option>
            <option value="DRAFT">草稿</option>
            <option value="OPEN">进行中</option>
            <option value="CLOSED">已关闭</option>
          </select>
        </label>
      </div>
      <State query={q}>
        {(v) => (
          <Grid
            rows={v.items}
            identify={(r) => r.id}
            columns={[
              {
                title: "现象",
                cell: (r) => (
                  <Link to={"/defects/" + r.id}>{r.phenomenon}</Link>
                ),
              },
              {
                title: "SN",
                cell: (r) => (
                  <>
                    {r.sn} <Source kind={r.source_kind} />
                  </>
                ),
              },
              { title: "责任部门", cell: (r) => r.owner_dept || "—" },
              { title: "状态", cell: (r) => <StatusTag value={r.state} /> },
            ]}
          />
        )}
      </State>
      <Modal
        open={adding}
        title="新建不良单"
        footer={null}
        onCancel={() => open(false)}
      >
        <form
          className="form-stack"
          onSubmit={(e) => create.mutate(formValues(e))}
        >
          <label className="form-field">
            整机 SN
            <input required name="sn" />
          </label>
          <label className="form-field">
            不良现象
            <textarea required name="phenomenon" />
          </label>
          <label className="form-field">
            责任部门
            <input name="owner_dept" />
          </label>
          <Failure error={create.error} />
          <Button htmlType="submit" loading={create.isPending}>
            保存不良单
          </Button>
        </form>
      </Modal>
    </>
  );
}
function DefectForm({ r, onSaved }: { r: Defect; onSaved: () => void }) {
  const [state, set] = useState(r.state),
    [disp, choose] = useState(r.disposition ?? "");
  const m = useMutation({
    mutationFn: (data: Record<string, string>) =>
      api(
        "/api/v1/defects/" + r.id,
        jsonWrite("PATCH", { ...data, disposition: disp || null, state }),
      ),
    onSuccess: onSaved,
  });
  return (
    <form className="form-stack" onSubmit={(e) => m.mutate(formValues(e))}>
      <label className="form-field">
        现象
        <textarea name="phenomenon" defaultValue={r.phenomenon} required />
      </label>
      <label className="form-field">
        原因
        <textarea name="cause" defaultValue={r.cause} />
      </label>
      <label className="form-field">
        责任部门
        <input name="owner_dept" defaultValue={r.owner_dept} />
      </label>
      <label className="form-field">
        处理状态
        <select value={state} onChange={(e) => set(e.target.value)}>
          <option value="DRAFT" disabled={r.state !== "DRAFT"}>
            草稿
          </option>
          <option value="OPEN">进行中</option>
          <option value="CLOSED" disabled={r.state === "DRAFT"}>
            已关闭
          </option>
        </select>
      </label>
      <label className="form-field">
        处置方式
        <select
          value={disp}
          onChange={(e) => choose(e.target.value)}
          required={state === "CLOSED"}
        >
          <option value="">请选择</option>
          {Object.entries(choices).map(([v, n]) => (
            <option value={v} key={v}>
              {n}
            </option>
          ))}
        </select>
      </label>
      <Failure error={m.error} />
      <Button
        htmlType="submit"
        disabled={state === "CLOSED" && !disp}
        loading={m.isPending}
      >
        保存处置
      </Button>
    </form>
  );
}
export function DefectDetail({ canEdit }: { canEdit: boolean }) {
  const { id = "" } = useParams(),
    q = useData<Defect>("defects/" + id);
  return (
    <State query={q}>
      {(r) => (
        <>
          <h1>不良详情</h1>
          <p>
            <Link to={"/units/" + encodeURIComponent(r.sn)}>{r.sn}</Link>　
            <StatusTag value={r.state} />　<Source kind={r.source_kind} />
          </p>
          {r.archive_id && (
            <Link to={"/archives/" + r.archive_id}>
              查看关联归档
              {r.row_keys?.length ? " · " + r.row_keys.join("、") : ""}
            </Link>
          )}
          <Region name="处置">
            {canEdit && r.state !== "CLOSED" ? (
              <DefectForm
                key={r.id + r.state}
                r={r}
                onSaved={() => {
                  void q.refetch();
                }}
              />
            ) : (
              <p>
                {[
                  r.phenomenon,
                  r.cause,
                  choices[r.disposition ?? ""],
                  r.owner_dept,
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </p>
            )}
          </Region>
          <Region name="修改历史">
            <Grid
              rows={r.history ?? []}
              identify={(_, i) => String(i)}
              columns={[
                {
                  title: "时间",
                  cell: (h) => <When value={String(h.at ?? "")} />,
                },
                {
                  title: "修改内容",
                  cell: (h) => <pre>{JSON.stringify(h.change, null, 2)}</pre>,
                },
              ]}
            />
          </Region>
        </>
      )}
    </State>
  );
}
type Station = {
  source_id: string;
  name: string;
  last_presence?: { source_kind?: string } | null;
  online: boolean;
  last_seen_at?: string;
  software_version?: string;
  below_minimum?: boolean;
  today_submissions: number;
  pending_reviews: number;
};
export function Stations() {
  const q = useData<Listing<Station>>("factory/stations");
  return (
    <>
      <h1>工位</h1>
      <State query={q}>
        {(v) => (
          <Grid
            rows={v.items}
            identify={(r) => r.source_id}
            columns={[
              { title: "工位", cell: (r) => <>{r.name || r.source_id} <Source kind={r.last_presence?.source_kind} /></> },
              { title: "编号", cell: (r) => r.source_id },
              { title: "连接", cell: (r) => (r.online ? "在线" : "离线") },
              {
                title: "软件版本",
                cell: (r) => (
                  <span className={r.below_minimum ? "invalid" : ""}>
                    {r.software_version || "未知"}{" "}
                    {r.below_minimum ? "低于最低版本" : ""}
                  </span>
                ),
              },
              {
                title: "最近上报",
                cell: (r) => <When value={r.last_seen_at} />,
              },
              { title: "今日提交", cell: (r) => r.today_submissions },
              { title: "待审核", cell: (r) => r.pending_reviews },
            ]}
          />
        )}
      </State>
    </>
  );
}
