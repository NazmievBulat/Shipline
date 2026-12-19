"""Go packages and the reverse dependencies that test them."""

import json
import os
from collections import defaultdict
from pathlib import Path

from selection import GRAPH_SECONDS, Graph, Unavailable, inside, matches, run

# Tests can have dependencies a package's production imports do not have.
_IMPORTS = ("Imports", "TestImports", "XTestImports")
_FILES = (
    "GoFiles", "CgoFiles", "CFiles", "CXXFiles", "MFiles", "HFiles", "FFiles", "SFiles",
    "SwigFiles", "SwigCXXFiles", "SysoFiles", "TestGoFiles", "XTestGoFiles",
    "EmbedFiles", "TestEmbedFiles", "XTestEmbedFiles",
)


def manifest(path: str) -> bool:
    """The module's own configuration. It names sources without reading their content."""
    return Path(path).name in {"go.mod", "go.sum", "go.work", "go.work.sum"}


def setup(path: str, config: dict) -> bool:
    return manifest(path) or matches(path, config.get("whole", []))


def package_matches(package: str, globs: list[str]) -> bool:
    # Like Go's `./internal/...`, `./internal/**` covers `./internal` itself and `./**` covers `.`.
    return matches(package, globs) or matches(package + "/", [glob for glob in globs if glob.endswith("/**")])


def graph(root: Path, config: dict, files: set[str]) -> Graph:
    module = inside(root, config["module"])
    if not inside(module, "go.mod").is_file():
        raise Unavailable("the Go module has no go.mod")
    # Do not discover another workspace, fetch dependencies or start another toolchain. The
    # caller's trusted CI setup provides the Go version and any cached dependencies.
    env = {**os.environ, "GOWORK": "off", "GOTOOLCHAIN": "local", "GOENV": "off",
           "GOFLAGS": "", "GOPROXY": "off", "GOSUMDB": "off", "GOVCS": "*:off", "GOTELEMETRY": "off"}
    # A module that vendors its dependencies reads them from its tracked vendor folder.
    folder = config["module"]
    vendored = (folder.rstrip("/") + "/" if folder != "." else "") + "vendor/modules.txt" in files
    mode = "-mod=vendor" if vendored else "-mod=readonly"
    raw = run(module, "go", "list", "-deps", "-test", "-json", mode, "-buildvcs=false", "./...",
              timeout=GRAPH_SECONDS, env=env)
    decoder = json.JSONDecoder()
    owners = defaultdict(set)
    imports = defaultdict(set)
    targets = {}
    at = 0
    try:
        while at < len(raw):
            while at < len(raw) and raw[at].isspace():
                at += 1
            if at == len(raw):
                break
            package, at = decoder.raw_decode(raw, at)
            location = Path(package.get("Dir", "/"))
            replacement = (package.get("Module") or {}).get("Replace")
            if replacement and not replacement.get("Version") and not location.resolve().is_relative_to(root):
                raise Unavailable("a Go replacement module is outside the checkout")
            if not location.is_relative_to(root):
                continue
            if package.get("Incomplete") or package.get("Error") or package.get("DepsErrors"):
                raise Unavailable("go list could not resolve all package inputs")
            name = package["ImportPath"]
            owner = package.get("ForTest") or name
            if name.endswith(".test") and package.get("Name") == "main" and not package.get("ForTest"):
                # The synthetic test binary's imports are already present on its variants.
                continue
            if not package.get("ForTest") and not package.get("DepOnly") and location.is_relative_to(module):
                working = location.relative_to(module).as_posix()
                targets[name] = "." if working == "." else f"./{working}"
            imports[owner].update(
                dependency.split(" ", 1)[0] for field in _IMPORTS for dependency in package.get(field, ())
            )
            for field in _FILES:
                for source in package.get(field, ()):
                    path = location / source
                    if path.is_relative_to(root):
                        relative = path.relative_to(root).as_posix()
                        if relative in files:
                            inside(root, relative)
                            owners[relative].add(owner)
    except (KeyError, TypeError, ValueError):
        raise Unavailable("go list returned invalid package information") from None
    if not targets:
        raise Unavailable("go list found no packages in the module")
    return Graph(dict(owners), dict(imports), targets)
