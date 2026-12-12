// Lets `node --test` load the app's TypeScript and TSX with no extra dependency: resolves the "@/" alias and
// extensionless imports, and transpiles .ts/.tsx with the project's own `typescript` (JSX: react-jsx).
// Used by `npm test` (node --import ./tests/register.mjs --test tests/*.test.tsx).
import { existsSync, readFileSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import ts from "typescript";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SUFFIXES = ["", ".ts", ".tsx", "/index.ts", "/index.tsx"];

function find(base) {
  for (const suffix of SUFFIXES) {
    const candidate = base + suffix;
    if (existsSync(candidate) && statSync(candidate).isFile()) return candidate;
  }
  return null;
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    const parent = context.parentURL?.startsWith("file:") ? fileURLToPath(context.parentURL) : null;
    let base = null;
    if (specifier.startsWith("@/")) base = path.join(root, specifier.slice(2));
    else if (parent && !parent.includes("node_modules") && /^\.\.?\//.test(specifier)) {
      base = path.resolve(path.dirname(parent), specifier);
    }
    const file = base ? find(base) : null;
    if (file) return { url: pathToFileURL(file).href, shortCircuit: true };
    try {
      return nextResolve(specifier, context);
    } catch (error) {
      // CommonJS packages without an "exports" map ("next/navigation") need the extension in ESM.
      if (error?.code === "ERR_MODULE_NOT_FOUND" && /^[@\w][^:]*\/[^.]+$/.test(specifier)) {
        return nextResolve(`${specifier}.js`, context);
      }
      throw error;
    }
  },
  load(url, context, nextLoad) {
    if (/\.tsx?$/.test(url) && !url.includes("/node_modules/")) {
      const fileName = fileURLToPath(url);
      const { outputText } = ts.transpileModule(readFileSync(fileName, "utf8"), {
        fileName,
        compilerOptions: {
          module: ts.ModuleKind.ESNext,
          target: ts.ScriptTarget.ES2022,
          jsx: ts.JsxEmit.ReactJSX,
          esModuleInterop: true,
        },
      });
      return { format: "module", source: outputText, shortCircuit: true };
    }
    return nextLoad(url, context);
  },
});
