import fs from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "..");
const source = path.resolve(root, "node_modules/pdfjs-dist");

for (const [from, to] of [
  ["cmaps", "public/cmaps"],
  ["standard_fonts", "public/standard_fonts"],
]) {
  await fs.rm(path.join(root, to), { recursive: true, force: true });
  await fs.cp(path.join(source, from), path.join(root, to), { recursive: true });
}
console.log("copied pdf.js cmaps + standard fonts into public/");
