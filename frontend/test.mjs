import * as esbuild from "esbuild";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const tempDir = mkdtempSync(join(tmpdir(), "scheduler-plus-test-"));
const testFiles = readdirSync("tests").filter((name) => name.endsWith(".test.ts"));
const outFiles = testFiles.map((name) => join(tempDir, name.replace(/\.ts$/, ".mjs")));

try {
  await esbuild.build({
    entryPoints: testFiles.map((name) => `tests/${name}`),
    bundle: true,
    platform: "node",
    format: "esm",
    target: "node20",
    outdir: tempDir,
    outExtension: { ".js": ".mjs" },
  });
  const result = spawnSync(process.execPath, ["--test", ...outFiles], {
    stdio: "inherit",
  });
  process.exitCode = result.status ?? 1;
} finally {
  rmSync(tempDir, { recursive: true, force: true });
}
