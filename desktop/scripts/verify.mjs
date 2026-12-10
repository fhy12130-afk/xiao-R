// Static checks for the desktop shell (no Rust needed). Real build/sign/install checks
// can only run on macOS/Windows; see desktop/README.md.
import { access, readFile, readdir } from "node:fs/promises";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(fileURLToPath(new URL("../", import.meta.url)));
const required = [
  "package.json",
  "src-tauri/Cargo.toml",
  "src-tauri/build.rs",
  "src-tauri/src/main.rs",
  "src-tauri/tauri.conf.json",
  "src-tauri/capabilities/default.json",
  "scripts/build-frontend.mjs",
  "scripts/build-sidecar.sh",
  "scripts/build-sidecar.ps1",
];
for (const file of required) await access(join(root, file));

const config = JSON.parse(await readFile(join(root, "src-tauri/tauri.conf.json"), "utf8"));
if (config.build?.frontendDist !== "../dist") throw new Error("frontendDist must point at desktop/dist");
if (!config.bundle?.externalBin?.includes("binaries/abs-core")) throw new Error("bundle.externalBin must include binaries/abs-core");
const icons = config.bundle?.icon || [];
for (const icon of icons) await access(join(root, "src-tauri", icon));
for (const ext of [".icns", ".ico"]) {
  if (!icons.some((icon) => icon.endsWith(ext))) throw new Error(`bundle.icon needs a ${ext} file (macOS / Windows)`);
}
const label = config.app?.windows?.[0]?.label;
const capability = JSON.parse(await readFile(join(root, "src-tauri/capabilities/default.json"), "utf8"));
if (!capability.windows?.includes(label)) throw new Error("capabilities/default.json must target the main window label");
if (!capability.permissions?.includes("notification:default")) throw new Error("notifications need notification:default");
if (config.app?.withGlobalTauri !== true) throw new Error("native notifications need withGlobalTauri enabled");
const delivery = await readFile(join(root, "../src/abs_lab/web/delivery.js"), "utf8");
if (!delivery.includes("globalThis.__TAURI__") || !delivery.includes("sendNotification")) {
  throw new Error("desktop delivery must use the native notification API");
}

const main = await readFile(join(root, "src-tauri/src/main.rs"), "utf8");
for (const marker of [
  "GET /api/health",   // reuse only a Core that speaks the health contract
  "127.0.0.1",
  "current_exe()",        // externalBin lives next to the executable in a bundle
  "ABS_PARENT_PID",       // Core stops itself if the shell dies
  "core.log",             // Core output is kept for diagnosis
  "-TERM",                // graceful stop before kill
  ".build(tauri::generate_context!())",
]) {
  if (!main.includes(marker)) throw new Error(`desktop lifecycle guard missing: ${marker}`);
}
if (main.includes("ABS_API_TOKEN")) throw new Error("the desktop probe must never access the API token");
if (main.includes("core_is_running")) throw new Error("desktop must verify the Core health contract, not only TCP reachability");
if (main.includes("tauri_plugin_shell")) throw new Error("the shell plugin is not used; keep it out of the bundle");

if (process.argv.includes("--require-sidecar")) {
  const binaries = await readdir(join(root, "src-tauri/binaries"));
  if (!binaries.some((file) => file.startsWith("abs-core-") && !file.endsWith(".json"))) {
    throw new Error("no target-specific abs-core sidecar found; run the platform build-sidecar script first");
  }
}
if (!process.argv.includes("--allow-missing")) {
  const index = await readFile(join(root, "dist/index.html"), "utf8");
  if (!index.includes("./static/runtime.js")) throw new Error("dist/index.html is missing the desktop runtime");
  await access(join(root, "dist/static/app.js"));
}
console.log(`desktop scaffold verified (${required.length} files, ${icons.length} icons)`);
