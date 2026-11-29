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
