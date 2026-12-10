// 把 src/abs_lab/web 复制成 Tauri 随包的界面：静态路径改成相对路径，并注入 runtime.js
// （告诉界面 Core 的地址，以及「现在是桌面版」）。
import { cp, mkdir, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { dirname, extname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const desktop = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const source = resolve(desktop, "../src/abs_lab/web");
const output = resolve(desktop, "dist");
const staticOutput = join(output, "static");
const endpoint = new URL(process.env.ABS_DESKTOP_API_ORIGIN || `http://127.0.0.1:${process.env.ABS_CORE_PORT || "8765"}`);
if (!["http:", "https:"].includes(endpoint.protocol) || !["127.0.0.1", "localhost", "[::1]"].includes(endpoint.hostname) ||
    endpoint.username || endpoint.password || endpoint.pathname !== "/" || endpoint.search || endpoint.hash) {
  throw new Error("桌面 Core 地址必须是无凭据的本机 HTTP(S) origin");
}
const apiOrigin = endpoint.origin;
const MARKER = "<!-- desktop-runtime -->";

await rm(output, { recursive: true, force: true });
await mkdir(staticOutput, { recursive: true });

let index = await readFile(join(source, "index.html"), "utf8");
if (!index.includes(MARKER)) throw new Error(`index.html 缺少 ${MARKER} 标记`);
index = index
  .replaceAll('href="/static/', 'href="./static/')
  .replaceAll('src="/static/', 'src="./static/')
  .replace(MARKER, '<script src="./static/runtime.js"></script>');
await writeFile(join(output, "index.html"), index, "utf8");
await writeFile(
  join(staticOutput, "runtime.js"),
  `globalThis.__ABS_API_ORIGIN__ = ${JSON.stringify(apiOrigin)};\nglobalThis.__ABS_DESKTOP__ = true;\n`,
  "utf8",
);

const copied = [];
for (const name of await readdir(source)) {
  if ([".js", ".css", ".svg", ".png"].includes(extname(name))) {
    await cp(join(source, name), join(staticOutput, name));
    copied.push(name);
  }
}

console.log(`desktop frontend prepared: ${output} (${copied.length} files)`);
