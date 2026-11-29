import {cleanup,render,screen} from "@testing-library/react";
import {QueryClient,QueryClientProvider} from "@tanstack/react-query";
import {MemoryRouter} from "react-router-dom";
import {afterEach,expect,it,vi} from "vitest";
import App from "../App";

afterEach(()=>{cleanup();vi.unstubAllGlobals()});
function open(path:string, replies:Record<string,unknown>, fail=false){
 vi.stubGlobal("fetch",vi.fn(async(url:string)=>new Response(JSON.stringify(fail?{error:{message:"测试错误",incident:"0101beef"}}:
     {data:replies[url.split("?")[0]]??{items:[]}}),{status:fail?503:200})));
 render(<QueryClientProvider client={new QueryClient()}><MemoryRouter initialEntries={[path]}><App/></MemoryRouter></QueryClientProvider>);
}
it.each(["/","/units","/units/S-01","/archives/a","/archives/a/evidence"])("错误包含诊断编号 %s",async path=>{
 open(path,{},true);expect((await screen.findByRole("alert")).textContent).toContain("0101beef");
 expect(screen.queryByRole("link",{name:"角色授权"})).toBeNull();
});
it("整机列表显示真实来源及最近测试时间",async()=>{
 open("/units",{"/api/v1/units":{items:[{sn:"S-01",model:"24轴",source_kind:"simulated",summary_state:"HAS_FAIL",last_tested_at:"2026-11-30T12:34:56Z"}]}});
 expect(await screen.findByText("模拟数据")).toBeTruthy();expect(screen.getByText("2026-11-30 20:34:56")).toBeTruthy();
 expect(screen.getByRole("link",{name:"S-01"}).getAttribute("href")).toBe("/units/S-01");
});
it("未上传证据时给出空状态",async()=>{
 open("/archives/a/evidence",{"/api/v1/factory/robot-result-archives/a":{evidence:[]}});
 expect(await screen.findByText("暂无证据包")).toBeTruthy();
});
