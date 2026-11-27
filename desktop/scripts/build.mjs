import { build } from "esbuild";
import { access, cp, mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";

const root = fileURLToPath(new URL("../", import.meta.url));
const renderer = path.join(root, "../web/dist");
try {
  await access(path.join(renderer, "index.html"));
} catch {
  console.error("Missing web renderer build at web/dist. Run `npm --workspace web run build` first.");
  process.exit(1);
}
await mkdir(path.join(root, "dist"), { recursive: true });
await build({
  entryPoints: { main: path.join(root, "src/main.ts"), preload: path.join(root, "src/preload.ts") },
  outdir: path.join(root, "dist"), outExtension: { ".js": ".cjs" },
  bundle: true, platform: "node", format: "cjs", target: "node22", external: ["electron"],
  sourcemap: true,
});
await cp(renderer, path.join(root, "dist/renderer"), { recursive: true });
