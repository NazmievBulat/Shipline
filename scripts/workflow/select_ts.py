"""Read the TypeScript import graph using a trusted TypeScript compiler installation."""

import json
import os
import re
import shutil
from pathlib import Path, PurePosixPath

from selection import GRAPH_SECONDS, Graph, Unavailable, inside, matches, run, under

_TESTS = [f"**/*.{kind}.{suffix}" for suffix in ("ts", "tsx", "mts", "cts", "js", "jsx", "mjs", "cjs")
          for kind in ("test", "spec")]
_MANIFESTS = {"package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml",
              "yarn.lock", "bun.lock", "bun.lockb"}


def roots(path: str, config: dict) -> bool:
    return any(under(path, folder) for folder in config["roots"])


def tests(config: dict, files: set[str]) -> set[str]:
    return {path for path in files if roots(path, config) and matches(path, config.get("tests", _TESTS))}


def stray(config: dict, files: set[str]) -> list[str]:
    """Tests `ts.tests` names outside every root. The graph never holds them, so a selection
    would drop them."""
    if "tests" not in config:
        return []
    return sorted(path for path in files if not roots(path, config) and matches(path, config["tests"]))


# Spec formats a test runner may run that the TypeScript graph cannot read. Any other file
# that is not a script, such as a fixture, a page or a `.gitkeep`, is not a spec.
_UNREADABLE = {".vue", ".svelte", ".feature", ".mdx", ".astro", ".marko", ".coffee", ".elm",
               ".res", ".re"}
_DECLARATION = re.compile(r".*\.d\.[cm]?ts")
# A name that marks a spec by its runner's convention, whatever its format.
_MARKED = re.compile(r".*\.(test|spec|cy|e2e|stories|story)\.[^.]+")


def looks_like_test(path: str, config: dict) -> bool:
    return matches(path, [*config.get("tests", []), *_TESTS])


_SCRIPT = re.compile(r".*\.[cm]?[jt]sx?")


def job_specs(config: dict, files: set[str], jobs: list[list[str]]) -> list[set[str] | str]:
    """For each job's `ts` globs, the specs it names by its runner's own convention, such as
    Cypress's `*.cy.ts`, Jest's `__tests__` folders or `*.e2e.ts`: scripts that are not the
    graph's tests and do not look like tests. The graph reads them, inside the roots or not,
    as that job's tests. Declarations and files that are not scripts are left out. A file
    that looks like a test but is not one of the graph's tests, or a spec format the graph
    cannot read, is reached by no change: it is returned instead of the job's specs."""
    held = tests(config, files)
    # Each file: whether it is a script the graph reads, a spec it cannot read, or a file that
    # is a spec only where a job's glob names its suffix, such as an HTML test page.
    candidates = []
    for path in sorted(files - held):
        name = PurePosixPath(path).name.lower()
        suffix = PurePosixPath(name).suffix
        if looks_like_test(path, config) or suffix in _UNREADABLE:
            candidates.append((path, "unreadable", suffix))
        elif _SCRIPT.fullmatch(name):
            if not _DECLARATION.fullmatch(name):
                candidates.append((path, "script", suffix))
        elif _MARKED.fullmatch(name):
            candidates.append((path, "unreadable", suffix))
        elif suffix:
            candidates.append((path, "other", suffix))
    answers = []
    for globs in jobs:
        named = {suffix for glob in globs if (suffix := PurePosixPath(glob.lower()).suffix)}
        specs: set[str] | str = set()
        for path, kind, suffix in candidates:
            if matches(path, globs):
                if kind == "unreadable" or (kind == "other" and suffix in named):
                    specs = path
                    break
                if kind == "script":
                    specs.add(path)
        answers.append(specs)
    return answers


def manifest(path: str, config: dict) -> bool:
    """The project's own configuration: the tsconfig, and a package manifest or lockfile in a
    root or in a folder above one. It names sources without reading their content."""
    return path == config["tsconfig"] or (
        Path(path).name in _MANIFESTS and (roots(path, config) or any(
            under(folder, Path(path).parent.as_posix()) for folder in config["roots"]
        ))
    )


def setup(path: str, config: dict) -> bool:
    # A Jest or Vitest manual mock in `__mocks__` replaces a module, or a package, for every
    # spec that mocks it, without an import the graph can see.
    if "__mocks__" in Path(path).parts and roots(path, config):
        return True
    return manifest(path, config) or matches(path, config.get("whole", []))


def whole_scripts(config: dict, files: set[str]) -> frozenset[str]:
    """The scripts `ts.whole` names, inside the roots or not."""
    return frozenset(path for path in files if matches(path, config.get("whole", []))
                     and _SCRIPT.fullmatch(PurePosixPath(path).name.lower()))


# A runner resolves a folder to its `index` script, or Jest's preset folder to its preset.
_ENTRIES = {"index", "jest-preset"}
# A file named by a runner config that is a runner config too, such as a shared base config,
# a preset or a workspace file: the names it gives count as well.
_CHAIN = re.compile(r".*(?:config|preset|base|workspace|jest|vitest|playwright|cypress|mocha|karma|wdio).*")
# A relative module a runner config imports or requires, such as shared options.
_RELATIVE = re.compile(r"""(?:\bfrom|\bimport|\brequire)\s*\(?\s*["'`](\.{1,2}(?:/[^"'`]*)?)["'`]""")
# The runner's own folder, named alone, as in `setupFiles: ["<rootDir>"]`.
_OWN_FOLDER = re.compile(r"""(?:<rootDir>|(?<![\w.-])\.)/?["'`]""")


def _read(root: Path, path: str) -> str | None:
    location = inside(root, path)
    if location.is_dir():
        return None
    try:
        return location.read_bytes().decode(errors="replace")
    except OSError:
        raise Unavailable("a ts.whole file could not be read") from None


def _named(text: str, keys: dict[str, set[str]]) -> set[str]:
    """The files a text names by any of the keys: a key counts where it stands alone, between
    characters that cannot be part of a file name, and with any script extension after it, as
    `./test/setup.js` names `setup.ts`. Any character can be in a key, `@`, `+`, a space or a
    letter outside ASCII included."""
    found = set()
    for key, paths in keys.items():
        if key in text and re.search(rf"(?<![\w.-]){re.escape(key)}(?:\.[cm]?[jt]sx?)?(?![\w.-])", text):
            found |= paths
    return found


class _Files:
    """The tracked files by folder and by path without a script extension."""

    def __init__(self, files: set[str]):
        self.entries: dict[str, set[str]] = {}
        self.bases: dict[str, set[str]] = {}
        for path in files:
            folder, name = PurePosixPath(path).parent.as_posix(), PurePosixPath(path).name
            if PurePosixPath(name).stem in _ENTRIES:
                self.entries.setdefault(folder, set()).add(path)
            self.bases.setdefault(path, set()).add(path)
            if _SCRIPT.fullmatch(name.lower()):
                self.bases.setdefault(path.rsplit(".", 1)[0], set()).add(path)

    def resolve(self, target: str) -> set[str]:
        """The files a runner resolves a path to: the file, the path with any script
        extension, or the folder's `index` script or Jest preset."""
        base = target.rsplit(".", 1)[0] if _SCRIPT.fullmatch(target.lower()) else target
        return self.bases.get(target, set()) | self.bases.get(base, set()) | self.entries.get(target, set())


def _package(root: Path, manifest: str, files: _Files) -> tuple[str | None, set[str]]:
    """A package's name and the files it resolves to: its `index` script and every path its
    `main`, `module`, `browser`, `types` or `exports` names, wherever that is."""
    folder = PurePosixPath(manifest).parent
    entries = set(files.entries.get(folder.as_posix(), ()))
    try:
        fields = json.loads(_read(root, manifest) or "{}")
    except (ValueError, RecursionError):
        return None, entries
    if not isinstance(fields, dict):
        return None, entries
    values: list = [fields.get(key) for key in ("main", "module", "browser", "types", "exports")]
    while values:
        value = values.pop()
        if isinstance(value, str):
            entries |= files.resolve(os.path.normpath((folder / value).as_posix()))
        elif isinstance(value, dict):
            values.extend(value.values())
        elif isinstance(value, list):
            values.extend(value)
    name = fields.get("name")
    return (name if isinstance(name, str) and name else None), entries


def named_setup(root: Path, config: dict, files: set[str], specs: frozenset[str]) -> frozenset[str]:
    """The files a `ts.whole` file names as a runner resolves a name, such as a test config's
    `setupFiles`, Cypress's `supportFile` or Jest's `preset`, wherever they are: a script by
    its file name, without its extension or with another script extension; a folder's `index`
    script or Jest preset by the folder's name; a package's entry by its folder's name or its
    package name; and the runner's own folder named alone. A runner config such a file names,
    such as a shared base config, names more in turn, and so does a module such a config
    imports by a relative path, such as shared options. They run before the tests as the config
    does. Tests and specs it names, such as by a `testMatch`, are left out."""
    whole = config.get("whole", [])
    if not whole:
        return frozenset()
    keys: dict[str, set[str]] = {}
    for path in files:
        name = PurePosixPath(path).name
        script = _SCRIPT.fullmatch(name.lower()) and path not in specs
        if not (script or _CHAIN.fullmatch(name.lower())) or name in _MANIFESTS:
            continue
        stem = PurePosixPath(name).stem
        for word in {name, stem}:
            keys.setdefault(word, set()).add(path)
        if stem in _ENTRIES and (folder := PurePosixPath(path).parent.name):
            keys.setdefault(folder, set()).add(path)
    packages = {}
    index = _Files(files)
    for manifest in files:
        if PurePosixPath(manifest).name == "package.json":
            package, entries = _package(root, manifest, index)
            packages[PurePosixPath(manifest).parent.as_posix()] = entries
            for word in {PurePosixPath(manifest).parent.name, package} - {None, ""}:
                keys.setdefault(word, set()).update(entries)
    found: set[str] = set()
    pending = sorted(path for path in files if matches(path, whole))
    read = set(pending)
    while pending:
        path = pending.pop()
        if (text := _read(root, path)) is None:
            continue
        named = _named(text, keys)
        if _OWN_FOLDER.search(text):
            folder = PurePosixPath(path).parent
            named |= packages.get(folder.as_posix(), set()) | index.entries.get(folder.as_posix(), set())
        found |= named
        # The names a config gives may sit in a module it imports, in any number of steps.
        imported = set().union(*(index.resolve(os.path.normpath((PurePosixPath(path).parent / spec).as_posix()))
                                 for spec in _RELATIVE.findall(text)))
        found |= imported
        for chained in sorted((named | imported) - read):
            if chained in imported or _CHAIN.fullmatch(PurePosixPath(chained).name.lower()):
                read.add(chained)
                pending.append(chained)
    return frozenset(path for path in found if not looks_like_test(path, config))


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


def graph(root: Path, config: dict, files: set[str], checkouts: tuple[Path, ...],
          specs: frozenset[str] = frozenset()) -> tuple[Graph, set[str]]:
    """The import graph of the configured tests. It also reads `specs`, the files jobs name by
    their runner's own convention, wherever they are, so the job matrix can place them."""
    tsconfig = inside(root, config["tsconfig"])
    for folder in config["roots"]:
        if not inside(root, folder).is_dir():
            raise Unavailable("a TypeScript root is missing")
    if outside := stray(config, files):
        raise Unavailable(f"a TypeScript test is outside ts.roots: {outside[0]}")
    selected = tests(config, files)
    # A `ts.whole` script runs before the tests wherever it is, such as a Vitest setup file
    # beside the roots or Cypress's support file, and so does a script a `ts.whole` file names,
    # so the modules either imports are setup too: each is read like a job's spec.
    named = named_setup(root, config, files, frozenset(specs))
    scripts = frozenset(path for path in named if _SCRIPT.fullmatch(PurePosixPath(path).name.lower()))
    specs = frozenset(specs) | whole_scripts(config, files) | scripts
    checkouts = (root, *(checkout.resolve() for checkout in checkouts))
    entry = compiler(checkouts)
    node = shutil.which("node")
    if not node:
        raise Unavailable("Node.js is unavailable")
    raw = run(root, str(_trusted(Path(node), checkouts, "Node.js executable")),
              "-e", _READ_IMPORTS, str(entry), str(tsconfig),
              data=json.dumps({"files": sorted(files), "roots": config["roots"],
                              "tests": sorted(selected), "specs": sorted(specs)}),
              timeout=GRAPH_SECONDS, env={**os.environ, "NODE_OPTIONS": "", "NODE_PATH": ""})
    try:
        answer = json.loads(raw)
        if "error" in answer:
            raise Unavailable(answer["error"])
        imports = {path: set(dependencies) for path, dependencies in answer["imports"].items()}
        setup = set(answer["setup"]) | named
    except (KeyError, AttributeError, TypeError, ValueError):
        raise Unavailable("the TypeScript compiler did not return an import graph") from None
    # Module resolution reads the package manifests above a file, such as a workspace
    # package's `main` or `exports`, without listing them: each file the graph holds reads
    # every tracked manifest in a folder above it.
    manifests = {path for path in files if Path(path).name in _MANIFESTS}
    for path in [*imports]:
        for folder in Path(path).parents:
            for name in _MANIFESTS:
                if (found := (folder / name).as_posix()) in manifests:
                    imports[path].add(found)
                    imports.setdefault(found, set())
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
const loaderNames = new Set(["require", "createRequire", "_load", "eval", "Function", "Worker", "SharedWorker",
  "importScripts"]);
// Objects that carry the loaders: the global object under its names, and the test frameworks.
const hostNames = new Set(["globalThis", "window", "self", "global", "top", "parent", "frames", "opener",
  "jest", "vi", "module"]);
const hostMembers = new Set(["globalThis", "window", "self", "global", "top", "parent", "frames", "opener",
  "defaultView"]);
// Timers that run code given as a string.
const timers = new Set(["setTimeout", "setInterval"]);
// Built-in modules that run a file or code by a path or text the graph cannot follow.
const runners = new Set(["module", "vm", "child_process", "cluster"]);
const inertAssets = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico", ".bmp",
  ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".webm", ".wav", ".ogg", ".txt", ".csv"]);
const styles = new Set([".css", ".scss", ".sass", ".less"]);
const unresolved = "a TypeScript import could not be resolved";

// A stylesheet's references to other files, read from a scan that knows its strings and
// comments. url(), @import, @use, @forward, @plugin, @require, @config, @reference, @source,
// and `from` in composes and @value name files, and each relative reference to a tracked
// file is an edge. Anything else that can load a file, a reference that cannot be placed, or
// a quoted string that looks like a path and that no followed reference consumed, throws.
function scanStyle(text, lineComments, blockComments = true) {
  if (/[\\`]|#\{|@\{/.test(text)) throw new Error(unresolved);
  let code = "";
  const strings = [];
  const raws = [];
  for (let at = 0; at < text.length;) {
    const rest = text.slice(at);
    if (rest.startsWith("/*")) {
      if (!blockComments) throw new Error(unresolved);
      const end = text.indexOf("*/", at + 2);
      if (end < 0) throw new Error(unresolved);
      code += " ";
      at = end + 2;
    } else if (lineComments && rest.startsWith("//")) {
      const end = text.indexOf("\n", at);
      code += " ";
      at = end < 0 ? text.length : end;
    } else if (rest[0] === '"' || rest[0] === "'") {
      const end = text.indexOf(rest[0], at + 1);
      if (end < 0 || text.slice(at, end).includes("\n")) throw new Error(unresolved);
      strings.push(text.slice(at + 1, end));
      code += "\u0002" + (strings.length - 1) + "\u0002";
      at = end + 1;
    } else {
      const url = /^url\s*\(\s*(?=[^\s"'])/i.exec(rest);
      if (url) {
        const end = text.indexOf(")", at + url[0].length);
        if (end < 0) throw new Error(unresolved);
        raws.push(text.slice(at + url[0].length, end).trim());
        code += "url(\u0001" + (raws.length - 1) + ")";
        at = end + 1;
      } else {
        code += rest[0];
        at += 1;
      }
    }
  }
  return {code, strings, raws};
}

// In the indented syntax, a comment that starts a line runs on through the lines indented
// under it, and ends there rather than at */.
function sassComments(text) {
  let depth = null;
  return text.split("\n").map(line => {
    const indent = line.length - line.trimStart().length;
    if (depth !== null && (!line.trim() || indent > depth)) return "";
    depth = null;
    if (/^\s*\/[/*]/.test(line)) {
      depth = indent;
      return "";
    }
    return line;
  }).join("\n");
}

// Functions and rules that load a file or build a reference the scan cannot read.
const styleLoaders = /(?:image-set|cross-fade|data-uri|image-size|image-width|image-height|load-css|svg-gradient)\s*\(|(?<![\w-])(?:image|src)\s*\(|:import\s*\(/i;
const styleRules = "import|use|forward|plugin|require|config|reference|source";

// A string that names a file: a path with a segment beside a slash, or a name with an extension.
// A ratio such as "16/9" and a lone "/" name none.
function pathLike(value) {
  if (/^\s*\d+(?:\.\d+)?\s*\/\s*\d+(?:\.\d+)?\s*$/.test(value)) return false;
  return /[\w.~@-]\/|\/[\w.~@-]/.test(value) || /\.[a-z][a-z0-9]{0,5}$/i.test(value);
}

function styleReferences(file, text) {
  const suffix = path.extname(file).toLowerCase();
  const sass = suffix === ".sass";
  const {code, strings, raws} = scanStyle(sass ? sassComments(text) : text, suffix !== ".css", !sass);
  if (styleLoaders.test(code)) throw new Error(unresolved);
  const found = [];
  const consumed = new Set();
  const string = /\u0002(\d+)\u0002/g;
  const urls = [...code.matchAll(/url\s*\(\s*(?:\u0001(\d+)|\u0002(\d+)\u0002)\s*\)/gi)];
  if (urls.length !== (code.match(/url\s*\(/gi) || []).length) throw new Error(unresolved);
  for (const match of urls) {
    if (match[2] !== undefined) consumed.add(Number(match[2]));
    found.push([match[1] !== undefined ? raws[Number(match[1])] : strings[Number(match[2])], false]);
  }
  const end = sass ? "[^;{}\\n]*" : "[^;{}]*";
  for (const match of code.matchAll(new RegExp("@(" + styleRules + ")(?![\\w-])(" + end + ")", "gi"))) {
    const rule = match[1].toLowerCase();
    const quoted = [...match[2].matchAll(string)].map(item => Number(item[1]));
    if (!quoted.length && !/url\s*\(/i.test(match[2])) throw new Error(unresolved);
    // @import names every string; the other rules name the first, as in @use "x" with (...).
    quoted.forEach((index, position) => {
      consumed.add(index);
      if (rule === "import" || position === 0) found.push([strings[index], rule !== "plugin" && rule !== "config"]);
    });
  }
  // @namespace and @charset name a namespace and an encoding, and Tailwind's theme() a key of
  // its config, not a file.
  for (const match of code.matchAll(/@(?:namespace|charset)(?![\w-])[^;{}]*|(?<![\w-])theme\s*\(\s*\u0002\d+\u0002/gi)) {
    for (const item of match[0].matchAll(string)) consumed.add(Number(item[1]));
  }
  for (const match of code.matchAll(/(?:(?<![\w-])composes\s*:|@value(?![\w-]))([^;{}]*)/gi)) {
    if (!/\bfrom\b/i.test(match[1])) continue;
    const from = /\bfrom\s+(?:\u0002(\d+)\u0002|(global))\s*$/i.exec(match[1]);
    if (!from) throw new Error(unresolved);
    if (from[1] !== undefined) {
      consumed.add(Number(from[1]));
      found.push([strings[Number(from[1])], false]);
    }
  }
  // A string no followed reference consumed can still reach the output as a reference, as in
  // Less ~"url(x.png)" or Sass unquote("url(x.png)"), so one that names a file or holds a
  // reference throws.
  const reference = new RegExp("url\\s*\\(|@(?:" + styleRules + ")(?![\\w-])", "i");
  strings.forEach((value, index) => {
    if (!consumed.has(index) && (pathLike(value) || reference.test(value) || styleLoaders.test(value))) {
      throw new Error(unresolved);
    }
  });
  const targets = new Set();
  const directory = path.dirname(path.join(root, file));
  for (const [reference, sheet] of found) {
    if (/^(?:#|data:|[a-z][\w+.-]*:\/\/|\/\/|sass:)/i.test(reference)) continue;
    const target = reference.replace(/[?#].*$/, "");
    if (!target || target.startsWith("/") || target.startsWith("~")) throw new Error(unresolved);
    const base = path.resolve(directory, target);
    const candidates = [base];
    if (sheet) {
      const partial = path.join(path.dirname(base), "_" + path.basename(base));
      for (const ending of ["", ".scss", ".sass", ".css", ".less"]) {
        candidates.push(base + ending, partial + ending, base + ".import" + ending, partial + ".import" + ending,
                        path.join(base, "index" + ending), path.join(base, "_index" + ending));
      }
    }
    const tracked = candidates.filter(name => files.has(relative(name)));
    if (!tracked.length) throw new Error(unresolved);
    for (const name of tracked) targets.add(name);
  }
  return targets;
}

// An SVG that refers only to its own fragments, or to inline data, loads nothing else.
function checkSvg(text) {
  // An animation that sets href, as in <set attributeName="href" to="x.png"/>, loads its value.
  if (/<!ENTITY|<\?xml-stylesheet|@import|<script|<foreignObject|xi:include|\\|&(?!(?:amp|lt|gt|quot|apos);)/i.test(text) ||
      /attributeName\s*=\s*["']?\s*(?:xlink:)?(?:href|src)\b/i.test(text) ||
      /(?:image-set|cross-fade)\s*\(|(?<![\w-])(?:image|src)\s*\(/i.test(text)) {
    throw new Error(unresolved);
  }
  for (const match of text.matchAll(/(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)'|(\S+))/gi)) {
    if (!/^(?:#|data:)/i.test(match[1] ?? match[2] ?? match[3])) throw new Error(unresolved);
  }
  const urls = text.match(/url\s*\(/gi) || [];
  const local = text.match(/url\s*\(\s*["']?#/gi) || [];
  if (urls.length !== local.length) throw new Error(unresolved);
}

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
  const absolute = path.join(root, file);
  if (!extension.test(file)) {
    const suffix = path.extname(file).toLowerCase();
    if (styles.has(suffix)) {
      for (const name of styleReferences(file, checkedRead(absolute))) add(name);
    } else if (suffix === ".svg") {
      checkSvg(checkedRead(absolute));
    }
    return;
  }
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
  // A relative import of a tracked file the compiler does not resolve, such as a stylesheet
  // or an image, is an edge to that file. A raster image, a font, media or plain text is a
  // leaf. A stylesheet or an SVG is read for its own references. A component, such as a Vue
  // file, can import anything, so it is not an asset.
  function assetEdge(name) {
    const target = /^\.\.?\//.test(name) ? path.resolve(path.dirname(absolute), name) : null;
    const suffix = target === null ? "" : path.extname(target).toLowerCase();
    if (target === null || !files.has(relative(target)) ||
        !(inertAssets.has(suffix) || styles.has(suffix) || suffix === ".svg")) {
      return false;
    }
    add(target);
    return true;
  }
  // `replaced` marks a module a test framework mocks rather than loads.
  function resolve(specifier, typeOnly = false, replaced = false) {
    if (!specifier || !ts.isStringLiteralLike(specifier)) {
      throw new Error("a TypeScript import is computed at runtime");
    }
    const name = specifier.text;
    if (!typeOnly && !replaced && isBuiltin(name) && runners.has(name.replace(/^node:/, "").split("/")[0])) {
      // module, vm, child_process and cluster run a file or code the graph cannot follow.
      throw new Error("a TypeScript import is computed at runtime");
    }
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
        } else if (local && declaration.test(typed) && !isBuiltin(name) && !assetEdge(name)) {
          // A typed asset, such as a.module.css with a.module.css.d.ts, runs as the asset.
          throw new Error("a TypeScript runtime dependency could not be resolved");
        }
      }
    }
    if (!resolved && !isBuiltin(name) && !assetEdge(name)) {
      throw new Error("a TypeScript import could not be resolved");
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
       !ts.isPropertyAccessExpression(parent) && !ts.isBindingElement(parent) &&
       !(ts.isParameter(parent) && parent.parent.body) &&
       !(ts.isVariableDeclaration(parent) && parent.initializer));
  }
  // The name of an import-equals, as in import e = globalThis.eval, reads a value.
  function importEquals(node) {
    while (ts.isQualifiedName(node.parent)) node = node.parent;
    return ts.isImportEqualsDeclaration(node.parent) && node.parent.moduleReference === node;
  }
  // A name that declares or types something, rather than reading a value.
  function declaresName(node) {
    const parent = node.parent;
    return ts.isTypeReferenceNode(parent) || ts.isTypeQueryNode(parent) ||
      (ts.isQualifiedName(parent) && !importEquals(node)) ||
      ts.isTypeOfExpression(outer(node)[1]) ||
      (ts.isImportSpecifier(parent) || ts.isExportSpecifier(parent)) ||
      // interface I extends Worker, class C implements Worker
      (ts.isExpressionWithTypeArguments(parent) && ts.isHeritageClause(parent.parent) &&
       (ts.isInterfaceDeclaration(parent.parent.parent) || parent.parent.token === ts.SyntaxKind.ImplementsKeyword)) ||
      // A component, as in <Worker/>, is called with its props, not constructed.
      ((ts.isJsxOpeningElement(parent) || ts.isJsxSelfClosingElement(parent) || ts.isJsxClosingElement(parent)) &&
       parent.tagName === node) ||
      (parent.name === node && (ts.isMethodDeclaration(parent) || ts.isPropertyDeclaration(parent) ||
        ts.isPropertySignature(parent) || ts.isMethodSignature(parent) || ts.isPropertyAssignment(parent) ||
        ts.isGetAccessorDeclaration(parent) || ts.isSetAccessorDeclaration(parent) || ts.isClassDeclaration(parent) ||
        ts.isInterfaceDeclaration(parent) || ts.isTypeAliasDeclaration(parent) || ts.isFunctionDeclaration(parent) ||
        ts.isEnumMember(parent) || ts.isImportClause(parent) || ts.isVariableDeclaration(parent) ||
        ts.isParameter(parent)));
  }
  // A value that is only tested, compared or discarded, never kept, passed or called.
  function tested(node) {
    const [self, parent] = outer(node);
    const kind = ts.SyntaxKind;
    if (ts.isTypeOfExpression(parent) || ts.isVoidExpression(parent) || ts.isExpressionStatement(parent) ||
        (ts.isPrefixUnaryExpression(parent) && parent.operator === kind.ExclamationToken) ||
        ((ts.isIfStatement(parent) || ts.isWhileStatement(parent) || ts.isDoStatement(parent)) &&
         parent.expression === self) ||
        (ts.isConditionalExpression(parent) && parent.condition === self)) {
      return true;
    }
    if (!ts.isBinaryExpression(parent)) return false;
    const operator = parent.operatorToken.kind;
    return [kind.EqualsEqualsToken, kind.EqualsEqualsEqualsToken, kind.ExclamationEqualsToken,
            kind.ExclamationEqualsEqualsToken].includes(operator) ||
      ((operator === kind.InstanceOfKeyword || operator === kind.InKeyword) && parent.right === self) ||
      (operator === kind.AmpersandAmpersandToken && parent.left === self);
  }
  // `this` outside every function and class is the global object, or the module's exports.
  function topLevelThis(node) {
    for (let parent = node.parent; parent; parent = parent.parent) {
      if (ts.isFunctionLike(parent) && !ts.isArrowFunction(parent)) return false;
      if (ts.isClassLike(parent)) return false;
    }
    return true;
  }
  // A name the file binds in a scope around the use, as in const self = this, is its own. An
  // ambient `declare const window` names the global, and an import such as {jest} from
  // "@jest/globals" names the framework.
  function bindingNames(name, names) {
    if (ts.isIdentifier(name)) {
      names.add(name.text);
    } else if (name && name.elements) {
      for (const element of name.elements) if (!ts.isOmittedExpression(element)) bindingNames(element.name, names);
    }
  }
  function ambient(node) {
    return Boolean(ts.getCombinedModifierFlags(node) & ts.ModifierFlags.Ambient);
  }
  const scopes = new Map();
  function scopeNames(scope) {
    if (scopes.has(scope)) return scopes.get(scope);
    const names = new Set();
    const statements = ts.isSourceFile(scope) || ts.isBlock(scope) || ts.isModuleBlock(scope) ? scope.statements
      : ts.isCaseBlock(scope) ? scope.clauses.flatMap(clause => [...clause.statements]) : [];
    for (const statement of statements) {
      if (ts.isVariableStatement(statement)) {
        for (const item of statement.declarationList.declarations) if (!ambient(item)) bindingNames(item.name, names);
      } else if ((ts.isFunctionDeclaration(statement) || ts.isClassDeclaration(statement) ||
                  ts.isEnumDeclaration(statement)) && statement.name && !ambient(statement)) {
        names.add(statement.name.text);
      }
    }
    const body = ts.isSourceFile(scope) ? scope : ts.isFunctionLike(scope) ? scope.body : null;
    if (ts.isSourceFile(scope) || ts.isModuleBlock(scope)) {
      // An import binds its name too, except jest and vi, which name the framework.
      for (const statement of scope.statements) {
        const clause = ts.isImportDeclaration(statement) ? statement.importClause : null;
        const bound = [];
        if (clause?.name) bound.push(clause.name);
        if (clause?.namedBindings) {
          if (ts.isNamespaceImport(clause.namedBindings)) bound.push(clause.namedBindings.name);
          else for (const element of clause.namedBindings.elements) bound.push(element.name);
        }
        if (ts.isImportEqualsDeclaration(statement)) bound.push(statement.name);
        for (const name of bound) if (name.text !== "jest" && name.text !== "vi") names.add(name.text);
      }
    }
    if (ts.isFunctionLike(scope)) {
      for (const parameter of scope.parameters || []) bindingNames(parameter.name, names);
      if ((ts.isFunctionExpression(scope) || ts.isClassExpression(scope)) && scope.name) names.add(scope.name.text);
    }
    if (body) {
      // `var` anywhere in a function body, outside the functions nested in it.
      (function vars(node) {
        if (node !== body && ts.isFunctionLike(node)) return;
        if (ts.isVariableDeclarationList(node) && !(node.flags & (ts.NodeFlags.Let | ts.NodeFlags.Const))) {
          for (const item of node.declarations) if (!ambient(item)) bindingNames(item.name, names);
        }
        ts.forEachChild(node, vars);
      })(body);
    }
    if ((ts.isForStatement(scope) || ts.isForInStatement(scope) || ts.isForOfStatement(scope)) &&
        scope.initializer && ts.isVariableDeclarationList(scope.initializer)) {
      for (const item of scope.initializer.declarations) bindingNames(item.name, names);
    }
    if (ts.isCatchClause(scope) && scope.variableDeclaration) bindingNames(scope.variableDeclaration.name, names);
    if (ts.isClassExpression(scope) && scope.name) names.add(scope.name.text);
    scopes.set(scope, names);
    return names;
  }
  function boundLocally(node) {
    for (let scope = node.parent; scope; scope = scope.parent) {
      if (scopeNames(scope).has(node.text)) return true;
    }
    return false;
  }
  // An identifier that reads a variable, rather than naming a property, a declaration's
  // member, an attribute or a label.
  function reference(node) {
    const parent = node.parent;
    if ((ts.isPropertyAccessExpression(parent) || ts.isQualifiedName(parent)) && parent !== node &&
        (parent.name === node || parent.right === node)) {
      return false;
    }
    if (ts.isBindingElement(parent) && parent.propertyName === node) return false;
    return !(parent.name === node && (ts.isPropertyAssignment(parent) || ts.isPropertyDeclaration(parent) ||
      ts.isPropertySignature(parent) || ts.isMethodDeclaration(parent) || ts.isMethodSignature(parent) ||
      ts.isGetAccessorDeclaration(parent) || ts.isSetAccessorDeclaration(parent) || ts.isEnumMember(parent) ||
      ts.isModuleDeclaration(parent) || ts.isJsxAttribute(parent))) &&
      !(ts.isLabeledStatement(parent) || ts.isBreakOrContinueStatement(parent));
  }
  function host(node) {
    return hostNames.has(node.text) && reference(node) && !boundLocally(node);
  }
  // document.defaultView, el.ownerDocument.defaultView: the window of a document.
  function documentView(node) {
    if (!ts.isPropertyAccessExpression(node) || node.name.text !== "defaultView") return false;
    const object = bare(node.expression);
    return (named(object, "document") && !boundLocally(object)) ||
      (ts.isPropertyAccessExpression(object) && ["document", "ownerDocument"].includes(object.name.text));
  }
  // The global object under any of its names, or a test framework object.
  function hostObject(node) {
    node = bare(node);
    if (ts.isIdentifier(node)) return host(node);
    if (node.kind === ts.SyntaxKind.ThisKeyword) return topLevelThis(node);
    return ts.isPropertyAccessExpression(node) && ((hostMembers.has(node.name.text) && hostObject(node.expression)) ||
      documentView(node));
  }
  // Calls that take a host object only to change, watch or dispatch on one of its properties:
  // a spy or a property definition on a key that names no loader, whose result, for the
  // Object calls that return their target, is dropped; and test events.
  function propertyCall(call) {
    const callee = bare(call.expression);
    if (named(callee, "fromEvent") || named(callee, "fireEvent")) return true;
    if (!ts.isPropertyAccessExpression(callee)) return false;
    const object = bare(callee.expression);
    if (named(object, "fireEvent")) return true;
    const key = call.arguments[1];
    // Object.assign and Object.defineProperty return their target: safe when the result is
    // dropped, or handed back from a callback, as in beforeEach(() => Object.defineProperty(…)).
    if (named(object, "Object") && ["assign", "defineProperty", "defineProperties"].includes(callee.name.text)) {
      return tested(call) || callbackResult(call);
    }
    return (named(object, "jest") || named(object, "vi")) && ["spyOn", "replaceProperty"].includes(callee.name.text) &&
      key && ts.isStringLiteralLike(key) && !loaderKey(key.text);
  }
  // The result of an arrow's expression body, where that arrow is passed to a call.
  function callbackResult(call) {
    const [self, parent] = outer(call);
    if (!ts.isArrowFunction(parent) || parent.body !== self) return false;
    const [arrow, use] = outer(parent);
    return ts.isCallExpression(use) && use.arguments.includes(arrow);
  }
  // A key that reaches a loader, another name of the global object, or a constructor.
  function loaderKey(key) {
    return loaderNames.has(key) || hostNames.has(key) || hostMembers.has(key) || frameworkLoaders.has(key) ||
      key === "constructor";
  }
  // A host object read for a named member is safe: the member itself is checked where it is
  // named. Read by a computed key, kept, passed or aliased, it hands its loaders on.
  function guardHost(node) {
    if (ts.isIdentifier(node) && declaresName(node)) return;
    const [self, parent] = outer(node);
    if (ts.isPropertyAccessExpression(parent) && parent.expression === self) {
      // jest.requireActual kept as a value rather than called.
      const [member, use] = outer(parent);
      if ((named(bare(node), "jest") || named(bare(node), "vi")) && frameworkLoaders.has(parent.name.text) &&
          !(ts.isCallExpression(use) && use.expression === member)) {
        resolve(undefined);
      }
      return;
    }
    if (ts.isElementAccessExpression(parent) && parent.expression === self) {
      const key = parent.argumentExpression;
      if (!ts.isStringLiteralLike(key) || loaderKey(key.text)) resolve(undefined);
      return;
    }
    if (tested(self) || (ts.isCallExpression(parent) && parent.arguments[0] === self && propertyCall(parent))) return;
    resolve(undefined);
  }
  // A constructor reached from a value, as in (() => 0).constructor, can be Function. A class's
  // own this.constructor, its name and a comparison with it are safe.
  function guardConstructor(node) {
    const object = bare(node.expression);
    if (object.kind === ts.SyntaxKind.ThisKeyword && !topLevelThis(object)) return;
    const [self, parent] = outer(node);
    if ((ts.isPropertyAccessExpression(parent) && parent.expression === self && parent.name.text === "name") ||
        tested(self)) {
      return;
    }
    resolve(undefined);
  }
  // eval, Function, _load and the worker constructors, named bare or through a host object.
  // A method of the same name on an object of its own, as in redis.eval or this._load, is not
  // the loader. A worker constructor and importScripts load the modules their literal paths
  // name; any other use of a loader that is not only tested is computed.
  function guardLoader(node) {
    const [self, parent] = outer(node);
    let target = self;
    if (ts.isPropertyAccessExpression(parent) && parent.name === node) {
      const worker = node.text === "Worker" || node.text === "SharedWorker";
      if (!worker && !hostObject(parent.expression)) return;
      target = outer(parent)[0];
    } else if (declaresName(node)) {
      return;
    }
    const use = target.parent;
    if (ts.isPropertyAccessExpression(use) && use.expression === target) {
      // Function.prototype, Worker.create: a member of the loader that does not call it.
      if (!["call", "apply", "bind", "constructor"].includes(use.name.text)) return;
      resolve(undefined);
    }
    if (tested(target)) return;
    if (node.text === "Worker" || node.text === "SharedWorker") {
      resolve(ts.isNewExpression(use) && use.expression === target ? use.arguments?.[0] : undefined);
    } else if (node.text === "importScripts" && ts.isCallExpression(use) && use.expression === target) {
      if (!use.arguments.length) resolve(undefined);
      for (const argument of use.arguments) resolve(argument);
    } else {
      resolve(undefined);
    }
  }
  // jest, vi, or a framework object read from a namespace import, as in V.vi.
  function framework(node) {
    return named(node, "jest") || named(node, "vi") ||
      (ts.isPropertyAccessExpression(node) && ["jest", "vi"].includes(node.name.text));
  }
  function stringLike(node) {
    node = bare(node);
    return ts.isStringLiteralLike(node) || ts.isTemplateExpression(node) ||
      (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.PlusToken);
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
      } else if (object && framework(object) && frameworkLoaders.has(member.name.text)) {
        // vi.mock(import("./x")) names its module with an import, which is followed as one.
        const argument = node.arguments[0] && bare(node.arguments[0]);
        if (!(argument && ts.isCallExpression(argument) && argument.expression.kind === ts.SyntaxKind.ImportKeyword)) {
          resolve(node.arguments[0], false, !/Actual$/.test(member.name.text));
        }
      } else if (((ts.isIdentifier(callee) && timers.has(callee.text)) || (member && timers.has(member.name.text) && hostObject(object))) &&
                 node.arguments[0] && stringLike(node.arguments[0])) {
        // A timer given a string runs it as code.
        resolve(undefined);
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
    } else if (named(node, "createRequire")) {
      // Imported, aliased or read from the module object, it makes a require of its own.
      resolve(undefined);
    } else if ((ts.isImportSpecifier(node) || ts.isExportSpecifier(node)) && node.propertyName &&
               node.propertyName.text !== node.name.text &&
               (loaderNames.has(node.propertyName.text) || hostNames.has(node.propertyName.text))) {
      // A loader or a host object under a name of its own, which no guard would know.
      resolve(undefined);
    } else if (ts.isPropertyAccessExpression(node) && node.name.text === "getBuiltinModule") {
      // process.getBuiltinModule("vm") loads a built-in as an import does.
      const [self, parent] = outer(node);
      resolve(ts.isCallExpression(parent) && parent.expression === self ? parent.arguments[0] : undefined);
    } else if (ts.isBindingElement(node) && node.propertyName &&
               (ts.isIdentifier(node.propertyName) || ts.isStringLiteralLike(node.propertyName)) &&
               node.propertyName.text === "constructor") {
      // const {constructor: F} = () => 0 reads Function.
      resolve(undefined);
    } else if ((ts.isIdentifier(node) && host(node)) ||
               (node.kind === ts.SyntaxKind.ThisKeyword && topLevelThis(node)) ||
               (ts.isPropertyAccessExpression(node) && hostObject(node))) {
      guardHost(node);
    } else if ((ts.isPropertyAccessExpression(node) && node.name.text === "constructor") ||
               (ts.isElementAccessExpression(node) && ts.isStringLiteralLike(node.argumentExpression) &&
                node.argumentExpression.text === "constructor")) {
      guardConstructor(node);
    } else if (ts.isElementAccessExpression(node) &&
               ((ts.isStringLiteralLike(node.argumentExpression) && loaderNames.has(node.argumentExpression.text)) ||
                (!ts.isStringLiteralLike(node.argumentExpression) &&
                 (named(bare(node.expression), "require") || named(bare(node.expression), "module"))))) {
      // module["require"], require[name], and a computed member of a module object.
      resolve(undefined);
    } else if (ts.isIdentifier(node) && loaderNames.has(node.text) && node.text !== "require" &&
               node.text !== "createRequire") {
      guardLoader(node);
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
  // A job's specs and the scripts `ts.whole` names are read wherever they are.
  for (const file of input.specs) {
    pending.add(file);
  }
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
