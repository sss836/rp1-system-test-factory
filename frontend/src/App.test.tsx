/// <reference types="vite/client" />
import { render, screen, fireEvent, cleanup } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import App from "./App";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { api } from "./api/client";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
it("可以从看板切换至工单", () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("link", { name: "工单" }));
  expect(screen.getByRole("heading", { name: "工单" })).toBeTruthy();
});
it("写请求传递 CSRF 和会话凭据", async () => {
  document.cookie = "rp1_csrf=test-value";
  const fetcher = vi
    .fn()
    .mockResolvedValue(new Response(JSON.stringify({ data: 1 })));
  vi.stubGlobal("fetch", fetcher);
  expect(await api("/api/test", { method: "POST" })).toBe(1);
  expect(fetcher.mock.calls[0][1].headers.get("X-CSRF-Token")).toBe(
    "test-value",
  );
  expect(fetcher.mock.calls[0][1].credentials).toBe("include");
});

it("网页没有直接审核或出厂放行的请求路径", () => {
  const modules = import.meta.glob<string>(
    ["./**/*.{ts,tsx}", "!./**/*.test.{ts,tsx}"],
    { query: "?raw", import: "default", eager: true },
  );
  expect(Object.keys(modules)).toContain("./pages/Units.tsx");
  for (const [file, source] of Object.entries(modules)) {
    expect(source, file).not.toMatch(/\/(review|approve|reject|decide|release)(?:["'`?\/]|$)/);
  }
});

it("HTTP 页面在发送个人凭据前提示使用 HTTPS", async () => {
  const {sendCredentials} = await import("./api/client");
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  expect(() => sendCredentials("/api/v1/auth/login", "POST", {password: crypto.randomUUID()})).toThrow("HTTPS");
  expect(fetcher).not.toHaveBeenCalled();
});
