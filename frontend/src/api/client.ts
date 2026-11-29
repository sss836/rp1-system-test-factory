export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly incident?: string,
  ) {
    super(message);
  }
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  if (!path.startsWith("/api/") || path.includes("\\"))
    throw new Error("接口地址无效");
  const headers = new Headers(init.headers);
  if (
    !["GET", "HEAD", "OPTIONS"].includes((init.method ?? "GET").toUpperCase())
  ) {
    const csrf = document.cookie
      .split("; ")
      .find((c) => c.startsWith("rp1_csrf="))
      ?.slice(9);
    if (csrf) headers.set("X-CSRF-Token", decodeURIComponent(csrf));
  }
  let response: Response;
  try {
    response = await fetch(path, { ...init, headers, credentials: "include" });
  } catch {
    throw new ApiError(
      0,
      "network_unavailable",
      "无法连接量产系统，请连接公司网络或 VPN 后重试",
    );
  }
  if (response.status === 204) return undefined as T;

  const body = await response.json();
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith("/api/v1/auth/"))
      window.dispatchEvent(new Event("mfg:login-required"));
    throw new ApiError(
      response.status,
      body.error?.code ?? "network_error",
      (body.error?.message ?? "请求失败") +
        (body.error?.incident
          ? "（诊断编号 " + body.error.incident + "）"
          : ""),
      body.error?.incident,
    );
  }
  return body.data as T;
}

export function sendCredentials<T>(path: string, method: "POST" | "PUT", data: object) {
  if (location.protocol !== "https:") {
    throw new ApiError(0, "https_required", "请通过 HTTPS 打开量产平台后再输入账号密码。");
  }
  return api<T>(path, {method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)});
}
