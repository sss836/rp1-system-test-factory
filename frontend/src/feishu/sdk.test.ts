import {expect,it,vi} from "vitest";
import {requestCode,type NativeSdk} from "./sdk";

it("新版 SDK 提示 103 时使用旧授权方法",async()=>{
  const legacy=vi.fn<NativeSdk["requestAuthCode"]>(o=>o.success({code:"sample"}));
  const sdk:NativeSdk={requestAccess:o=>o.fail({errno:103}),requestAuthCode:legacy};
  expect(await requestCode(sdk,"fixture")).toBe("sample");
  expect(legacy).toHaveBeenCalledOnce();
});
it("其他错误保持失败",async()=>{
  await expect(requestCode({requestAccess:o=>o.fail({errno:401}),requestAuthCode:vi.fn()},"fixture")).rejects.toThrow();
});
