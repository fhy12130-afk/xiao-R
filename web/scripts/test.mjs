import { access } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
await access(resolve(here, "../src/api/types.gen.ts"));
await access(resolve(here, "../src/api/events.ts"));
await access(resolve(here, "../src/api/client.ts"));
await access(resolve(here, "../src/app.ts"));
await access(resolve(here, "../src/features/tasks.ts"));
console.log("web contract type smoke test passed");
