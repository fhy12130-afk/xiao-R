// 和 Core 通信。桌面版通过 runtime.js 设置 __ABS_API_ORIGIN__；网页版同源。
const ORIGIN = globalThis.__ABS_API_ORIGIN__ || "";

export class ApiError extends Error {
  constructor(message, { code = "", status = 0 } = {}) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

// Core 的错误有三种形状：{ok:false,error}、FastAPI 的 {detail}、纯文本。都转成一句中文。
async function parse(res) {
  const raw = await res.text();
  let body = null;
  try { body = raw ? JSON.parse(raw) : null; } catch { /* 纯文本错误 */ }
  if (body && typeof body === "object" && "ok" in body) {
    if (body.ok) return body.data;
    throw new ApiError(body.error?.message || "请求没有成功。", { code: body.error?.code, status: res.status });
  }
  if (!res.ok) {
    const detail = Array.isArray(body?.detail) ? body.detail.map((d) => d.msg).join("；") : body?.detail;
    throw new ApiError(detail || raw || `请求没有成功（${res.status}）。`, { status: res.status });
  }
  return body;
}

export async function api(path, { method = "GET", body } = {}) {
  const headers = { "X-ABS-Client": "app" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let res;
  try {
    res = await fetch(ORIGIN + "/api/v1" + path, {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError("没连上秘书。", { code: "OFFLINE" });
  }
  return parse(res);
}

export const get = (path) => api(path);
export const post = (path, body) => api(path, { method: "POST", body });
export const patch = (path, body) => api(path, { method: "PATCH", body });
export const del = (path) => api(path, { method: "DELETE" });

// 对话：/message/stream 每轮只回一个 message 事件，读完整个响应再解析。
export async function say(text) {
  let res;
  try {
    res = await fetch(ORIGIN + "/api/v1/message/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-ABS-Client": "app" },
      body: JSON.stringify({ text }),
    });
  } catch {
    throw new ApiError("没连上秘书。", { code: "OFFLINE" });
  }
  const type = res.headers.get("content-type") || "";
  if (!type.includes("text/event-stream")) return parse(res);
  const raw = await res.text();
  const line = raw.split("\n").find((x) => x.startsWith("data: ") && x !== "data: {}");
  if (!line) throw new ApiError("秘书没有回复。");
  const envelope = JSON.parse(line.slice(6));
  if (!envelope.ok) throw new ApiError(envelope.error?.message || "这句话没有处理成功。", { code: envelope.error?.code });
  return envelope.data;
}

// 策略动作可能返回 200 但 status=failed，把失败原因取出来。
export function actionError(result) {
  if (result && result.status === "failed") return result.error?.message || "没有完成。";
  return "";
}
