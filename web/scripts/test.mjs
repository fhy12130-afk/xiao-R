import { access, readFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
await access(resolve(here, "../src/api/types.gen.ts"));
await access(resolve(here, "../src/api/events.ts"));
await access(resolve(here, "../src/api/client.ts"));
await access(resolve(here, "../src/app.ts"));
await access(resolve(here, "../src/features/tasks.ts"));
for (const feature of ["approvals", "memories", "people", "profile", "reminders", "plugins", "settings", "tasks"]) {
  await access(resolve(here, `../src/features/${feature}.ts`));
}
const app = await readFile(resolve(here, "../src/app.ts"), "utf8");
for (const route of ["conversation", "tasks", "inbox", "memories", "people", "profile", "reminders", "plugins", "settings"]) {
  if (!app.includes(`key: "${route}"`)) throw new Error(`missing M2 route: ${route}`);
}
const client = await readFile(resolve(here, "../src/api/client.ts"), "utf8");
for (const endpoint of ["/memories", "/people", "/reminders", "/plugins", "/plugins/install", "/settings", "/vault/sync"]) {
  if (!client.includes(endpoint)) throw new Error(`missing web API endpoint: ${endpoint}`);
}
console.log("web contract type smoke test passed");
