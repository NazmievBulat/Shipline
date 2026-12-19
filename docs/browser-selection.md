# Browser spec selection

Browser specs (Playwright, Cypress and the like) do not import the application: they open
addresses. An import graph from the spec files says almost nothing about which screens a spec
tests, so a pull request that changes one screen would run every spec. `shipline select browser`
reads, without running anything of the repository's (but a configured server command), where each spec starts and where the
application can take it from there, and runs only the specs that can reach what changed.

```sh
shipline select browser HEAD^1
shipline select browser origin/main --files-from changed.txt
```

It compares the checkout with the base, or reads the changed files from `--files-from` (one
checkout path per line, or separated by NUL bytes), and prints one JSON object:

```json
{"whole": false, "tests": ["web/e2e/results.spec.ts"], "total": 63,
 "reasons": ["web/src/pages/Results.tsx: held by route /results/:id; 1 spec"]}
```

Run the whole browser suite when `whole` is true. Otherwise pass `tests` to the suite's runner;
an empty list with `whole: false` needs no browser specs. To use it as the browser suite's
selection, set `cloud_pre_push.suites.browser.select` to `shipline select browser`, which reads
`whole` as well as `tests`. A command that passes on the spec list alone would read a `whole`
answer as no specs at all. A spec-side or changed path that cannot be passed to a runner as an
argument (one starting with `-`, or holding a line break) runs the whole suite, and the reason
names it; other tracked names (a screenshot with an unusual space in its name) do not matter.

## Settings

The `browser` key of `shipline.json`:

```json
"browser": {
  "specs": ["web/e2e"],
  "tests": ["web/e2e/**/*.spec.ts"],
  "sources": ["web/src", "web/design", "web/index.html"],
  "shell": "web/index.html",
  "router": "web/src/router.tsx",
  "routes": {"/reports/*": "web/src/reports/index.tsx"},
  "pages": {"/design/*.html": "web/design/*.html"},
  "aliases": {"@/": "web/src/"},
  "whole": ["web/playwright.config.ts", "web/e2e/global-setup.ts"],
  "ignore": ["docs/**", "**/*.md"],
  "texts": {"files": "web/src/locales/*/{namespace}.json", "calls": ["useTranslation"], "default": "common"},
  "server": {"paths": ["server/**"], "command": "tools/shipline/server-specs"}
}
```

| Key | What it names |
| --- | --- |
| `specs` | The folders of the specs and their helpers. Required. |
| `tests` | Globs of the spec files under `specs`. By default the `*.spec`, `*.test` and `*.cy` files of every TypeScript and JavaScript kind (`.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs`, `.cjs`). `total` counts them; with none, the whole suite runs. |
| `sources` | The application's folders and files. Required. Code here that no route or page loads but a test or story loads selects nothing (a component only a unit test imports, say); a test or story file selects nothing; other code that no screen, spec, test or story loads, even through other code, runs the whole suite, since a tool may load it by configuration (`setupProxy.js` and what it imports), and so does code that a configuration module beside the sources loads (`web/vite.config.ts` importing `web/src/dev/proxy.ts`), even when a unit test loads it too: name such files under `whole` or `ignore`. |
| `shell` | The application's entry: its `index.html` or main module. Every route runs inside it. |
| `router` | The file that declares the routes. Shipline reads `path` and `index` keys of route objects (`{path: "/x", element: <X />}`, `lazy: () => import("./X")`, `children`) and `<Route path=... element=...>` elements, with nested paths joined and layout routes passed on to their children. A path may be a string, a constant or an enum member. |
| `routes` | A route table, address pattern to entry module, beside the router or instead of it (file-based routing, a router Shipline cannot read). |
| `pages` | Standalone entry pages: address to entry file. One `*` in both stands for the same text, so `"/design/*.html": "web/design/*.html"` names every design page. An HTML entry loads its scripts, styles and inline module imports. |
| `aliases` | Import prefixes and the checkout paths they stand for, such as `@/` for `web/src/`. A package under `sources` or `specs` is found by the `name` its tracked `package.json` gives, without an alias. Other bare imports are packages, which Shipline does not read: name a package of spec helpers here so its helpers are followed. A bare import shaped like an alias (`@/x`, `~/x`, `#x`, or `components/x` where the checkout has a `components` folder) that no alias names is an unknown import, and so is one of a package that no tracked `package.json` lists when any does (`@app/components/Button` from a `tsconfig.json` path). |
| `whole` | Globs of global setup: a change to one, or to a file one imports (the `baseURL` a `playwright.config.ts` reads from `e2e/env.ts`), runs the whole suite. |
| `ignore` | Globs of files that no spec can depend on. A change to one selects nothing. |
| `texts` | Namespaced texts: `files` is a path pattern holding `{namespace}` once; `calls` are the functions whose first argument names a namespace (a string or a list of strings); `default` is the namespace of a call without one. A module also uses a namespace its keys name (`t("results:title")`) or an `ns` attribute or option gives (`<Trans ns="results">`); an `ns` that is not a string counts as every namespace. An `i18nKey`, an `i18n.t(...)` call or a `t(...)` imported from a package (`import {t} from "i18next"`) whose key names no namespace uses `default`, and with no `default` every namespace. `getFixedT` takes the language first and the namespace second. |
| `server` | `paths` are the server's globs. With `command`, a changed server file adds the specs the command names to the specs that load it (a shared package a screen imports); without it, the whole suite runs. |

Address patterns use `:name` for one segment, `:name?` for an optional one, `$name` and
`[name]` likewise, and `*`, `**`, `$`, `:name*` or `[...name]` for the rest of the address.
Path globs follow the rules of `hot_paths`.

The server command is run in the checkout as `<command> <base> --files-from <file>`. Its
program, the first word with a folder in it, is read from the main checkout as every configured
command's is, so a pull request does not supply it; a command such as `npm run server-specs`
runs what the checkout's own files say. The file lists the changed server files, and the
command answers in the same JSON shape. Its `tests` must be spec files; `whole: true`, a failure, an answer that takes over 120 seconds, or anything else that
cannot be read runs the whole suite.

## Where a spec starts

Shipline follows the code that runs for a spec: the spec file, every helper module it imports
from outside `sources`, and each helper it calls, wherever the helper is kept. Each `goto(...)`
or `visit(...)` call there is a start. Its
address is resolved through the spec's own imports:

- a string: `page.goto("/settings")`;
- a template, each `${...}` part being one path segment: `` page.goto(`/results/${id}`) ``;
- a constant, an enum member, or a `for (const where of [...])` over a list of addresses; a
  value the code writes after declaring it (`start = "/x"`, `urls.push(x)`, `config.start = x`)
  cannot be resolved;
- a Cypress custom command defined on the spec side with `Cypress.Commands.add("name", fn)`:
  `cy.name(...)` runs `fn`;
- a call of a path builder: `page.goto(paths.results(id))`, where `paths.results` returns an
  address, in the application or in the helpers;
- a helper that ends in a `goto` of one of those: `open(page, id)` whose body calls
  `page.goto(paths.results(id))`, or `visit(page, "/settings")` whose body calls
  `page.goto(url)`. Helpers are followed through default arguments, namespace imports
  (`helpers.visit(...)`), page objects (`new AboutPage(page).open()`) and fixtures
  (`test.extend({page: async ({page}, use) => { await page.goto("/") ... }})`).

Code under `specs` that no spec imports is what a runner loads by its configuration, around or
before every spec: a Cypress support file's `beforeEach(() => cy.visit("/settings"))`, a
Playwright set-up project's `page.goto("/settings")`. Its starts are every spec's, what it
imports every spec loads, and a destination there it cannot resolve makes every spec run for
every change.
A call is read alike in every form: `page.goto(...)`, `page.goto?.(...)`, `page["goto"](...)`,
`page!["goto"](...)`, `cy["visit"](...)`, `helpers["visit"](page, ...)`; the same holds for
Cypress commands and package functions below.
`Cypress.Commands.add(...)` defines a command and is followed only where a spec calls it.
`Cypress.Commands.overwrite("visit", ...)` anywhere on the spec side changes where every visit
goes: every spec then runs for every change.

An origin, a query and a fragment are ignored: `http://example-app.localhost/results/7?tab=x`
starts on `/results/:id`. A fragment that holds a path (`/#/settings`, for a hash router) counts
as an address too, and a router's `basename` (in its options or on the shell's router element)
may be left out: with `basename: "/app"`, `/app/settings` starts on `/settings`.

A spec runs for every change, with a reason, when Shipline cannot tell where it starts:

- a destination that cannot be resolved, such as `page.goto(process.env.TARGET)`; the reason
  names the file and line of the `goto`;
- an address that matches no route and no standalone page, or only a catch-all route (`*`,
  or optional segments before one, `/:lang?/*`):
  the catch-all also takes the addresses of routes Shipline cannot read, such as a `basename`
  it cannot read, so a spec for the not-found page runs for every change too. An address under
  a route that no other route takes (`/dashboard/stats` beside `/dashboard`, whose children
  the router does not hold inline: `children: dashboardRoutes`) starts on that route, which
  holds those children;
- no destination at all, as when a spec navigates only by a runner setting;
- a Cypress command that is neither Cypress's own nor a custom command defined on the spec
  side;
- a function from a package, other than the test runner's own, given the page
  (`signIn(page)` from a package of helpers);
- a call by a member that is not a plain string, on the page, `cy`, an import or a
  parameter or a local name whose value cannot be read (`page[method]("/x")`,
  `` cy[`visit`]("/x") ``, `helpers[name](page)`, `p[how](url)` in a helper or after
  `const p = page`), or on a member named `page` or used as a page
  (`this.page[how](url)` in a page object);
- a `goto` or `visit` of the page taken as a value rather than called: `page.goto.call(...)`,
  `.apply(...)`, `.bind(page)`, `(0, page.goto)(...)`, `const {goto} = page`. A type
  (`Parameters<Page["goto"]>`) and a `typeof page.goto` are not values;
- a page address set from the spec side, inside `page.evaluate(...)` or
  `cy.window().then(...)`: `location` set on its own, on a global or on a parameter
  (`w.location = "/x"`); a part of it set (`location.pathname = "/x"`, also with `+=`, `||=`);
  an `href` set on any object (`where.href = "/x"`, for `where = window.location`);
  `location.assign(...)` or `replace(...)`, also on a local name for it; a history push
  called; `navigation.navigate(...)`; `open("/x", "_self")`; the same given to a Cypress
  `invoke` (`its("location").invoke("assign", "/x")`, `invoke("pushState", ...)`,
  `invoke("open", "/x", "_self")`); or any of these in code text given to `evaluate`,
  `addInitScript` or `eval` (`page.evaluate("location.href = '/x'")`, also inside an object
  or template given to it, and any string of a module that gives such a call its code by a
  name, `page.evaluate(code)`). Reading the address
  (`cy.location()`, `location.href === ...`), spying on a push
  (`cy.spy(w.history, "pushState")`), a `URL` object's parts, a local `location` and test
  data (`user.location = "x"`, a `?location=` query) are not writes.

## Where a spec can go

Clicks do not navigate anywhere: links do. From each route a spec starts on, Shipline adds the
routes whose address or path builder the route's modules reference: a `<Link to="/profile">`,
`navigate(paths.settings())`, `href="/about"`, `BASE + "/advanced"`. A relative link
(`<Link to="advanced">`, `"../profile"`) in a `to`, `href` or `pathname`, or as the first
argument of `navigate`, `push`, `replace`, `redirect` or a name given to `useNavigate()`
(`const go = useNavigate(); go("details")`), stands for that path under the route and under
each of its parents; a string or template starting with `./` or `../` counts wherever it is, and a template
(`` `contacts/${id}` ``) counts in those places as a string does. The application shell's references count for
every route, since every screen shows it. And so on, transitively, from each route reached.

- An address matches every route it can stand for. One no route takes reaches each route
  whose address leads it (`/dashboard/stats` reaches `/dashboard`, which may hold unread
  children), and a catch-all route (`*`) stands only for an address no other route takes,
  such as a link to a route the router lacks.
- A link written as a hash address (`href="#/settings"`, for a hash router) is a link to its
  path.
- A member of a path object or menu that holds a spread (`{...base, home: () => "/"}`,
  `[...common, {to: "/about"}]`) is read through the spread; a member Shipline cannot read
  stands for every address the object holds.
- The shell holds the modules it imports, a route's entry included when a shell module other
  than the router imports it (a bar rendering a screen or two): a change there selects every
  spec of the application. The imports of entries by the router, and by the modules the router
  loads on its own (a module of child routes), are the routes'. With a route table and no
  router, only a pattern import of entries (`import.meta.glob("./pages/*.tsx")`) is the
  routes'.
- A route's element may be a component the router file declares itself; the modules it renders,
  through other such components too, are that route's entries.
- The router file's own paths are not references; its links outside its routes (a bar or a
  layout component it declares itself) count for every route, as the shell's do; the router's redirects
  (`<Navigate to="/x" />`) are references of their route.
- A path builder's own text is not a reference: `paths.ts`, imported by a screen for one
  builder, does not make that screen reach every address it defines. An exported address no
  module imports, such as a route's `handle` or `meta`, is read by a framework, and counts as
  a reference of its module.
- A standalone page is reached only by a spec that names its address. Its links into the
  application (`<a href="/settings">`) are followed as starts of the spec; a spec that opens
  only standalone pages with no such link never runs for a file only the application loads.
- A link may be written as markup in a string (`el.innerHTML = '<a href="/settings">'`, a
  lit `` html`...` `` template), quoted or not, with `${...}` parts beside it or in it. A loader or guard the router file declares itself
  (`loader: guard`) is read for its redirects.
- `:id?` and a static segment marked optional (`/en?/settings`) may be left out, and
  `[[...slug]]` stands for the rest of the address or nothing.

## What a change selects

A spec loads its own import closure, the closure of each route it can reach together with the
shell's, and the closure of each standalone page it opens. A changed file selects the specs that
load it:

- A screen selects the specs that start on its route or can navigate there.
- A file only the shell loads selects every spec of the application, and never a spec that only
  opens a standalone page that does not load it.
- A spec selects itself; a helper selects the specs that import it. A deleted or renamed spec
  selects nothing of its own: the runner no longer loads it.
- A text file matching `texts.files` selects the specs that load a module using its namespace,
  or a namespace whose texts nest its own (`"Welcome to $t(common:app)"`), even when one global
  module imports every text file. The namespaces a set-up call lists
  (`i18n.init({ns: ["home", "results"]})`) are loaded, not used, and do not count. A change to a
  namespace the application names as its `fallbackNS`, in any tracked code file (a set-up
  options file beside the sources included), counts every module using any namespace (a
  `fallbackNS` that is not a string or a list of strings counts for every namespace). A spec
  whose closure is open (an import Shipline cannot place) is selected
  too, as it is for a changed module. A namespace no module uses runs the whole suite.
- A server file selects what the server command names, or else the whole suite. With a
  command, the specs whose routes hold the file (a shared package a screen imports) and, where
  an unknown import may name it, the specs whose closures are open run too. Server code under
  `sources` that no screen loads (an API folder beside the screens) is the command's alone: it
  does not run the whole suite as other unloaded code does.
- A text file that a module imports itself selects that module's specs too, and a spec that
  imports it selects itself; a module gathering the files of several namespaces does not count.
- A deleted module selects nothing when a changed module, page or stylesheet (not an ignored
  one) named it at the change base as an import does (its name, or its folder's for an `index`
  module, ending a quoted path: `"./Old"`): the import that loaded it changed too, and that
  file's own change places it. A pattern import (`import.meta.glob("./widgets/*.tsx")`, a
  template `import()`) that named it did not change, so a deleted module it matches selects the
  specs that load the importer. A deleted module no changed file named, or any deleted module
  without a change base, runs the whole suite: a runner or a tool may have loaded it by its
  configuration. Any other deleted file counts as changed, since it may have been read by its
  address or path.
- A module a bundler loads by its address, `new Worker(new URL("./worker.ts", import.meta.url))`,
  counts as imported, and so does what a stylesheet loads: `@import` (each file of a list, and
  with Less options such as `(reference)`), `@use`, `@forward`, a CSS module's
  `composes: x from "./y.css"` and `url(...)`, with or without the extension, a Sass partial (`_name.scss`) or a folder's `index`
  or `_index`. A relative `@import`, `@use` or `@forward` that names no tracked file keeps the
  closure open; a package's (`~x`, or a bare name no file answers) is not read.
- `import.meta.glob(...)`, with type arguments or as `globEager`, loads the files it names; a
  root-absolute pattern (`/src/widgets/*.tsx`) is read from the nearest folder above the
  importer whose files it names.
- `shipline.json`, a CI workflow, a `whole` file, a file outside `sources`, `specs` and
  `server` that no spec loads, a file under `specs` that no spec imports (it may be global
  setup), a non-code file under `sources` that no module imports (a page may fetch it by its
  address) and a router or page that cannot be read run the whole suite.

An import Shipline cannot follow, such as a computed `import(name)`, a missing file, a
pattern import of more than three `*`, `**` or `+`, or a `.vue` or `.svelte` component, keeps that closure open: every file of `sources` may be in it.
A changed source file that no closure holds then selects the specs whose closures are open.
Code that no screen, spec, test or story loads by a known import is placed so only when an
unknown import may name it: a computed one, or one whose last part is its name
(`@/widgets/Widget` for `web/src/widgets/Widget.tsx`); otherwise a tool may load it, and it
runs the whole suite. A deleted module is placed by the change base as above, open closures
or not.

## Reading the reasons

Each changed file gets one reason, in the file's order, followed by one for each spec that runs
for every change:

| Reason | Meaning |
| --- | --- |
| `web/src/pages/Results.tsx: held by route /results/:id; 3 specs` | The route's closure holds the file, and 3 specs can reach that route. |
| `web/src/NavBar.tsx: held by the application shell; 14 specs` | Only the shell holds it: every spec of the application runs. |
| `web/src/components/Button.tsx: held by route /, page /design/buttons.html; 2 specs` | Several routes and pages hold it. |
| `web/e2e/helpers.ts: held by the specs that import it; 2 specs` | A helper. |
| `web/e2e/home.spec.ts: a spec; 1 spec` | The spec itself. |
| `web/src/locales/en/results.json: namespace results, used by 1 module; 3 specs` | Selected by its namespace. |
| `web/src/lib/generated.ts: may be loaded where an import is unknown (web/src/pages/Profile.tsx:1: an import names no tracked file); 1 spec` | An open closure. Make the import followable (an alias, a tracked file) to narrow it. |
| `web/src/components/Unused.tsx: no route, page or spec loads it; 0 specs` | No spec can reach it (only a unit test imports it). When some specs run for every change, the reason adds `beyond the specs that run for every change`. |
| `web/src/pages/Admin.tsx: held by route /admin, which no spec reaches; 0 specs` | A route holds it, but no spec starts on that route or links to it. |
| `web/e2e/old.spec.ts: a deleted spec; 0 specs` | A deleted or renamed spec. |
| `server/results/handler.go: server change, by the server command; 1 spec` | The server command's answer. |
| `web/e2e/broken.spec.ts:4: a goto destination cannot be resolved; web/e2e/broken.spec.ts runs for every change` | Make that address resolvable to narrow the spec. |
| `web/e2e/old.spec.ts: /reports/2020 matches no route or page; web/e2e/old.spec.ts runs for every change` | Add the route to the router or the route table, or fix the address. |
| `web/e2e/admin.spec.ts: /admin/users matches only a catch-all route; web/e2e/admin.spec.ts runs for every change` | Name the route in the route table (`routes`) if the router cannot show it. |
| `web/src/widgets/A.tsx: deleted, and loaded by a pattern import in web/src/pages/Home.tsx; 1 spec` | A deleted module a glob import loaded. |
| `web/src/pages/Old.tsx: deleted, and loaded by web/src/pages/About.tsx, which changed too; 0 specs` | The file that imported it places the change. |
| `web/e2e/login.cy.ts:3: cy.loginAs is a command the selector cannot follow; web/e2e/login.cy.ts runs for every change` | Define the command on the spec side with `Cypress.Commands.add`, or keep the package that defines it under `aliases`. |
| `web/e2e/kit.spec.ts:3: signIn from a package is given the page; web/e2e/kit.spec.ts runs for every change` | Name the package under `aliases` so its helper is read. |
| `web/src/locales/en/home.json: namespace home, used by 1 module, and imported by specs; 2 specs` | A text file a spec imports itself. |
| `web/e2e/api.spec.ts: no goto destination is found; web/e2e/api.spec.ts runs for every change` | Name the package of its helpers under `aliases`, or keep the spec out of `tests`. |

With `whole: true`, the one reason names the file and why it cannot be placed, such as
`web/playwright.config.ts: global setup of the browser suite` or
`web/src/router.tsx:3: a route path cannot be read`.

## Limits

Shipline reads code; it does not run it. Navigation to an address the application computes at
run time (`navigate(location.state.from)`, `window.location.href = next`) is not followed, nor
are addresses read from data files a module fetches (a JSON file it imports is read: every
string in it that is an address counts as a link). Navigation inside `page.evaluate(...)` is
not followed either: a spec that sets the address there runs for every change, as listed
above. Rarer forms are missed: an array pattern (`[location.href] = ["/x"]`),
`Object.assign(location, ...)`, a method of a location reached by a destructured or callback
name or a parameter (`const {location: l} = window; l.assign("/x")`,
`its("location").then((l) => l.assign("/x"))`), and `setAttribute("href", ...)` before a
click. A `location` set on a parameter's data (`user.location = "x"` in a builder) runs its
spec for every change. An `href` set on an object that is not a location (`url.href = "/x"` on a `URL`) runs
its spec for every change. A `${...}`
part of an address stands for one segment even when its value is unknown, so
`` goto(`/${process.env.SLUG}`) `` with a slug holding a `/` is missed. A part that starts an
address (`` `${baseURL}/settings` ``, `` `${pathname}/edit` ``, `location.pathname + "/edit"`)
stands for an origin or any path, so it reaches every route that ends that way. Relative links are read
only in the places named above. A router whose routes are built by a function or spread from
another module is read in part: the routes it cannot read are left to the route that holds
them, or else to the catch-all, and a spec that opens an address only the catch-all matches
runs for every change.
Text calls are found by name only, on their own or on an object (`i18n.getFixedT("en",
"results")`, whose language comes first); a `t` passed in props or by a higher-order
component (`withTranslation("results")`, unless listed in `calls`) names no namespace. Check a selection over
the repository's history with `shipline select backtest`, which replays the last merged pull
requests and reports any spec that failed on the default branch and would have been left out.
