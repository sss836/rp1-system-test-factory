import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import App from "../App";

vi.mock("../components/chartEngine", () => ({ mount: () => () => {} }));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
const prefix = "/api/v1/factory/";
const record = prefix + "robot-result-archives/a";
const fileRoot = prefix + "evidence/e/files/";
function page(path: string, replies: Record<string, unknown>, mobile = false) {
  vi.stubGlobal("matchMedia", () => ({
    matches: mobile,
    addEventListener() {},
    removeEventListener() {},
  }));
  const request = vi.fn(async (url: string) => {
    if (!Object.hasOwn(replies, url)) throw new Error("缺少测试响应 " + url);
    return new Response(
      JSON.stringify(
        url.startsWith(fileRoot) ? replies[url] : { data: replies[url] },
      ),
    );
  });
  vi.stubGlobal("fetch", request);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return request;
}
const timestamp = "2026-11-30T01:02:03Z";
const unit = {
  sn: "S",
  model: "24轴",
  simulated: true,
  projects: [
    {
      case_code: "SYS-001",
      test_name: "基础自检",
      archive_id: "a",
      verdict: "通过",
    },
  ],
  archives: [
    {
      id: "b",
      source_kind: "real",
      source_id: "PC-B",
      submitter_name: "提交乙",
      status: "PENDING",
      review: null,
    },
    {
      id: "a",
      source_kind: "simulated",
      source_id: "PC-A",
      submitter_name: "提交甲",
      status: "APPROVED",
      review: {
        approvers: ["QA甲", "QA乙"],
        comments: ["首次意见"],
        decided_at: timestamp,
        applied: true,
      },
    },
  ],
  releases: [
    {
      id: "r",
      decided_at: timestamp,
      approvers: ["放行人"],
      basis: [{ id: "a", revision: 2 }],
    },
  ],
};
const manifest = {
  files: [
    { path: "trace.json", kind: "trace", source_kind: "simulated", bytes: 120 },
    {
      path: "segments/s/summary.json",
      kind: "segment_key_summary",
      source_kind: "real",
      bytes: 140,
    },
  ],
};
const evidence = {
  [record]: {
    source_kind: "simulated",
    evidence: [{ id: "e", state: "READY" }],
  },
  [prefix + "evidence/e/manifest"]: manifest,
  [fileRoot + "trace.json"]: {
    source_history: [
      { row_key: "row1", source_token: "v0", record_id: "OLD" },
      {
        row_key: "row1",
        source_token: "v1",
        record_id: "record1",
        snapshot: { source_kind: "simulated" },
      },
    ],
    edit_history: [
      {
        row_key: "row1",
        source_token: "v1",
        actor: "本地操作人",
        reason: "更正记录",
        changed_at: timestamp,
        before: { notes: "初稿" },
        after: { notes: "已核实" },
      },
    ],
  },
  [fileRoot + "segments/s/summary.json"]: {
    duration_seconds: 10,
    metrics: {
      temperature: {
        unit: "°C",
        valid: 1,
        missing: 1,
        observations: 2,
        minimum: 0,
        mean: 0,
        maximum: 0,
      },
    },
    exception_windows: [
      {
        elapsed_seconds: 7,
        before: [
          {
            elapsed_seconds: 2,
            groups: {
              motion: { elapsed_seconds: 1.95, values: { temperature: null } },
            },
          },
        ],
        nearest: {
          motion: { elapsed_seconds: 6.9, values: { temperature: 0 } },
        },
        after: [],
      },
    ],
  },
};
it("各归档分别显示对应的提交人、审批意见、来源和放行依据，按需读取原始行", async () => {
  const request = page("/units/S", {
    "/api/v1/units/S": unit,
    [record]: {
      source_kind: "simulated",
      rows: [
        {
          record_id: "R1",
          case_code: "SYS-001",
          test_name: "自检子项",
          actual_result: "24路已读取",
          verdict: "通过",
        },
        {
          record_id: "R2",
          case_code: "SYS-002",
          test_name: "另一项目",
          actual_result: "其他数据",
        },
      ],
    },
  });
  const first = (await screen.findByText("提交甲")).closest("tr")!;
  expect(within(first).getByText("首次意见")).toBeTruthy();
  expect(within(first).getByText("QA甲、QA乙")).toBeTruthy();
  expect(within(first).getByTitle(timestamp).textContent).toBe(
    "2026-11-30 09:02:03",
  );
  expect(within(first).getByText("查看原始 CSV").getAttribute("href")).toBe(
    record + "/file",
  );
  const pending = screen.getByText("提交乙").closest("tr")!;
  expect(within(pending).queryByText("首次意见")).toBeNull();
  expect(within(pending).getByText("实机来源")).toBeTruthy();
  const release = screen.getByText("放行人").closest("tr")!;
  expect(within(release).getByTitle(timestamp)).toBeTruthy();
  expect(within(release).getByRole("link").getAttribute("href")).toBe(
    "/archives/a",
  );
  expect(request.mock.calls.some(([url]) => url === record)).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "实测摘要与子项" }));
  expect(await screen.findByText("24路已读取")).toBeTruthy();
  expect(screen.queryByText("其他数据")).toBeNull();
});
it("从 U5 文件展示行版本、字段前后值、真实异常窗口时标和缺失点", async () => {
  page("/archives/a/evidence", evidence);
  const row = (await screen.findByText("更正记录")).closest("tr")!;
  expect(within(row).getByText("record1")).toBeTruthy();
  expect(within(row).getByText("notes · 初稿 → 已核实")).toBeTruthy();
  expect(within(row).getByText("模拟数据")).toBeTruthy();
  fireEvent.click(
    screen.getByRole("button", { name: /segments\/s\/summary.json/ }),
  );
  expect(
    await screen.findByText("单位 °C · 观察 2 · 有效 1 · 缺失 1"),
  ).toBeTruthy();
  expect(screen.getByText(/1.95 秒\s+缺失/)).toBeTruthy();
  expect(screen.getByText(/6.9 秒\s+0/)).toBeTruthy();
});
it("手机不请求桌面 JSON 或统计图数据，保留下载", async () => {
  const request = page("/archives/a/evidence", evidence, true);
  expect(await screen.findByText("请在电脑上查看此类证据")).toBeTruthy();
  expect(request.mock.calls.some(([url]) => url.startsWith(fileRoot))).toBe(
    false,
  );
  expect(screen.getByRole("link", { name: "下载" }).getAttribute("href")).toBe(
    fileRoot + "trace.json",
  );
});
it("窄屏整机区块可展开", async () => {
  page("/units/S", { "/api/v1/units/S": unit }, true);
  const section = (await screen.findByText("提交历史")).closest("details")!;
  expect(section.open).toBe(false);
  fireEvent.click(within(section).getByText("提交历史"));
  expect(section.open).toBe(true);
});
