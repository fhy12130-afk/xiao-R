import { cp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const desktop = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const source = resolve(desktop, "../src/abs_lab/web");
const output = resolve(desktop, "dist");
const staticOutput = join(output, "static");
const apiOrigin = process.env.ABS_DESKTOP_API_ORIGIN || "http://127.0.0.1:8765";

await rm(output, { recursive: true, force: true });
await mkdir(staticOutput, { recursive: true });

let index = await readFile(join(source, "index.html"), "utf8");
index = index
  .replaceAll('href="/static/', 'href="./static/')
  .replaceAll('src="/static/', 'src="./static/')
  .replace(
    '<script type="module" src="./static/app.js"></script>',
    '<script src="./static/runtime.js"></script>\n<script type="module" src="./static/app.js"></script>',
  );
await writeFile(join(output, "index.html"), index, "utf8");
await writeFile(
  join(staticOutput, "runtime.js"),
  `globalThis.__ABS_API_ORIGIN__ = ${JSON.stringify(apiOrigin)};\n`,
  "utf8",
);

for (const name of ["app.js", "api.js", "chat.js", "panels.js", "style.css"]) {
  await cp(join(source, name), join(staticOutput, name));
}

console.log(`desktop frontend prepared: ${output}`);
