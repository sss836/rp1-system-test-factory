import {cleanup,render,screen,fireEvent} from "@testing-library/react";
import {QueryClient,QueryClientProvider} from "@tanstack/react-query";
import {MemoryRouter} from "react-router-dom";
import {afterEach,beforeEach,expect,it,vi} from "vitest";
import App from "../App";
beforeEach(()=>{window.matchMedia=vi.fn().mockImplementation(()=>({matches:false,addEventListener:vi.fn(),removeEventListener:vi.fn(),addListener:vi.fn(),removeListener:vi.fn()}))});
afterEach(()=>{cleanup();vi.unstubAllGlobals()});
function open(path:string,admin:boolean,data:unknown,error=false){
 vi.stubGlobal("fetch",vi.fn(async()=>new Response(JSON.stringify(error?{error:{message:"模拟错误",incident:"f02ef102"}}:{data}),{status:error?503:200})));
 render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter initialEntries={[path]}><App user={{name:"测试",id:"fixture",system:"MFG",role:"VIEWER",mfg_roles:admin?["MFG_ADMIN"]:["MFG_VIEWER"]}}/></MemoryRouter></QueryClientProvider>);
}
it.each(["/admin/audit","/software","/admin/integration"])("拒绝普通用户打开管理页面 %s",async path=>{
 open(path,false,{});expect(await screen.findByText("页面不存在或当前账号没有权限")).toBeTruthy();
});
it.each(["/admin/audit","/software","/admin/integration","/admin/roles"])("显示管理 API 的诊断编号 %s",async path=>{
 open(path,true,{},true);expect(await screen.findByText(/f02ef102/)).toBeTruthy();
});
it("撤销软件必须写明原因",async()=>{
 open("/software",true,{items:[{release_id:"deadbeef",version:"0.2.0",architecture:"amd64"}]});
 fireEvent.click(await screen.findByRole("button",{name:/^撤\s*销$/}));
 const button=await screen.findByRole("button",{name:"确认撤销"}) as HTMLButtonElement;
 expect(button.disabled).toBe(true);fireEvent.change(screen.getByLabelText("撤销原因"),{target:{value:"包已替换"}});
 expect(button.disabled).toBe(false);
});
it("审计日志按北京日期传入后端 start 与 end", async () => {
 open("/admin/audit",true,{items:[]});
 fireEvent.change(await screen.findByLabelText("开始日期"),{target:{value:"2026-11-29"}});
 fireEvent.change(screen.getByLabelText("结束日期"),{target:{value:"2026-11-30"}});
 fireEvent.click(screen.getByRole("button",{name:/查\s*询/}));
 await vi.waitFor(() => {
   const urls=vi.mocked(fetch).mock.calls.map(([url])=>new URL(String(url),"https://local.test"));
   expect(urls.some(u=>u.searchParams.get("start")==="2026-11-29T00:00:00+08:00" &&
     u.searchParams.get("end")==="2026-11-30T23:59:59.999999+08:00")).toBe(true);
 });
});
