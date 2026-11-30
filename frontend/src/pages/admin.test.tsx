// @vitest-environment-options {"url":"https://mfg.test/"}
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
it.each(["/admin/audit","/software","/admin/integration","/admin/roles"])("拒绝普通用户打开管理页面 %s",async path=>{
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

it.each([false, true])("管理员给已有人员设置个人凭据（已有账号 %s）沿用原用户 ID", async registered => {
 const user = {id: "same-snapshot-owner", name: "张工", username: registered ? "zhang" : null,
   feishu_user_id: "feishu-person", active: true, mfg_roles: ["MFG_OPERATOR"]};
 open("/admin/roles", true, {items: [user]});
 fireEvent.click(await screen.findByRole("button", {name: registered ? "重置密码" : "分配个人账号"}));
 const username = screen.getByLabelText("登录账号") as HTMLInputElement;
 if (registered) { expect(username.readOnly).toBe(true); expect(username.value).toBe("zhang"); }
 else fireEvent.change(username, {target: {value: "zhang"}});
 const password = screen.getByLabelText(/新密码/) as HTMLInputElement;
 expect(password.type).toBe("password");
 const fixture = crypto.randomUUID();
 fireEvent.change(password, {target: {value: fixture}});
 fireEvent.change(screen.getByLabelText("变更原因"), {target: {value: "人员领用"}});
 fireEvent.click(screen.getByRole("button", {name: /^保\s*存$/}));
 await screen.findByRole("status");
 const calls = vi.mocked(fetch).mock.calls.filter(([,init]) => init?.method === "PUT");
 expect(calls).toHaveLength(1);
 expect(calls[0][0]).toBe("/api/v1/admin/users/same-snapshot-owner/credentials");
 expect(JSON.parse(String(calls[0][1]?.body))).toEqual({username: "zhang", password: fixture, reason: "人员领用"});
 expect(document.body.textContent).not.toContain(fixture);
 expect(screen.queryByLabelText(/新密码/)).toBeNull();
});

it("管理员可以创建个人账号、分配操作员角色并保留选填的飞书身份", async () => {
 open("/admin/roles", true, {items: []});
 fireEvent.click(screen.getByRole("button", {name: "创建个人账号"}));
 const submit = screen.getByRole("button", {name: /^保\s*存$/}) as HTMLButtonElement;
 expect(submit.disabled).toBe(true);
 const fixture = crypto.randomUUID();
 for (const [field, value] of [
   ["姓名", "周工"], ["登录账号", "zhou.q"], ["新密码（12–128 个字符）", fixture],
   ["变更原因", "工位交接"], ["飞书用户 ID（选填）", "fs-person"],
 ]) fireEvent.change(screen.getByLabelText(field), {target: {value}});
 fireEvent.click(screen.getByRole("checkbox", {name: "MFG_OPERATOR"}));
 fireEvent.click(submit);
 await screen.findByText("创建个人账号成功");
 const writes = vi.mocked(fetch).mock.calls.filter(([,init]) => init?.method === "POST");
 expect(writes).toHaveLength(1);
 expect(writes[0][0]).toBe("/api/v1/admin/users");
 expect(JSON.parse(String(writes[0][1]?.body))).toEqual({name: "周工", username: "zhou.q", password: fixture,
   roles: ["MFG_OPERATOR"], feishu_user_id: "fs-person", reason: "工位交接"});
 expect(document.body.textContent).not.toContain(fixture);
});
