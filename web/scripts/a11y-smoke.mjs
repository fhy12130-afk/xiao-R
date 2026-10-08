import { readFile } from "node:fs/promises";
const files = ["src/app.ts", "src/features/profile.ts", "src/features/tasks.ts", "src/ui/ApprovalCard.ts"];
for (const file of files) {
  const source = await readFile(file, "utf8");
  if (!source.includes("textContent")) throw new Error(`${file}: user text must use textContent`);
  if ((source.match(/createElement\("button"\)/g) || []).length && !source.includes("textContent")) throw new Error(`${file}: unlabeled button`);
}
console.log(`a11y static smoke passed (${files.length} files)`);
