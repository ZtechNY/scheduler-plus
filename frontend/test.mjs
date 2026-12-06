import * as esbuild from "esbuild";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const tempDir = mkdtempSync(join(tmpdir(), "scheduler-plus-test-"));
const outFile = join(tempDir, "modes-helpers.test.mjs");

try {
  await esbuild.build({
    entryPoints: ["tests/modes-helpers.test.ts"],
    bundle: true,
    platform: "node",
    format: "esm",
    target: "node20",
    outfile: outFile,
  });
  const result = spawnSync(process.execPath, ["--test", outFile], {
    stdio: "inherit",
  });
  process.exitCode = result.status ?? 1;
} finally {
  rmSync(tempDir, { recursive: true, force: true });
}
