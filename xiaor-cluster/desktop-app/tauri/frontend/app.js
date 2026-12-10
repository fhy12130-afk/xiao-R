const KEY_URL = "xiaor_workbench_url";
const KEY_AUTO = "xiaor_workbench_autoconnect";
// Build-time optional default URL placeholder (replaced by CI if provided)
const BUILD_DEFAULT_URL = document.documentElement.dataset.defaultUrl;
const FALLBACK_URL = (BUILD_DEFAULT_URL && BUILD_DEFAULT_URL.startsWith("http"))
  ? BUILD_DEFAULT_URL
  : "http://127.0.0.1:8788";

const urlInput = document.getElementById("urlInput");
const statusEl = document.getElementById("status");
const autoChk = document.getElementById("autoChk");
const savedChip = document.getElementById("savedChip");

function normalizeUrl(raw) {
  let s = (raw || "").trim().replace(/\/+$/, "");
  if (!s) return "";
  if (!/^https?:\/\//i.test(s)) s = "http://" + s;
  try {
    const u = new URL(s);
    if (u.protocol !== "http:" && u.protocol !== "https:") return "";
    return u.origin;
  } catch {
    return "";
  }
}

function setStatus(msg, cls = "") {
  statusEl.textContent = msg;
  statusEl.className = "status " + cls;
}

async function probe(baseUrl) {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), 3000);
  try {
    const resp = await fetch(baseUrl + "/api/health", { mode: "cors", cache: "no-store", signal: ctrl.signal });
    if (resp.ok) return { ok: true };
    return { ok: false, reason: "HTTP " + resp.status };
  } catch (e) {
    // Fallback: no-cors opaque reachability check in case CORS header differs
    try {
      const ctrl2 = new AbortController();
      const t2 = setTimeout(() => ctrl2.abort(), 2500);
      await fetch(baseUrl + "/", { mode: "no-cors", cache: "no-store", signal: ctrl2.signal });
      clearTimeout(t2);
      return { ok: true };
    } catch (e2) {
      return { ok: false, reason: (e && e.name === "AbortError") ? "连接超时（3s）" : "无法连接目标端口" };
    }
  } finally {
    clearTimeout(t);
  }
}

async function connect(rawUrl, skipSave = false) {
  const url = normalizeUrl(rawUrl);
  if (!url) {
    setStatus("请输入有效的 http:// 或 https:// 地址", "err");
    return;
  }
  if (!skipSave) {
    localStorage.setItem(KEY_URL, url);
    localStorage.setItem(KEY_AUTO, autoChk.checked ? "1" : "0");
  }
  setStatus("正在检测中枢连通性：" + url + " …");
  const r = await probe(url);
  if (r.ok) {
    setStatus("已连通，正在进入工作台…", "ok");
    window.location.replace(url + "/");
  } else {
    setStatus("暂时连不上 " + url + "（" + r.reason + "）。请确认 Headscale / WSL2 服务已启动后重试。", "err");
  }
}

document.querySelectorAll(".chip[data-url]").forEach((btn) => {
  btn.addEventListener("click", () => {
    urlInput.value = btn.dataset.url;
  });
});

document.getElementById("connectBtn").addEventListener("click", () => connect(urlInput.value));
document.getElementById("testBtn").addEventListener("click", async () => {
  const url = normalizeUrl(urlInput.value);
  if (!url) return setStatus("地址格式无效", "err");
  setStatus("正在检测 " + url + " …");
  const r = await probe(url);
  setStatus(r.ok ? "连通正常，可以点击「连接工作台」进入。" : "未连通：" + r.reason, r.ok ? "ok" : "err");
});
urlInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") connect(urlInput.value);
});

const saved = localStorage.getItem(KEY_URL) || FALLBACK_URL;
const auto = localStorage.getItem(KEY_AUTO) !== "0";
urlInput.value = saved;
autoChk.checked = auto;
if (saved && saved !== "http://127.0.0.1:8788") {
  savedChip.style.display = "inline-block";
  savedChip.textContent = "上次地址 (" + saved.replace(/^https?:\/\//, "") + ")";
  savedChip.addEventListener("click", () => { urlInput.value = saved; });
}

const params = new URLSearchParams(window.location.search);
if (params.get("config") !== "1" && auto && saved) {
  connect(saved, true);
}
