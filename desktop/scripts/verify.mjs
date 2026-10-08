import { access, readFile } from "node:fs/promises";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(fileURLToPath(new URL("../", import.meta.url)));
const required = [
  "package.json",
  "src-tauri/Cargo.toml",
  "src-tauri/build.rs",
  "src-tauri/src/main.rs",
  "src-tauri/tauri.conf.json",
];
for (const file of required) await access(join(root, file));
const config = JSON.parse(await readFile(join(root, "src-tauri/tauri.conf.json"), "utf8"));
if (config.build?.frontendDist !== "../../web/dist") throw new Error("frontendDist must point at web/dist");
for (const icon of config.bundle?.icon || []) await access(join(root, "src-tauri", icon));
if (!process.argv.includes("--allow-missing")) await access(resolve(root, "../web/dist"));
console.log(`desktop scaffold verified (${required.length} files)`);
