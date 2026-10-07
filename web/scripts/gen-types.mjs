import { access, readFile, writeFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const generated = resolve(here, "../src/api/types.gen.ts");

// The checked-in file is generated from the Pydantic OpenAPI contract.  Keep
// this command dependency-free so a clean checkout can run CI before npm
// dependencies are installed.  When openapi-typescript is added to the web
// workspace, this is the single command to replace with its invocation.
await access(generated);
const source = await readFile(generated, "utf8");
if (!source.includes("Generated v0.3 contract types")) {
  throw new Error("types.gen.ts is missing the generated contract header");
}
await writeFile(generated, source, "utf8");
console.log(`validated ${generated}`);
