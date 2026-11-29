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
