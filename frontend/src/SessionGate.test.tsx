// @vitest-environment-options {"url":"https://mfg.test/"}
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import SessionGate from "./SessionGate";
import { login as feishuLogin } from "./feishu/login";

vi.mock("./feishu/login", () => ({login: vi.fn()}));
beforeEach(() => {
  window.matchMedia = vi.fn().mockImplementation(() => ({
    matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn(),
  }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.clearAllMocks(); });

function CurrentRoute() {
  const r = useLocation();
  return <output aria-label="当前位置">{r.pathname + r.search + r.hash}</output>;
}
function start(path: string, answer: (url: string, init: RequestInit) => Response) {
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  const fetcher = vi.fn(async (input: string, init: RequestInit) => answer(input, init));
  vi.stubGlobal("fetch", fetcher);
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}>
    <CurrentRoute/><SessionGate/>
  </MemoryRouter></QueryClientProvider>);
  return {client, fetcher};
}
const user = {id: "person-test", name: "测试员", role: "TEST_EXECUTOR", system: "MFG", mfg_roles: ["MFG_OPERATOR"]};
const ok = (data: unknown) => new Response(JSON.stringify({data}));
const expired = () => new Response(JSON.stringify({error: {code: "unauthorized"}}), {status: 401});

it.each([
  ["/archives/a1?show=latest#details", "归档详情"],
  ["/units/SN-DEMO", "SN-DEMO"],
])("未登录访问 %s 用个人账号登录后返回原页面", async (path, heading) => {
  const {client, fetcher} = start(path, (url) => {
    if (url === "/api/v1/auth/me") return expired();
    if (url === "/api/v1/auth/login") return ok({user});
    if (url === "/api/v1/auth/logout") return new Response(null, {status: 204});
    if (url.startsWith("/api/v1/factory/robot-result-archives/")) return ok({id: "a1", serial_number: "SN-DEMO", rows: []});
    return ok({sn: "SN-DEMO", items: []});
  });
  const username = await screen.findByLabelText("个人账号");
  expect(screen.getByLabelText("当前位置").textContent).toBe("/login?" + new URLSearchParams({redirect: path}));
  const password = screen.getByLabelText("密码") as HTMLInputElement;
  expect(password.type).toBe("password");
  const fixture = crypto.randomUUID();
  fireEvent.change(username, {target: {value: "tester"}});
  fireEvent.change(password, {target: {value: fixture}});
  fireEvent.click(screen.getByRole("button", {name: "账号登录"}));
  expect(await screen.findByRole("heading", {name: heading})).toBeTruthy();
  expect(screen.getByLabelText("当前位置").textContent).toBe(path);
  const request = fetcher.mock.calls.find(([url]) => url === "/api/v1/auth/login")![1];
  expect(request.method).toBe("POST");
  expect(JSON.parse(String(request.body))).toEqual({username: "tester", password: fixture, client: "web"});
  expect(feishuLogin).not.toHaveBeenCalled();
  expect(document.body.textContent).not.toContain(fixture);

  client.setQueryData(["user-only"], "session-specific");
  fireEvent.click(screen.getByRole("button", {name: "退出"}));
  await screen.findByLabelText("个人账号");
  expect(client.getQueryData(["user-only"])).toBeUndefined();
});

it("登录失败后清空口令并保留可重试的个人登录表单", async () => {
  const fixture = crypto.randomUUID();
  start("/units/SN-DEMO", url => url.endsWith("/login")
    ? new Response(JSON.stringify({error: {message: fixture, incident: "mock-01"}}), {status: 401}) : expired());
  fireEvent.change(await screen.findByLabelText("个人账号"), {target: {value: "tester"}});
  const password = screen.getByLabelText("密码") as HTMLInputElement;
  fireEvent.change(password, {target: {value: fixture}});
  fireEvent.click(screen.getByRole("button", {name: "账号登录"}));
  expect((await screen.findByRole("alert")).textContent).toContain("mock-01");
  expect(password.value).toBe("");
  expect(document.body.textContent).not.toContain(fixture);
  expect(feishuLogin).not.toHaveBeenCalled();
});

it("已登录的外部 redirect 返回本地首页", async () => {
  const {fetcher} = start("/login?redirect=" + encodeURIComponent("//example.test/secret"), url =>
    url.endsWith("/me") ? ok({user}) : new Response(JSON.stringify({error: {}}), {status: 503}));
  await waitFor(() => expect(screen.getByLabelText("当前位置").textContent).toBe("/"));
  expect(fetcher.mock.calls.every(([url]) => url.startsWith("/api/"))).toBe(true);
});
