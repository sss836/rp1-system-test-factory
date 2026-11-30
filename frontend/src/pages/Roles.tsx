import { useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Checkbox, Input, Modal, Space, Switch, Table } from "antd";
import { api, ApiError, sendCredentials } from "../api/client";

export const roles = ["MFG_ADMIN", "MFG_QA", "MFG_PLANNER", "MFG_OPERATOR", "MFG_VIEWER"];
type Row = {id: string; name: string; active: boolean; mfg_roles: string[]; username: string | null; feishu_user_id: string | null};
type Edit = {kind: "create"} | {kind: "credentials" | "roles" | "active"; user: Row};

function UserDialog({ edit, close, saved }: {edit: Edit; close: () => void; saved: (message: string) => void}) {
  const user = "user" in edit ? edit.user : undefined;
  const [picked, pick] = useState<string[]>(user?.mfg_roles ?? []);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const credentials = edit.kind === "create" || edit.kind === "credentials";
  const action = edit.kind === "create" ? "创建个人账号"
    : edit.kind === "credentials" ? user?.username ? "重置密码" : "分配个人账号"
    : edit.kind === "roles" ? "编辑角色" : user?.active ? "停用账号" : "启用账号";

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const reason = String(fields.get("reason")).trim();
    if (!reason) { setError("请填写变更原因"); return; }
    const request: Record<string, unknown> = {reason};
    let route = "/api/v1/admin/users";
    if (user) route += "/" + encodeURIComponent(user.id) + "/" + edit.kind;
    if (edit.kind === "create" || edit.kind === "roles") request.roles = picked;
    if (edit.kind === "active") request.active = !user!.active;
    if (edit.kind === "create") {
      request.name = String(fields.get("name")).trim();
      const feishu = String(fields.get("feishu_user_id")).trim();
      if (feishu) request.feishu_user_id = feishu;
    }
    if (credentials) {
      request.username = String(fields.get("username")).trim();
      request.password = fields.get("password");
      (form.elements.namedItem("password") as HTMLInputElement).value = "";
    }
    setPending(true);
    setError("");
    try {
      if (credentials) await sendCredentials(route, edit.kind === "create" ? "POST" : "PUT", request);
      else await api(route, {method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify(request)});
      saved(action + "成功");
    } catch (err) {
      if (credentials) {
        const message = err instanceof ApiError && err.code === "https_required" ? err.message
          : err instanceof ApiError && err.status === 409 ? "账号或人员身份冲突，请在用户列表核对。"
          : err instanceof ApiError && err.status === 422 ? "请核对账号、密码和人员信息。"
          : err instanceof ApiError && err.status === 403 ? "当前账号没有管理权限。"
          : "账号设置未确认，请刷新列表核对后重试。";
        setError(message + (err instanceof ApiError && err.incident ? "（诊断编号 " + err.incident + "）" : ""));
      } else setError(err instanceof Error ? err.message : "变更未保存");
    } finally {
      setPending(false);
    }
  }

  return <Modal open title={user ? action + " · " + user.name : action} onCancel={close} footer={null}
    closable={!pending} maskClosable={!pending} keyboard={!pending}>
    <form className="form-stack" onSubmit={submit}>
      {user && <p>人员 ID {user.id}{user.feishu_user_id ? " · 飞书用户 ID " + user.feishu_user_id : ""}</p>}
      {edit.kind === "credentials" && <p>保存后，该人员需要重新登录已打开的会话。</p>}
      {edit.kind === "create" && <>
        <p>已有人员请在用户列表中分配个人账号，沿用其测试记录归属。</p>
        <label className="form-field">姓名<input name="name" required maxLength={120}/></label>
      </>}
      {credentials && <>
        <label className="form-field">登录账号<input name="username" autoComplete="off" required minLength={3} maxLength={64}
          pattern="[A-Za-z0-9][A-Za-z0-9._\-]{2,63}" title="3–64 个字母、数字、点、下划线或短横线，首位须为字母或数字"
          defaultValue={user?.username ?? ""} readOnly={!!user?.username}/></label>
        <label className="form-field">新密码（12–128 个字符）<input name="password" autoComplete="new-password" type="password" required minLength={12} maxLength={128}/></label>
      </>}
      {edit.kind === "create" && <label className="form-field">飞书用户 ID（选填）<input name="feishu_user_id" autoComplete="off" maxLength={128}/></label>}
      {(edit.kind === "create" || edit.kind === "roles") && <fieldset>
        <legend>角色</legend><Checkbox.Group options={roles} value={picked} onChange={v => pick(v.map(String))}/>
      </fieldset>}
      {edit.kind === "active" && <p>{user?.active ? "停用后将注销该人员的所有会话。" : "启用后该人员可重新登录。"}</p>}
      <label className="form-field">变更原因<textarea name="reason" required maxLength={500}/></label>
      {error && <Alert role="alert" type="error" message={error}/>}
      <Space><Button htmlType="submit" type="primary" disabled={edit.kind === "create" && !picked.length} loading={pending}>保存</Button>
        <Button disabled={pending} onClick={close}>取消</Button></Space>
    </form>
  </Modal>;
}

export default function Roles() {
  const [q, search] = useState("");
  const [editing, edit] = useState<Edit>();
  const [notice, setNotice] = useState("");
  const cache = useQueryClient();
  const query = useQuery({queryKey: ["users", q], queryFn: () => api<{items: Row[]}>("/api/v1/admin/users?q=" + encodeURIComponent(q))});
  function open(target: Edit) { setNotice(""); edit(target); }
  return <>
    <p>个人账号用于登录上位机和量产网页。测试审核与出厂放行由飞书审批处理。</p>
    <div className="filters">
      <Input.Search style={{maxWidth: 360}} aria-label="搜索用户" placeholder="搜索姓名、个人账号或飞书用户 ID" onSearch={search}/>
      <Button type="primary" onClick={() => open({kind: "create"})}>创建个人账号</Button>
    </div>
    {notice && <p role="status">{notice}</p>}
    {query.error && <Alert role="alert" type="error" message={query.error.message}/>}
    <Table rowKey="id" dataSource={query.data?.items} loading={query.isFetching} scroll={{x: "max-content"}} columns={[
      {title: "姓名", dataIndex: "name"},
      {title: "个人账号", render: (_, user: Row) => user.username || "未分配"},
      {title: "飞书用户 ID", render: (_, user: Row) => user.feishu_user_id || "未登记"},
      {title: "角色", render: (_, user: Row) => user.mfg_roles.join("、") || "等待授权"},
      {title: "账号启用", render: (_, user: Row) => <Switch aria-label={"切换" + user.name + "的账号状态"} checked={user.active} onClick={() => open({kind: "active", user})}/>},
      {title: "操作", render: (_, user: Row) => <Space wrap>
        <Button onClick={() => open({kind: "credentials", user})}>{user.username ? "重置密码" : "分配个人账号"}</Button>
        <Button onClick={() => open({kind: "roles", user})}>编辑角色</Button>
      </Space>},
    ]}/>
    {editing && <UserDialog edit={editing} close={() => edit(undefined)} saved={message => {
      edit(undefined); setNotice(message); void cache.invalidateQueries({queryKey: ["users"]});
    }}/>}
  </>;
}
