import { useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Checkbox, Input, Modal, Switch, Table } from "antd";
import { api } from "../api/client";
export const roles=["MFG_ADMIN","MFG_QA","MFG_PLANNER","MFG_OPERATOR","MFG_VIEWER"];
type Row={id:string;name:string;active:boolean;mfg_roles:string[]};

export default function Roles() {
  const [q,search]=useState(""), [editing,edit]=useState<Row>(), [reason,setReason]=useState("");
  const [picked,pick]=useState<string[]>([]),[activation,setActivation]=useState(false);
  const cache=useQueryClient();
  const query=useQuery({queryKey:["users",q],queryFn:()=>api<{items:Row[]}>("/api/v1/admin/users?q="+encodeURIComponent(q))});
  const save=useMutation({mutationFn:async()=>{
    if(!editing) return;
    const body=activation?{active:!editing.active,reason}:{roles:picked,reason};
    await api("/api/v1/admin/users/"+editing.id+(activation?"/active":"/roles"),{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  },onSuccess:()=>{edit(undefined);void cache.invalidateQueries({queryKey:["users"]})}});
  function open(row:Row,active:boolean){edit(row);pick(row.mfg_roles);setReason("");setActivation(active);save.reset()}
  return <><Input.Search aria-label="搜索用户" placeholder="姓名或飞书用户 ID" onSearch={search}/>
    {query.error&&<Alert type="error" message={query.error.message}/>}
    <Table rowKey="id" dataSource={query.data?.items} loading={query.isFetching} columns={[
      {title:"姓名",dataIndex:"name"},{title:"角色",render:(_,r:Row)=>r.mfg_roles.join("、")||"等待授权"},
      {title:"账号启用",render:(_,r:Row)=><Switch aria-label={"切换"+r.name+"的账号状态"} checked={r.active} onClick={()=>open(r,true)}/>},
      {title:"操作",render:(_,r:Row)=><Button onClick={()=>open(r,false)}>编辑角色</Button>}
    ]}/>
    <Modal open={!!editing} title={editing?.name} onCancel={()=>edit(undefined)} onOk={()=>save.mutate()} okButtonProps={{disabled:!reason.trim()}} confirmLoading={save.isPending}>
      {activation?<p>{editing?.active?"停用账号并注销所有会话":"重新启用账号"}</p>:<Checkbox.Group options={roles} value={picked} onChange={v=>pick(v.map(String))}/>}
      <Input.TextArea aria-label="变更原因" value={reason} onChange={e=>setReason(e.target.value)} placeholder="变更原因"/>
      {save.error&&<Alert type="error" message={save.error.message}/>}
    </Modal></>
}
