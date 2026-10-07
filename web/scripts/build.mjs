import { access } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
await access(resolve(here, "../src/api/types.gen.ts"));
console.log("web contract build smoke test passed");
