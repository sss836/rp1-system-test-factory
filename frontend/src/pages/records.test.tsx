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
 expect(screen.queryByRole("link",{name:"账号与角色"})).toBeNull();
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
it("部分归档展示审核快照、继承的上传人及整机报告下载",async()=>{
 const row={cells:Array(17).fill(""),id:1,verdict:"中断",level:"项目",actual_result:"已中断",record_id:"r-1",
   case_code:"SYS-009",test_name:"站立记录",source_archive_id:"previous",submitter_name:"首位操作员"};
 open("/archives/current",{"/api/v1/factory/robot-result-archives/current":{
   id:"current",serial_number:"SN-01",model:"24轴",source_id:"PC",submission_mode:"partial",
   source_kind:"simulated",rows:[],effective_rows:[row],status:"PENDING"
 }});
 const link=await screen.findByRole("link",{name:"下载该样品最新整机报告 PDF"});
 expect(link.getAttribute("href")).toBe("/api/v1/factory/robot-result-archives/current/latest-report.pdf");
 expect(screen.getByRole("link",{name:"原始归档"}).getAttribute("href")).toBe("/archives/previous");
 expect(screen.getByText(/首位操作员/)).toBeTruthy();
});
