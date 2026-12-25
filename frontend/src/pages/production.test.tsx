import {cleanup,fireEvent,render,screen,waitFor} from "@testing-library/react";
import {QueryClient,QueryClientProvider} from "@tanstack/react-query";
import {MemoryRouter} from "react-router-dom";
import {afterEach,beforeAll,expect,it,vi} from "vitest";
import type {User} from "../feishu/login";
import App from "../App";

const operator:User={id:"fixture",name:"测试员",role:"TEST_EXECUTOR",system:"MFG",mfg_roles:["MFG_OPERATOR"]};
beforeAll(()=>{window.matchMedia=vi.fn().mockImplementation(()=>({matches:false,addEventListener:vi.fn(),removeEventListener:vi.fn(),addListener:vi.fn(),removeListener:vi.fn()}))});
afterEach(()=>{cleanup();vi.unstubAllGlobals()});
function open(path:string,roles:string[],result:(url:string,init:RequestInit)=>unknown){
 const f=vi.fn(async (url:string,init:RequestInit)=>new Response(JSON.stringify({data:result(url,init)})));
 vi.stubGlobal("fetch",f);
 render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={[path]}><App user={{...operator,mfg_roles:roles}}/></MemoryRouter></QueryClientProvider>);
 return f;
}
it("计划员必须先预览再确认 SN 批次",async()=>{
 const f=open("/work-orders/wo",["MFG_PLANNER"],url=>url.endsWith("/sn-import")?{id:"b",total:1,accepted:1,preview:[{row:2,sn:"0001",accepted:true}]}:
  {id:"wo",order_no:"WO-42",model:"24轴",status:"OPEN",planned_qty:2});
 const file=await screen.findByLabelText("选择 CSV 或 XLSX");
 fireEvent.change(file,{target:{files:[new File(["sn\n0001"],"plan.csv")]}});
 fireEvent.click(screen.getByRole("button",{name:"预览导入"}));
 expect(await screen.findByText("0001")).toBeTruthy();
 expect(f.mock.calls.some(([u])=>u.endsWith("/confirm"))).toBe(false);
 fireEvent.click(screen.getByRole("button",{name:"确认导入"}));
 await waitFor(()=>expect(f.mock.calls.some(([u])=>u.endsWith("/b/confirm"))).toBe(true));
});
it("质量员关闭不良前须填写处置",async()=>{
 open("/defects/d",["MFG_QA"],()=>({id:"d",sn:"fixture",state:"OPEN",phenomenon:"间歇断线"}));
 fireEvent.change(await screen.findByLabelText("处理状态"),{target:{value:"CLOSED"}});
 const button=screen.getByRole("button",{name:"保存处置"}) as HTMLButtonElement;
 expect(button.disabled).toBe(true);
 fireEvent.change(screen.getByLabelText("处置方式"),{target:{value:"RETEST"}});
 expect(button.disabled).toBe(false);
});
it.each([["/work-orders","新建工单"],["/defects","新建不良单"]])("查看者只读 %s",async(path,action)=>{
 open(path,["MFG_VIEWER"],()=>({items:[]}));
 expect(await screen.findByText("暂无记录")).toBeTruthy();
 expect(screen.queryByRole("button",{name:action})).toBeNull();
});

it.each(["MFG_OPERATOR","MFG_VIEWER"])("展示归档对应的冻结报告及独立状态 %s",async(role)=>{
  open("/archives/aid/evidence",[role],()=>({serial_number:"RP-14",source_kind:"real",evidence:[],
    cycle_id:"RP-14#1",report_id:"rid",report_revision:2,report_state:"RENDERED",notification:{state:"FAILED"},
    tester_name:"张三",report_uploader:"李四",release_state:"NOT_RELEASED",evidence_state:"READY",snapshot_count:2}));
  const pdf=await screen.findByText("下载本次整机报告 PDF");
  expect(pdf.getAttribute("href")).toBe("/api/v1/factory/robot-ledgers/RP-14/reports/rid.pdf");
  expect(screen.getByText(/PDF 已生成 · 飞书 发送失败 · 未放行/)).toBeTruthy();
  expect(screen.getByText(/实际测试人 张三 · 报告提交人 李四/)).toBeTruthy();
  expect(!!screen.queryByText("下载本次追溯包")).toBe(role==="MFG_OPERATOR");
  expect(screen.queryByText("暂无证据包")).toBeNull();
});

it.each(["MFG_OPERATOR","MFG_QA"])("仅质检或管理员可重试生成失败的 PDF %s",async(role)=>{
  const f=open("/archives/fail",[role],()=>({id:"fail",serial_number:"SN1",source_kind:"real",evidence:[],rows:[],
    status:"PENDING",cycle_id:"SN1#1",report_id:"rid",report_revision:1,report_state:"FAILED",notification:{state:"REPORT_FAILED"}}));
  expect(await screen.findByText(/PDF 生成失败/)).toBeTruthy();
  const button=screen.queryByText("用本次冻结记录重新生成 PDF");
  expect(!!button).toBe(role==="MFG_QA");
  if(button){
    fireEvent.change(screen.getByLabelText("重试原因"),{target:{value:"存储已恢复"}});
    fireEvent.click(button);
    await waitFor(()=>expect(f.mock.calls.some(([url,init])=>url.endsWith("/reports/rid/retry-render")&&init.method==="POST")).toBe(true));
  }
});
