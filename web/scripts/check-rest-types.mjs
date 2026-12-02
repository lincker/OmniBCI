#!/usr/bin/env node
/**
 * Verify web/src/api/rest-types.ts matches docs/openapi.json without POSIX-only tools.
 *
 * Usage:
 *   node scripts/check-rest-types.mjs ../docs/openapi.json src/api/rest-types.ts
 */
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import process from "node:process";

const [specPath, existingPath] = process.argv.slice(2);
if (!specPath || !existingPath) {
  console.error("Usage: check-rest-types.mjs <openapi.json> <rest-types.ts>");
  process.exit(2);
}

const require = createRequire(import.meta.url);
const pkgPath = require.resolve("openapi-typescript/package.json");
const pkg = JSON.parse(readFileSync(pkgPath, "utf8"));
const cliRel = typeof pkg.bin === "string" ? pkg.bin : pkg.bin["openapi-typescript"];
const cliPath = join(dirname(pkgPath), cliRel);
const tempDir = mkdtempSync(join(tmpdir(), "omnibci-codegen-"));
const tempFile = join(tempDir, "rest-types.check.ts");

try {
  execFileSync(process.execPath, [cliPath, specPath, "-o", tempFile], { stdio: "inherit" });
  const generated = readFileSync(tempFile, "utf8").replace(/\r\n/g, "\n");
  const existing = readFileSync(existingPath, "utf8").replace(/\r\n/g, "\n");
  if (existing !== generated) {
    console.error(`${existingPath} is out of date with ${specPath}; run \`npm --workspace web run codegen\`.`);
    process.exit(1);
  }
} finally {
  rmSync(tempDir, { recursive: true, force: true });
}
