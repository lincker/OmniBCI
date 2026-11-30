import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import ts from "typescript";

const WEB_SRC = path.resolve(import.meta.dirname, "../src");
const DOMAIN_DIR = path.join(WEB_SRC, "domain");

function runtimeExternalImports(filePath) {
  const sourceText = fs.readFileSync(filePath, "utf8");
  const sourceFile = ts.createSourceFile(filePath, sourceText, ts.ScriptTarget.Latest, true);
  const violations = [];

  const isExternal = (specifier) => !specifier.startsWith("./");

  function visit(node) {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      const spec = node.moduleSpecifier.text;
      if (isExternal(spec)) {
        const clause = node.importClause;
        if (!clause) {
          violations.push(`side-effect import "${spec}"`);
        } else if (!clause.isTypeOnly) {
          const hasRuntimeDefault = Boolean(clause.name);
          const bindings = clause.namedBindings;
          const hasRuntimeNamespace = Boolean(bindings && ts.isNamespaceImport(bindings));
          const hasRuntimeNamed = Boolean(
            bindings &&
              ts.isNamedImports(bindings) &&
              bindings.elements.some((el) => !el.isTypeOnly),
          );
          if (hasRuntimeDefault || hasRuntimeNamespace || hasRuntimeNamed) {
            violations.push(`runtime import from "${spec}"`);
          }
        }
      }
    } else if (ts.isExportDeclaration(node) && node.moduleSpecifier && ts.isStringLiteral(node.moduleSpecifier)) {
      const spec = node.moduleSpecifier.text;
      if (isExternal(spec) && !node.isTypeOnly) {
        const clause = node.exportClause;
        const allTypeOnly = Boolean(
          clause && ts.isNamedExports(clause) && clause.elements.every((el) => el.isTypeOnly),
        );
        if (!allTypeOnly) {
          violations.push(`runtime re-export from "${spec}"`);
        }
      }
    } else if (ts.isCallExpression(node)) {
      const callee = node.expression;
      const isDynamicImport = callee.kind === ts.SyntaxKind.ImportKeyword;
      const isRequire = ts.isIdentifier(callee) && callee.text === "require";
      if ((isDynamicImport || isRequire) && node.arguments.length > 0) {
        const first = node.arguments[0];
        const spec = ts.isStringLiteral(first) ? first.text : "<dynamic>";
        if (!spec.startsWith("./")) {
          violations.push(`${isDynamicImport ? "dynamic import" : "require"}(${JSON.stringify(spec)})`);
        }
      }
    }
    ts.forEachChild(node, visit);
  }

  visit(sourceFile);
  return violations;
}

test("web/src/domain/*.ts has zero runtime external imports", () => {
  const entries = fs.readdirSync(DOMAIN_DIR).filter((name) => /\.tsx?$/.test(name)).sort();
  assert.ok(entries.length > 0, "Expected domain TypeScript modules");

  const allViolations = [];
  for (const name of entries) {
    const violations = runtimeExternalImports(path.join(DOMAIN_DIR, name));
    for (const violation of violations) {
      allViolations.push(`${name}: ${violation}`);
    }
  }
  assert.deepEqual(allViolations, [], `Domain purity violated:\n${allViolations.join("\n")}`);
});

test("web/src root keeps only the 5 entry .tsx files", () => {
  const rootTsx = fs
    .readdirSync(WEB_SRC, { withFileTypes: true })
    .filter((entry) => entry.isFile() && entry.name.endsWith(".tsx"))
    .map((entry) => entry.name)
    .sort();
  assert.deepEqual(rootTsx, [
    "App.tsx",
    "BrowserApp.tsx",
    "DesktopApp.tsx",
    "i18n.tsx",
    "main.tsx",
  ]);
});
