"""Read the TypeScript import graph using a trusted TypeScript compiler installation."""

import json
import os
import shutil
from pathlib import Path

from selection import GRAPH_SECONDS, Graph, Unavailable, inside, matches, run, under

_TESTS = [f"**/*.{kind}.{suffix}" for suffix in ("ts", "tsx", "mts", "cts", "js", "jsx", "mjs", "cjs")
          for kind in ("test", "spec")]
_MANIFESTS = {"package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml",
              "yarn.lock", "bun.lock", "bun.lockb"}


def roots(path: str, config: dict) -> bool:
    return any(under(path, folder) for folder in config["roots"])


def tests(config: dict, files: set[str]) -> set[str]:
    return {path for path in files if roots(path, config) and matches(path, config.get("tests", _TESTS))}


def setup(path: str, config: dict) -> bool:
    return path == config["tsconfig"] or matches(path, config.get("whole", [])) or (
        Path(path).name in _MANIFESTS and (roots(path, config) or any(
            under(folder, Path(path).parent.as_posix()) for folder in config["roots"]
        ))
    )


def _trusted(path: Path, checkouts: tuple[Path, ...], tool: str) -> Path:
    resolved = path.resolve()
    if any(resolved.is_relative_to(checkout) for checkout in checkouts):
        raise Unavailable(f"the {tool} is inside the checkout")
    return resolved


def compiler(checkouts: tuple[Path, ...]) -> Path:
    if named := os.getenv("SHIPLINE_TYPESCRIPT"):
        path = Path(named)
    elif tsc := shutil.which("tsc"):
        path = Path(tsc).resolve().parent.parent / "lib/typescript.js"
    else:
        raise Unavailable("the TypeScript compiler is unavailable")
    if not path.is_absolute() or not path.is_file():
        raise Unavailable("the TypeScript compiler must be an installed absolute entry point")
    return _trusted(path, checkouts, "TypeScript compiler")


def graph(root: Path, config: dict, files: set[str], checkouts: tuple[Path, ...]) -> tuple[Graph, set[str]]:
    tsconfig = inside(root, config["tsconfig"])
    for folder in config["roots"]:
        if not inside(root, folder).is_dir():
            raise Unavailable("a TypeScript root is missing")
    selected = tests(config, files)
    checkouts = (root, *(checkout.resolve() for checkout in checkouts))
    entry = compiler(checkouts)
    node = shutil.which("node")
    if not node:
        raise Unavailable("Node.js is unavailable")
    raw = run(root, str(_trusted(Path(node), checkouts, "Node.js executable")),
              "-e", _READ_IMPORTS, str(entry), str(tsconfig),
              data=json.dumps({"files": sorted(files), "roots": config["roots"], "tests": sorted(selected)}),
              timeout=GRAPH_SECONDS, env={**os.environ, "NODE_OPTIONS": "", "NODE_PATH": ""})
    try:
        answer = json.loads(raw)
        if "error" in answer:
            raise Unavailable(answer["error"])
        imports = {path: set(dependencies) for path, dependencies in answer["imports"].items()}
        setup = set(answer["setup"])
    except (KeyError, AttributeError, TypeError, ValueError):
        raise Unavailable("the TypeScript compiler did not return an import graph") from None
    return Graph({path: {path} for path in imports}, imports, {path: path for path in selected}), setup


# The compiler parses and resolves imports without loading, building or testing repository modules.
_READ_IMPORTS = r"""
const fs = require("node:fs");
const path = require("node:path");
const {isBuiltin} = require("node:module");
const ts = require(process.argv[1]);
const config = process.argv[2];
const root = process.cwd();
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const files = new Set(input.files);
const tests = new Set(input.tests);
const imports = new Map();
const setup = new Set();
const extension = /\.[cm]?[jt]sx?$/;
const declaration = /\.d\.[cm]?ts$/;
const javascript = /\.[cm]?jsx?$/;
const loaderNames = new Set(["require", "createRequire", "_load"]);
const inertAssets = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico", ".bmp",
  ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".webm", ".wav", ".ogg", ".txt", ".csv"]);
// Test framework calls that load or replace a module named by their first argument.
const frameworkLoaders = new Set(["requireActual", "importActual", "requireMock", "importMock", "mock",
  "doMock", "unmock", "dontMock", "createMockFromModule", "genMockFromModule", "unstable_mockModule"]);
const runtimeExtensions = {".ts": [".js"], ".tsx": [".js", ".jsx"], ".mts": [".mjs"], ".cts": [".cjs"]};

function relative(name) {
  const file = path.relative(root, name);
  return file !== ".." && !file.startsWith("../") && !path.isAbsolute(file) ? file : null;
}

function checkedRead(name) {
  if (relative(name) === null || fs.realpathSync(name) !== path.resolve(name)) {
    throw new Error("a TypeScript input travels outside its checked out path");
  }
  return fs.readFileSync(name, "utf8");
}

function compileConfig() {
  const host = {
    ...ts.sys,
    readFile(name) {
      if (!ts.sys.fileExists(name)) return undefined;
      const file = relative(name);
      if (files.has(file)) setup.add(file);
      return checkedRead(name);
    },
    onUnRecoverableConfigFileDiagnostic() {
      throw new Error("the TypeScript project config could not be read");
    },
    // The checkout's tracked sources, plus their imports, determine the graph's scope.
    readDirectory: () => [],
  };
  const parsed = ts.getParsedCommandLineOfConfigFile(config, {}, host);
  if (!parsed || parsed.errors.some(error => error.code !== 18003)) {
    throw new Error("the TypeScript project config could not be read");
  }
  return parsed.options;
}

function inspect(file, options, resolutionCache, runtime, runtimeCache, pending) {
  const dependencies = new Set();
  imports.set(file, dependencies);
  if (!extension.test(file)) return;
  const absolute = path.join(root, file);
  const source = ts.createSourceFile(absolute, checkedRead(absolute), ts.ScriptTarget.Latest, true);
  if (source.parseDiagnostics.length) throw new Error("a TypeScript source did not parse");
  // A CommonJS module is a module too: its declarations are not global.
  let commonjs = false;
  function add(name) {
    const imported = relative(name);
    if (imported === null || !files.has(imported)) {
      throw new Error("a local TypeScript dependency is outside the tracked sources");
    }
    if (fs.realpathSync(name) !== path.resolve(name)) {
      throw new Error("a TypeScript dependency is a symbolic link");
    }
    dependencies.add(imported);
    if (!imports.has(imported)) pending.add(imported);
  }
  function addModule(module) {
    const resolved = module.resolvedFileName;
    const original = module.originalPath || resolved;
    const installed = original.split(path.sep).includes("node_modules") &&
      resolved.split(path.sep).includes("node_modules");
    if (!module.isExternalLibraryImport || files.has(relative(resolved)) || !installed) {
      add(resolved);
      return true;
    }
    return false;
  }
  function addRuntimeSiblings(name) {
    const extension = path.extname(name);
    if (declaration.test(name)) return;
    for (const extensionForRuntime of runtimeExtensions[extension] || []) {
      const candidate = name.slice(0, -extension.length) + extensionForRuntime;
      if (files.has(relative(candidate))) add(candidate);
    }
  }
  function resolve(specifier, typeOnly = false) {
    if (!specifier || !ts.isStringLiteralLike(specifier)) {
      throw new Error("a TypeScript import is computed at runtime");
    }
    const name = specifier.text;
    // A suite may contain both ESM and CJS loaders. Include edges in both modes.
    let resolved = false;
    for (const mode of [ts.ModuleKind.ESNext, ts.ModuleKind.CommonJS]) {
      const module = ts.resolveModuleName(name, absolute, options, ts.sys, resolutionCache,
                                          undefined, mode).resolvedModule;
      if (!module) continue;
      resolved = true;
      const local = addModule(module);
      const typed = module.resolvedFileName;
      if (!typeOnly && runtimeExtensions[path.extname(typed)]) {
        // An explicit .js import can type-check against .ts or .d.ts while
        // executing JavaScript. Keep both edges for tracked implementations.
        if (local) addRuntimeSiblings(typed);
        const implementation = ts.resolveModuleName(name, absolute, runtime, ts.sys,
                                                     runtimeCache, undefined, mode).resolvedModule;
        if (implementation && !declaration.test(implementation.resolvedFileName)) {
          if (addModule(implementation)) addRuntimeSiblings(implementation.resolvedFileName);
        } else if (local && declaration.test(typed) && !isBuiltin(name)) {
          throw new Error("a TypeScript runtime dependency could not be resolved");
        }
      }
    }
    if (!resolved && !isBuiltin(name)) {
      // A relative import of a tracked file the compiler does not resolve, such as a
      // stylesheet or an image, is an edge to that file.
      // Only a file that cannot load anything in turn is a leaf: a raster image, a font,
      // media or plain text. A stylesheet, an SVG or a component can load other files.
      const target = /^\.\.?\//.test(name) ? path.resolve(path.dirname(absolute), name) : null;
      const suffix = target === null ? "" : path.extname(target).toLowerCase();
      if (target === null || !files.has(relative(target)) || !inertAssets.has(suffix)) {
        throw new Error("a TypeScript import could not be resolved");
      }
      add(target);
    }
  }
  for (const reference of source.referencedFiles) {
    add(path.resolve(path.dirname(absolute), reference.fileName));
  }
  function bare(node) {
    while (ts.isParenthesizedExpression(node) || ts.isAsExpression(node) || ts.isNonNullExpression(node) ||
           ts.isTypeAssertionExpression(node) || (ts.isSatisfiesExpression && ts.isSatisfiesExpression(node))) {
      node = node.expression;
    }
    return node;
  }
  function named(node, name) {
    return ts.isIdentifier(node) && node.text === name;
  }
  function outer(node) {
    let parent = node.parent;
    while (parent && parent.expression === node && (ts.isParenthesizedExpression(parent) ||
           ts.isAsExpression(parent) || ts.isNonNullExpression(parent) || ts.isTypeAssertionExpression(parent) ||
           (ts.isSatisfiesExpression && ts.isSatisfiesExpression(parent)))) {
      node = parent;
      parent = node.parent;
    }
    return [node, parent];
  }
  // `require` that is called, read for a member (require.resolve, require.cache), tested with
  // typeof or declared loads nothing the graph misses. Passed around, it can load anything.
  function boundRequire(node) {
    const [self, parent] = outer(node);
    // A member named require, as in module.require or require.main.require, loads relative
    // to another module, so it is not bound here.
    return (ts.isCallExpression(parent) && parent.expression === self) ||
      (ts.isPropertyAccessExpression(parent) && parent.expression === self) ||
      ts.isTypeOfExpression(parent) || ts.isTypeQueryNode(parent) ||
      (ts.isQualifiedName(parent) && parent.left === node) ||
      // A declared name only: a parameter, a destructured binding or an initialised variable
      // named require can hold any loader.
      (parent.name === node && !ts.isShorthandPropertyAssignment(parent) &&
       !ts.isPropertyAccessExpression(parent) && !ts.isBindingElement(parent) && !ts.isParameter(parent) &&
       !(ts.isVariableDeclaration(parent) && parent.initializer));
  }
  function moduleUrl(node) {
    const base = node && bare(node);
    return base && ts.isPropertyAccessExpression(base) && base.name.text === "url" &&
      ts.isMetaProperty(bare(base.expression));
  }
  function visit(node) {
    if (ts.isImportDeclaration(node) || (ts.isExportDeclaration(node) && node.moduleSpecifier)) {
      resolve(node.moduleSpecifier, node.isTypeOnly || node.importClause?.isTypeOnly);
    } else if (ts.isExternalModuleReference(node)) {
      resolve(node.expression);
    } else if (ts.isImportTypeNode(node) && ts.isLiteralTypeNode(node.argument)) {
      resolve(node.argument.literal, true);
    } else if (ts.isCallExpression(node)) {
      const callee = bare(node.expression);
      const member = ts.isPropertyAccessExpression(callee) ? callee : null;
      const object = member && bare(member.expression);
      if (callee.kind === ts.SyntaxKind.ImportKeyword || named(callee, "require")) {
        commonjs ||= named(callee, "require");
        resolve(node.arguments[0]);
      } else if (object && named(object, "require")) {
        // require.resolve names one module. Other members, such as require.context, load a
        // computed set of modules.
        if (member.name.text !== "resolve") resolve(undefined);
        resolve(node.arguments[0]);
      } else if (object && ts.isMetaProperty(object) && object.keywordToken === ts.SyntaxKind.ImportKeyword) {
        // import.meta.glob and import.meta.resolve load modules the import graph cannot list.
        resolve(undefined);
      } else if (object && (named(object, "jest") || named(object, "vi")) && frameworkLoaders.has(member.name.text)) {
        resolve(node.arguments[0]);
      } else if (named(callee, "eval") || named(callee, "Function")) {
        // Code built at run time can load anything.
        resolve(undefined);
      } else if (named(callee, "createRequire") || (member && member.name.text === "createRequire")) {
        // A require of its own, which the graph cannot follow.
        resolve(undefined);
      }
    } else if (ts.isNewExpression(node) && named(bare(node.expression), "URL") && moduleUrl(node.arguments?.[1])) {
      // new URL("./worker.ts", import.meta.url) hands a module to a worker or loader.
      resolve(undefined);
    } else if (named(node, "require") && !boundRequire(node)) {
      resolve(undefined);
    } else if (named(node, "createRequire") || named(node, "_load")) {
      // Imported, aliased or read from the module object, each loads modules of its own.
      resolve(undefined);
    } else if (ts.isElementAccessExpression(node) && (!ts.isStringLiteralLike(node.argumentExpression) ||
               loaderNames.has(node.argumentExpression.text)) &&
               (named(bare(node.expression), "require") || named(bare(node.expression), "module") ||
                (ts.isStringLiteralLike(node.argumentExpression) && loaderNames.has(node.argumentExpression.text)))) {
      // module["require"], require[name] and the like.
      resolve(undefined);
    } else if (ts.isNewExpression(node) && named(bare(node.expression), "Function")) {
      resolve(undefined);
    } else if (ts.isPropertyAccessExpression(node) && (named(node.expression, "exports") ||
               (named(node.expression, "module") && node.name.text === "exports"))) {
      commonjs = true;
    }
    ts.forEachChild(node, visit);
  }
  visit(source);
  // A TypeScript script's declarations are global to the type checker even if it calls require.
  if (!tests.has(file) && ((!ts.isExternalModule(source) && !(commonjs && javascript.test(file))) ||
                           declaration.test(file))) {
    setup.add(file);
  }
}

try {
  const options = compileConfig();
  const resolutionCache = ts.createModuleResolutionCache(root, file => file, options);
  const runtime = {...options, noDtsResolution: true};
  const runtimeCache = ts.createModuleResolutionCache(root, file => file, runtime);
  const pending = new Set(input.files.filter(file => (extension.test(file) || tests.has(file)) &&
    input.roots.some(folder => folder === "." || file.startsWith(folder + "/"))));
  while (pending.size) {
    const file = pending.values().next().value;
    pending.delete(file);
    inspect(file, options, resolutionCache, runtime, runtimeCache, pending);
  }
  const edges = Object.fromEntries([...imports].map(([file, dependencies]) => [file, [...dependencies]]));
  console.log(JSON.stringify({imports: edges, setup: [...setup]}));
} catch (error) {
  // Compiler, filesystem and repository errors can contain local paths. Only report the
  // bounded messages raised here for known unsupported inputs.
  const message = error.constructor === Error && /^a (local |TypeScript )|^the TypeScript /.test(error.message)
    ? error.message : "the TypeScript graph could not be read";
  console.log(JSON.stringify({error: message}));
}
"""
