#!/usr/bin/env node
/**
 * Generate web/src/api/ws-types.ts from the exported WsMessage schemas in docs/openapi.json.
 *
 * Usage:
 *   node scripts/generate-ws-types.mjs ../docs/openapi.json src/api/ws-types.ts
 *   node scripts/generate-ws-types.mjs --check ../docs/openapi.json src/api/ws-types.ts
 */
import { readFileSync, writeFileSync } from "node:fs";
import process from "node:process";

const REF_PREFIX = "#/components/schemas/";

function generate(specPath) {
  const spec = JSON.parse(readFileSync(specPath, "utf8"));
  const schemas = spec?.components?.schemas ?? {};
  const wsUnion = schemas.WsMessage;
  if (!wsUnion || !Array.isArray(wsUnion.anyOf) || wsUnion.anyOf.length === 0) {
    throw new Error(`Missing components.schemas.WsMessage union in ${specPath}`);
  }

  const members = wsUnion.anyOf.map((entry) => {
    const ref = entry?.$ref;
    if (typeof ref !== "string" || !ref.startsWith(REF_PREFIX)) {
      throw new Error(`Unexpected WsMessage union entry: ${JSON.stringify(entry)}`);
    }
    const name = ref.slice(REF_PREFIX.length);
    const schema = schemas[name];
    const eventName = schema?.properties?.event?.const;
    if (typeof eventName !== "string" || eventName.length === 0) {
      throw new Error(`WsMessage member ${name} is missing a const event discriminator`);
    }
    return { name, eventName };
  });

  const typeDefs = members.map(({ name }) => {
    if (name === "RuntimeStateChangedMessage") {
      return `export type ${name} = Omit<S["${name}"], "data"> & {\n  data: RuntimeSnapshot;\n};`;
    }
    return `export type ${name} = S["${name}"];`;
  });

  const unionMembers = members.map(({ name }) => `  | ${name}`).join("\n");
  const eventNames = members.map(({ eventName }) => `  ${JSON.stringify(eventName)},`).join("\n");

  return [
    "/**",
    " * WebSocket message types for /api/v1/ws/results.",
    " *",
    " * Auto-generated from docs/openapi.json (omnibci/presentation/schemas/ws.py).",
    " * Do not edit manually — run `npm --workspace web run codegen`.",
    " */",
    'import type { components } from "./rest-types";',
    'import type { RuntimeSnapshot } from "./client";',
    "",
    'type S = components["schemas"];',
    "",
    ...typeDefs,
    "",
    "export type WsMessage =",
    `${unionMembers};`,
    "",
    "const WS_EVENTS = new Set<string>([",
    eventNames,
    "]);",
    "",
    "/** Type guard for incoming raw JSON. */",
    "export function isWsMessage(value: unknown): value is WsMessage {",
    "  return (",
    '    typeof value === "object" &&',
    "    value !== null &&",
    '    "event" in value &&',
    '    typeof (value as { event: unknown }).event === "string" &&',
    "    WS_EVENTS.has((value as { event: string }).event)",
    "  );",
    "}",
    "",
  ].join("\n");
}

const args = process.argv.slice(2);
const check = args[0] === "--check";
const [specPath, outPath] = check ? args.slice(1) : args;
if (!specPath || !outPath) {
  console.error("Usage: generate-ws-types.mjs [--check] <openapi.json> <ws-types.ts>");
  process.exit(2);
}

const content = generate(specPath);
if (check) {
  const existing = readFileSync(outPath, "utf8").replace(/\r\n/g, "\n");
  if (existing !== content) {
    console.error(`${outPath} is out of date with ${specPath}; run \`npm --workspace web run codegen\`.`);
    process.exit(1);
  }
} else {
  writeFileSync(outPath, content, "utf8");
}
