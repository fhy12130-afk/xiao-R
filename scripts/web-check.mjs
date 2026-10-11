// Fast, dependency-free checks for the app UI in src/abs_lab/web (no build step).
// Real behaviour is covered by scripts/ui-smoke.py in a browser; this catches the
// cheap mistakes first: syntax, broken imports, unsafe HTML, files the server won't serve.
import { execFileSync } from "node:child_process";
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const web = resolve(dirname(fileURLToPath(import.meta.url)), "../src/abs_lab/web");
const files = readdirSync(web);
const js = files.filter((f) => f.endsWith(".js"));
const SERVED = /^[a-z0-9][a-z0-9_-]*\.(?:js|css|svg|png)$/;  // same rule as _STATIC_NAME in api.py
const problems = [];

for (const file of files) {
  if (file !== "index.html" && !SERVED.test(file)) problems.push(`${file}: the Core will not serve this file name`);
}

for (const file of js) {
  try {
    execFileSync(process.execPath, ["--check", join(web, file)], { stdio: "pipe" });
  } catch (error) {
    problems.push(`${file}: syntax error\n${String(error.stderr)}`);
  }
  const src = readFileSync(join(web, file), "utf8");
  if (/\.(innerHTML|outerHTML)\s*=|insertAdjacentHTML|document\.write\(/.test(src)) {
    problems.push(`${file}: writes HTML; user text must go through textContent`);
  }
  for (const m of src.matchAll(/import\s*\{([^}]+)\}\s*from\s*"\.\/([^"]+)"/g)) {
    if (!files.includes(m[2])) { problems.push(`${file}: imports missing file ${m[2]}`); continue; }
    const target = readFileSync(join(web, m[2]), "utf8");
    for (const raw of m[1].split(",").map((s) => s.trim()).filter(Boolean)) {
      const name = raw.split(/\s+as\s+/)[0];
      const exported = new RegExp(`export\\s+(async\\s+)?(function|const|let|class)\\s+${name}\\b|export\\s*\\{[^}]*\\b${name}\\b`);
      if (!exported.test(target)) problems.push(`${file}: ${m[2]} does not export ${name}`);
    }
  }
}

const index = readFileSync(join(web, "index.html"), "utf8");
for (const m of index.matchAll(/(?:href|src)="\/static\/([^"]+)"/g)) {
  if (!files.includes(m[1])) problems.push(`index.html: references missing /static/${m[1]}`);
}
if (!index.includes("<!-- desktop-runtime -->")) problems.push("index.html: missing <!-- desktop-runtime --> marker used by the desktop build");

if (problems.length) {
  console.error(problems.join("\n"));
  process.exit(1);
}
console.log(`web check passed (${js.length} modules, ${files.length} files)`);
