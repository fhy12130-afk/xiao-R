import { access } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
await access(resolve(here, "../src/api/types.gen.ts"));
await access(resolve(here, "../src/app.ts"));
for (const feature of ["approvals", "memories", "people", "profile", "reminders", "plugins", "settings", "tasks"]) {
  await access(resolve(here, `../src/features/${feature}.ts`));
}
console.log("web contract build smoke test passed");
