import { useState, type FormEvent } from "react";
import { useMutation } from "@tanstack/react-query";
import { Alert, Button, Modal } from "antd";
import { api } from "../api/client";
import { queryString, jsonWrite, type Listing } from "../api/production";
import {
  Grid,
  Region,
  State,
  StatusTag,
  When,
  useData,
} from "../components/Data";

type Release = {
  release_id: string;
  product: string;
  version: string;
  architecture: string;
  revoked_at?: string;
  notes?: string;
  published_at: string;
};
type Policy = {
  min_supported_version?: string;
  updated_at?: string;
  reason?: string;
};
type Releases = Listing<Release> & {
  min_supported_version?: string;
  policy_history?: Policy[];
};
async function upload(files: FormData, progress: (n: number) => void) {
  const chosen = files.get("manifest"),
    sig = files.get("signature"),
    deb = files.get("package");
  if (
    !(chosen instanceof File) ||
    chosen.size > 1024 * 1024 ||
    (sig instanceof File && sig.size > 4096) ||
    !(deb instanceof File) ||
    !deb.size ||
    deb.size > 512 * 1024 ** 2
  )
    throw new Error("请核对清单、签名和不超过 512 MiB 的 DEB 文件");
  const form = new FormData();
  const raw = await chosen.text();
  let envelope;
  try { envelope = JSON.parse(raw); } catch { throw new Error("清单须为有效 JSON"); }
  const signature = sig instanceof File && sig.size ? (await sig.text()).trim() : envelope?.signature;
  if (typeof signature !== "string" || !signature) throw new Error("请选择带签名的清单，或提供独立签名文件");
  form.set("manifest", raw);
  form.set("signature", signature);
  form.set("package", deb);
  return new Promise<void>((resolve, reject) => {
    const req = new XMLHttpRequest();
    req.open("POST", "/api/v1/hmi/updates/releases");
    req.withCredentials = true;
    const csrf = document.cookie
      .split("; ")
      .find((v) => v.startsWith("rp1_csrf="))
      ?.slice(9);
    if (csrf) req.setRequestHeader("X-CSRF-Token", decodeURIComponent(csrf));
    req.setRequestHeader("Idempotency-Key", crypto.randomUUID());
    req.upload.onprogress = (e) => {
      if (e.lengthComputable) progress(Math.round((100 * e.loaded) / e.total));
    };
    req.onerror = () =>
      reject(new Error("无法连接量产系统，请检查公司网络或 VPN"));
    req.onload = () => {
      if (req.status >= 200 && req.status < 300) return resolve();
      if (req.status === 401)
        window.dispatchEvent(new Event("mfg:login-required"));
      let msg = "上传失败";
      try {
        const err = JSON.parse(req.responseText).error;
        if (err) msg = [err.message, err.incident].filter(Boolean).join(" · ");
      } catch {
        /* gateway response may be plain text */
      }
      reject(new Error(msg));
    };
    req.send(form);
  });
}
export function Software() {
  const product = "rp1-monitor-app",
    path = "hmi/updates/releases",
    q = useData<Releases>(path + "?product=" + product),
    [percent, progress] = useState(0),
    [selected, choose] = useState<Release>(),
    [reason, note] = useState(""),
    [min, setMin] = useState("");
  const publish = useMutation({
    mutationFn: (data: FormData) => upload(data, progress),
    onSuccess: () => {
      void q.refetch();
    },
  });
  const revoke = useMutation({
    mutationFn: () =>
      api(
        "/api/v1/" + path + "/" + selected!.release_id + "/revoke",
        jsonWrite("POST", { reason }),
      ),
    onSuccess: () => {
      choose(undefined);
      void q.refetch();
    },
  });
  const policy = useMutation({
    mutationFn: () =>
      api(
        "/api/v1/hmi/updates/policy/" + product,
        jsonWrite("PUT", { min_supported_version: min || null }),
      ),
    onSuccess: () => {
      void q.refetch();
    },
  });
  return (
    <>
      <h1>软件发布</h1>
      <Region name="量产上位机安装包">
        <form
          onSubmit={(e) => {
            e.preventDefault();
            progress(0);
            publish.mutate(new FormData(e.currentTarget));
          }}
          className="form-stack"
        >
          {(
            [
              ["manifest", "签名清单（JSON）", ".json"],
              ["signature", "独立签名（清单已含签名时可留空）", ""],
              ["package", "DEB 安装包", ".deb"],
            ] as const
          ).map(([name, label, accept]) => (
            <label key={name} className="form-field">
              {label}
              <input required={name !== "signature"} name={name} type="file" accept={accept} />
            </label>
          ))}
          <Button htmlType="submit" type="primary" loading={publish.isPending}>
            上传并校验
          </Button>
          {publish.isPending && (
            <progress aria-label="上传进度" max={100} value={percent} />
          )}
          {publish.isSuccess && <p role="status">发布已保存</p>}
          {publish.error && (
            <Alert type="error" message={publish.error.message} />
          )}
        </form>
      </Region>
      <State query={q}>
        {(v) => (
          <>
            <Region name="发布历史">
              <Grid
                rows={v.items}
                identify={(r) => r.release_id}
                columns={[
                  { title: "版本", cell: (r) => r.version },
                  { title: "架构", cell: (r) => r.architecture },
                  {
                    title: "发布时间",
                    cell: (r) => <When value={r.published_at} />,
                  },
                  { title: "说明", cell: (r) => r.notes || "—" },
                  {
                    title: "状态",
                    cell: (r) =>
                      r.revoked_at ? (
                        "已撤销"
                      ) : (
                        <Button
                          onClick={() => {
                            choose(r);
                            note("");
                            revoke.reset();
                          }}
                        >
                          撤销
                        </Button>
                      ),
                  },
                ]}
              />
            </Region>
            <Region name="最低上传版本">
              <p>当前 {v.min_supported_version || "未设置"}</p>
              <form
                className="filters"
                onSubmit={(e) => {
                  e.preventDefault();
                  policy.mutate();
                }}
              >
                <label>
                  最低版本（留空可清除）
                  <input value={min} onChange={(e) => setMin(e.target.value)} />
                </label>
                <Button htmlType="submit" loading={policy.isPending}>
                  保存最低版本
                </Button>
              </form>
              {policy.error && (
                <Alert type="error" message={policy.error.message} />
              )}
              <Grid
                rows={v.policy_history ?? []}
                identify={(_, i) => String(i)}
                columns={[
                  {
                    title: "版本",
                    cell: (r) => r.min_supported_version || "已清除",
                  },
                  {
                    title: "修改时间",
                    cell: (r) => <When value={r.updated_at} />,
                  },
                ]}
              />
            </Region>
          </>
        )}
      </State>
      <Modal
        title={"撤销版本 " + (selected?.version ?? "")}
        open={!!selected}
        onCancel={() => choose(undefined)}
        onOk={() => revoke.mutate()}
        okText="确认撤销"
        cancelText="取消"
        okButtonProps={{ disabled: !reason.trim() }}
        confirmLoading={revoke.isPending}
      >
        <label className="form-field">
          撤销原因
          <textarea value={reason} onChange={(e) => note(e.target.value)} />
        </label>
        {revoke.error && <Alert type="error" message={revoke.error.message} />}
      </Modal>
    </>
  );
}
type Task = {
  id: string;
  kind: string;
  sn?: string;
  last_error?: string;
  state?: string;
  failed_at?: string;
  attempts?: number;
};
type Integration = {
  connector_heartbeat?: string;
  inbox_pending: number;
  outbox_pending: number;
  outbox_failed: number;
  recent_errors: Task[];
  approval_tasks: Task[];
  definitions?: {name: string; at?: string; detail?: unknown}[];
};
export function Integrations() {
  const q = useData<Integration>("admin/integration/status"),
    [operation, set] = useState<{ task: Task; approval: boolean }>();
  const m = useMutation({
    mutationFn: () => {
      const target = operation!.approval
        ? "approval-tasks/" + operation!.task.id + "/recreate"
        : "outbox/" + operation!.task.id + "/retry";
      return api("/api/v1/admin/" + target, jsonWrite("POST", {}));
    },
    onSuccess: () => {
      set(undefined);
      void q.refetch();
    },
  });
  return (
    <>
      <h1>集成状态</h1>
      <State query={q}>
        {(v) => (
          <>
            <p>
              飞书长连接最近心跳　
              <When value={v.connector_heartbeat} />
            </p>
            <div className="metrics">
              {[
                ["收件箱待处理", v.inbox_pending],
                ["发件箱待发送", v.outbox_pending],
                ["发件箱失败", v.outbox_failed],
              ].map(([label, n]) => (
                <div key={label} className="panel">
                  {label}
                  <h2>{n}</h2>
                </div>
              ))}
            </div>
            <Region name="发件箱异常">
              <Grid
                rows={v.recent_errors}
                identify={(r) => String(r.id)}
                columns={[
                  { title: "类型", cell: (r) => r.kind },
                  { title: "重试次数", cell: (r) => r.attempts ?? 0 },
                  { title: "错误", cell: (r) => r.last_error },
                  {
                    title: "操作",
                    cell: (r) =>
                      r.failed_at &&
                      r.kind === "unit.recompute" ? (
                        <Button
                          onClick={() => set({ task: r, approval: false })}
                        >
                          重试任务
                        </Button>
                      ) : (
                        "请核对送达状态"
                      ),
                  },
                ]}
              />
            </Region>
            <Region name="审批任务">
              <Grid
                rows={v.approval_tasks}
                identify={(r) => r.id}
                columns={[
                  { title: "SN", cell: (r) => r.sn },
                  { title: "类型", cell: (r) => r.kind },
                  { title: "状态", cell: (r) => <StatusTag value={r.state} /> },
                  { title: "结果", cell: (r) => r.last_error || "—" },
                  {
                    title: "操作",
                    cell: (r) =>
                      ["FAILED", "CANCELED"].includes(r.state || "") ? (
                        <Button
                          onClick={() => set({ task: r, approval: true })}
                        >
                          重新发起审批
                        </Button>
                      ) : (
                        "—"
                      ),
                  },
                ]}
              />
            </Region>
            <Region name="审批定义校验">
              <Grid rows={v.definitions ?? []} identify={r=>r.name} columns={[
                {title:"审批定义",cell:r=>r.name},
                {title:"最近校验",cell:r=><When value={r.at}/>},
                {title:"结果",cell:r=>typeof r.detail==="string" ? r.detail : JSON.stringify(r.detail ?? {})}
              ]}/>
            </Region>
          </>
        )}
      </State>
      <Modal
        title={operation?.approval ? "重新发起飞书审批" : "重试失败任务"}
        open={!!operation}
        okText="确认执行"
        cancelText="取消"
        onCancel={() => set(undefined)}
        onOk={() => m.mutate()}
        confirmLoading={m.isPending}
      >
        <p>
          {operation?.task.kind} · {operation?.task.id}
        </p>
        {m.error && <Alert type="error" message={m.error.message} />}
      </Modal>
    </>
  );
}
type AuditRow = {
  id: number;
  at: string;
  actor_user_id?: string;
  action: string;
  target: string;
  detail: unknown;
  request_id?: string;
};
export function Audit() {
  const [filter, apply] = useState<Record<string, string>>({}),
    [cursor, setCursor] = useState(""),
    q = useData<Listing<AuditRow>>(
      "admin/audit" + queryString({ ...filter, cursor }),
    );
  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const vals = Object.fromEntries(new FormData(e.currentTarget)) as Record<
      string,
      string
    >;
    if (vals.start) vals.start += "T00:00:00+08:00";
    if (vals.end) vals.end += "T23:59:59.999999+08:00";
    apply(vals);
    setCursor("");
  }
  return (
    <>
      <h1>审计日志</h1>
      <form onSubmit={submit} className="filters">
        {[
          ["action", "操作"],
          ["actor", "用户 ID"],
          ["target", "目标"],
          ["start", "开始日期"],
          ["end", "结束日期"],
        ].map(([k, label]) => (
          <label key={k}>
            {label}
            <input
              type={["start", "end"].includes(k) ? "date" : "search"}
              name={k}
            />
          </label>
        ))}
        <Button htmlType="submit">查询</Button>
      </form>
      <State query={q}>
        {(r) => (
          <>
            <Grid
              rows={r.items}
              identify={(a) => String(a.id)}
              columns={[
                { title: "时间", cell: (a) => <When value={a.at} /> },
                { title: "操作", cell: (a) => a.action },
                { title: "目标", cell: (a) => a.target },
                { title: "用户", cell: (a) => a.actor_user_id || "系统" },
                {
                  title: "明细",
                  cell: (a) => (
                    <details>
                      <summary>查看</summary>
                      <pre>{JSON.stringify(a.detail, null, 2)}</pre>
                    </details>
                  ),
                },
              ]}
            />
            {r.next_cursor && (
              <Button onClick={() => setCursor(String(r.next_cursor))}>
                下一页
              </Button>
            )}
            {cursor && <Button onClick={() => setCursor("")}>回到首页</Button>}
          </>
        )}
      </State>
    </>
  );
}
