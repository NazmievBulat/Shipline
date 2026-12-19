"""The browser specs a change can reach, by the routes each spec visits.

    shipline select browser [base] [--files-from <file>]

Browser specs do not import the application: they open addresses. This selector reads the
repository's sources, without running any of them, to learn three things:

- Where a spec starts: every `goto` or `visit` that the spec, and the helpers it imports, call.
  Each address is resolved through the spec's own imports: a string, a template (each `${...}`
  part is one path segment), a call of one of the repository's path builders, or a helper whose
  `goto` takes one of those from its caller. A destination that still cannot be resolved makes
  that spec run for every change, and a reason names its file and line.
- Where it can go from there: from each route it starts on, the routes whose address or path
  builder that route's modules, or the application shell's, reference; and on from those. A
  standalone page is reached only by a spec that names its address.
- What it loads: its own import closure, the closure of each route it can reach together with
  the shell's, and the closure of each standalone page it opens.

A changed file selects the specs that load it; a file only the shell loads selects every spec
of the application, never one that only opens a standalone page. A namespaced text file selects
the specs of the modules that use its namespace. A server file selects the specs a configured
command names for it, or else the whole suite. `shipline.json`, CI workflows, global setup
(`whole`) and a file the selector cannot place give the whole suite.

It prints one JSON line: `{"whole": bool, "tests": [spec paths], "total": int, "reasons": [str]}`.
`docs/browser-selection.md` explains the settings and the reasons.
"""

from __future__ import annotations

import argparse
import bisect
import html.parser
import json
import posixpath
import re
import shlex
import subprocess
import sys
import tempfile
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any

import workflow_config

CODE = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
# TypeScript proper has `<T>` type assertions where JSX would stand; every other source may hold JSX.
_PLAIN = (".ts", ".mts", ".cts")
_PAGES = (".html", ".htm")
_STYLES = (".css", ".scss", ".sass", ".less")
# A stylesheet's rules that load files: `@import "a.css", "b.css"`, `@import (reference) "x.less"`,
# `@import url(x.css)`, `@use "x"`, `@forward "x"`, and CSS modules' `composes: a from "x.css"`.
_STYLE_RULES = re.compile(r"""@(?:import|use|forward)\b([^;{}]*)|\bcomposes\s*:([^;{}]*)""")
# The addresses in a rule, and `url(x.png)` anywhere.
_STYLE_ADDRESSES = re.compile(r"""url\(\s*(?:"([^"]+)"|'([^']+)'|([^()"'\s]+))\s*\)|"([^"]+)"|'([^']+)'""")
# Components the selector does not read: an import of one keeps its closure open.
_OPAQUE = (".vue", ".svelte", ".astro", ".mdx")
_EXTENSIONS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".json")
# Node's own modules, which no `package.json` lists.
_NODE = frozenset("""assert async_hooks buffer child_process cluster console constants crypto dgram
diagnostics_channel dns domain events fs http http2 https inspector module net os path perf_hooks
process punycode querystring readline repl stream string_decoder sys timers tls trace_events tty url
util v8 vm wasi worker_threads zlib""".split())
_RUNTIME = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}
# Playwright's and Cypress's names, in every script kind.
DEFAULT_TESTS = [f"**/*.{kind}{extension}" for kind in ("spec", "test", "cy") for extension in CODE]
NAVIGATION = ("goto", "visit")
# What a browser page is driven by, to tell a page from other values.
_PAGE_METHODS = frozenset({"goto", "click", "fill", "type", "press", "locator", "getByRole", "getByText",
                           "getByTestId", "getByLabel", "getByPlaceholder", "waitForURL", "evaluate",
                           "reload", "goBack", "title", "url", "context", "mouse", "keyboard"})
# Packages of the test runners themselves: their functions do not navigate.
_FRAMEWORKS = ("@playwright/", "playwright", "cypress", "@cypress/", "vitest", "@vitest/", "jest", "@jest/",
               "@testing-library/", "chai", "node:")
# Cypress's own commands; of them only `visit` opens an address.
CYPRESS_COMMANDS = frozenset("""
and as blur check children clear clearAllCookies clearAllLocalStorage clearAllSessionStorage clearCookie
clearCookies clearLocalStorage click clock closest contains dblclick debug document each end eq exec filter
find first fixture focus focused get getAllCookies getAllLocalStorage getAllSessionStorage getCookie getCookies
go hash hover intercept invoke its last location log mount next nextAll nextUntil not origin parent parents
parentsUntil pause prev prevAll prevUntil readFile reload request rightclick root route screenshot scrollIntoView
scrollTo select selectFile server session setCookie shadow should siblings spy stub submit task then tick title
trigger type uncheck url viewport wait window within wrap writeFile
""".split())
# Calls that keep an address as it is, or one part of it.
_PASSING = ("encodeURIComponent", "encodeURI", "String", "generatePath")
_ROUTE_KEYS = ("path", "index", "children", "element", "Component", "component", "lazy", "errorElement")
LARGEST = 4 * 1024 * 1024
# Inside the five minutes a cloud pre-push gives a selection, so a slow command runs whole.
COMMAND_SECONDS = 120
GIT_SECONDS = 60
MOST_SHAPES = 64
DEEPEST = 24
MOST_CALLS = 4000
MOST_STARS = 3
HOLE = None


class Unreadable(Exception):
    """A source the reader cannot follow, at a line."""

    def __init__(self, line: int, what: str):
        super().__init__(what)
        self.line = line
        self.what = what


class Unavailable(Exception):
    """The inputs cannot prove a narrower run."""


# ---------------------------------------------------------------------------------------------
# Reading JavaScript and TypeScript: tokens, with JSX elements and templates kept as brackets.


@dataclass(frozen=True, slots=True)
class Token:
    # name, string, number, regex, punct; tpl< tpl-str tpl{ tpl} tpl>; jsx< jsx>
    kind: str
    value: str
    line: int


_PUNCTUATORS = sorted(
    ">>>= ... === !== **= <<= >>= >>> &&= ||= ??= => == != <= >= && || ?? ?. ++ -- += -= *= /= %= "
    "&= |= ^= ** << >> { } ( ) [ ] ; , < > + - * / % & | ^ ! ~ ? : = . @ #".split(),
    key=len, reverse=True,
)
_BEFORE_EXPRESSION = {"return", "typeof", "instanceof", "in", "of", "new", "delete", "void", "throw",
                      "case", "do", "else", "yield", "await", "extends"}
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
_SPACE = " \t\r\f\v\ufeff\u00a0\u2028\u2029"


def _expression_start(previous: Token | None) -> bool:
    if previous is None:
        return True
    if previous.kind == "punct":
        return previous.value not in (")", "]", "}")
    if previous.kind == "tpl{":
        return True
    return previous.kind == "name" and previous.value in _BEFORE_EXPRESSION


class _Lexer:
    def __init__(self, text: str, jsx: bool):
        self.text = text
        self.jsx = jsx
        self.at = 0
        self.line = 1
        self.out: list[Token] = []
        if text.startswith("#!"):
            self.at = text.find("\n") if "\n" in text else len(text)

    def fail(self, what: str) -> None:
        raise Unreadable(self.line, what)

    def emit(self, kind: str, value: str = "", line: int | None = None) -> None:
        self.out.append(Token(kind, value, self.line if line is None else line))

    def skip(self) -> None:
        text = self.text
        while self.at < len(text):
            char = text[self.at]
            if char == "\n":
                self.line += 1
                self.at += 1
            elif char in _SPACE:
                self.at += 1
            elif text.startswith("//", self.at):
                end = text.find("\n", self.at)
                self.at = len(text) if end < 0 else end
            elif text.startswith("/*", self.at):
                end = text.find("*/", self.at + 2)
                if end < 0:
                    self.fail("an unclosed comment")
                self.line += text.count("\n", self.at, end)
                self.at = end + 2
            else:
                return

    def run(self, closing: bool = False) -> None:
        text = self.text
        depth = 0
        while True:
            self.skip()
            if self.at >= len(text):
                if closing:
                    self.fail("an unclosed brace")
                return
            char = text[self.at]
            if char == "}" and closing and depth == 0:
                self.at += 1
                return
            previous = self.out[-1] if self.out else None
            following = text[self.at + 1:self.at + 2]
            if char in "\"'":
                self.string(char)
            elif char == "`":
                self.template()
            elif char.isdigit() or (char == "." and following.isdigit()):
                self.number()
            elif char.isalpha() or char in "_$" or ord(char) > 127:
                start = self.at
                while self.at < len(text) and (text[self.at].isalnum() or text[self.at] in "_$"
                                               or ord(text[self.at]) > 127):
                    self.at += 1
                self.emit("name", text[start:self.at])
            elif char == "/" and _expression_start(previous):
                self.regex()
            elif (char == "<" and self.jsx and _expression_start(previous)
                  and (following.isalpha() or following == ">")):
                at, line, size = self.at, self.line, len(self.out)
                try:
                    self.element()
                except Unreadable:
                    # A generic arrow function, `<T,>(x) => x`, is not an element.
                    self.at, self.line = at, line
                    del self.out[size:]
                    self.emit("punct", "<")
                    self.at += 1
            else:
                for punct in _PUNCTUATORS:
                    if text.startswith(punct, self.at):
                        break
                else:
                    self.fail("an unexpected character")
                if punct == "?." and text[self.at + 2:self.at + 3].isdigit():
                    punct = "?"
                self.emit("punct", punct)
                self.at += len(punct)
                if punct == "{":
                    depth += 1
                elif punct == "}":
                    depth -= 1

    def number(self) -> None:
        text = self.text
        start = self.at
        self.at += 1
        while self.at < len(text) and (
            text[self.at].isalnum() or text[self.at] in "._"
            or (text[self.at] in "+-" and text[self.at - 1] in "eE" and not text[start:start + 2].lower() == "0x")
        ):
            self.at += 1
        self.emit("number", text[start:self.at])

    def string(self, quote: str) -> None:
        text = self.text
        line = self.line
        self.at += 1
        parts = []
        while True:
            if self.at >= len(text) or text[self.at] == "\n":
                self.fail("an unclosed string")
            char = text[self.at]
            if char == quote:
                self.at += 1
                break
            if char == "\\":
                following = text[self.at + 1:self.at + 2]
                if following == "\n":
                    self.line += 1
                elif following != "\r":
                    parts.append(_ESCAPES.get(following, following))
                self.at += 2
                continue
            parts.append(char)
            self.at += 1
        self.emit("string", "".join(parts), line)

    def template(self) -> None:
        text = self.text
        self.emit("tpl<")
        self.at += 1
        part: list[str] = []
        while True:
            if self.at >= len(text):
                self.fail("an unclosed template")
            char = text[self.at]
            if char == "\\":
                following = text[self.at + 1:self.at + 2]
                if following == "\n":
                    self.line += 1
                else:
                    part.append(_ESCAPES.get(following, following))
                self.at += 2
            elif char == "`":
                self.emit("tpl-str", "".join(part))
                self.emit("tpl>")
                self.at += 1
                return
            elif text.startswith("${", self.at):
                self.emit("tpl-str", "".join(part))
                part = []
                self.emit("tpl{")
                self.at += 2
                self.run(closing=True)
                self.emit("tpl}")
            else:
                if char == "\n":
                    self.line += 1
                part.append(char)
                self.at += 1

    def regex(self) -> None:
        text = self.text
        start = self.at
        self.at += 1
        within = False
        while True:
            if self.at >= len(text) or text[self.at] == "\n":
                self.fail("an unclosed regular expression")
            char = text[self.at]
            if char == "\\":
                self.at += 2
                continue
            if char == "[":
                within = True
            elif char == "]":
                within = False
            elif char == "/" and not within:
                break
            self.at += 1
        self.at += 1
        while self.at < len(text) and (text[self.at].isalnum() or text[self.at] in "_$"):
            self.at += 1
        self.emit("regex", text[start:self.at])

    def element_name(self) -> str:
        text = self.text
        start = self.at
        while self.at < len(text) and (text[self.at].isalnum() or text[self.at] in "_$-.:"):
            self.at += 1
        return text[start:self.at]

    def container(self) -> None:
        self.emit("punct", "{")
        self.at += 1
        self.run(closing=True)
        self.emit("punct", "}")

    def element(self) -> None:
        text = self.text
        self.at += 1
        self.skip()
        name = self.element_name()
        self.emit("jsx<", name)
        while True:
            self.skip()
            if self.at >= len(text):
                self.fail("an unclosed element")
            if text.startswith("/>", self.at):
                self.at += 2
                self.emit("jsx>", name)
                return
            char = text[self.at]
            if char == ">":
                self.at += 1
                break
            if char == "{":
                self.container()
                continue
            attribute = self.element_name()
            if not attribute:
                self.fail("an unreadable element")
            self.emit("name", attribute)
            self.skip()
            if text.startswith("=", self.at):
                self.emit("punct", "=")
                self.at += 1
                self.skip()
                char = text[self.at:self.at + 1]
                if char in ("\"", "'"):
                    end = text.find(char, self.at + 1)
                    if end < 0:
                        self.fail("an unclosed attribute")
                    self.emit("string", text[self.at + 1:end])
                    self.line += text.count("\n", self.at, end)
                    self.at = end + 1
                elif char == "{":
                    self.container()
                elif char == "<":
                    self.element()
                else:
                    self.fail("an unreadable attribute")
        while True:
            if self.at >= len(text):
                self.fail("an unclosed element")
            char = text[self.at]
            if char == "{":
                self.container()
            elif text.startswith("</", self.at):
                self.at += 2
                self.skip()
                closing = self.element_name()
                self.skip()
                if closing != name or not text.startswith(">", self.at):
                    self.fail("a mismatched closing tag")
                self.at += 1
                self.emit("jsx>", name)
                return
            elif char == "<":
                self.element()
            else:
                if char == "\n":
                    self.line += 1
                self.at += 1


def tokenize(text: str, *, jsx: bool) -> list[Token]:
    """The tokens of one source; Unreadable names the line of what cannot be read."""
    lexer = _Lexer(text, jsx)
    lexer.run()
    return lexer.out


# ---------------------------------------------------------------------------------------------
# One module: its brackets, functions, declarations, imports and exports.

_OPENERS = {"(": ")", "[": "]", "{": "}", "tpl<": "tpl>", "tpl{": "tpl}", "jsx<": "jsx>"}
_CLOSERS = set(_OPENERS.values())
_NOT_METHODS = {"if", "for", "while", "switch", "catch", "function", "return", "with", "super", "import",
                "typeof", "await", "new", "void", "delete", "yield", "do", "else", "case", "throw"}
_MODIFIERS = {"async", "static", "get", "set", "public", "private", "protected", "readonly", "override",
              "abstract", "declare", "accessor"}
_CONTINUE_AFTER = {"=", "+", "-", "*", "/", "%", "**", "&&", "||", "??", "?", "?.", ":", ".", ",", "=>",
                   "<", ">", "<=", ">=", "==", "!=", "===", "!==", "&", "|", "^", "<<", ">>", ">>>", "(",
                   "[", "{", "...", "~", "+=", "-=", "*=", "/=", "%=", "&&=", "||=", "??="}
_CONTINUE_BEFORE = {".", "?.", "?", ":", "=>", "+", "-", "*", "/", "%", "**", "&&", "||", "??", "==", "!=",
                    "===", "!==", "<", ">", "<=", ">=", "&", "|", "^", "(", "[", "=", "<<", ">>"}
_DECLARING = {"const", "let", "var"}
_OWNER = object()


def _opens(token: Token) -> bool:
    return (token.value if token.kind == "punct" else token.kind) in _OPENERS


def _is(token: Token, *values: str) -> bool:
    return token.kind == "punct" and token.value in values


def _opening(tokens: list[Token], index: int) -> int | None:
    """The `(` of a call whose arguments open at `index`: `f(...)`, or `f?.(...)`."""
    if index < len(tokens) and _is(tokens[index], "("):
        return index
    if index + 1 < len(tokens) and _is(tokens[index], "?.") and _is(tokens[index + 1], "("):
        return index + 1
    return None


def _member_bracket(tokens: list[Token], index: int) -> bool:
    """Whether the `[` at `index` reads a member (`x["a"]`, `f()["a"]`, `x?.["a"]`, `x!["a"]`),
    not an array."""
    if index < 1 or not _is(tokens[index], "["):
        return False
    at = index - 1
    while at >= 1 and _is(tokens[at], "!"):
        at -= 1  # TypeScript's non-null `x!`: a `!` after a value is no negation.
    if at < index - 1 and not (tokens[at].kind == "name" and tokens[at].value not in _BEFORE_VALUE
                               or _is(tokens[at], ")", "]")):
        return False
    before = tokens[at]
    return before.kind == "name" and before.value not in _BEFORE_VALUE or before.kind == "string" \
        or _is(before, ")", "]", "?.")


# Words after which `[` opens an array, not a member: `return [a]`, `for (x of [a])`.
_BEFORE_VALUE = frozenset({"return", "of", "in", "await", "yield", "typeof", "case", "else", "do", "new", "void",
                           "delete", "throw", "instanceof", "export", "default", "extends"})


def _holder(tokens: list[Token], index: int) -> int:
    """The last token of the object a member `[` or `.` at `index` reads, past a `?.` and a
    non-null `!`."""
    at = index - 2 if index >= 2 and _is(tokens[index - 1], "?.") else index - 1
    while at >= 1 and _is(tokens[at], "!"):
        at -= 1
    return at


# Writes that move a page: `location.href = "/x"`, `location.assign("/x")`, `history.pushState(...)`.
_ASSIGNING = frozenset({"=", "+=", "||=", "&&=", "??="})
_ADDRESS_PARTS = frozenset({"href", "pathname", "search", "hash"})
_LOCATION_CALLS = frozenset({"assign", "replace"})
_HISTORY_CALLS = frozenset({"pushState", "replaceState"})
_SAME_TAB = frozenset({"_self", "_top", "_parent"})
_GLOBALS = frozenset({"window", "document", "self", "top", "parent", "globalThis", "frames"})
# Calls that run code given as text in the page: `page.evaluate("location.href = '/x'")`.
_CODE_RUNNERS = frozenset({"evaluate", "evaluateHandle", "evaluateAll", "addInitScript", "$eval", "$$eval",
                           "eval", "Function"})
# The writes inside such code text. Each `\s*` stands between fixed words and `[^)]*` ends at the
# first `)`, so a match takes linear time.
_CODE_MOVES = re.compile(
    r"\blocation\s*(?:\.\s*(?:href|pathname|search|hash)\s*)?(?:=(?!=)|\+=|\|\|=|&&=|\?\?=)"
    r"|\blocation\s*\.\s*(?:assign|replace)\s*\(|\b(?:push|replace)State\s*\(|\bnavigation\s*\.\s*navigate\s*\("
    r"|\.\s*(?:href|pathname)\s*=(?!=)|\bopen\s*\([^)]*['\"`]_(?:self|top|parent)['\"`]")


def _parents(module: "Module") -> list[int]:
    """For each token, the index of the innermost bracket that holds it, or -1: one pass, so
    a module of many strings costs no more than its length."""
    if module.parents is None:
        parents, open_at = [], []
        for at, token in enumerate(module.tokens):
            kind = token.value if token.kind == "punct" else token.kind
            if kind in _CLOSERS and open_at and module.pair.get(at) == open_at[-1]:
                open_at.pop()
            parents.append(open_at[-1] if open_at else -1)
            if _opens(token) and at in module.pair:
                open_at.append(at)
        module.parents = parents
    return module.parents


def _enclosing_call(module: "Module", index: int, *, through: bool = False) -> int | None:
    """The `(` of the call whose arguments hold the token at `index` directly, or None; with
    `through`, also inside an object, array or template given to it
    (`addInitScript({content: "..."})`)."""
    parents = _parents(module)
    at = parents[index]
    while at >= 0:
        if _is(module.tokens[at], "("):
            return at
        if not through:
            return None
        at = parents[at]
    return None


def _runs_named_code(module: "Module") -> bool:
    """Whether the module gives a code runner its code by a name (`page.evaluate(code)`), so
    any string it holds may be that code."""
    tokens = module.tokens
    for at, token in enumerate(tokens):
        if _is(token, "(") and _callee(tokens, at) in _CODE_RUNNERS:
            spans = module.arguments(at)
            if spans and spans[0][1] - spans[0][0] == 1 and tokens[spans[0][0]].kind == "name":
                return True
    return False


def _callee(tokens: list[Token], opening: int) -> str | None:
    """The name called by the `(` at `opening`: `f` in `f(`, `x.f(`, `x.f?.(` or `x["f"](`."""
    at = opening - 1
    if at >= 0 and _is(tokens[at], "?."):
        at -= 1
    if at >= 2 and _is(tokens[at], "]") and tokens[at - 1].kind == "string" and _is(tokens[at - 2], "["):
        return tokens[at - 1].value
    return tokens[at].value if at >= 0 and tokens[at].kind == "name" else None


def _first_string(module: "Module", opening: int) -> str | None:
    spans = module.arguments(opening)
    if not spans or spans[0][1] - spans[0][0] != 1 or module.tokens[spans[0][0]].kind != "string":
        return None
    return module.tokens[spans[0][0]].value


def _same_tab(module: "Module", opening: int) -> bool:
    """Whether a call's arguments name the current tab: `open("/x", "_self")`."""
    tokens = module.tokens
    return any(tokens[at].kind == "string" and tokens[at].value in _SAME_TAB
               for start, end in module.arguments(opening) for at in range(start, end))


def _destructured_from(module: "Module", index: int) -> int | None:
    """The first token after the `=` when the name at `index` is a key of a destructuring
    pattern (`const {goto} = page`, `{goto: go} = page`), or None."""
    tokens = module.tokens
    if index < 1 or not _is(tokens[index - 1], "{", ",") or index + 1 >= len(tokens) \
            or not _is(tokens[index + 1], "}", ",", ":", "="):
        return None
    at = index - 1
    while at >= 0:
        token = tokens[at]
        if (token.value if token.kind == "punct" else token.kind) in _CLOSERS and at in module.pair:
            at = module.pair[at] - 1
            continue
        if _opens(token):
            break
        at -= 1
    if at < 0 or not _is(tokens[at], "{"):
        return None
    closed = module.pair.get(at)
    if closed is None or closed + 2 >= len(tokens) or not _is(tokens[closed + 1], "="):
        return None
    return closed + 2


def _named(token: Token, *values: str) -> bool:
    return token.kind == "name" and token.value in values


@dataclass
class Param:
    name: str
    default: tuple[int, int] | None
    position: int | None
    rest: bool = False


@dataclass
class Function:
    index: int
    start: int
    end: int
    body: tuple[int, int]
    params: list[Param]
    block: bool
    parent: int | None = None
    returns: list[int] = field(default_factory=list)


@dataclass
class Declaration:
    name: str
    kind: str  # value, function, class, enum, each, unknown
    span: tuple[int, int] | None
    scope: int | None
    whole: tuple[int, int]
    function: int | None = None


@dataclass(frozen=True)
class Import:
    specifier: str
    line: int
    pattern: bool = False


class Module:
    def __init__(self, path: str, tokens: list[Token]):
        self.path = path
        self.tokens = tokens
        self.broken: tuple[int, str] | None = None
        count = len(tokens)
        self.pair: dict[int, int] = {}
        self.enclosing = [-1] * count
        stack: list[int] = []
        for index, token in enumerate(tokens):
            key = token.value if token.kind == "punct" else token.kind
            self.enclosing[index] = stack[-1] if stack else -1
            if key in _OPENERS:
                stack.append(index)
            elif key in _CLOSERS:
                if not stack:
                    raise Unreadable(token.line, "an unbalanced bracket")
                opened = stack.pop()
                opener = tokens[opened]
                if _OPENERS[opener.value if opener.kind == "punct" else opener.kind] != key:
                    raise Unreadable(token.line, "an unbalanced bracket")
                self.pair[opened] = index
                self.pair[index] = opened
        if stack:
            raise Unreadable(tokens[stack[-1]].line, "an unclosed bracket")
        self.functions: list[Function] = []
        self.starting: dict[int, Function] = {}
        self.declarations: dict[tuple[int | None, str], Declaration] = {}
        self.declared: set[int] = set()
        self.imports: list[Import] = []
        self.unknown: list[tuple[int, str]] = []
        self.bindings: dict[str, tuple[str, str]] = {}
        self.exports: dict[str, tuple[str, ...]] = {}
        self.star_exports: list[str] = []
        self.statements: list[tuple[int, int]] = []
        self.deferred: dict[int, int] = {}
        self.pages: frozenset[str] | None = None
        self.parents: list[int] | None = None
        self.navigators: frozenset[str] | None = None
        self.written: frozenset[str] | None = None
        self._functions()
        self._declarations()
        self._imports()
        self._deferred()

    # -- structure ---------------------------------------------------------------------------

    def end_of(self, start: int) -> int:
        """Where the expression that starts at `start` ends, by the brackets and the rules of
        automatic semicolons."""
        tokens = self.tokens
        index = start
        while index < len(tokens):
            token = tokens[index]
            if _opens(token):
                index = self.pair[index] + 1
                continue
            if _is(token, ",", ";") or (token.value if token.kind == "punct" else token.kind) in _CLOSERS:
                return index
            if index > start and token.line > tokens[index - 1].line:
                before = tokens[index - 1]
                continues = (
                    (before.kind == "punct" and before.value in _CONTINUE_AFTER)
                    or (before.kind == "name" and before.value in _BEFORE_EXPRESSION)
                    or (token.kind == "punct" and token.value in _CONTINUE_BEFORE)
                    or _named(token, "as", "satisfies", "instanceof")
                    or token.kind == "tpl<"
                )
                if not continues:
                    return index
            index += 1
        return index

    def arguments(self, opened: int) -> list[tuple[int, int]]:
        """The spans of the comma-separated parts between a bracket and its pair."""
        spans = []
        closed = self.pair[opened]
        start = index = opened + 1
        while index < closed:
            token = self.tokens[index]
            if _opens(token):
                index = self.pair[index] + 1
                continue
            if _is(token, ","):
                spans.append((start, index))
                start = index + 1
            index += 1
        if start < closed:
            spans.append((start, closed))
        return spans

    def _skip_type(self, index: int, stops: tuple[str, ...]) -> int:
        tokens = self.tokens
        angle = 0
        while index < len(tokens):
            token = tokens[index]
            if token.kind == "punct":
                if angle <= 0 and token.value in stops:
                    return index
                if token.value in _OPENERS:
                    index = self.pair[index] + 1
                    continue
                if token.value in (")", "]", "}", ";"):
                    return index
                if token.value == "<":
                    angle += 1
                elif token.value == ">":
                    angle -= 1
                elif token.value == ">>":
                    angle -= 2
            elif token.kind in _OPENERS:
                index = self.pair[index] + 1
                continue
            elif token.kind == "name" and angle <= 0 and token.value in stops:
                return index
            index += 1
        return index

    def _body(self, index: int) -> tuple[tuple[int, int], bool, int] | None:
        """The body that starts at `index` after a function's parameters and return type."""
        tokens = self.tokens
        if index < len(tokens) and _is(tokens[index], ":"):
            index = self._skip_type(index + 1, ("{", "=>"))
            # A type literal right after the colon is the return type, not the body.
            while index < len(tokens) and _is(tokens[index], "{") and _is(tokens[index - 1], ":", "|", "&", "<", ","):
                index = self._skip_type(self.pair[index] + 1, ("{", "=>"))
        if index < len(tokens) and _is(tokens[index], "{"):
            return (index + 1, self.pair[index]), True, self.pair[index] + 1
        return None

    def _params(self, opened: int) -> list[Param]:
        params = []
        position = 0
        for start, end in self.arguments(opened):
            index = start
            while index + 1 < end and _named(self.tokens[index], *_MODIFIERS) and self.tokens[index + 1].kind == "name":
                index += 1
            rest = _is(self.tokens[index], "...")
            if rest:
                index += 1
            token = self.tokens[index]
            if token.kind == "name":
                if token.value == "this":
                    continue
                default = None
                cursor = self._skip_type(index + 1, ("=", ","))
                if cursor < end and _is(self.tokens[cursor], "="):
                    default = (cursor + 1, end)
                params.append(Param(token.value, default, position, rest))
            elif _is(token, "{", "["):
                params.extend(Param(name, None, None) for name in self._pattern(index))
            position += 1
        return params

    def _pattern(self, opened: int) -> list[str]:
        names = []
        for index in range(opened + 1, self.pair[opened]):
            token = self.tokens[index]
            following = self.tokens[index + 1]
            if token.kind == "name" and not _is(following, ":", ".", "(") and not _is(self.tokens[index - 1], "."):
                names.append(token.value)
        return names

    def _add_function(self, start: int, end: int, body: tuple[int, int], params: list[Param], block: bool) -> None:
        function = Function(len(self.functions), start, end, body, params, block)
        self.functions.append(function)
        self.starting.setdefault(start, function)

    def _functions(self) -> None:
        tokens = self.tokens
        for index, token in enumerate(tokens):
            after_dot = index > 0 and _is(tokens[index - 1], ".", "?.")
            if _named(token, "function") and not after_dot:
                cursor = index + 1
                if cursor < len(tokens) and _is(tokens[cursor], "*"):
                    cursor += 1
                if cursor < len(tokens) and tokens[cursor].kind == "name":
                    cursor += 1
                if cursor < len(tokens) and _is(tokens[cursor], "<"):
                    cursor = self._skip_type(cursor + 1, ("(",))
                if cursor < len(tokens) and _is(tokens[cursor], "("):
                    found = self._body(self.pair[cursor] + 1)
                    if found:
                        body, block, end = found
                        self._add_function(index, end, body, self._params(cursor), block)
            elif _is(token, "=>"):
                before = index - 1
                if before < 0:
                    continue
                if _is(tokens[before], ")"):
                    opened = self.pair[before]
                    params = self._params(opened)
                elif tokens[before].kind == "name":
                    opened = before
                    params = [Param(tokens[before].value, None, 0)]
                else:
                    opened = self._typed_arrow(index)
                    if opened is None:
                        continue
                    params = self._params(opened)
                start = opened - 1 if opened > 0 and _named(tokens[opened - 1], "async") else opened
                following = index + 1
                if following < len(tokens) and _is(tokens[following], "{"):
                    self._add_function(start, self.pair[following] + 1, (following + 1, self.pair[following]),
                                       params, True)
                elif following < len(tokens):
                    end = self.end_of(following)
                    self._add_function(start, end, (following, end), params, False)
            elif (token.kind == "name" and not after_dot and token.value not in _NOT_METHODS
                  and index + 1 < len(tokens) and _is(tokens[index + 1], "(")
                  and self.enclosing[index] >= 0 and _is(tokens[self.enclosing[index]], "{")):
                before = index - 1
                while before >= 0 and (_named(tokens[before], *_MODIFIERS) or _is(tokens[before], "*")):
                    before -= 1
                if before >= 0 and not _is(tokens[before], "{", ",", ";", "}"):
                    continue
                found = self._body(self.pair[index + 1] + 1)
                if found:
                    body, block, end = found
                    self._add_function(index, end, body, self._params(index + 1), block)
        self.owner: list[int | None] = [None] * len(tokens)
        for function in sorted(self.functions, key=lambda item: (item.start, -item.end)):
            function.parent = self.owner[function.start]
            for index in range(function.start, function.end):
                self.owner[index] = function.index
        for index, token in enumerate(tokens):
            if _named(token, "return") and self.owner[index] is not None:
                self.functions[self.owner[index]].returns.append(index)

    def _typed_arrow(self, arrow: int) -> int | None:
        """The parameters' bracket of `(a): Type => ...`."""
        tokens = self.tokens
        index = arrow - 1
        for _ in range(64):
            if index <= 0:
                return None
            token = tokens[index]
            if (token.value if token.kind == "punct" else token.kind) in _CLOSERS:
                index = self.pair[index] - 1
                continue
            if _is(token, ":") and _is(tokens[index - 1], ")"):
                return self.pair[index - 1]
            if _is(token, ";", "=", ",") or _named(token, "return"):
                return None
            index -= 1
        return None

    def _declare(self, name: str, kind: str, span: tuple[int, int] | None, at: int, whole: tuple[int, int],
                 function: int | None = None, scope: Any = _OWNER) -> Declaration:
        scope = self.owner[at] if scope is _OWNER else scope
        declaration = Declaration(name, kind, span, scope, whole, function)
        self.declarations.setdefault((scope, name), declaration)
        self.declared.add(at)
        return declaration

    def _declarations(self) -> None:
        tokens = self.tokens
        count = len(tokens)
        exported_at = {index + 1 for index, token in enumerate(tokens) if _named(token, "export")}
        for index, token in enumerate(tokens):
            if token.kind != "name" or (index > 0 and _is(tokens[index - 1], ".", "?.")):
                continue
            statement = index - 1 if index > 0 and _named(tokens[index - 1], "async", "abstract", "declare", "const") else index
            exported = statement in exported_at and self.enclosing[statement] == -1
            if token.value in _DECLARING and index + 1 < count:
                cursor = index + 1
                while cursor < count:
                    current = tokens[cursor]
                    names: list[tuple[str, int]] = []
                    if current.kind == "name":
                        names = [(current.value, cursor)]
                        after = self._skip_type(cursor + 1, ("=", ",", ";", "of", "in")) if (
                            cursor + 1 < count and _is(tokens[cursor + 1], ":")) else cursor + 1
                    elif _is(current, "{", "["):
                        names = [(name, cursor) for name in self._pattern(cursor)]
                        after = self.pair[cursor] + 1
                    else:
                        break
                    if after < count and _is(tokens[after], "="):
                        end = self.end_of(after + 1)
                        kind = "value" if current.kind == "name" else "unknown"
                        for name, at in names:
                            self._declare(name, kind, (after + 1, end), at, (index, end))
                        cursor = end
                    elif after < count and _named(tokens[after], "of", "in"):
                        opened = self.enclosing[after]
                        closed = self.pair.get(opened, after + 1) if opened >= 0 else self.end_of(after + 1)
                        kind = "each" if _named(tokens[after], "of") and current.kind == "name" else "unknown"
                        for name, at in names:
                            self._declare(name, kind, (after + 1, closed), at, (index, closed))
                        break
                    else:
                        for name, at in names:
                            self._declare(name, "unknown", None, at, (index, after))
                        cursor = after
                    if cursor < count and _is(tokens[cursor], ","):
                        cursor += 1
                        continue
                    break
                if exported:
                    for name, at in [(tokens[at].value, at) for at in range(index + 1, cursor)
                                     if at in self.declared and self.owner[at] is None]:
                        self.exports[name] = ("local", name)
            elif token.value == "function" and index + 1 < count:
                cursor = index + 2 if _is(tokens[index + 1], "*") else index + 1
                function = self.starting.get(index)
                if function and cursor < count and tokens[cursor].kind == "name":
                    self._declare(tokens[cursor].value, "function", (function.start, function.end), cursor,
                                  (statement, function.end), function.index, scope=function.parent)
                    if exported:
                        self.exports[tokens[cursor].value] = ("local", tokens[cursor].value)
            elif token.value in ("class", "enum") and index + 1 < count and tokens[index + 1].kind == "name":
                cursor = self._skip_type(index + 2, ("{",))
                if cursor < count and _is(tokens[cursor], "{"):
                    name = tokens[index + 1].value
                    self._declare(name, token.value, (cursor, self.pair[cursor] + 1), index + 1,
                                  (statement, self.pair[cursor] + 1))
                    if exported:
                        self.exports[name] = ("local", name)
            elif token.value == "export" and index + 1 < count and self.owner[index] is None:
                self._export(index)

    def _export(self, index: int) -> None:
        tokens = self.tokens
        following = tokens[index + 1]
        if _named(following, "default"):
            cursor = index + 2
            if cursor < len(tokens) and _named(tokens[cursor], "async"):
                cursor += 1
            if cursor < len(tokens) and _named(tokens[cursor], "function", "class"):
                name = tokens[cursor + 1].value if cursor + 1 < len(tokens) and tokens[cursor + 1].kind == "name" else None
                function = self.starting.get(cursor) if tokens[cursor].value == "function" else None
                if name:
                    self.exports["default"] = ("local", name)
                elif function:
                    self._declare("*default*", "function", (function.start, function.end), index + 1,
                                  (index, function.end), function.index, scope=None)
                    self.exports["default"] = ("local", "*default*")
            elif cursor < len(tokens):
                end = self.end_of(cursor)
                self._declare("*default*", "value", (cursor, end), index + 1, (index, end), scope=None)
                self.exports["default"] = ("local", "*default*")
        elif _is(following, "{"):
            closed = self.pair[index + 1]
            source = None
            if closed + 2 < len(tokens) and _named(tokens[closed + 1], "from") and tokens[closed + 2].kind == "string":
                source = tokens[closed + 2].value
                self.statements.append((index, closed + 3))
            else:
                self.statements.append((index, closed + 1))
            for start, end in self.arguments(index + 1):
                words = [token.value for token in self.tokens[start:end] if token.kind in ("name", "string")]
                if words and words[0] == "type" and len(words) > 1:
                    words = words[1:]
                if not words:
                    continue
                inner, outer = words[0], words[-1]
                self.exports[outer] = ("from", source, inner) if source else ("local", inner)
        elif _is(following, "*"):
            cursor = index + 2
            alias = None
            if _named(tokens[cursor], "as"):
                alias = tokens[cursor + 1].value
                cursor += 2
            if _named(tokens[cursor], "from") and tokens[cursor + 1].kind == "string":
                source = tokens[cursor + 1].value
                self.statements.append((index, cursor + 2))
                if alias:
                    self.exports[alias] = ("from", source, "*")
                else:
                    self.star_exports.append(source)

    def _imports(self) -> None:
        tokens = self.tokens
        count = len(tokens)
        for index, token in enumerate(tokens):
            if token.kind != "name" or (index > 0 and _is(tokens[index - 1], ".", "?.")):
                continue
            following = tokens[index + 1] if index + 1 < count else None
            if token.value == "import" and following is not None:
                if _is(following, "("):
                    self._dynamic(index + 1, token.line)
                elif _is(following, ".") and index + 4 < count and _named(tokens[index + 2], "meta") and \
                        _is(tokens[index + 3], ".") and _named(tokens[index + 4], "glob", "globEager"):
                    opened = index + 5
                    if opened < count and _is(tokens[opened], "<"):
                        # `import.meta.glob<Type>(...)`: past the type arguments.
                        depth = 0
                        while opened < count:
                            depth += _is(tokens[opened], "<") - _is(tokens[opened], ">")
                            depth -= 2 * _is(tokens[opened], ">>")
                            opened = self.pair[opened] + 1 if _opens(tokens[opened]) else opened + 1
                            if depth <= 0:
                                break
                    if opened < count and _is(tokens[opened], "("):
                        self._glob(opened, token.line)
                    else:
                        self.unknown.append((token.line, "an import pattern cannot be read"))
                else:
                    self._static(index)
            elif token.value == "URL" and index > 0 and _named(tokens[index - 1], "new") and following is not None \
                    and _is(following, "("):
                # `new Worker(new URL("./worker.ts", import.meta.url))`: a bundler loads the module.
                spans = self.arguments(index + 1)
                if len(spans) == 2 and spans[0][1] - spans[0][0] == 1 and tokens[spans[0][0]].kind == "string" \
                        and [item.value for item in tokens[spans[1][0]:spans[1][1]]] == ["import", ".", "meta", ".", "url"]:
                    address = tokens[spans[0][0]].value
                    if not re.match(r"[a-z][a-z0-9+.-]*:|//", address, re.IGNORECASE):
                        # A URL is relative to the module, with or without `./`.
                        self.imports.append(Import(address if address.startswith((".", "/")) else "./" + address,
                                                   token.line))
            elif token.value == "require" and following is not None:
                if _is(following, "("):
                    self._dynamic(index + 1, token.line)
                elif _is(following, "."):
                    self.unknown.append((token.line, "a computed require"))
            elif token.value == "from" and index > 0 and following is not None and following.kind == "string":
                # Re-exports are read by `_export`; their sources are imports too.
                start = index - 1
                while start > 0 and not _named(tokens[start], "export", "import"):
                    start -= 1
                if _named(tokens[start], "export"):
                    self.imports.append(Import(following.value, following.line))

    def _static(self, index: int) -> None:
        tokens = self.tokens
        count = len(tokens)
        cursor = index + 1
        if tokens[cursor].kind == "string":
            self.imports.append(Import(tokens[cursor].value, tokens[cursor].line))
            self.statements.append((index, cursor + 1))
            return
        if _named(tokens[cursor], "type") and cursor + 1 < count and not _is(tokens[cursor + 1], ",") and \
                not _named(tokens[cursor + 1], "from"):
            cursor += 1
        names: list[tuple[str, str]] = []
        while cursor < count:
            current = tokens[cursor]
            if current.kind == "name" and current.value != "from":
                if cursor + 1 < count and _is(tokens[cursor + 1], "="):
                    # import name = require("x")
                    if cursor + 4 < count and _named(tokens[cursor + 2], "require") and \
                            tokens[cursor + 4].kind == "string":
                        source = tokens[cursor + 4].value
                        self.imports.append(Import(source, current.line))
                        self.bindings[current.value] = (source, "*")
                        self.statements.append((index, cursor + 6))
                    return
                names.append((current.value, "default"))
                cursor += 1
            elif _is(current, ","):
                cursor += 1
            elif _is(current, "*") and cursor + 2 < count and _named(tokens[cursor + 1], "as"):
                names.append((tokens[cursor + 2].value, "*"))
                cursor += 3
            elif _is(current, "{"):
                for start, end in self.arguments(cursor):
                    words = [token.value for token in tokens[start:end] if token.kind in ("name", "string")]
                    if words and words[0] == "type" and len(words) > 1:
                        words = words[1:]
                    if words:
                        names.append((words[-1], words[0]))
                cursor = self.pair[cursor] + 1
            else:
                break
        if cursor + 1 < count and _named(tokens[cursor], "from") and tokens[cursor + 1].kind == "string":
            source = tokens[cursor + 1].value
            self.imports.append(Import(source, tokens[cursor + 1].line))
            for local, imported in names:
                self.bindings[local] = (source, imported)
            self.statements.append((index, cursor + 2))

    def _dynamic(self, opened: int, line: int) -> None:
        spans = self.arguments(opened)
        if spans:
            start, end = spans[0]
            first = self.tokens[start]
            if end - start == 1 and first.kind == "string":
                self.imports.append(Import(first.value, line))
                return
            if first.kind == "tpl<" and self.pair[start] == end - 1:
                parts = [token.value if token.kind == "tpl-str" else "*" for token in self.tokens[start + 1:end - 1]
                         if token.kind in ("tpl-str", "tpl{")]
                self.imports.append(Import("".join(parts), line, pattern=True))
                return
        self.unknown.append((line, "a computed import"))

    def _glob(self, opened: int, line: int) -> None:
        spans = self.arguments(opened)
        if spans:
            start, end = spans[0]
            if end - start == 1 and self.tokens[start].kind == "string":
                self.imports.append(Import(self.tokens[start].value, line, pattern=True))
                return
            if _is(self.tokens[start], "[") and self.pair[start] == end - 1:
                items = self.arguments(start)
                if items and all(b - a == 1 and self.tokens[a].kind == "string" for a, b in items):
                    for a, _ in items:
                        if not self.tokens[a].value.startswith("!"):
                            self.imports.append(Import(self.tokens[a].value, line, pattern=True))
                    return
        self.unknown.append((line, "a computed import"))

    def _deferred(self) -> None:
        """Spans that run only when something names them: named functions, classes, and the
        values of top-level declarations that hold functions."""
        starts = sorted(item.start for item in self.functions)
        for declaration in {id(item): item for item in self.declarations.values()}.values():
            if declaration.kind in ("function", "class") and declaration.span:
                start, end = declaration.span
            elif declaration.kind == "value" and declaration.span:
                start, end = declaration.span
                function = self.function_at(start)
                if not (function and function.end == end) and not (
                    declaration.scope is None and bisect.bisect_left(starts, start) < bisect.bisect_left(starts, end)
                ):
                    continue
            else:
                continue
            self.deferred.setdefault(start, end)

    def function_at(self, start: int) -> Function | None:
        function = self.starting.get(start)
        if function is None and start < len(self.tokens) and _named(self.tokens[start], "async"):
            function = self.starting.get(start + 1)
        return function

    def in_statement(self, index: int) -> bool:
        if not hasattr(self, "_statement_tokens"):
            self._statement_tokens = {at for start, end in self.statements for at in range(start, end)}
        return index in self._statement_tokens


class Broken:
    """A source the reader could not read: its imports are unknown."""

    def __init__(self, path: str, line: int, what: str):
        self.path = path
        self.broken = (line, what)


# ---------------------------------------------------------------------------------------------
# Values: the addresses an expression can hold, as tuples of text and holes.

Shape = tuple
Shapes = frozenset


@dataclass
class Scope:
    module: Module
    function: int | None
    # Argument position to (module, span, scope); None when the caller is not known.
    arguments: dict[int, tuple[Module, tuple[int, int], Scope]] | None
    parent: Scope | None


def _join(left: Shape, right: Shape) -> Shape:
    if not left:
        return right
    if not right:
        return left
    if isinstance(left[-1], str) and isinstance(right[0], str):
        return left[:-1] + (left[-1] + right[0],) + right[1:]
    if left[-1] is HOLE and right[0] is HOLE:
        return left + right[1:]
    return left + right


def _product(left: Shapes | None, right: Shapes | None) -> Shapes | None:
    if left is None or right is None or len(left) * len(right) > MOST_SHAPES:
        return None
    return frozenset(_join(one, other) for one in left for other in right)


_ANY = frozenset({(HOLE,)})


def _text(shape: Shape) -> str:
    return "".join("\0" if part is HOLE else part for part in shape)


def address_like(shape: Shape, *, origin: bool = False) -> bool:
    text = _text(shape)
    if origin and re.match(r"https?://", text):
        return True
    # `#/settings` and `#!/settings`: a hash router's address, written as a link.
    return (text.startswith("/") and not text.startswith("//")) or text.startswith(("\0/", "#/", "#!/"))


def _segments(text: str) -> list[str]:
    return [segment for segment in text.split("/") if segment]


def addresses(shape: Shape) -> list[list[str]]:
    """The paths an address can stand for, as segments, a hole being `\\0`."""
    text = _text(shape)
    origin = re.match(r"(?:https?:)?//[^/]*", text)
    if origin:
        text = text[origin.end():] or "/"
    fragment = re.search(r"#!?(/[^?#]*)", text)
    for mark in "?#":
        if mark in text:
            text = text[:text.index(mark)]
    if fragment:
        # A hash router reads its address from the fragment; the path stands too, unless the
        # link is the fragment alone, which keeps the page's path.
        return [*(addresses((text,)) if text else []), _segments(fragment.group(1))]
    if text.startswith("\0") and not origin:
        # A leading part may be an origin or any path: `${baseURL}/x`, `${pathname}/edit`.
        rest = text[1:]
        return [[MANY, *_segments(rest)]] if rest.startswith("/") or not rest else [_segments(text)]
    return [_segments(text)]


# An address segment standing for any number of segments: a leading unknown part.
MANY = "\0\0**"


# A link relative to the route that renders it, kept apart from addresses as `(RELATIVE, text)`.
RELATIVE = "\1relative"
_LINK_NAMES = ("to", "href", "pathname")
_LINK_CALLS = ("navigate", "push", "replace", "redirect")


# A link written as markup inside a string: `el.innerHTML = '<a href="/settings">'`, lit's html``.
# A template's parts stand as `\0`: `<a class="${x}" href="/users/${id}">`.
_MARKUP_LINK = re.compile(r"""<[a-zA-Z][^<>]*?\s(?:href|to|action)\s*=\s*(?:"(/[^"\s]*)"|'(/[^'\s]*)'|(/[^"'\s<>`=]*))""")


def _markup_links(text: str) -> set[Shape]:
    if "<" not in text:
        return set()
    found = set()
    for groups in _MARKUP_LINK.findall(text):
        link = next(group for group in groups if group)
        found.add(tuple(HOLE if part == "\0" else part for part in re.split("(\0)", link) if part))
    return found


def _relative_link(text: str) -> bool:
    # Segments of these characters, `.` and `..` among them; written without overlap, the match
    # is linear in the text.
    return bool(re.fullmatch(r"[\w~.$:\0-]+(?:/[\w~.$:\0-]+)*/?", text))


_ASSIGNING = frozenset("= += -= *= /= %= **= <<= >>= >>>= &= |= ^= &&= ||= ??=".split())
_MUTATORS = frozenset({"push", "unshift", "splice", "set", "add", "fill", "reverse", "sort", "copyWithin"})


def _written(module: "Module") -> frozenset[str]:
    """The names a module writes after declaring them: `start = "/x"`, `start++`, `urls.push(x)`,
    `config.start = "/x"`, `config[key] = x`, `Object.assign(config, ...)`. Such a value is not
    its initializer alone."""
    if module.written is None:
        tokens = module.tokens
        count = len(tokens)
        found = set()
        for index, token in enumerate(tokens):
            if token.kind != "name" or index in module.declared or (index > 0 and _is(tokens[index - 1], ".", "?.")):
                continue
            enclosing = module.enclosing[index]
            if enclosing >= 0 and tokens[enclosing].kind == "jsx<":
                continue
            following = tokens[index + 1] if index + 1 < count else None
            if following is None:
                continue
            if (following.kind == "punct" and following.value in _ASSIGNING | {"++", "--"}) or \
                    (index > 0 and _is(tokens[index - 1], "++", "--")):
                found.add(token.value)
            elif _is(following, ".", "?.") and index + 2 < count and tokens[index + 2].kind == "name":
                after = tokens[index + 3] if index + 3 < count else None
                if after is not None and ((after.kind == "punct" and after.value in _ASSIGNING) or (
                        tokens[index + 2].value in _MUTATORS and _is(after, "("))):
                    found.add(token.value)
            elif _is(following, "[") and module.pair[index + 1] + 1 < count and \
                    tokens[module.pair[index + 1] + 1].kind == "punct" and \
                    tokens[module.pair[index + 1] + 1].value in _ASSIGNING:
                found.add(token.value)
            elif token.value == "assign" and index >= 2 and _named(tokens[index - 2], "Object") and \
                    _is(following, "(") and index + 2 < count and tokens[index + 2].kind == "name":
                found.add(tokens[index + 2].value)
        module.written = frozenset(found)
    return module.written


def _navigators(module: "Module") -> frozenset[str]:
    """The names a module gives the router's navigate function: `const go = useNavigate()`."""
    if module.navigators is None:
        tokens = module.tokens
        module.navigators = frozenset(
            tokens[index].value for index in range(len(tokens) - 3)
            if tokens[index].kind == "name" and _is(tokens[index + 1], "=")
            and _named(tokens[index + 2], "useNavigate") and _is(tokens[index + 3], "("))
    return module.navigators


def _link_place(tokens: list, index: int, calls: frozenset[str] = frozenset()) -> bool:
    """Whether the expression at `index` is a link's destination: `to="x"`, `href: "x"`,
    `to={"x"}`, `{pathname: "x"}`, `navigate("x")`, or a call of a name in `calls`."""
    before = [tokens[at] for at in range(max(index - 3, 0), index)]
    if len(before) >= 2 and _is(before[-1], "=", ":") and before[-2].kind == "name" and before[-2].value in _LINK_NAMES:
        return True
    if len(before) == 3 and _is(before[2], "{") and _is(before[1], "=") and before[0].kind == "name" \
            and before[0].value in _LINK_NAMES:
        return True
    return len(before) >= 2 and _is(before[-1], "(") and before[-2].kind == "name" and (
        before[-2].value in _LINK_CALLS or before[-2].value in calls)


def _operand_end(module: "Module", index: int) -> int | None:
    """Where an operand of `+` that starts at `index` ends: a string, a template or a name with
    its members and calls."""
    tokens = module.tokens
    if index >= len(tokens):
        return None
    if tokens[index].kind == "string":
        return index + 1
    if tokens[index].kind == "tpl<":
        return module.pair[index] + 1
    if tokens[index].kind != "name":
        return None
    at = index + 1
    while at < len(tokens):
        if _is(tokens[at], ".", "?.") and at + 1 < len(tokens) and tokens[at + 1].kind == "name":
            at += 2
        elif _is(tokens[at], "(") and at in module.pair:
            at = module.pair[at] + 1
        else:
            break
    return at


def resolve_relative(text: str, base: "Pattern") -> set[Shape]:
    """The addresses a relative link may stand for from a route: against the route and each of
    its parents, as a router may count `..` by routes or by segments."""
    rest = [part for part in text.split("/") if part not in ("", ".", "..")]
    prefix = [HOLE if kind != "text" else value for kind, value in base.parts]
    found = set()
    for size in range(len(prefix) + 1):
        parts: list = []
        for segment in prefix[:size] + rest:
            parts.append("/")
            if segment is HOLE:
                parts.append(HOLE)
            else:
                parts.extend(HOLE if piece == "\0" else piece for piece in re.split("(\0)", segment) if piece)
        found.add(tuple(parts) or ("/",))
    return found


@dataclass(frozen=True)
class Pattern:
    text: str
    parts: tuple[tuple[str, str], ...]

    @property
    def catch_all(self) -> bool:
        # `/*`, and `/:lang?/*`: optional segments before a splat.
        return any(kind == "splat" for kind, _ in self.parts) and all(
            kind in ("splat", "optional") for kind, _ in self.parts)


def pattern(text: str) -> Pattern:
    parts = []
    for segment in _segments(text):
        if segment in ("*", "**", "$") or segment.startswith(("[...", "[[...")) or (
            segment.startswith(":") and segment.endswith(("*", "+"))
        ):
            parts.append(("splat", segment))
        elif segment.endswith("?"):
            # `:id?`, or a static segment that may be left out (`/en?/settings`).
            parts.append(("optional", segment))
        elif segment.startswith((":", "$")) or (segment.startswith("[") and segment.endswith("]")):
            parts.append(("param", segment))
        else:
            parts.append(("text", segment.lower()))
    return Pattern(text, tuple(parts))


def _wild_fits(pieces: list[str], text: str) -> bool:
    """Whether `text` is the pieces in order with anything between them, first and last at its
    ends: in time linear in the text for each piece, however many parts it has."""
    first, last = pieces[0], pieces[-1]
    if len(pieces) == 1:
        return first == text
    if len(text) < len(first) + len(last) or not text.startswith(first) or not text.endswith(last):
        return False
    at = len(first)
    end = len(text) - len(last)
    for piece in pieces[1:-1]:
        # The earliest place of each piece leaves the most room for the rest.
        found = text.find(piece, at, end)
        if found < 0:
            return False
        at = found + len(piece)
    return True


def _fits(segment: str, kind: str, text: str) -> bool:
    if kind in ("param", "optional"):
        return True
    if segment.startswith((":", "[", "$")):
        return True
    if "\0" not in segment:
        return segment.lower() == text
    return _wild_fits([part.lower() for part in segment.split("\0")], text)


def _matches(path: list[str], parts: tuple[tuple[str, str], ...]) -> bool:
    # Each (segment, part) pair is tried once: optional parts would otherwise double the work.
    failed: set[tuple[int, int]] = set()

    def fits(at: int, part: int) -> bool:
        if part == len(parts):
            return at == len(path) or (at == len(path) - 1 and path[at] == MANY)
        if (at, part) in failed:
            return False
        kind, text = parts[part]
        if kind == "splat":
            return True
        if at < len(path) and path[at] == MANY:
            # Any number of the pattern's parts, none included.
            if fits(at + 1, part) or fits(at, part + 1):
                return True
            failed.add((at, part))
            return False
        if (kind == "optional" and fits(at, part + 1)) or (
                at < len(path) and _fits(path[at], kind, text) and fits(at + 1, part + 1)):
            return True
        failed.add((at, part))
        return False

    return fits(0, 0)


def matching(shape: Shape, patterns: list[Pattern], *, parents: bool = True) -> list[Pattern]:
    found = [item for item in patterns for path in addresses(shape) if _matches(path, item.parts)]
    found = list(dict.fromkeys(found))
    # A catch-all route stands for an address only when no other route does.
    specific = [item for item in found if not item.catch_all]
    if specific or not parents:
        return specific or found
    # A route whose children the router does not show (`children: dashboardRoutes`, kept in
    # another module) renders the addresses under its own: `/dashboard/stats` is `/dashboard`'s.
    parents = [item for item in patterns if not item.catch_all and item.parts for path in addresses(shape)
               if any(_matches(path[:length], item.parts) for length in range(1, len(path)))]
    return list(dict.fromkeys(parents)) + found


# ---------------------------------------------------------------------------------------------
# Standalone and shell pages.


class _Page(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sources: list[tuple[str, int]] = []
        self.links: list[str] = []
        self.scripts: list[tuple[int, str]] = []
        self._script: tuple[int, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        line = self.getpos()[0]
        if tag == "script":
            if values.get("src"):
                self.sources.append((values["src"], line))
            else:
                self._script = (line, [])
        elif tag == "link" and values.get("href"):
            self.sources.append((values["href"], line))
        elif tag in ("img", "source", "iframe") and values.get("src"):
            self.sources.append((values["src"], line))
        elif tag in ("a", "area") and values.get("href"):
            self.links.append(values["href"])

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script[1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._script is not None:
            self.scripts.append((self._script[0], "".join(self._script[1])))
            self._script = None


# ---------------------------------------------------------------------------------------------
# The selection.


# Code a test runner or a story book loads, not the application.
_TESTS = re.compile(r"(?:^|/)(?:__tests__|__mocks__|__fixtures__)/|\.(?:test|spec|cy|stories|story)\.[^/]+$|\.d\.[cm]?ts$")


def _uncommented(text: str) -> str:
    """A stylesheet without its `/* */` comments, in one pass."""
    kept = []
    at = 0
    while (start := text.find("/*", at)) >= 0:
        kept.append(text[at:start])
        end = text.find("*/", start + 2)
        if end < 0:
            return "".join(kept)
        at = end + 2
    kept.append(text[at:])
    return "".join(kept)


def _under(path: str, folder: str) -> bool:
    return folder == "." or path == folder or path.startswith(folder.rstrip("/") + "/")


@cache
def _glob(text: str) -> re.Pattern[str]:
    # `**/**/` is `**/`; written out, each one more doubles the time a path that fails takes.
    return workflow_config.path_pattern(re.sub(r"(?:(?<=/)|^)(?:\*\*/)+", "**/", text))


def _globbed(path: str, globs: list[str]) -> bool:
    return any(_glob(item).fullmatch(path) for item in globs)


@dataclass
class Closure:
    files: frozenset[str]
    unknown: tuple[str, ...]


@dataclass
class Route:
    pattern: Pattern
    entries: frozenset[str]
    references: frozenset = frozenset()


@dataclass
class Reach:
    own: frozenset[str]
    held: set[str]
    unknown: list[str]
    everything: list[str]
    routes: set[str]
    pages: set[str]
    app: bool


class Project:
    """The repository's sources at one tree, read once."""

    def __init__(self, root: Path, config: dict, files: set[str]):
        self.root = root.resolve()
        self.config = config
        self.files = files
        self.modules: dict[str, Module | Broken | None] = {}
        self.depends: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {}
        self.references: dict[str, frozenset] = {}
        self.addressed: dict[tuple, frozenset] = {}
        # Each object literal's members, read once: a lookup of each member would read them again.
        self.entries: dict[tuple[int, tuple[int, int]], tuple[Module, list]] = {}
        # The imports read that name no tracked file, and whether any import could not be read.
        self.unnamed: set[str] = set()
        self.computed = False
        self.aliases = sorted((config.get("aliases") or {}).items(), key=lambda item: -len(item[0]))
        self._folders: set[str] | None = None
        self._workspaces: list[tuple[str, str]] | None = None
        self._packages: frozenset[str] | None = None
        self._commands: dict[str, tuple[Module, Function]] | None = None
        self._imported: tuple[set[tuple[str, str]], set[str]] | None = None
        self._namespaces: dict[str, frozenset[str] | None] = {}

    # -- files -----------------------------------------------------------------------------

    def read(self, path: str) -> str | None:
        full = self.root / path
        try:
            if path not in self.files or full.is_symlink() or full.resolve() != full or not full.is_file():
                return None
            if full.stat().st_size > LARGEST:
                return None
            return full.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None

    def module(self, path: str) -> Module | Broken | None:
        if path in self.modules:
            return self.modules[path]
        found: Module | Broken | None = None
        if path.endswith(CODE) and path in self.files:
            text = self.read(path)
            if text is None:
                found = Broken(path, 1, "the source cannot be read")
            else:
                try:
                    found = Module(path, tokenize(text, jsx=not path.endswith(_PLAIN)))
                except Unreadable as error:
                    found = Broken(path, error.line, error.what)
                except (IndexError, KeyError, RecursionError):
                    found = Broken(path, 1, "the source cannot be read")
        self.modules[path] = found
        return found

    def app(self, path: str) -> bool:
        return any(_under(path, folder) for folder in self.config["sources"]) and not self.spec_side(path)

    def spec_side(self, path: str) -> bool:
        return any(_under(path, folder) for folder in self.config["specs"])

    # -- imports ---------------------------------------------------------------------------

    def _candidates(self, base: str) -> list[str]:
        base = posixpath.normpath(base)
        if base.startswith("../") or base == ".." or base.startswith("/"):
            return []
        found = [base] + [base + extension for extension in _EXTENSIONS]
        found += [base + "/index" + extension for extension in _EXTENSIONS]
        suffix = PurePosixPath(base).suffix
        for replacement in _RUNTIME.get(suffix, ()):
            found.append(base[: -len(suffix)] + replacement)
        return found

    def _base(self, importer: str, specifier: str) -> str | None:
        specifier = specifier.split("?")[0].split("#")[0]
        if specifier.startswith(("./", "../")) or specifier in (".", ".."):
            return posixpath.join(posixpath.dirname(importer), specifier)
        for prefix, target in self.aliases:
            if prefix.endswith("/") and specifier.startswith(prefix):
                return posixpath.join(target, specifier[len(prefix):])
            if specifier == prefix or specifier.startswith(prefix + "/"):
                return target + specifier[len(prefix):]
        for name, folder in self.workspaces():
            if specifier == name or specifier.startswith(name + "/"):
                return folder + specifier[len(name):]
        if specifier.startswith("/") and not specifier.startswith("//"):
            # A root-absolute address: from the folder of the page upwards.
            folder = posixpath.dirname(importer)
            while True:
                candidate = posixpath.join(folder, specifier.lstrip("/"))
                if any(name in self.files for name in self._candidates(candidate)):
                    return candidate
                if not folder:
                    return posixpath.join(posixpath.dirname(importer), specifier.lstrip("/"))
                folder = posixpath.dirname(folder)
        return None

    def resolve(self, importer: str, specifier: str) -> str | None | bool:
        """The tracked file an import names; False for a package; None for a local file that
        is not tracked."""
        base = self._base(importer, specifier)
        if base is None:
            if self._local(specifier):
                return None
            # A package the repository's `package.json` files do not list may be an alias of a
            # bundler's or `tsconfig.json`'s (`@app/x`): not followed, it keeps the closure open.
            listed = self.packages()
            name = "/".join(specifier.split("/")[:2 if specifier.startswith("@") else 1])
            if listed and name not in listed and not specifier.startswith("node:") and name not in _NODE:
                return None
            return False
        for candidate in self._candidates(base):
            if candidate in self.files:
                return candidate
        return None

    def packages(self) -> frozenset[str]:
        """The packages the tracked `package.json` files list, theirs and their own names."""
        if self._packages is None:
            found = set()
            for path in sorted(self.files):
                if PurePosixPath(path).name != "package.json" or "node_modules" in PurePosixPath(path).parts:
                    continue
                try:
                    data = json.loads(self.read(path) or "{}")
                except (ValueError, RecursionError):
                    continue
                if not isinstance(data, dict):
                    continue
                if isinstance(data.get("name"), str):
                    found.add(data["name"])
                for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                    if isinstance(data.get(key), dict):
                        found |= {name for name in data[key] if isinstance(name, str)}
            self._packages = frozenset(found)
        return self._packages

    def workspaces(self) -> list[tuple[str, str]]:
        """The repository's own packages under the sources and the specs, by the name their
        `package.json` gives, longest first: `@example/ui` for `web/src/ui`."""
        if self._workspaces is None:
            found = {}
            for path in sorted(self.files):
                if PurePosixPath(path).name != "package.json" or "node_modules" in PurePosixPath(path).parts or \
                        not (self.app(path) or self.spec_side(path)):
                    continue
                try:
                    name = json.loads(self.read(path) or "{}").get("name")
                except (ValueError, AttributeError, RecursionError):
                    continue
                if isinstance(name, str) and re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+", name):
                    found[name] = posixpath.dirname(path) or "."
            self._workspaces = sorted(found.items(), key=lambda item: -len(item[0]))
        return self._workspaces

    def importers(self, path: str) -> set[str]:
        """The application's and the specs' files that load `path`, by an import or a pattern."""
        return {importer for importer in sorted(self.files)
                if (self.app(importer) or self.spec_side(importer)) and path in self.dependencies(importer)[0]}

    def pattern_importers(self, path: str) -> set[str]:
        """The modules whose pattern imports (`import.meta.glob`, a template `import()`) name `path`,
        whether or not it is tracked."""
        found = set()
        for importer in sorted(self.files):
            if not importer.endswith(CODE) or not (self.app(importer) or self.spec_side(importer)):
                continue
            module = self.module(importer)
            if not isinstance(module, Module):
                continue
            for item in module.imports:
                if item.pattern:
                    expressions = self._patterns(importer, item.specifier) or []
                    if any(expression.fullmatch(path) for expression in expressions):
                        found.add(importer)
        return found

    def _local(self, specifier: str) -> bool:
        """Whether a bare import is the repository's own, through an alias no setting names:
        `@/x`, `~/x`, `#x`, or `components/x` where the checkout has a `components` folder."""
        if specifier.startswith("node:") or re.match(r"@[a-z0-9][\w.-]*/[\w.-]", specifier, re.IGNORECASE):
            return False
        if not re.match(r"[a-z0-9][\w.-]*(?:/|$)", specifier, re.IGNORECASE):
            return True
        if self._folders is None:
            self._folders = {part for path in self.files for part in PurePosixPath(path).parts[:-1]} - {"node_modules"}
        return "/" in specifier and specifier.split("/", 1)[0] in self._folders

    def _patterns(self, importer: str, specifier: str) -> list[re.Pattern[str]] | None:
        """The path patterns an import pattern may stand for: one, or for a root-absolute one
        (`/src/widgets/*.tsx`, from a bundler's root) one under each folder above the importer."""
        if specifier.startswith("/") and not specifier.startswith("//"):
            bases = []
            folder = posixpath.dirname(importer)
            while True:
                bases.append(posixpath.join(folder, specifier.lstrip("/")))
                if not folder:
                    break
                folder = posixpath.dirname(folder)
        else:
            base = self._base(importer, specifier)
            if base is None:
                return None
            bases = [base]
        found = []
        for base in bases:
            base = posixpath.normpath(base)
            # Each `*`, `**` or `+` repeats: a path that fails takes time that grows with
            # their power.
            if base.startswith("..") or "{" in base or len(re.findall(r"\*\*?|\+", base)) > MOST_STARS:
                return None
            found.append(_glob(base))
        return found

    def pattern_loads(self, path: str) -> set[str]:
        """The files `path`'s pattern imports name."""
        module = self.module(path) if path.endswith(CODE) else None
        found: set[str] = set()
        if isinstance(module, Module):
            for item in module.imports:
                if item.pattern:
                    found |= self._pattern_files(path, item.specifier) or set()
        return found

    def _pattern_files(self, importer: str, specifier: str) -> set[str] | None:
        if not specifier.startswith("/") and self._base(importer, specifier) is None:
            return set()
        expressions = self._patterns(importer, specifier)
        if expressions is None:
            return None
        for expression in expressions:
            # The nearest folder whose files the pattern names is the root it is written from.
            matched = {path for path in self.files if expression.fullmatch(path)}
            if matched:
                return matched
        return set() if len(expressions) == 1 else None

    def dependencies(self, path: str) -> tuple[frozenset[str], tuple[str, ...]]:
        """The tracked files `path` loads, and why its closure may hold more."""
        if path in self.depends:
            return self.depends[path]
        found: set[str] = set()
        unknown: list[str] = []
        if path.endswith(_PAGES):
            text = self.read(path)
            if text is None:
                unknown.append(f"{path}: the page cannot be read")
            else:
                page = _Page()
                try:
                    page.feed(text)
                    page.close()
                except (AssertionError, ValueError):
                    unknown.append(f"{path}: the page cannot be read")
                for source, line in page.sources:
                    if re.match(r"[a-z][a-z0-9+.-]*:|//", source, re.IGNORECASE):
                        continue
                    target = self.resolve(path, source if source.startswith(("/", ".")) else "./" + source)
                    if target:
                        found.add(target)
                    elif source.split("?")[0].endswith(CODE + _OPAQUE):
                        unknown.append(f"{path}:{line}: a script names no tracked file")
                for line, script in page.scripts:
                    try:
                        inline = Module(path, tokenize(script, jsx=False))
                    except (Unreadable, IndexError, KeyError, RecursionError):
                        unknown.append(f"{path}:{line}: an inline script cannot be read")
                        continue
                    self._imports_of(path, inline, found, unknown, line - 1)
        elif path.endswith(CODE):
            module = self.module(path)
            if isinstance(module, Broken):
                unknown.append(f"{path}:{module.broken[0]}: {module.broken[1]}")
            elif module is not None:
                self._imports_of(path, module, found, unknown)
        elif path.endswith(_STYLES):
            text = self.read(path)
            if text is None:
                unknown.append(f"{path}: the stylesheet cannot be read")
            else:
                text = _uncommented(text)
                links: list[tuple[bool, str]] = []
                for rule in _STYLE_RULES.finditer(text):
                    body = rule.group(1)
                    if body is None:
                        # `composes: a b from "x.css"`; without `from`, the classes are its own.
                        body = re.sub(r"\s", " ", rule.group(2)).partition(" from ")[2]
                    for parts in _STYLE_ADDRESSES.findall(body):
                        links.append((True, next(part for part in parts if part)))
                # `url()` outside a rule: an asset.
                outside = _STYLE_RULES.sub(" ", text)
                for parts in _STYLE_ADDRESSES.findall(outside):
                    if any(parts[:3]):
                        links.append((False, next(part for part in parts[:3] if part)))
                for rule, source in links:
                    source = source.strip()
                    if re.match(r"[a-z][a-z0-9+.-]*:|//|#|~", source, re.IGNORECASE):
                        continue
                    target = self._style_target(path, source)
                    if target:
                        found.add(target)
                    elif rule and source.startswith("."):
                        # A rule's relative link that names no tracked file. A bare one may name a
                        # package or a load path; a root-absolute one is served from elsewhere, and an
                        # asset's change places itself.
                        unknown.append(f"{path}: a stylesheet link names no tracked file ({source})")
        elif path.endswith(_OPAQUE):
            unknown.append(f"{path}: the selector does not read {PurePosixPath(path).suffix} components")
        answer = (frozenset(found - {path}), tuple(unknown))
        self.depends[path] = answer
        return answer

    def _style_target(self, path: str, source: str) -> str | None:
        """The tracked file a stylesheet's link names: relative to it, with or without its
        extension, or a Sass partial (`_name`) or a folder's `index` or `_index`."""
        base = self._base(path, source if source.startswith(("/", ".")) else "./" + source)
        if base is None:
            return None
        base = posixpath.normpath(base)
        if base.startswith("../") or base == ".." or base.startswith("/"):
            return None
        folder, name = posixpath.split(base)
        stems = [base, posixpath.join(folder, "_" + name), base + "/index", base + "/_index"]
        for candidate in [base] + [stem + extension for stem in stems for extension in _STYLES]:
            if candidate in self.files:
                return candidate
        return None

    def _imports_of(self, path: str, module: Module, found: set[str], unknown: list[str], offset: int = 0) -> None:
        for item in module.imports:
            if item.pattern:
                matched = self._pattern_files(path, item.specifier)
                if matched is None:
                    self.computed = True
                    unknown.append(f"{path}:{item.line + offset}: an import pattern cannot be read")
                else:
                    found |= matched
                continue
            target = self.resolve(path, item.specifier)
            if target:
                found.add(target)
            elif target is None:
                self.unnamed.add(item.specifier)
                unknown.append(f"{path}:{item.line + offset}: an import names no tracked file")
        for line, what in module.unknown:
            self.computed = True
            unknown.append(f"{path}:{line + offset}: {what}")

    def may_name(self, path: str) -> bool:
        """Whether an import the selector could not place may load `path`: a computed one, or
        one whose last part is the module's name (`@/widgets/Widget`), or its folder's for an
        `index` module."""
        stem = PurePosixPath(path).stem.split(".")[0]
        if stem == "index":
            stem = PurePosixPath(path).parent.name
        return self.computed or any(
            specifier.rstrip("/").rsplit("/", 1)[-1].split(".")[0] == stem for specifier in self.unnamed)

    def closure(self, starts: set[str] | frozenset[str], stop: frozenset[str] = frozenset(),
                router: str | None = None) -> Closure:
        """The files `starts` load. An import into `stop` is not followed from the router, nor from
        a module the router loads without passing one (one that gathers routes); any other
        module that imports one renders it, as the shell's bar may render part of a screen.
        Without a router, only a pattern import into `stop` (`import.meta.glob`) gathers."""
        held: set[str] = set()
        unknown: list[str] = []
        routing: set[str] = set()
        if router is not None:
            waiting = deque([router])
            while waiting:
                path = waiting.popleft()
                if path not in routing and path not in stop:
                    routing.add(path)
                    waiting.extend(sorted(self.dependencies(path)[0] - routing))
        pending = deque(sorted(starts))
        while pending:
            path = pending.popleft()
            if path in held:
                continue
            held.add(path)
            found, reasons = self.dependencies(path)
            unknown.extend(reasons)
            if path in routing:
                found = found - stop
            elif router is None and found & stop:
                found = found - (self.pattern_loads(path) & stop)
            pending.extend(sorted(item for item in found if item not in held))
        return Closure(frozenset(held), tuple(dict.fromkeys(unknown)))

    # -- names -----------------------------------------------------------------------------

    def root_scope(self, module: Module) -> Scope:
        return Scope(module, None, {}, None)

    def scope_at(self, module: Module, index: int, scope: Scope | None) -> Scope:
        """The scope of the token at `index` while `scope` runs: functions between them are
        callbacks whose callers are not known."""
        base = scope if scope is not None and scope.module is module else self.root_scope(module)
        chain = []
        function = module.owner[index] if index < len(module.owner) else None
        while function is not None and function != base.function:
            chain.append(function)
            function = module.functions[function].parent
        if function != base.function:
            base = self.root_scope(module)
        for function in reversed(chain):
            base = Scope(module, function, None, base)
        return base

    def lexical(self, module: Module, function: Function, near: Scope | None) -> Scope:
        """The scope a function defined in `module` closes over, the running one if it is there."""
        parent = function.parent
        scope = near
        while scope is not None:
            if scope.module is module and scope.function == parent:
                return scope
            scope = scope.parent
        if parent is None:
            return self.root_scope(module)
        return self.scope_at(module, module.functions[parent].body[0], None)

    def export(self, path: str, name: str, depth: int = 0) -> tuple | None:
        module = self.module(path)
        if not isinstance(module, Module) or depth > 12:
            return None
        if name == "*":
            return ("namespace", module)
        target = module.exports.get(name)
        if target:
            if target[0] == "local":
                return self.find(module, target[1], self.root_scope(module), depth + 1)
            resolved = self.resolve(path, target[1])
            return self.export(resolved, target[2], depth + 1) if resolved else None
        for source in module.star_exports:
            resolved = self.resolve(path, source)
            if resolved and name != "default":
                found = self.export(resolved, name, depth + 1)
                if found:
                    return found
        return None

    def find(self, module: Module, name: str, scope: Scope, depth: int = 0) -> tuple | None:
        current: Scope | None = scope
        while current is not None and current.function is not None:
            function = module.functions[current.function]
            for param in function.params:
                if param.name == name:
                    if current.arguments is None or param.position is None or param.rest:
                        return ("unknown",)
                    argument = current.arguments.get(param.position)
                    if argument is None:
                        if param.default:
                            return ("expr", module, param.default, current)
                        return ("unknown",)
                    return ("expr", *argument)
            declaration = module.declarations.get((current.function, name))
            if declaration:
                return ("decl", module, declaration, current)
            current = current.parent
        declaration = module.declarations.get((None, name))
        if declaration:
            return ("decl", module, declaration, self.root_scope(module))
        if name in module.bindings:
            source, imported = module.bindings[name]
            resolved = self.resolve(module.path, source)
            if resolved and depth <= 12:
                return self.export(resolved, imported, depth + 1)
        return None

    def thing(self, module: Module, name: str, scope: Scope, depth: int) -> tuple | None:
        found = self.find(module, name, scope)
        if found is None:
            return ("builtin", name) if name in _PASSING else None
        if found[0] == "expr":
            return self.normal(found[1], found[2][0], found[2][1], found[3], depth + 1)
        if found[0] == "decl":
            return self.declared(found[1], found[2], found[3], depth + 1)
        if found[0] == "namespace":
            return found
        return None

    def declared(self, module: Module, declaration: Declaration, scope: Scope, depth: int) -> tuple | None:
        if declaration.kind == "value" and declaration.name in _written(module):
            # Written after its declaration: its value is not known here.
            return None
        if declaration.kind == "value" and declaration.span:
            return self.normal(module, *declaration.span, scope, depth + 1)
        if declaration.kind == "function" and declaration.function is not None:
            return ("function", module, module.functions[declaration.function], scope)
        if declaration.kind == "enum" and declaration.span:
            return ("enum", module, declaration.span, scope)
        if declaration.kind == "each" and declaration.span:
            return ("each", module, declaration.span, scope)
        if declaration.kind == "class" and declaration.span:
            return ("class", module, declaration.span, scope)
        return None

    def _strip(self, module: Module, start: int, end: int) -> tuple[int, int]:
        tokens = module.tokens
        while start < end:
            if _named(tokens[start], "await", "void", "typeof") and end - start > 1:
                start += 1
            elif _is(tokens[start], "(") and module.pair.get(start) == end - 1:
                start, end = start + 1, end - 1
            elif _is(tokens[end - 1], "!"):
                end -= 1
            else:
                cut = self._top(module, start, end, lambda token: _named(token, "as", "satisfies"))
                if not cut:
                    break
                end = cut[0]
        return start, end

    def _top(self, module: Module, start: int, end: int, wanted) -> list[int]:
        found = []
        index = start
        while index < end:
            token = module.tokens[index]
            if wanted(token):
                found.append(index)
            if _opens(token):
                index = module.pair[index] + 1
                continue
            index += 1
        return found

    def normal(self, module: Module, start: int, end: int, scope: Scope, depth: int) -> tuple | None:
        if depth > DEEPEST:
            return None
        start, end = self._strip(module, start, end)
        if start >= end:
            return None
        tokens = module.tokens
        if _is(tokens[start], "{") and module.pair[start] == end - 1:
            return ("object", module, (start, end), scope)
        if _is(tokens[start], "[") and module.pair[start] == end - 1:
            return ("array", module, (start, end), scope)
        function = module.function_at(start)
        if function and function.end == end:
            return ("function", module, function, scope)
        if tokens[start].kind == "name":
            found = self.chain(module, start, end, scope, depth + 1)
            if found is not None:
                return found
        return ("expr", module, (start, end), scope)

    def chain(self, module: Module, start: int, end: int, scope: Scope, depth: int) -> tuple | None:
        """What a name, its members and calls stand for; None when the span is not such a chain."""
        tokens = module.tokens
        if tokens[start].kind != "name" or depth > DEEPEST:
            return None
        steps: list[tuple[str, Any]] = []
        index = start + 1
        while index < end:
            token = tokens[index]
            if _is(token, ".", "?.") and index + 1 < end and tokens[index + 1].kind == "name":
                steps.append(("member", tokens[index + 1].value))
                index += 2
            elif _is(token, "[") and module.pair[index] == index + 2 and tokens[index + 1].kind in ("string", "number"):
                steps.append(("member", tokens[index + 1].value))
                index += 3
            elif _is(token, "(") and module.pair[index] < end:
                steps.append(("call", index))
                index = module.pair[index] + 1
            elif _is(token, "!"):
                index += 1
            else:
                return None
        found = self.thing(module, tokens[start].value, scope, depth + 1)
        for kind, step in steps:
            if found is None:
                break
            if kind == "member":
                found = self.member(found, step, depth + 1)
            else:
                found = self.call(found, module, step, scope, depth + 1)
        return ("none",) if found is None and steps else found

    def _entries(self, module: Module, span: tuple[int, int]) -> list[tuple[str, str, int, int]]:
        """The members of an object literal or enum: (kind, name, start, end) of each, the kind
        being value, method, short (`{name}`), bare (an enum member without a value) or spread."""
        known = self.entries.get((id(module), span))
        if known is not None and known[0] is module:
            return known[1]
        entries = []
        tokens = module.tokens
        for start, end in module.arguments(span[0]):
            index = start
            while index + 1 < end and _named(tokens[index], "async", "get", "set", "static") and \
                    tokens[index + 1].kind == "name":
                index += 1
            token = tokens[index]
            if _is(token, "..."):
                entries.append(("spread", "", index + 1, end))
            elif token.kind in ("name", "string", "number"):
                following = tokens[index + 1] if index + 1 < end else None
                if following is not None and _is(following, ":", "="):
                    entries.append(("value", token.value, index + 2, end))
                elif following is not None and _is(following, "("):
                    entries.append(("method", token.value, index, end))
                elif following is None and token.kind == "name":
                    entries.append(("short", token.value, index, end))
                else:
                    entries.append(("bare", token.value, index, end))
        self.entries[(id(module), span)] = (module, entries)
        return entries

    def member(self, found: tuple | None, name: str, depth: int) -> tuple | None:
        if found is None or depth > DEEPEST:
            return None
        kind = found[0]
        if kind in ("object", "enum"):
            module, span, scope = found[1], found[2], found[3]
            # The last member of a name wins, as it does in an object literal.
            for entry, key, start, end in reversed(self._entries(module, span)):
                if entry == "spread":
                    # `{...base, home}`: the member is the spread's when it holds one, else an
                    # earlier entry's; a spread that cannot be read leaves the member unknown.
                    source = self.normal(module, start, end, scope, depth + 1)
                    if source is None or source[0] not in ("object", "enum"):
                        return None
                    keys = {item[1] for item in self._entries(source[1], source[2])}
                    if name in keys or any(item[0] == "spread" for item in self._entries(source[1], source[2])):
                        return self.member(source, name, depth + 1)
                    continue
                if key != name:
                    continue
                if entry == "value":
                    return self.normal(module, start, end, scope, depth + 1)
                if entry == "method":
                    function = module.function_at(start)
                    return ("function", module, function, scope) if function else None
                if entry == "short":
                    return self.thing(module, key, scope, depth + 1)
                return None
            return None
        if kind == "namespace":
            found = self.export(found[1].path, name)
            if found and found[0] == "decl":
                return self.declared(found[1], found[2], found[3], depth + 1)
            return found if found and found[0] == "namespace" else None
        return None

    def call(self, found: tuple | None, module: Module, opened: int, scope: Scope, depth: int) -> tuple | None:
        if found is None:
            return None
        spans = module.arguments(opened)
        if found[0] == "builtin":
            if not spans:
                return None
            value = self.value(module, *spans[0], scope, depth + 1)
            if value is None and found[1] != "generatePath":
                value = _ANY
            return ("values", value) if value is not None else None
        if found[0] != "function":
            return None
        arguments = None if any(_is(module.tokens[start], "...") for start, _ in spans) else {
            position: (module, span, scope) for position, span in enumerate(spans)}
        value = self.returns(found[1], found[2], arguments, found[3], depth + 1)
        return ("values", value) if value is not None else None

    def returns(self, module: Module, function: Function, arguments: dict | None, near: Scope | None,
                depth: int) -> Shapes | None:
        if depth > DEEPEST:
            return None
        scope = Scope(module, function.index, arguments, self.lexical(module, function, near))
        if not function.block:
            return self.value(module, *function.body, scope, depth + 1)
        if not function.returns:
            return None
        result: set[Shape] = set()
        for index in function.returns:
            value = self.value(module, index + 1, module.end_of(index + 1), scope, depth + 1)
            if value is None:
                return None
            result |= value
        return frozenset(result) if len(result) <= MOST_SHAPES else None

    def realize(self, found: tuple | None, depth: int) -> Shapes | None:
        if found is None or depth > DEEPEST:
            return None
        if found[0] == "values":
            return found[1]
        if found[0] == "expr":
            return self.value(found[1], *found[2], found[3], depth + 1)
        if found[0] == "each":
            items = self.normal(found[1], *found[2], found[3], depth + 1)
            if items and items[0] == "array":
                return self._union([self.value(items[1], start, end, items[3], depth + 1)
                                    for start, end in items[1].arguments(items[2][0])])
        return None

    def _union(self, values: list[Shapes | None]) -> Shapes | None:
        if not values or any(value is None for value in values):
            return None
        result = frozenset().union(*values)
        return result if len(result) <= MOST_SHAPES else None

    def value(self, module: Module, start: int, end: int, scope: Scope, depth: int = 0) -> Shapes | None:
        """The addresses an expression can hold, or None when it cannot be told."""
        if depth > DEEPEST:
            return None
        start, end = self._strip(module, start, end)
        if start >= end:
            return None
        tokens = module.tokens
        questions = self._top(module, start, end, lambda token: _is(token, "?"))
        if questions:
            colon = self._colon(module, questions[0] + 1, end)
            if colon is None:
                return None
            return self._union([self.value(module, questions[0] + 1, colon, scope, depth + 1),
                                self.value(module, colon + 1, end, scope, depth + 1)])
        for operators in (("||", "??"), ("&&",)):
            splits = self._top(module, start, end, lambda token, operators=operators: _is(token, *operators))
            if splits:
                bounds = [start, *splits, end]
                spans = [(bounds[at] + (at > 0), bounds[at + 1]) for at in range(len(bounds) - 1)]
                if operators == ("&&",):
                    return self.value(module, *spans[-1], scope, depth + 1)
                return self._union([self.value(module, a, b, scope, depth + 1) for a, b in spans])
        pluses = [index for index in self._top(module, start, end, lambda token: _is(token, "+"))
                  if index > start and not (tokens[index - 1].kind == "punct" and tokens[index - 1].value not in (")", "]", "}"))]
        if pluses:
            bounds = [start, *pluses, end]
            values = [self.value(module, bounds[at] + (at > 0), bounds[at + 1], scope, depth + 1)
                      for at in range(len(bounds) - 1)]
            if all(value is None for value in values):
                return None
            result: Shapes | None = frozenset({()})
            for value in values:
                result = _product(result, _ANY if value is None else value)
            return result
        token = tokens[start]
        if end - start == 1 and token.kind in ("string", "number"):
            return frozenset({(token.value,)})
        if token.kind == "tpl<" and module.pair[start] == end - 1:
            result = frozenset({()})
            index = start + 1
            while index < end - 1:
                part = tokens[index]
                if part.kind == "tpl-str":
                    result = _product(result, frozenset({(part.value,)}))
                    index += 1
                elif part.kind == "tpl{":
                    inner = self.value(module, index + 1, module.pair[index], scope, depth + 1)
                    result = _product(result, _ANY if inner is None else inner)
                    index = module.pair[index] + 1
                else:
                    index += 1
            return result
        if token.kind == "name":
            return self.realize(self.chain(module, start, end, scope, depth + 1), depth + 1)
        return None

    def _colon(self, module: Module, start: int, end: int) -> int | None:
        nested = 0
        for index in self._top(module, start, end, lambda token: _is(token, "?", ":")):
            if _is(module.tokens[index], "?"):
                nested += 1
            elif nested:
                nested -= 1
            else:
                return index
        return None

    # -- what modules reference ------------------------------------------------------------

    def addressed_by(self, found: tuple | None, depth: int = 0) -> frozenset:
        """The addresses a binding stands for: a value, a path builder's returns with unknown
        arguments, or every member of an object of them."""
        if found is None or depth > 6:
            return frozenset()
        kind = found[0]
        key = None
        if kind in ("function",):
            key = (kind, found[1].path, found[2].start)
        elif kind in ("object", "expr", "enum", "array"):
            key = (kind, found[1].path, found[2])
        if key is not None and key in self.addressed:
            return self.addressed[key]
        if key is not None:
            self.addressed[key] = frozenset()
        result: set[Shape] = set()
        if kind == "function":
            result |= self.returns(found[1], found[2], None, found[3], 0) or frozenset()
        elif kind in ("object", "enum"):
            for entry, name, start, end in self._entries(found[1], found[2]):
                if entry == "spread":
                    result |= self.addressed_by(self.normal(found[1], start, end, found[3], 0), depth + 1)
                else:
                    result |= self.addressed_by(self.member(found, name, 0), depth + 1)
        elif kind == "array":
            for start, end in found[1].arguments(found[2][0]):
                if start < end and _is(found[1].tokens[start], "..."):
                    start += 1  # `[...common, {to: "/about"}]`: the spread's members are the array's.
                result |= self.addressed_by(self.normal(found[1], start, end, found[3], 0), depth + 1)
        else:
            result |= self.realize(found, 0) or frozenset()
        answer = frozenset(shape for shape in result if address_like(shape))
        if key is not None:
            self.addressed[key] = answer
        return answer

    def commands(self) -> dict[str, tuple[Module, Function]]:
        """Cypress custom commands the spec side defines: `Cypress.Commands.add("name", fn)`."""
        if self._commands is None:
            found: dict[str, tuple[Module, Function]] = {}
            # The spec side, and the helper packages an alias names.
            folders = [target for _, target in self.aliases]
            for path in sorted(self.files):
                if not path.endswith(CODE) or not (self.spec_side(path) or (
                        any(_under(path, folder.rstrip("/")) for folder in folders) and not self.app(path))):
                    continue
                module = self.module(path)
                if not isinstance(module, Module):
                    continue
                tokens = module.tokens
                for at in range(len(tokens) - 8):
                    if [token.value for token in tokens[at:at + 6]] == ["Cypress", ".", "Commands", ".", "add", "("] \
                            and tokens[at + 6].kind == "string" and _is(tokens[at + 7], ","):
                        # The function is the last argument: `add("name", {prevSubject: true}, fn)`.
                        spans = module.arguments(at + 5)
                        function = module.function_at(spans[-1][0]) if len(spans) > 1 else None
                        if function is not None:
                            found[tokens[at + 6].value] = (module, function)
            self._commands = found
        return self._commands

    def builders(self, module: Module) -> list[tuple[int, int]]:
        """The spans of top-level path builders: their own text is not navigation, their callers'
        is. An exported address no module imports, such as a route's `handle`, is read by a
        framework instead, and counts as the module's own reference."""
        spans = []
        root = self.root_scope(module)
        exported = {target[1] for target in module.exports.values() if target[0] == "local"}
        imported = self.imported()
        for (scope, name), declaration in module.declarations.items():
            if scope is not None or not self.addressed_by(self.declared(module, declaration, root, 0)):
                continue
            if name in exported and module.path not in imported[1] and (module.path, name) not in imported[0]:
                continue
            spans.append(declaration.whole)
        return spans

    def imported(self) -> tuple[set[tuple[str, str]], set[str]]:
        """The declarations other modules import by name, and the modules imported whole (by a
        namespace or re-exported by `export *`)."""
        if self._imported is None:
            names: set[tuple[str, str]] = set()
            whole: set[str] = set()
            for path in sorted(self.files):
                if not (path.endswith(CODE) and (self.app(path) or self.spec_side(path))):
                    continue
                module = self.module(path)
                if not isinstance(module, Module):
                    continue
                pairs = list(module.bindings.values())
                pairs += [(target[1], target[2]) for target in module.exports.values() if target[0] == "from"]
                pairs += [(source, "*") for source in module.star_exports]
                for source, name in pairs:
                    resolved = self.resolve(path, source)
                    if not resolved:
                        continue
                    if name == "*":
                        whole.add(resolved)
                        continue
                    found = self.export(resolved, name)
                    if found is not None and found[0] == "decl":
                        names.add((found[1].path, found[2].name))
                    elif found is not None and found[0] == "namespace":
                        whole.add(found[1].path)
            self._imported = (names, whole)
        return self._imported

    def referenced(self, path: str) -> frozenset:
        """The addresses a module or page names outside its path builders' own definitions."""
        if path in self.references:
            return self.references[path]
        self.references[path] = frozenset()
        found: set[Shape] = set()
        if path.endswith(_PAGES):
            text = self.read(path)
            if text is not None:
                page = _Page()
                try:
                    page.feed(text)
                    page.close()
                except (AssertionError, ValueError):
                    pass
                found |= {(link,) for link in page.links}
        elif path.endswith(".json"):
            # A menu kept in data (`[{"to": "/settings"}]`) that a module imports and renders.
            found |= {(value,) for value in _json_strings(self.read(path))}
        else:
            module = self.module(path)
            if isinstance(module, Module):
                found |= self._referenced_in(module, 0, len(module.tokens), self.builders(module))
        answer = frozenset(shape for shape in found if address_like(shape) or shape[:1] == (RELATIVE,))
        self.references[path] = answer
        return answer

    def _referenced_in(self, module: Module, start: int, end: int, skip: list[tuple[int, int]],
                       ignored: set[int] = frozenset()) -> set[Shape]:
        found: set[Shape] = set()
        tokens = module.tokens
        # Where each skipped span starts, to its furthest end: one lookup a token.
        jumps: dict[int, int] = {}
        for a, b in skip:
            if b > a:
                jumps[a] = max(jumps.get(a, a), b)
        index = start
        for a, b in skip:
            if a <= index < b:
                index = max(index, b)
        while index < end:
            jump = jumps.get(index)
            if jump is not None:
                index = jump
                continue
            token = tokens[index]
            if index in ignored or module.in_statement(index):
                index += 1
                continue
            if token.kind in ("string", "name", "tpl<"):
                found |= self._composed(module, index)
            if token.kind == "string":
                found.add((token.value,))
                found |= _markup_links(token.value)
                if _relative_link(token.value) and (token.value.startswith(".") or _link_place(tokens, index, _navigators(module))):
                    found.add((RELATIVE, token.value))
            elif token.kind == "tpl<":
                shapes = self.value(module, index, module.pair[index] + 1,
                                    self.scope_at(module, index, None)) or frozenset()
                found |= shapes
                for shape in shapes:
                    # `` `profile/${id}` `` in a link's place, `` `./${id}` `` anywhere.
                    text = _text(shape)
                    if not address_like(shape) and _relative_link(text) and (
                            text.startswith(".") or _link_place(tokens, index, _navigators(module))):
                        found.add((RELATIVE, text))
                found |= _markup_links("".join(
                    item.value if item.kind == "tpl-str" else "\0" for item in tokens[index + 1:module.pair[index]]
                    if item.kind in ("tpl-str", "tpl{")))
                index = module.pair[index] + 1
                continue
            elif (token.kind == "name" and index not in module.declared
                  and not (index > 0 and _is(tokens[index - 1], ".", "?."))
                  and not (index + 1 < len(tokens) and _is(tokens[index + 1], ":")
                           and index > 0 and _is(tokens[index - 1], "{", ","))):
                scope = self.scope_at(module, index, None)
                thing = self.thing(module, token.value, scope, 0)
                if thing is not None and thing[0] in ("object", "enum", "namespace") and \
                        index + 2 < len(tokens) and _is(tokens[index + 1], ".", "?.") and tokens[index + 2].kind == "name":
                    # A member that cannot be read stands for every address its object holds.
                    thing = self.member(thing, tokens[index + 2].value, 0) or (
                        thing if thing[0] != "namespace" else None)
                found |= self.addressed_by(thing)
            index += 1
        return found

    def _composed(self, module: Module, start: int) -> set[Shape]:
        """The addresses `a + "/b"` stands for, when an operand starts at `start`."""
        tokens = module.tokens
        if start > 0 and _is(tokens[start - 1], "+", "."):
            return set()
        end = _operand_end(module, start)
        if end is None or end >= len(tokens) or not _is(tokens[end], "+"):
            return set()
        while end is not None and end < len(tokens) and _is(tokens[end], "+"):
            end = _operand_end(module, end + 1)
        if end is None:
            return set()
        shapes = self.value(module, start, end, self.scope_at(module, start, None)) or frozenset()
        found = {shape for shape in shapes if address_like(shape)}
        for shape in shapes:
            text = _text(shape)
            if not address_like(shape) and _relative_link(text.replace("\0", "x")) and (
                    text.startswith(".") or _link_place(tokens, start, _navigators(module))):
                found.add((RELATIVE, text))
        return found

    # -- texts -----------------------------------------------------------------------------

    def namespaces(self, path: str) -> set[str] | None:
        """The namespaces a module's text calls name; None for every namespace."""
        if path not in self._namespaces:
            found = self._read_namespaces(path)
            self._namespaces[path] = None if found is None else frozenset(found)
        found = self._namespaces[path]
        return None if found is None else set(found)

    def _read_namespaces(self, path: str) -> set[str] | None:
        texts = self.config.get("texts") or {}
        module = self.module(path)
        if not isinstance(module, Module):
            return None if isinstance(module, Broken) else set()
        found: set[str] = set()
        tokens = module.tokens

        # `import {t} from "i18next"`: a package's own `t`, on its default namespace.
        packaged = {local for local, (source, name) in module.bindings.items()
                    if name == "t" and self.resolve(path, source) is False}

        def keyed(at: int) -> bool:
            """Whether the value at `at` is a key that names its namespace (`"results:title"`)."""
            if at < len(tokens) and _is(tokens[at], "{") and at + 1 < len(tokens):
                at += 1
            return at < len(tokens) and tokens[at].kind == "string" and bool(
                re.match(r"([\w.-]+):(?!//)\S", tokens[at].value))

        for index, token in enumerate(tokens):
            following_token = tokens[index + 1] if index + 1 < len(tokens) else None
            if token.kind == "name" and following_token is not None and (
                (token.value == "i18nKey" and _is(following_token, "=", ":"))
                or (_is(following_token, "(") and (
                    (token.value == "t" and index > 0 and _is(tokens[index - 1], ".", "?."))
                    or (not (index > 0 and _is(tokens[index - 1], ".", "?.")) and token.value in packaged)))
            ):
                # `<Trans i18nKey="ok">` and `i18n.t("ok")`: the default namespace, unless the key
                # names its own; a `ns` beside it is counted where it stands.
                if not keyed(index + 2):
                    if "default" not in texts:
                        return None
                    found.add(texts["default"])
                continue
            if token.kind == "string" and (key := re.match(r"([\w.-]+):(?!//)\S", token.value)):
                # `t("results:title")`: a key that names its namespace.
                found.add(key.group(1))
            elif token.kind == "name" and token.value == "ns" and index + 1 < len(tokens) and \
                    _is(tokens[index + 1], "=", ":") and not (index > 0 and _is(tokens[index - 1], ".")):
                # `<Trans ns="results">` and `{ns: "results"}`; any other value may name any namespace.
                if _set_up_option(module, index):
                    # `i18n.init({ns: ["home", "results"]})` lists what is loaded, not what is used.
                    continue
                following = tokens[index + 2] if index + 2 < len(tokens) else None
                if following is not None and _is(following, "{") and index + 3 < len(tokens):
                    following = tokens[index + 3] if module.pair.get(index + 2) == index + 4 else None
                if following is None or following.kind != "string":
                    return None
                found.add(following.value)
                continue
            # A configured call, alone or on an object: `useTranslation("x")`, `i18n.getFixedT(null, "x")`.
            if not (token.kind == "name" and token.value in texts.get("calls", ()) and index + 1 < len(tokens)
                    and _is(tokens[index + 1], "(")):
                continue
            spans = module.arguments(index + 1)
            if not spans:
                if "default" not in texts:
                    return None
                found.add(texts["default"])
                continue
            start, end = spans[0]
            if len(spans) > 1 and (token.value == "getFixedT" or (
                    end - start == 1 and _named(tokens[start], "null", "undefined"))):
                # `i18n.getFixedT("en", "results")`: the language first, then the namespace.
                start, end = spans[1]
            if end - start == 1 and tokens[start].kind == "string":
                found.add(tokens[start].value)
            elif _is(tokens[start], "[") and module.pair[start] == end - 1 and all(
                b - a == 1 and tokens[a].kind == "string" for a, b in module.arguments(start)
            ):
                found |= {tokens[a].value for a, _ in module.arguments(start)}
            else:
                return None
        return found


class Selector:
    def __init__(self, root: Path, config: dict, files: set[str], base: str | None = None,
                 history: tuple[Path, str] | None = None, words: Callable[[str], list[str]] | None = None):
        self.project = Project(root, config, files)
        self.words = words or shlex.split
        self.config = config
        self.files = files
        self.base = base
        # The repository and the commit a deleted module is looked up at: the change base in the
        # checkout, or, for a tree replayed outside its repository, the two given.
        self.history = history or ((root, base) if base else None)
        tests = config.get("tests") or DEFAULT_TESTS
        self.specs = sorted(path for path in files if self.project.spec_side(path) and _globbed(path, tests))
        self._routes: list[Route] | None = None
        self._pages: dict[str, tuple[Pattern, frozenset[str]]] | None = None
        self._shell: Closure | None = None
        self._route_closures: dict[str, Closure] = {}
        self._route_links: dict[str, frozenset] = {}
        self._reach: dict[str, Reach] = {}
        self._page_closures: dict[str, Closure] = {}
        self._shell_links: frozenset | None = None
        self._basenames: list[str] | None = None
        self._matched: dict[Shape, list[Pattern]] = {}
        self._shell_targets: set[Pattern] | None = None
        self._route_targets: dict[str, set[Pattern]] = {}
        self._setup: tuple[set[Shape], list[str]] | None = None
        self._page_targets: dict[str, set[Pattern]] = {}
        self._anchored: frozenset[str] | None = None
        self._router_links: frozenset = frozenset()
        self._global: dict[str, str] | None = None
        self._nested: dict[str, set[str]] | None = None
        self._text_files: re.Pattern | None = None
        self._text_users: dict[tuple[frozenset[str], bool], frozenset[str]] = {}
        self._importers: dict[str, set[str]] | None = None
        self._app_code: list[str] | None = None
        self._deleted_loaders: dict[str, set[str]] | None = None
        self._fallback: tuple[set[str] | None] | tuple[()] = ()
        self._tooling: dict[str, str] | None = None
        self.loose: frozenset[str] = frozenset()
        self.setup_closure = Closure(frozenset(), ())
        self.changed: set[str] = set()

    # -- routes, pages, shell --------------------------------------------------------------

    @property
    def routes(self) -> list[Route]:
        if self._routes is None:
            # The router's routes, and the table's beside them.
            routes = {route.pattern.text: route for route in (
                self._router(self.config["router"]) if self.config.get("router") else [])}
            for address, entry in (self.config.get("routes") or {}).items():
                if entry not in self.files:
                    raise Unavailable(f"the route table names a missing entry for {address}")
                known = routes.get(address)
                routes[address] = Route(pattern(address), frozenset({entry}) | (known.entries if known else set()),
                                        known.references if known else frozenset())
            self._routes = list(routes.values())
        return self._routes

    def _router(self, path: str) -> list[Route]:
        project = self.project
        module = project.module(path)
        if isinstance(module, Broken):
            raise Unavailable(f"{path}:{module.broken[0]}: the router cannot be read: {module.broken[1]}")
        if module is None:
            raise Unavailable(f"{path}: the router is not a tracked source")
        tokens = module.tokens
        root = project.root_scope(module)
        # Each route node: its bracket span and where its path's value is.
        nodes: dict[int, dict[str, Any]] = {}
        for index, token in enumerate(tokens):
            if (token.kind == "name" and token.value in _ROUTE_KEYS and index + 1 < len(tokens)
                    and _is(tokens[index + 1], ":") and _is(tokens[index - 1], "{", ",")
                    and module.enclosing[index] >= 0 and _is(tokens[module.enclosing[index]], "{")):
                opened = module.enclosing[index]
                node = nodes.setdefault(opened, {"span": (opened, module.pair[opened] + 1), "path": None,
                                                 "index": False, "line": tokens[opened].line})
                if token.value == "path":
                    node["path"] = (index + 2, module.end_of(index + 2))
                elif token.value == "index":
                    node["index"] = True
            elif token.kind == "jsx<" and token.value.split(".")[-1].endswith("Route"):
                node = nodes.setdefault(index, {"span": (index, module.pair[index] + 1), "path": None,
                                                "index": False, "line": token.line})
                for at in range(index + 1, module.pair[index]):
                    if module.enclosing[at] != index:
                        continue
                    if _named(tokens[at], "path") and _is(tokens[at + 1], "="):
                        value = at + 2
                        if _is(tokens[value], "{"):
                            node["path"] = (value + 1, module.pair[value])
                        else:
                            node["path"] = (value, value + 1)
                    elif _named(tokens[at], "index"):
                        node["index"] = True
        if not nodes:
            raise Unavailable(f"{path}: no routes found in the router")
        ordered = sorted(nodes.values(), key=lambda node: node["span"][0])
        stack: list[dict[str, Any]] = []
        routes: dict[str, Route] = {}
        for node in ordered:
            while stack and not (stack[-1]["span"][0] <= node["span"][0] < stack[-1]["span"][1]):
                stack.pop()
            parent = stack[-1] if stack else None
            node["parent"] = parent
            inherited = parent["address"] if parent else "/"
            if node["path"]:
                value = project.value(module, *node["path"], root)
                if not value or len(value) != 1 or any(part is HOLE for part in next(iter(value))):
                    raise Unavailable(f"{path}:{tokens[node['path'][0]].line}: a route path cannot be read")
                own = _text(next(iter(value)))
                node["address"] = own if own.startswith("/") else inherited.rstrip("/") + "/" + own
            else:
                node["address"] = inherited
            stack.append(node)
        for node in ordered:
            children = [other["span"] for other in ordered if other.get("parent") is node]
            skip = children + ([node["path"]] if node["path"] else [])
            node["entries"] = self._route_entries(module, node["span"], skip)
            found = project._referenced_in(module, *node["span"], skip)
            # A loader or guard the router declares itself (`loader: guard`), and its redirects.
            for at in range(*node["span"]):
                token = tokens[at]
                if token.kind != "name" or any(a <= at < b for a, b in children) or \
                        (at > 0 and _is(tokens[at - 1], ".", "?.")):
                    continue
                declaration = module.declarations.get((None, token.value))
                if declaration is not None and declaration.kind in ("function", "value") and declaration.span \
                        and not declaration.span[0] <= at < declaration.span[1] \
                        and not node["span"][0] <= declaration.span[0] < node["span"][1]:
                    found |= project._referenced_in(module, *declaration.span, [])
            node["links"] = frozenset(shape for shape in found if address_like(shape) or shape[:1] == (RELATIVE,))
        for node in ordered:
            if not (node["path"] or node["index"]):
                continue
            entries: set[str] = set()
            links: set = set()
            current = node
            while current is not None:
                entries |= current["entries"]
                current = current["parent"]
            address = node["address"]
            for shape in node["links"]:
                links |= resolve_relative(shape[1], pattern(address)) if shape[:1] == (RELATIVE,) else {shape}
            if address in routes:
                existing = routes[address]
                routes[address] = Route(existing.pattern, existing.entries | entries, existing.references | links)
            else:
                routes[address] = Route(pattern(address), frozenset(entries), frozenset(links))
        if not routes:
            raise Unavailable(f"{path}: no routes found in the router")
        # What the router file links to outside its routes, such as a bar or a layout it declares
        # itself, its screens show: the shell's links.
        rest = project._referenced_in(module, 0, len(tokens), project.builders(module) +
                                      [node["span"] for node in ordered])
        self._router_links = frozenset(shape for shape in rest if address_like(shape) or shape[:1] == (RELATIVE,))
        return list(routes.values())

    def _route_entries(self, module: Module, span: tuple[int, int], skip: list[tuple[int, int]]) -> set[str]:
        project = self.project
        tokens = module.tokens
        entries: set[str] = set()
        index = span[0]
        while index < span[1]:
            jump = next((b for a, b in skip if a <= index < b), None)
            if jump is not None:
                index = jump
                continue
            token = tokens[index]
            name = None
            if token.kind == "jsx<":
                name = token.value.split(".")[0]
            elif token.kind == "name" and not (index > 0 and _is(tokens[index - 1], ".", "?.")):
                name = token.value
                if name == "import" and index + 2 < len(tokens) and _is(tokens[index + 1], "(") and \
                        tokens[index + 2].kind == "string":
                    target = project.resolve(module.path, tokens[index + 2].value)
                    if target:
                        entries.add(target)
                    index += 1
                    continue
            if name:
                entries |= self._named_entries(module, name)
            index += 1
        return entries

    def _named_entries(self, module: Module, name: str, seen: set[str] | None = None) -> set[str]:
        """The modules a name in the router stands for: an import, or a local value (such as
        `lazy(() => import("./x"))`, or a component rendering others) that imports them."""
        project = self.project
        if name in module.bindings:
            target = project.resolve(module.path, module.bindings[name][0])
            return {target} if target else set()
        seen = set() if seen is None else seen
        declaration = module.declarations.get((None, name))
        if name in seen or declaration is None or declaration.span is None or \
                declaration.kind not in ("value", "function"):
            return set()
        seen.add(name)
        start, end = declaration.span
        found: set[str] = set()
        for index in range(start, end):
            token = module.tokens[index]
            if token.kind == "name" and token.value == "import" and index + 2 < end and \
                    _is(module.tokens[index + 1], "(") and module.tokens[index + 2].kind == "string":
                target = project.resolve(module.path, module.tokens[index + 2].value)
                if target:
                    found.add(target)
            elif token.kind in ("name", "jsx<") and token.value.split(".")[0] in module.bindings:
                target = project.resolve(module.path, module.bindings[token.value.split(".")[0]][0])
                if target:
                    found.add(target)
            elif token.kind in ("name", "jsx<") and token.value.split(".")[0] != name:
                # Another local value or component of the router: what it stands for, in turn.
                found |= self._named_entries(module, token.value.split(".")[0], seen)
        return found

    @property
    def pages(self) -> dict[str, tuple[Pattern, frozenset[str]]]:
        if self._pages is None:
            pages = {}
            for address, entry in (self.config.get("pages") or {}).items():
                if "*" in entry:
                    before, after = entry.split("*", 1)
                    expression = re.compile(re.escape(before) + "([^/]+)" + re.escape(after))
                    for path in sorted(self.files):
                        if match := expression.fullmatch(path):
                            concrete = address.replace("*", match.group(1), 1)
                            pages[concrete] = (pattern(concrete), frozenset({path}))
                elif entry in self.files:
                    pages[address] = (pattern(address), frozenset({entry}))
                else:
                    raise Unavailable(f"the standalone page {address} names a missing entry")
            self._pages = pages
        return self._pages

    @property
    def shell(self) -> Closure:
        if self._shell is None:
            shell = self.config.get("shell")
            if shell and shell not in self.files:
                raise Unavailable("the application shell is not a tracked file")
            stop = frozenset().union(*(route.entries for route in self.routes)) if self.routes else frozenset()
            self._shell = self.project.closure({shell} if shell else set(), stop, self.config.get("router"))
        return self._shell

    def page_closure(self, address: str) -> Closure:
        if address not in self._page_closures:
            self._page_closures[address] = self.project.closure(self.pages[address][1])
        return self._page_closures[address]

    @property
    def shell_links(self) -> frozenset:
        if self._shell_links is None:
            self._shell_links = self._links(self.shell, pattern("/"))
        return self._shell_links

    def route_closure(self, route: Route) -> Closure:
        if route.pattern.text not in self._route_closures:
            self._route_closures[route.pattern.text] = self.project.closure(route.entries)
        return self._route_closures[route.pattern.text]

    @property
    def basenames(self) -> list[str]:
        """The address prefixes a router is mounted under (`basename`), from the router and the shell."""
        if self._basenames is None:
            found = set()
            places = set(self.shell.files)
            if self.config.get("router"):
                places.add(self.config["router"])
            for path in sorted(places):
                module = self.project.module(path) if path.endswith(CODE) else None
                if not isinstance(module, Module):
                    continue
                tokens = module.tokens
                for index, token in enumerate(tokens[:-2]):
                    if token.kind == "name" and token.value == "basename" and _is(tokens[index + 1], ":", "=") \
                            and tokens[index + 2].kind == "string" and tokens[index + 2].value.strip("/"):
                        found.add("/" + tokens[index + 2].value.strip("/"))
            self._basenames = sorted(found)
        return self._basenames

    def based(self, shape: Shape) -> list[Shape]:
        """An address as it is, and without a router's base."""
        variants = [shape]
        text = _text(shape)
        origin = re.match(r"(?:https?:)?//[^/]*", text)
        path = text[origin.end():] if origin else text
        for base in self.basenames:
            if path == base or path.startswith((base + "/", base + "?", base + "#")):
                rest = path[len(base):] or "/"
                variants.append(tuple(HOLE if part == "\0" else part for part in re.split("(\0)", "/" + rest.lstrip("/")) if part))
        return variants

    def _links(self, closure: Closure, base: Pattern) -> frozenset:
        router = self.config.get("router")
        found: set = set()
        for path in sorted(closure.files):
            if path != router:
                found |= self.project.referenced(path)
            else:
                self.routes  # Reads the router: `_router_links`.
                found |= self._router_links
        relative = {shape for shape in found if shape[:1] == (RELATIVE,)}
        for shape in relative:
            found |= resolve_relative(shape[1], base)
        return frozenset(found - relative)

    def matched(self, shape: Shape) -> list[Pattern]:
        if shape not in self._matched:
            # A plain link (`<a href="/app/settings">`) carries the router's base; a router link
            # does not: either stands.
            patterns = [route.pattern for route in self.routes]
            found = list(dict.fromkeys(item for variant in self.based(shape) for item in matching(variant, patterns)))
            self._matched[shape] = [item for item in found if not item.catch_all] or found
        return self._matched[shape]

    @property
    def shell_targets(self) -> set[Pattern]:
        """The routes the shell links to."""
        if self._shell_targets is None:
            self._shell_targets = {item for shape in self.shell_links for item in self.matched(shape)}
        return self._shell_targets

    def page_targets(self, address: str) -> set[Pattern]:
        """The application's routes a standalone page links to; not its catch-all, which other
        standalone pages' addresses match too."""
        if address not in self._page_targets:
            links = self._links(self.page_closure(address), pattern(address))
            self._page_targets[address] = {item for shape in links for item in self.matched(shape)
                                           if not item.catch_all}
        return self._page_targets[address]

    def route_targets(self, route: Route) -> set[Pattern]:
        """The routes a route links to."""
        if route.pattern.text not in self._route_targets:
            self._route_targets[route.pattern.text] = {
                item for shape in self.route_links(route) for item in self.matched(shape)}
        return self._route_targets[route.pattern.text]

    def route_links(self, route: Route) -> frozenset:
        if route.pattern.text not in self._route_links:
            self._route_links[route.pattern.text] = self._links(self.route_closure(route), route.pattern) | \
                route.references
        return self._route_links[route.pattern.text]

    # -- specs ------------------------------------------------------------------------------

    @property
    def setup(self) -> tuple[set[Shape], list[str]]:
        """Where the spec side's code that no spec imports navigates. A runner loads such a file
        by its configuration (a Cypress support file, a Playwright set-up project), around or
        before every spec, so its starts are every spec's."""
        if self._setup is None:
            imported: set[str] = set()
            for spec in self.specs:
                imported |= self.project.closure({spec}).files
            loose = {path for path in self.files if path.endswith(CODE) and self.project.spec_side(path)
                     and path not in imported}
            self.loose = frozenset(loose)
            self.setup_closure = self.project.closure(loose)
            self._setup = self.destinations("", self.setup_closure) if loose else (set(), [])
            for path in sorted(self.files):
                module = self.project.module(path) if path.endswith(CODE) and self.project.spec_side(path) else None
                if not isinstance(module, Module):
                    continue
                tokens = module.tokens
                for index in range(len(tokens) - 4):
                    # `Cypress.Commands.overwrite("visit", ...)`: where a visit goes is the new
                    # command's to say.
                    if _named(tokens[index], "Commands") and _is(tokens[index + 1], ".") and \
                            _named(tokens[index + 2], "overwrite") and _is(tokens[index + 3], "(") and \
                            tokens[index + 4].kind == "string" and tokens[index + 4].value in NAVIGATION:
                        self._setup[1].append(f"{path}:{tokens[index].line}: cy.{tokens[index + 4].value} "
                                              "is overwritten")
        return self._setup

    def destinations(self, spec: str, closure: Closure) -> tuple[set[Shape], list[str]]:
        runner = _Runner(self.project)
        for path in sorted(closure.files):
            if not path.endswith(CODE) or self.project.app(path):
                continue
            module = self.project.module(path)
            if isinstance(module, Broken):
                runner.unresolved.append(f"{path}:{module.broken[0]}: {module.broken[1]}")
            elif isinstance(module, Module):
                runner.root(module)
        return runner.shapes, runner.unresolved

    def reach(self, spec: str) -> Reach:
        if spec in self._reach:
            return self._reach[spec]
        own = self.project.closure({spec})
        shapes, unresolved = self.destinations(spec, own)
        # What a runner runs around every spec: a Cypress support file, a set-up project.
        shapes = shapes | self.setup[0]
        unresolved = unresolved + self.setup[1]
        # What that code loads, every spec loads.
        held = set(own.files) | self.setup_closure.files
        unknown = list(own.unknown) + list(self.setup_closure.unknown)
        patterns = [route.pattern for route in self.routes]
        by_pattern = {route.pattern: route for route in self.routes}
        page_patterns = {value[0]: address for address, value in self.pages.items()}
        start_routes: set[Pattern] = set()
        pages: set[str] = set()
        app = False
        unmatched = []
        caught = []
        for shape in sorted(shapes, key=_text):
            if not address_like(shape, origin=True) and not _text(shape).startswith("\0"):
                shape = ("/",) + shape
            opened = matching(shape, list(page_patterns), parents=False)
            if opened:
                pages |= {page_patterns[item] for item in opened}
                if not _text(shape).startswith("\0"):
                    continue
            found = set()
            for variant in self.based(shape):
                found |= set(matching(variant, patterns))
            if opened and not found:
                # `${baseURL}/`: a leading part that stands for an origin or a segment.
                continue
            app = True
            start_routes |= found
            if not found:
                unmatched.append(shape)
            elif all(item.catch_all for item in found):
                # A route the selector could not read (children it does not hold inline, a base
                # it cannot read) falls to the catch-all as well as a missing page does.
                caught.append(shape)
        for address in sorted(pages):
            # A standalone page that links into the application: the spec may follow the link.
            targets = self.page_targets(address)
            if targets:
                app = True
                start_routes |= targets
        reached: set[Pattern] = set()
        if app:
            pending = deque(start_routes)
            pending.extend(self.shell_targets)
            while pending:
                item = pending.popleft()
                if item in reached:
                    continue
                reached.add(item)
                pending.extend(self.route_targets(by_pattern[item]) - reached)
            held |= self.shell.files
            unknown.extend(self.shell.unknown)
            for item in reached:
                closure = self.route_closure(by_pattern[item])
                held |= closure.files
                unknown.extend(closure.unknown)
        for address in pages:
            closure = self.page_closure(address)
            held |= closure.files
            unknown.extend(closure.unknown)
        everything = [f"{place}; {spec} runs for every change" for place in unresolved]
        everything += [f"{spec}: {_text(shape).replace(chr(0), '*')} matches no route or page; "
                       f"{spec} runs for every change" for shape in unmatched]
        everything += [f"{spec}: {_text(shape).replace(chr(0), '*')} matches only a catch-all route; "
                       f"{spec} runs for every change" for shape in caught]
        if not shapes and not unresolved:
            # Its navigation is where the selector cannot see it: a package, or a runner's setting.
            everything.append(f"{spec}: no goto destination is found; {spec} runs for every change")
        answer = Reach(own.files, held, list(dict.fromkeys(unknown)), everything, {item.text for item in reached}, pages, app)
        self._reach[spec] = answer
        return answer

    def holders(self, path: str) -> list[str]:
        labels = []
        if path in self.shell.files:
            labels.append("the application shell")
        labels += [f"route {route.pattern.text}" for route in sorted(self.routes, key=lambda item: item.pattern.text)
                   if path in self.route_closure(route).files]
        labels += [f"page {address}" for address in sorted(self.pages)
                   if path in self.page_closure(address).files]
        return labels

    # -- the answer ------------------------------------------------------------------------

    def text_namespace(self, path: str) -> str | None:
        texts = self.config.get("texts")
        if not texts:
            return None
        if self._text_files is None:
            before, after = texts["files"].split("{namespace}", 1)
            self._text_files = re.compile(_glob(before).pattern + "([^/]+)" + _glob(after).pattern, re.DOTALL)
        match = self._text_files.fullmatch(path)
        return match.group(1) if match else None

    def answer(self, changed: set[str], whole: str | None = None) -> dict:
        total = len(self.specs)

        def full(reason: str) -> dict:
            return {"whole": True, "tests": [], "total": total, "reasons": [reason]}

        if whole:
            return full(whole)
        if not total:
            return full("no spec matches the tests globs under specs")
        if not changed:
            return {"whole": False, "tests": [], "total": total, "reasons": ["no changed files"]}
        self.changed = set(changed)
        config = self.config
        server = config.get("server") or {}
        selected: set[str] = set()
        reasons: list[str] = []
        servers: list[str] = []
        counted = False
        for path in sorted(changed):
            if path == workflow_config.FILE or _under(path, ".github/workflows"):
                return full(f"{path}: the selection or CI configuration changed")
        try:
            for path in sorted(changed):
                if _globbed(path, config.get("whole") or []):
                    return full(f"{path}: global setup of the browser suite")
                if path in self.global_setup:
                    return full(f"{path}: loaded by the global setup of the browser suite "
                                f"({self.global_setup[path]})")
                if _globbed(path, config.get("ignore") or []):
                    continue
                counted = True
                if server and _globbed(path, server["paths"]):
                    servers.append(path)
                    continue
                namespace = self.text_namespace(path)
                if namespace is not None:
                    picks, reason = self._texts(path, namespace)
                    if picks is None:
                        return full(reason)
                elif path in self.specs:
                    picks, reason = {path}, "a spec"
                elif self._deleted_spec(path):
                    picks, reason = set(), "a deleted spec"
                else:
                    picks, reason = self._held(path)
                    if picks is None:
                        return full(reason)
                selected |= picks
                count = len(picks)
                reasons.append(f"{path}: {reason}; {count} spec" + ("" if count == 1 else "s"))
            if servers:
                picks, reason = self._server(servers)
                if picks is None:
                    return full(reason)
                selected |= picks
                reasons.append(reason)
                # The command adds specs; the specs that load a server file the application
                # imports (a shared package) still run.
                for path in servers:
                    held, reason = self._server_held(path)
                    if held:
                        selected |= held
                        reasons.append(f"{path}: {reason}; {len(held)} spec" + ("" if len(held) == 1 else "s"))
            if counted:
                for spec in self.specs:
                    everything = self.reach(spec).everything
                    if everything:
                        selected.add(spec)
                        reasons.extend(everything)
        except Unavailable as error:
            return full(str(error))
        return {"whole": False, "tests": sorted(selected), "total": total, "reasons": reasons}

    def _deleted_spec(self, path: str) -> bool:
        """Whether `path` was a spec the change deleted: the runner no longer loads it, and no
        spec that is left imports it (a spec that did would not be reachable)."""
        return (path not in self.files and self.project.spec_side(path)
                and _globbed(path, self.config.get("tests") or DEFAULT_TESTS)
                and not any(path in self.reach(spec).own for spec in self.specs))

    def _held(self, path: str) -> tuple[set[str] | None, str]:
        project = self.project
        self.setup  # Reads the spec side's code no spec imports: `loose`.
        if path in self.loose:
            return None, (f"{path}: no spec imports it, and the runner may load it by configuration; "
                          "name it under whole or ignore")
        if path in self.tooling:
            return None, (f"{path}: loaded by {self.tooling[path]}, which a tool may load by configuration; "
                          "name it under whole or ignore")
        inside = project.app(path) or project.spec_side(path)
        picks = set()
        unknown_reason = None
        for spec in self.specs:
            reach = self.reach(spec)
            if path in reach.held:
                picks.add(spec)
            elif inside and project.app(path) and reach.unknown:
                picks.add(spec)
                unknown_reason = unknown_reason or reach.unknown[0]
        held = [spec for spec in picks if path in self.reach(spec).held]
        if held:
            text = self._held_by(path)
            if unknown_reason:
                text += f", and may be loaded where an import is unknown ({unknown_reason})"
            return picks, text
        if picks and path in self.files and path.endswith(CODE) and not _TESTS.search(path) \
                and path not in self.anchored and project.may_name(path):
            # Code no screen loads by a known import, that an unknown import may name.
            return picks, f"may be loaded where an import is unknown ({unknown_reason})"
        found, reason = self._unheld(path, inside)
        if not picks or found is None:
            return found, reason
        text = f"may be loaded where an import is unknown ({unknown_reason})"
        return picks | found, text + (f"; {reason}" if found else "")

    def _server_held(self, path: str) -> tuple[set[str], str]:
        """The specs whose reach holds a server file, or whose open closure may load it by an
        unknown import. The server command answers for the rest: no `whole` for server code that
        no screen loads, as an application file would get."""
        picks: set[str] = set()
        unknown = None
        reaches = {spec: self.reach(spec) for spec in self.specs}
        may_name = self.project.may_name(path)  # Known once the reaches are read.
        for spec, reach in reaches.items():
            if path in reach.held:
                picks.add(spec)
            elif reach.unknown and may_name:
                picks.add(spec)
                unknown = unknown or reach.unknown[0]
        if any(path in self.reach(spec).held for spec in picks):
            text = self._held_by(path)
            return picks, text + (f", and may be loaded where an import is unknown ({unknown})" if unknown else "")
        return picks, f"may be loaded where an import is unknown ({unknown})"

    def _held_by(self, path: str) -> str:
        """The reason for a file some spec's reach holds: the routes, pages or shell that hold it."""
        labels = self.holders(path)
        if any(path in self.reach(spec).own for spec in self.specs):
            labels.append("the specs that import it")
        return "held by " + ", ".join(labels) if labels else "held by the specs"

    def _unheld(self, path: str, inside: bool) -> tuple[set[str] | None, str]:
        """The answer for a file no spec's reach holds."""
        project = self.project
        if path not in self.files and inside and path.endswith(CODE):
            # A module is loaded by an import, a pattern import (`import.meta.glob`, which loads
            # what its folder holds) or a setting. An import's file changed too, and its own
            # change places it; a setting may be a runner's or a tool's.
            loaders = project.pattern_importers(path)
            picks = {spec for spec in self.specs if self.reach(spec).held & loaders}
            if loaders:
                return picks, "deleted, and loaded by a pattern import in " + ", ".join(sorted(loaders))
            if not self.history:
                return None, f"{path}: deleted, and without a change base what loaded it cannot be told"
            loaders = self._loaded_before(path)
            if not loaders:
                return None, (f"{path}: deleted, and no changed file loaded it: a runner or a tool may have "
                              "loaded it by its configuration")
            return set(), "deleted, and loaded by " + ", ".join(loaders) + ", which changed too"
        if not inside:
            return None, f"{path}: outside the application, the specs and the server, and loaded by no spec"
        if not project.app(path):
            return None, (f"{path}: no spec imports it, and the runner may load it by configuration; "
                          "name it under whole or ignore")
        if path.endswith(CODE) and not _TESTS.search(path) and path not in self.anchored:
            return None, (f"{path}: no screen, spec, test or story loads it, and a tool may load it by "
                          "configuration; name it under whole or ignore")
        if path.endswith(CODE):
            labels = self.holders(path)
            text = ("held by " + ", ".join(labels) + ", which no spec reaches" if labels
                    else "no route, page or spec loads it")
            if any(self.reach(spec).everything for spec in self.specs):
                return set(), text + ", beyond the specs that run for every change"
            return set(), text
        return None, f"{path}: no module imports it, and a page may fetch it by its address"

    @property
    def global_setup(self) -> dict[str, str]:
        """The files the `whole` files load, each with the first that loads it."""
        if self._global is None:
            self._global = {}
            for start in sorted(path for path in self.files if _globbed(path, self.config.get("whole") or [])):
                for path in sorted(self.project.closure({start}).files - {start}):
                    self._global.setdefault(path, start)
        return self._global

    @property
    def tooling(self) -> dict[str, str]:
        """The files that code a tool may load by its configuration loads, each with the first
        such code: a configuration module beside the sources (`web/vite.config.ts`), and code
        under the sources or specs that no screen, spec, test or story loads."""
        if self._tooling is None:
            folders = set()
            for folder in [*self.config["sources"], *self.config["specs"]]:
                parent = PurePosixPath(folder).parent
                while True:
                    folders.add(parent.as_posix() if parent.as_posix() != "." else "")
                    if parent.as_posix() in (".", ""):
                        break
                    parent = parent.parent
            project = self.project
            starts = sorted(
                path for path in self.files if path.endswith(CODE) and not _TESTS.search(path)
                and "node_modules" not in PurePosixPath(path).parts and path not in self.anchored
                and not _globbed(path, self.config.get("whole") or [])
                and (posixpath.dirname(path) in folders or project.app(path) or project.spec_side(path)))
            self._tooling = {}
            for start in starts:
                if project.spec_side(start) and start in self.loose:
                    continue
                for path in sorted(project.closure({start}).files - {start}):
                    if project.app(path) or project.spec_side(path):
                        self._tooling.setdefault(path, start)
        return self._tooling

    @property
    def anchored(self) -> frozenset[str]:
        """The files a screen, a spec, a test or a story loads: what the shell, the routes, the
        pages and the specs hold, and what the test-like files load."""
        if self._anchored is None:
            starts = {self.config["shell"]} if self.config.get("shell") else set()
            for route in self.routes:
                starts |= set(route.entries)
            for _, files in self.pages.values():
                starts |= files
            starts |= set(self.specs)
            starts |= {path for path in self.files if _TESTS.search(path) and path.endswith(CODE)
                       and (self.project.app(path) or self.project.spec_side(path))}
            self._anchored = self.project.closure(starts & self.files).files
        return self._anchored

    def _loaded_before(self, path: str) -> list[str]:
        """The changed modules, pages and stylesheets whose text at the change base named the
        deleted `path` as an import does: its name, or its folder's for an `index` module, ending
        a quoted path (`"./Old"`, `'../pages/Old.tsx'`, `"./widgets/index"`). Every deleted
        file is looked up in one pass."""
        if self._deleted_loaders is None:
            self._deleted_loaders = self._named_at_base(sorted(item for item in self.changed if item not in self.files))
        return sorted(self._deleted_loaders.get(_import_stem(path), set()) - {path})

    def _named_at_base(self, deleted: list[str]) -> dict[str, set[str]]:
        """For each import stem of the deleted files, the changed files that named it at the base:
        their base texts are read once and matched in time linear in their length."""
        stems = {_import_stem(path) for path in deleted}
        candidates = sorted(item for item in self.changed if item in self.files
                            and item.endswith(CODE + _PAGES + _STYLES + _OPAQUE)
                            and not _globbed(item, self.config.get("ignore") or []))
        found: dict[str, set[str]] = {}
        if not stems or not candidates:
            return found
        repository, base = self.history
        try:
            done = subprocess.run(
                ["git", "cat-file", "--batch"], cwd=repository, stdin=None, capture_output=True,
                input="".join(f"{base}:{item}\n" for item in candidates).encode(),
                timeout=GIT_SECONDS, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise Unavailable("git is unavailable or did not finish") from None
        if done.returncode:
            raise Unavailable(f"git cat-file exited {done.returncode}")
        output = done.stdout
        at = 0
        for item in candidates:
            line_end = output.find(b"\n", at)
            if line_end < 0:
                raise Unavailable("git cat-file answered in part")
            header = output[at:line_end].split()
            at = line_end + 1
            if len(header) != 3 or not header[2].isdigit():
                continue  # Missing at the base: a file the change added.
            size = int(header[2])
            text = output[at:at + size]
            at += size + 1
            if header[1] != b"blob" or b"\0" in text[:8000]:
                continue  # A binary file names no import.
            for match in _QUOTED_IMPORT.finditer(text.decode("utf-8", "replace")):
                if match.group(1) in stems:
                    found.setdefault(match.group(1), set()).add(item)
        return found

    def _nesting(self) -> dict[str, set[str]]:
        """For each namespace, the namespaces whose texts nest one of its own (`$t(common:app)`)."""
        if self._nested is not None:
            return self._nested
        nesting: dict[str, set[str]] = {}
        for item in sorted(self.files):
            outer = self.text_namespace(item)
            if outer is None:
                continue
            for inner in re.findall(r"\$t\(\s*([\w.-]+):", self.project.read(item) or ""):
                nesting.setdefault(inner, set()).add(outer)
        self._nested = nesting
        return nesting

    def _fallbacks(self) -> set[str] | None:
        """The fallback namespaces the application names (`fallbackNS: "common"`): a text missing
        from any namespace is read from them, so a change to one reaches every module that reads
        texts. None when a fallback is named by a value that is not read (every namespace)."""
        if self._fallback:
            return self._fallback[0]
        found: set[str] = set()
        unread = False
        for module in sorted(self.files):
            # Wherever the set-up's options are kept: a configuration file beside the sources
            # (`i18n.config.js`) is spread into `init` or read by a framework.
            if module.endswith(CODE) and "node_modules" not in PurePosixPath(module).parts \
                    and "fallbackNS" in (self.project.read(module) or ""):
                code = self.project.module(module)
                if not isinstance(code, Module):
                    unread = True
                    continue
                tokens = code.tokens
                for at, token in enumerate(tokens):
                    if not (_named(token, "fallbackNS") and at + 1 < len(tokens) and _is(tokens[at + 1], ":", "=")):
                        if _named(token, "fallbackNS"):
                            unread = True
                        continue
                    value = at + 2
                    if value < len(tokens) and tokens[value].kind == "string":
                        found.add(tokens[value].value)
                    elif value < len(tokens) and _is(tokens[value], "[") and all(
                            b - a == 1 and tokens[a].kind == "string" for a, b in code.arguments(value)):
                        found |= {tokens[a].value for a, _ in code.arguments(value)}
                    else:
                        unread = True
        self._fallback = (None if unread else found,)
        return self._fallback[0]

    @property
    def app_code(self) -> list[str]:
        if self._app_code is None:
            self._app_code = [module for module in sorted(self.files)
                              if module.endswith(CODE) and self.project.app(module)]
        return self._app_code

    @property
    def text_importers(self) -> dict[str, set[str]]:
        """For each text file, the application modules that import it themselves: not a module
        that gathers several namespaces' files, as a global set-up module does."""
        if self._importers is None:
            self._importers = {}
            for module in self.app_code:
                loaded = self.project.dependencies(module)[0]
                texts = [item for item in loaded if self.text_namespace(item) is not None]
                if len({self.text_namespace(item) for item in texts}) == 1:
                    for item in texts:
                        self._importers.setdefault(item, set()).add(module)
        return self._importers

    def _texts(self, path: str, namespace: str) -> tuple[set[str] | None, str]:
        project = self.project
        nesting = self._nesting()
        namespaces = {namespace}
        pending = [namespace]
        while pending:
            for outer in sorted(nesting.get(pending.pop(), set()) - namespaces):
                namespaces.add(outer)
                pending.append(outer)
        fallbacks = self._fallbacks()
        falls_back = fallbacks is None or bool(fallbacks & namespaces)
        key = (frozenset(namespaces), falls_back)
        if key not in self._text_users:
            self._text_users[key] = frozenset(
                module for module in self.app_code
                if (used := project.namespaces(module)) is None or used & namespaces or (falls_back and used))
        users = set(self._text_users[key]) | self.text_importers.get(path, set())
        importers = {spec for spec in self.specs if path in self.reach(spec).own}
        if not users and not importers:
            return None, f"{path}: no module uses the namespace {namespace}"
        picks = {spec for spec in self.specs if self.reach(spec).held & users} | importers
        # A user module may be loaded where an import is unknown, as a changed module may.
        unknown = {spec for spec in self.specs if users and self.reach(spec).unknown} - picks
        picks |= unknown
        count = len(users)
        reason = f"namespace {namespace}, used by {count} module" + ("" if count == 1 else "s")
        if importers:
            reason += ", and imported by specs"
        if unknown:
            reason += f", and may be used where an import is unknown ({self.reach(min(unknown)).unknown[0]})"
        return picks, reason

    def _server(self, paths: list[str]) -> tuple[set[str] | None, str]:
        command = (self.config.get("server") or {}).get("command")
        first = paths[0]
        if not command:
            return None, f"{first}: a server change, and no server command is configured"
        if not self.base:
            return None, f"{first}: a server change, and no change base for the server command"
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", prefix="shipline-server-",
                                             suffix=".txt") as listing:
                listing.write("".join(path + "\n" for path in paths))
                listing.flush()
                done = subprocess.run(
                    [*self.words(command), self.base, "--files-from", listing.name],
                    cwd=self.project.root, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    timeout=COMMAND_SECONDS, check=False,
                )
            if done.returncode:
                raise ValueError
            answer = json.loads(done.stdout)
            if not isinstance(answer, dict) or not isinstance(answer.get("whole"), bool) or not isinstance(
                answer.get("tests", []), list
            ):
                raise ValueError
        except (OSError, ValueError, subprocess.SubprocessError, UnicodeError, RecursionError,
                workflow_config.ConfigError):
            return None, f"{first}: the server command failed"
        if answer["whole"]:
            return None, f"{first}: the server command asks for the whole suite"
        tests = answer.get("tests", [])
        if not all(isinstance(test, str) and test in self.specs for test in tests):
            return None, f"{first}: the server command named a file that is not a spec"
        count = len(tests)
        files = len(paths)
        return set(tests), (f"{first}: server change" + ("" if files == 1 else f" with {files - 1} more")
                            + f", by the server command; {count} spec" + ("" if count == 1 else "s"))


class _Runner:
    """Runs a spec's code in the mind: where its gotos go, through the helpers it calls."""

    def __init__(self, project: Project):
        self.project = project
        self.shapes: set[Shape] = set()
        self.unresolved: list[str] = []
        self.ran: set[tuple[str, int]] = set()
        self.calls = 0
        self.coded: dict[str, bool] = {}

    def root(self, module: Module) -> None:
        key = (module.path, -1)
        if key in self.ran:
            return
        self.ran.add(key)
        self.run(module, 0, len(module.tokens), self.project.root_scope(module), None, 0)

    def run(self, module: Module, start: int, end: int, scope: Scope, own: int | None, depth: int) -> None:
        project = self.project
        tokens = module.tokens
        index = start
        while index < end:
            if index != own and index in module.deferred:
                index = module.deferred[index]
                continue
            token = tokens[index]
            if token.kind == "punct" and token.value == "[" and not module.in_statement(index):
                self.computed(module, index, scope)
                index += 1
                continue
            # A member: `.name`, `?.name`, `["name"]` or `?.["name"]`, after the object at `holder`.
            dotted = index > 0 and _is(tokens[index - 1], ".", "?.") and token.kind == "name"
            keyed = token.kind == "string" and index + 1 < end and _is(tokens[index + 1], "]") \
                and _member_bracket(tokens, index - 1)
            if keyed and not module.in_statement(index):
                holder, opening = _holder(tokens, index - 1), _opening(tokens, index + 2)
            elif dotted:
                holder, opening = _holder(tokens, index - 1), _opening(tokens, index + 1)
            else:
                holder, opening = -1, None
            if not module.in_statement(index) and index not in module.declared and self.moves(module, index, scope):
                self.unresolved.append(f"{module.path}:{token.line}: a page address set on the spec side "
                                       "cannot be followed")
            if token.kind == "name" and token.value in NAVIGATION and not dotted and not module.in_statement(index):
                source = _destructured_from(module, index)
                if source is not None and not self.local(module, source, scope):
                    # `const {goto} = page`: the navigation is called by another name.
                    self.unresolved.append(f"{module.path}:{token.line}: {token.value} is taken as a value, "
                                           "and its destination cannot be followed")
            if token.kind != "name" and not keyed or module.in_statement(index) or index in module.declared:
                index += 1
                continue
            following = tokens[index + 1] if index + 1 < len(tokens) else None
            if token.value == "Commands" and index + 3 < end and _is(tokens[index + 1], ".") and \
                    _named(tokens[index + 2], "add", "overwrite") and _is(tokens[index + 3], "("):
                # `Cypress.Commands.add("name", fn)` defines a command: it runs where a spec calls it.
                index = module.pair[index + 3] + 1
                continue
            member = dotted or keyed
            if member and opening is not None and token.value not in NAVIGATION and holder >= 0 \
                    and _named(tokens[holder], "cy") and not (holder > 0 and _is(tokens[holder - 1], ".", "?.")):
                self.cypress(module, index, opening, scope, depth)
            elif member and opening is not None and token.value not in NAVIGATION \
                    and token.value not in CYPRESS_COMMANDS and token.value in project.commands():
                # `cy.get("body").openSettings()`: a custom command on a subject.
                self.cypress(module, index, opening, scope, depth)
            elif member and token.value in NAVIGATION and opening is not None \
                    and not self.local(module, holder, scope):
                # `page.goto("/x")`, `page.goto?.("/x")` or `page["goto"]("/x")`.
                self.navigate(module, opening, token.line, scope, index)
            elif member and token.value in NAVIGATION and not self.local(module, holder, scope) \
                    and not _typed(tokens, holder):
                # `page.goto.call(page, "/x")`, `page.goto.bind(page)`, `(0, page.goto)("/x")`: a
                # navigation taken as a value may go anywhere.
                self.unresolved.append(f"{module.path}:{token.line}: {token.value} is taken as a value, "
                                       "and its destination cannot be followed")
            elif not member and not (following is not None and _is(following, ":") and
                                     _is(tokens[index - 1], "{", ",")):
                self.packaged(module, index, scope)
                self.reference(module, index, scope, depth)
            index += 1

    def navigate(self, module: Module, opening: int, line: int, scope: Scope, at: int) -> None:
        """A navigation call whose arguments open at `opening`: its destination is a start."""
        project = self.project
        spans = module.arguments(opening)
        if spans:
            value = project.value(module, *spans[0], project.scope_at(module, at, scope))
            if value is None:
                self.unresolved.append(f"{module.path}:{line}: a goto destination cannot be resolved")
            else:
                self.shapes |= value

    def computed(self, module: Module, index: int, scope: Scope) -> None:
        """`page[name](...)`, `cy[name]()`, `helpers[name](...)`, `p[how](url)`: a call by a member
        that is not a plain string, on the page, `cy`, an import or a parameter, may navigate
        anywhere."""
        tokens = module.tokens
        closed = module.pair.get(index)
        if closed is None or closed == index + 2 and tokens[index + 1].kind == "string" \
                or not _member_bracket(tokens, index) or _opening(tokens, closed + 1) is None:
            return
        holder = _holder(tokens, index)
        if holder < 0 or tokens[holder].kind != "name":
            return
        name = tokens[holder].value
        # A member holder (`this.page[how]`) is a page only by its name; a plain one may also be
        # an import (`helpers[name]`).
        member = holder > 0 and _is(tokens[holder - 1], ".", "?.")
        project = self.project
        if name in ("cy", "page") or name in _page_names(module) or not member and (
                name in module.bindings or self.unplaced(module, holder, scope)):
            self.unresolved.append(f"{module.path}:{tokens[index].line}: a call by a computed member of "
                                   f"{name} cannot be followed")

    def moves(self, module: Module, index: int, scope: Scope) -> bool:
        """Whether the token at `index` starts a write to the page's address in spec-side code:
        `location` set on its own, on a global or on a parameter (`w.location = x`); a `location`
        part set (`location.pathname = x`); an `href` set on anything (`where.href = x`, for
        `where = window.location`); `location.assign` or `replace` called, on a `location` or a
        local name for one; a history push called; `navigation.navigate(...)`; `open(x, "_self")`;
        a Cypress `invoke` of the same (`its("location").invoke("assign", "/x")`); or any of
        these in code text given to `evaluate` and its kin."""
        tokens = module.tokens
        token = tokens[index]
        count = len(tokens)

        def at(where: int, *values: str) -> bool:
            return 0 <= where < count and _is(tokens[where], *values)

        if token.kind == "string" and at(index - 1, "[") and at(index + 1, "]") and at(index + 2, *_ASSIGNING) \
                and _member_bracket(tokens, index - 1):
            # `w["location"]["href"] = x`, `window["location"] = x`, `location["pathname"] = x`.
            holder = _holder(tokens, index - 1)
            return token.value == "href" or token.value == "location" and self.window(module, holder, scope) \
                or token.value in _ADDRESS_PARTS and holder >= 0 and _named(tokens[holder], "location")
        if token.kind in ("string", "tpl-str"):
            # A template's text: the call holds the template, from its opening `` ` ``.
            start = _parents(module)[index] if token.kind == "tpl-str" else index
            outer = _enclosing_call(module, start, through=True)
            while outer is not None and not (_callee(tokens, outer) in _CODE_RUNNERS or _callee(
                    tokens, outer) == "invoke" and _first_string(module, outer) == "eval"):
                outer = _enclosing_call(module, outer, through=True)
            if outer is not None or self.named_code(module):
                if _CODE_MOVES.search(token.value):
                    return True
            opening = _enclosing_call(module, start)
            if opening is None:
                return False
            callee = _callee(tokens, opening)
            if callee != "invoke" or _first_string(module, opening) != token.value:
                return False
            if token.value in _HISTORY_CALLS:
                return True
            if token.value == "open":
                return _same_tab(module, opening)
            # `its("location").invoke("assign", "/x")`, not `invoke("text").invoke("replace", ...)`.
            subject = opening - 2
            if token.value not in _LOCATION_CALLS or not at(subject, ".") or not at(subject - 1, ")"):
                return False
            called = module.pair.get(subject - 1)
            return called is not None and _callee(tokens, called) == "its" \
                and _first_string(module, called) == "location"
        if token.kind != "name":
            return False
        dotted = index > 0 and _is(tokens[index - 1], ".", "?.")
        holder = _holder(tokens, index - 1) if dotted else -1
        opening = _opening(tokens, index + 1)
        project = self.project
        if dotted and token.value in _HISTORY_CALLS:
            return opening is not None
        if dotted and token.value == "navigate":
            return opening is not None and holder >= 0 and _named(tokens[holder], "navigation")
        if token.value == "open" and opening is not None and (dotted or project.find(
                module, "open", project.scope_at(module, index, scope)) is None):
            return _same_tab(module, opening)
        if dotted and token.value == "href":
            return at(index + 1, *_ASSIGNING)
        if dotted and token.value in _ADDRESS_PARTS:
            return at(index + 1, *_ASSIGNING) and holder >= 0 and (
                _named(tokens[holder], "location") or self.location_alias(module, holder, scope))
        if token.value in _LOCATION_CALLS and dotted and opening is not None:
            # `l.replace("/x")` for `const l = window.location`.
            return self.location_alias(module, holder, scope)
        if token.value != "location":
            return False
        if dotted:
            # `window.location`, `w.location` (a parameter); not `user.location` (test data).
            if not self.window(module, holder, scope):
                return False
        elif project.find(module, "location", project.scope_at(module, index, scope)) is not None:
            return False
        if at(index + 1, *_ASSIGNING):
            return True
        if at(index + 1, ".", "?.") and index + 2 < count and tokens[index + 2].value in _LOCATION_CALLS:
            return tokens[index + 2].kind == "name" and _opening(tokens, index + 3) is not None
        return at(index + 1, "[") and index + 3 < count and tokens[index + 2].value in _LOCATION_CALLS \
            and at(index + 3, "]") and _opening(tokens, index + 4) is not None

    def location_alias(self, module: Module, index: int, scope: Scope) -> bool:
        """Whether the plain name at `index` is declared as the page's location:
        `const l = window.location` or `const l = location`, not `const city = data.location`."""
        tokens = module.tokens
        if index < 0 or tokens[index].kind != "name" or (index > 0 and _is(tokens[index - 1], ".", "?.")):
            return False
        project = self.project
        found = project.find(module, tokens[index].value, project.scope_at(module, index, scope))
        if found is None or found[0] != "decl" or found[1] is not module or found[2].span is None:
            return False
        first, last = found[2].span[0], found[2].span[1] - 1
        while last > first and _is(tokens[last], ";", "!"):
            last -= 1
        if not _named(tokens[last], "location"):
            return False
        return last == first or last - 2 >= first and _is(tokens[last - 1], ".", "?.") \
            and self.window(module, _holder(tokens, last - 1), scope)

    def named_code(self, module: Module) -> bool:
        if module.path not in self.coded:
            self.coded[module.path] = _runs_named_code(module)
        return self.coded[module.path]

    def window(self, module: Module, index: int, scope: Scope) -> bool:
        """Whether the object ending at `index` may be the page's window or document: a global
        (`window`), a parameter (`w` in `cy.window().then((w) => ...)`) or a bracketed value
        (`(window as any)`); not a local value (`user` in `user.location`)."""
        tokens = module.tokens
        if index < 0:
            return False
        if _is(tokens[index], ")"):
            return True
        if tokens[index].kind != "name":
            return False
        if tokens[index].value in _GLOBALS:
            return True
        found = self.project.find(module, tokens[index].value, self.project.scope_at(module, index, scope))
        return found is not None and found[0] in ("unknown", "expr")

    def unplaced(self, module: Module, index: int, scope: Scope) -> bool:
        """Whether the name at `index` is a parameter or a local value the reader cannot place
        (`p` in `run(p, how)`, or `const p = page`), which may hold the page; a local object,
        class or function (`checks` in `checks[key](x)`) does not."""
        project = self.project
        found = project.find(module, module.tokens[index].value, project.scope_at(module, index, scope))
        if found is None:
            return False
        if found[0] in ("unknown", "expr"):
            return True
        if found[0] != "decl":
            return False
        thing = project.declared(found[1], found[2], found[3], 0)
        return thing is None or thing[0] in ("expr", "unknown")

    def cypress(self, module: Module, index: int, opening: int, scope: Scope, depth: int) -> None:
        """`cy.name(...)`: Cypress's own commands do not navigate but `visit`; a custom command
        is followed into its definition; any other may navigate anywhere."""
        name = module.tokens[index].value
        if name in CYPRESS_COMMANDS:
            return
        command = self.project.commands().get(name)
        if command is None:
            self.unresolved.append(f"{module.path}:{module.tokens[index].line}: cy.{name} is a command the "
                                   "selector cannot follow")
            return
        target, function = command
        self.call(("function", target, function, self.project.root_scope(target)), module, opening, scope, depth)

    def packaged(self, module: Module, index: int, scope: Scope) -> None:
        """A function from a package, given the browser page: the selector cannot read where it
        goes. A test framework's own functions (`expect(page)`) do not navigate."""
        tokens = module.tokens
        name = tokens[index].value
        after = index + 1
        if after + 1 < len(tokens) and _is(tokens[after], ".", "?.") and tokens[after + 1].kind == "name":
            after += 2  # `lib.go(page)`
        else:
            bracket = after + 1 if after < len(tokens) and _is(tokens[after], "?.") else after
            if bracket + 2 < len(tokens) and _is(tokens[bracket], "[") and tokens[bracket + 1].kind == "string" \
                    and _is(tokens[bracket + 2], "]"):
                after = bracket + 3  # `lib["go"](page)`
        opened = _opening(tokens, after)
        if name not in module.bindings or opened is None:
            return
        source = module.bindings[name][0]
        if source.startswith(_FRAMEWORKS) or self.project.resolve(module.path, source) is not False:
            return
        if self.project.find(module, name, self.project.scope_at(module, index, scope)) is not None:
            return
        pages = _page_names(module)

        def page(at: int) -> bool:
            # `page`, `{page}`, `{page: page}`, `this.page`; not `page.url()` nor a `page:` key.
            token = tokens[at]
            if token.kind != "name" or token.value not in pages:
                return False
            if at + 1 < len(tokens) and _is(tokens[at + 1], ":", ".", "?."):
                return False
            return not (at > 0 and _is(tokens[at - 1], ".", "?.")) or (at > 1 and _named(tokens[at - 2], "this"))

        if any(page(at) for start, end in module.arguments(opened) for at in range(start, end)):
            self.unresolved.append(f"{module.path}:{tokens[index].line}: {name} from a package is given the page")

    def local(self, module: Module, index: int, scope: Scope) -> bool:
        """Whether the name at `index` is the repository's own helpers, such as `helpers` in
        `helpers.visit(page, "/x")`, and not a browser page."""
        tokens = module.tokens
        if index < 0 or tokens[index].kind != "name" or (index > 0 and _is(tokens[index - 1], ".", "?.")):
            return False
        project = self.project
        found = project.find(module, tokens[index].value, project.scope_at(module, index, scope))
        if found is None:
            return False
        if found[0] == "namespace":
            return True
        if found[0] != "decl":
            return False
        thing = project.declared(found[1], found[2], found[3], 0)
        return thing is not None and thing[0] in ("object", "class", "function")

    def reference(self, module: Module, index: int, scope: Scope, depth: int) -> None:
        project = self.project
        tokens = module.tokens
        here = project.scope_at(module, index, scope)
        found = project.find(module, tokens[index].value, here)
        following = index + 1
        if found is not None and found[0] == "namespace" and following + 1 < len(tokens) and \
                _is(tokens[following], ".", "?.") and tokens[following + 1].kind == "name":
            # `helpers.open(...)` through `import * as helpers`.
            found = project.export(found[1].path, tokens[following + 1].value)
            following += 2
        elif found is not None and found[0] == "namespace":
            # `helpers["open"](...)` or `helpers?.["open"](...)`.
            bracket = following + 1 if following < len(tokens) and _is(tokens[following], "?.") else following
            if bracket + 2 < len(tokens) and _is(tokens[bracket], "[") and tokens[bracket + 1].kind == "string" \
                    and _is(tokens[bracket + 2], "]"):
                found = project.export(found[1].path, tokens[bracket + 1].value)
                following = bracket + 3
        if found is None or found[0] != "decl":
            return
        target, declaration, where = found[1], found[2], found[3]
        if declaration.span is None or declaration.span[0] not in target.deferred:
            return
        thing = project.declared(target, declaration, where, 0)
        if following < len(tokens) and _is(tokens[following], ".", "?.") and following + 2 < len(tokens) and \
                tokens[following + 1].kind == "name" and _opening(tokens, following + 2) is not None:
            member = project.member(thing, tokens[following + 1].value, 0)
            if member is not None and member[0] == "function":
                self.call(member, module, _opening(tokens, following + 2), here, depth)
                return
        if thing is not None and thing[0] == "function" and _opening(tokens, following) is not None:
            self.call(thing, module, _opening(tokens, following), here, depth)
            return
        start = declaration.span[0]
        key = (target.path, start)
        if key in self.ran:
            return
        self.ran.add(key)
        self.run(target, start, target.deferred[start], project.scope_at(target, start, None), start, depth + 1)

    def call(self, thing: tuple, module: Module, opened: int, scope: Scope, depth: int) -> None:
        target, function, near = thing[1], thing[2], thing[3]
        self.calls += 1
        if depth > 12 or self.calls > MOST_CALLS:
            key = (target.path, function.start)
            if key not in self.ran:
                self.ran.add(key)
                self.run(target, function.start, function.end, self.project.scope_at(target, function.start, None),
                         function.start, depth + 1)
            return
        spans = module.arguments(opened)
        arguments = None if any(_is(module.tokens[start], "...") for start, _ in spans) else {
            position: (module, span, scope) for position, span in enumerate(spans)}
        inner = Scope(target, function.index, arguments, self.project.lexical(target, function, near))
        self.run(target, function.body[0], function.body[1], inner, function.start, depth + 1)


def _json_strings(text: str | None) -> set[str]:
    """The string values of a JSON document, read without recursion."""
    try:
        pending = [json.loads(text)] if text is not None else []
    except (ValueError, RecursionError):
        return set()
    found = set()
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            found.add(value)
        elif isinstance(value, list):
            pending += value
        elif isinstance(value, dict):
            pending += value.values()
    return found


def _import_stem(path: str) -> str:
    """The name an import of a module ends with: its own, or its folder's for an `index` module."""
    stem = PurePosixPath(path).stem.split(".")[0]
    return PurePosixPath(path).parent.name if stem == "index" else stem


# A quoted path's last name, with its extensions and an `/index` after it: `"./Old"`,
# `'../Old.tsx'`, `"./widgets/index"`. The name holds no quote, slash, dot or line break.
_QUOTED_IMPORT = re.compile(r"""["'`/]([^"'`/.\n]+)(?:\.[A-Za-z0-9]+)*(?:/index(?:\.[A-Za-z0-9]+)*)?["'`]""")


def _set_up_option(module: Module, at: int) -> bool:
    """Whether the key at `at` sits directly in the options object of a text library's set-up
    call (`i18n.init({...})`, `i18next.createInstance({...})`)."""
    tokens = module.tokens
    index = at - 1
    while index >= 0:
        token = tokens[index]
        if (token.value if token.kind == "punct" else token.kind) in _CLOSERS and index in module.pair:
            index = module.pair[index] - 1
            continue
        if _opens(token):
            return (_is(token, "{") and index >= 2 and _is(tokens[index - 1], "(")
                    and _named(tokens[index - 2], "init", "createInstance"))
        index -= 1
    return False


def _typed(tokens: list[Token], holder: int) -> bool:
    """Whether the member read whose object ends at `holder` is a type or a type query, not a
    value: `Page["goto"]` (a type is named in capitals), `typeof page.goto`."""
    if holder < 0 or tokens[holder].kind != "name":
        return False
    if tokens[holder].value[:1].isupper():
        return True
    at = holder
    while at >= 2 and _is(tokens[at - 1], ".", "?.") and tokens[at - 2].kind == "name":
        at -= 2
    return at >= 1 and _named(tokens[at - 1], "typeof", "keyof")


def _page_names(module: Module) -> frozenset[str]:
    """The names a module drives a browser page through: `page` in `page.click()`."""
    if module.pages is None:
        tokens = module.tokens
        module.pages = frozenset(tokens[at].value for at in range(len(tokens) - 2)
                                 if tokens[at].kind == "name" and _is(tokens[at + 1], ".", "?.")
                                 and tokens[at + 2].kind == "name" and tokens[at + 2].value in _PAGE_METHODS)
    return module.pages


def tracked(root: Path) -> set[str]:
    return set(_git(root, "ls-files", "-z").split("\0")) - {""}


def _git(root: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", *args], cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=GIT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise Unavailable("git is unavailable or did not finish") from None
    if done.returncode:
        raise Unavailable(f"git {args[0]} exited {done.returncode}")
    return done.stdout


def select(root: Path, config: dict | None, changed: set[str], *, files: set[str] | None = None,
           base: str | None = None, whole: str | None = None, history: tuple[Path, str] | None = None,
           words: Callable[[str], list[str]] | None = None) -> dict:
    """The browser specs to run for `changed`, in the selectors' JSON shape. `words` splits the
    server command into its program and arguments; the command line passes the configuration's,
    which reads the repository's own program from its main checkout."""
    if not config:
        return {"whole": True, "tests": [], "total": 0, "reasons": ["no browser selector is configured"]}
    try:
        files = tracked(root) if files is None else set(files)
    except Unavailable as error:
        return {"whole": True, "tests": [], "total": 0, "reasons": [str(error)]}
    selector = Selector(root, config, files, base, history, words)
    if not whole:
        # Selected specs are passed to a runner as arguments, one a line: what may be selected
        # (the spec side's files) and what changed. Other tracked names are never passed.
        unsafe = sorted(path for path in files | changed if (path in changed or selector.project.spec_side(path))
                        and not _representable(path))
        if unsafe:
            whole = f"a path cannot be represented safely in the selection: {ascii(unsafe[0])}"
    try:
        return selector.answer(changed, whole)
    except RecursionError:
        return {"whole": True, "tests": [], "total": len(selector.specs),
                "reasons": ["the sources nest too deeply to read"]}
    except (IndexError, KeyError, ValueError, TypeError, AttributeError):
        # A source shape the reader does not expect: no narrower run is proven.
        return {"whole": True, "tests": [], "total": len(selector.specs),
                "reasons": ["the selector could not read the sources"]}


def _representable(path: str) -> bool:
    return bool(path and path.isprintable() and not path.startswith(("/", "-")) and "\\" not in path
                and ".." not in PurePosixPath(path).parts and PurePosixPath(path).as_posix() == path)


def _listed(path: Path) -> set[str]:
    listing = path.read_bytes().decode("utf-8")
    return set(listing.split("\0") if "\0" in listing else listing.splitlines()) - {""}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="shipline select browser")
    parser.add_argument("base", nargs="?")
    parser.add_argument("--files-from", type=Path)
    args = parser.parse_args(argv)
    try:
        config = workflow_config.load()
        root = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
        whole = None
        changed: set[str] = set()
        base = None
        if not args.base:
            whole = "no change base was supplied"
        else:
            try:
                base = _git(root, "rev-parse", "--verify", "--end-of-options", f"{args.base}^{{commit}}").strip()
                changed = set(_git(root, "diff", "--name-only", "--no-renames", "--no-ext-diff", "-z", base,
                                   "--").split("\0")) - {""}
                if args.files_from:
                    changed = _listed(args.files_from)
            except (OSError, UnicodeError):
                whole = "the changed file list could not be read"
            except Unavailable as error:
                whole = str(error)
        print(json.dumps(select(root, config.browser, changed, base=base, whole=whole, words=config.words)))
        return 0
    except (workflow_config.ConfigError, OSError, Unavailable) as error:
        print(f"shipline select browser: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
