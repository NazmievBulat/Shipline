# Test and job selection

Configure the built-in selectors in your repository's `shipline.json`. Each selector takes
a Git base and compares it with the checkout, or accepts the runner's list of changed files
with `--files-from`. The file list contains checkout-relative paths, one per line or separated
by NUL bytes. For CI's tested PR merge, use its first parent as the base and check out enough
history to read that parent. Include both sides of renames in a supplied list.

```sh
shipline select go HEAD^1
shipline select ts HEAD^1
shipline select data HEAD^1
```

These commands return one JSON object with `whole`, `tests`, `total` and `reasons`. Run the
regular whole suite when `whole` is true. Otherwise pass the selected entries to its runner.
An empty selection with `whole: false` needs no tests. Main, manual workflows, unreadable
graphs, and changes the selector cannot place run whole. A source that no test imports, such as
an app entry point the browser specs reach only through the running app, also runs whole. So
does a commit whose message has the line `Workflow-Whole-Suites: true`; in a pull request's
merge checkout (a `pull_request` run whose first parent is the base), the pull request
head's message counts as well. An unavailable inventory can
produce a total of zero with `whole: true`.

### Go

Set `go.module` to the module directory relative to the checkout, or `.` for a root module.
Set `go.whole` to checkout-relative path globs for shared test helpers and setup files.
A change to any `go.mod`, `go.sum`, `go.work` or `go.work.sum` in the checkout runs the suite
whole, as a nested module or a workspace can change what the module builds. The selector uses
`go list -deps -test` to find packages and follow imports, including test imports and
embedded files. Each selected package is written as a `go test` argument relative to
the module, such as `./internal/catalog`, or `.` for the module's root package.

Provide the Go toolchain and dependency cache used by CI. A module with a tracked
`vendor/modules.txt` is read from its vendor folder instead. Selection uses the current
platform and default build tags with workspace mode disabled. Use a whole-suite setup
rule for jobs that need different build constraints, or use path inputs for those jobs.

### TypeScript

Set `ts.roots` to the source and test directories and `ts.tsconfig` to the project config.
Use `ts.tests` to supply checkout-relative spec and test globs. Its default discovers
`*.test` and `*.spec` files with `.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs` or
`.cjs` extensions. A test that `ts.tests` names outside `ts.roots` is in no graph, so it
makes the suite whole. A job may name its specs in its `ts` input by its runner's own
convention, such as Cypress's `*.cy.ts`, Jest's `__tests__` folders or `*.e2e.ts`. The graph
reads each such script, inside the roots or outside them, as that job's spec: a change the
spec imports, directly or in turn, runs the job. A matched script that a source other than a
test or spec imports, such as an app component under a folder glob, still runs its job, but
does not count as a test importing it: a module only the app imports runs whole, as the
browser specs reach it through the running app. `shipline select ts` never returns those
specs, since a suite's runner
takes only the tests `ts.tests` names, and a spec the graph cannot read makes only the matrix
whole. A file a job's `ts` input names that looks like a test (by `ts.tests` or by those
default names) but is not one of the graph's tests, outside the roots or left out of
`ts.tests`, or a spec the graph cannot read, makes the matrix whole: no change would reach
it. Such a spec is a `.feature`, `.vue` or `.svelte` file and the like, a file named as a spec
(`*.test.html`, `*.cy.*`, `*.e2e.*`, `*.stories.*`), or a file whose suffix the job's glob
names, such as `*.html`. Declarations and other files a glob matches, such as fixtures,
snapshots and pages, are not specs.
Give each job `ts` globs that match only the tests it runs, such as `web/src/**/*.test.ts`,
and use `paths` for a job that only reads files, such as a linter. Put test runner
configs, global fixtures and other implicit inputs in `ts.whole`. TS config chain changes,
dependency manifests and global source files cause whole runs, and so does every module that
setup, a `ts.whole` file or a global source imports, directly or in turn, or that a `ts.whole`
file names by its path, such as a test config's `globalSetup`. A `ts.whole` script is read
wherever it is, inside the roots or not, such as a Vitest setup file beside them or a Cypress
support file, and so is a script a `ts.whole` file names as a runner resolves the name, such
as the `setupFiles` of a test config, other than a test or spec: by its file name, without its
extension or with another script extension (`./test/setup.js` for `setup.ts`), by its folder
for the folder's `index` script or Jest preset, by a package's folder or package name for the
entry its `package.json` names, or as the runner's own folder (`<rootDir>`). A runner config
such a file names, such as a shared base config or a preset, names more in turn, and so does a
module such a config imports by a relative path, such as shared options. Such a name may
also match an unrelated script of the same name, which then counts as setup too: a wider run,
never a narrower one. If one cannot be read, the selection
runs whole. A package manifest or lockfile
outside the roots, such as a workspace package's `package.json`, is an input of every file
the graph holds below it, since it decides which file an import of that package runs.

Provide Node.js and the project's TypeScript compiler version in the trusted runner setup.
Shipline finds the compiler from `tsc` on `PATH` or from the absolute `typescript.js` entry point
named by `SHIPLINE_TYPESCRIPT`. Install the dependencies needed to resolve imports. Shipline
uses TypeScript's resolver with the project's path aliases and follows static imports,
re-exports, literal dynamic imports, `require` and `require.resolve`, and the module named by
a Jest or Vitest loader such as `vi.mock`, `vi.importActual` or `jest.requireActual`, also
when it names its module with `import()`. A manual mock in a `__mocks__` folder under the
roots replaces a module for every spec that mocks it, so a change to one runs the suite whole.
Put a `__mocks__` folder outside the roots, such as Jest's mocks beside `node_modules`, in
`ts.whole`, so the modules its mocks import count as setup.

A relative import of a tracked raster image, font, media, `.txt` or `.csv` file is an edge to
that file, also when a declaration file such as `a.module.css.d.ts` types it. A relative import of a stylesheet (`.css`, `.scss`, `.sass`, `.less`) is an edge
too, and the stylesheet's own references are edges in turn. Those references are `url()`,
`@import`, `@use`, `@forward`, `@plugin`, `@require`, `@config`, `@reference`, `@source`, and
`from` in `composes` and `@value`. Sass partials, import-only files and index files count. The
stylesheet is read with its strings and comments, so a comment cannot hide a reference. In
the indented `.sass` syntax a comment that starts a line runs through the lines indented under
it. Strings in `@namespace`, `@charset` and Tailwind's `theme()` name no file. An SVG is an edge if it refers only to
its own fragments or to inline data.

These run the whole suite:

- a stylesheet reference that is absolute, starts with `~`, or is untracked;
- an unquoted reference, except in `url()` or `from global`, and any interpolation (`#{}`,
  `@{}`);
- a quoted string that no followed reference reads and that looks like a path (a segment beside
  a `/`, or a file extension; a ratio such as `"16/9"` or a lone `"/"` does not) or holds
  `url(`, a loading rule or a loading function, as in Less `~"url(x.png)"`;
- a `/*` comment that does not start a line in `.sass`;
- another loading function, such as `image-set()`, `image()`, `src()`, `data-uri()` or
  `:import()`;
- a backslash escape or a backtick;
- an SVG with an external `href`, `src` or `url()`, an animation that sets `href` or `src`, an
  entity, a character reference, a script or a stylesheet;
- an import of a Vue or Svelte component, which can import anything;
- any other computed or unresolved import.

So do loaders the graph cannot follow:

- `import.meta.glob`, `require.context`, `createRequire`, and `new URL(…, import.meta.url)`;
- a computed member of `require` or `module`, and a member named `require`, such as
  `module.require` or `module["require"]`;
- `eval`, `Function`, `_load`, `Worker`, `SharedWorker` and `importScripts` used as a value:
  called, kept, passed, aliased, extended by a class or reached with `.call`, `.apply` or
  `.bind`, bare or through the global object. Testing one (`typeof`, `!`, a comparison,
  `instanceof`) is safe, as are other members such as `Function.prototype`, a type or
  interface that names one, and a JSX component of the same name. A method of the same name
  on another object, such as `redis.eval` or `this._load`, is not the loader;
- the global object (`globalThis`, `window`, `self`, `global`, `top`, `parent`, `frames`,
  `opener`, `document.defaultView`, `this` outside every function), `module`, `jest` and `vi`
  read by a computed key or a key that names a loader, or kept, passed or aliased as a whole
  value. A spy (`spyOn`, `replaceProperty`) on a key that names no loader, an
  `Object.defineProperty`, `Object.defineProperties` or `Object.assign` whose result is dropped
  or returned from a callback, and a test event (`fireEvent`, `fromEvent`) are safe. A variable
  or import a scope around the use declares, such as `const self = this`, is its own (an import
  of `jest` or `vi` names the framework), and a property, attribute or `declare global` of the
  same name is not the global object;
- a Jest or Vitest loader read as a value, as in `const {requireActual} = jest`;
- a loader or a host object imported or exported under another name, as in
  `import {Worker as W}` or `import e = globalThis.eval`;
- a constructor reached from a value, as in `(() => 0).constructor` or
  `const {constructor: F} = f`, other than `this.constructor` inside a function or class, its
  `name` or a comparison with it;
- an import of `module`, `vm`, `child_process` or `cluster`, which run a file or code by a
  path or text the graph cannot follow, and the same through `process.getBuiltinModule`. A
  framework mock of one runs nothing and is safe;
- `setTimeout` or `setInterval` given code as a string;
- a worker started from anything but a literal path;
- `require` passed around as a value, taken as a parameter, or bound from another value.

A worker started from a literal path is an import, and so is a literal `importScripts`
argument.

JavaScript can reach a loader in ways no static reader lists, and Shipline follows the forms
above. A loader reached through a key computed on an ordinary value, as in `f[key]`, an
aliased timer given a string, or a file run by a third-party package from a path it builds,
is not seen. Declare such inputs as setup, in `ts.whole`, or as data. A JavaScript file that uses `require`,
`exports` or `module.exports` is a CommonJS module, not a global source.

Put framework-specific aliases in the TypeScript config and declare inputs loaded outside
the import graph as setup or data. Run setup using trusted tooling and keep the compiler
installation separate from untrusted checkout contents.

### Data

Set `data.paths` to data globs and `data.schemas` to schemas whose changes require whole
runs. `data.readers` maps a data glob to checkout-relative code and spec globs, useful for
paths constructed at runtime. Shipline also scans every tracked file for the changed file's
path or name, except `shipline.json` and documentation outside the data globs (`.md`,
`.markdown`, `.rst`, `.adoc`, and a `README`, `LICENSE`, `NOTICE`, `CHANGELOG`, `AUTHORS` or
`COPYING` without a suffix). A tracked symbolic link names its target. One pass over each
file records where the basenames of tracked files stand; names it did not record, such as a
deleted file's or one with a space, are searched for in one more pass for each batch of them.

Every file that names a changed data file, or that `data.readers` declares, is a reader, wherever
it is and whether a data glob matches it or not: code, scripts, build files such as a `Makefile`
or `Dockerfile`, compose files, configuration, CI configuration and files of any other kind. The
one exception is plain data that a data glob matches and that `data.readers` does not declare:
JSON (`.json`, `.jsonl`, `.ndjson`, `.json5`, `.jsonc`, `.geojson`), `.csv`, `.tsv`, `.txt`,
`.golden`, `.snap`, `.feature`, images, PDFs and documentation, except build and tool files in
those formats, such as `CMakeLists.txt`, `requirements.txt`, `package.json` or a
`tsconfig.json`, which are readers. Plain data reads nothing. A
plain data file that names another, such as an index of scenarios, passes the change on: the
files that name it become readers of the file it names, and the graph that holds it and the jobs
whose `paths` cover it are reached as well. Any other kind is a reader, so a kind Shipline does
not know can only widen a selection. YAML, TOML and XML are readers, since compose files and
build configuration use them. A file a data glob matches that is not plain data, such as a
loader or a seed script beside its scenarios, is data and a reader at once. Changed itself, it
is placed as code, by its graph and its `paths` jobs, and the files that name it are its
readers. As a reader of another data file it is placed the same way, by its own readers: a
manifest in `testdata` that includes another fixture is placed by the test that reads the
manifest. A CI workflow is a reader even when a data glob matches it.

The scan sees names, not paths built at run time: a reader that lists a folder, as in
`os.ReadDir("../data/scenarios")`, must be declared in `data.readers`, or a change that
another file happens to name is placed by that file alone, and one that a Go package embeds
or a TypeScript module imports is placed by that graph alone. A plain data file that names the
changed file, but that nothing names and no graph or job holds, is a dead end: it is not a
reader, so it does not widen the selection.

A reader named in the source or by an explicit glob feeds into the Go or TypeScript graph.
Each reader counts as if it had changed itself, unless another selector claims it.

One rule decides which selector claims a file, in the suites and in the job matrix alike. A
`.go` file is Go's, and a TypeScript or JavaScript file is TypeScript's, where that selector
is configured and its module or `ts.roots` hold the file. Another selector whose folder
holding the file is nearer, deeper in the checkout, claims it as well if it can load the file:
Go can embed any file, but TypeScript cannot import a Go file. A Go test that reads a file
which a deeper TypeScript root holds, such as `web/static/app.js` under a module at the
checkout root, must declare it in `data.paths` with the test as a reader; if not, the
matrix leaves it to the TypeScript jobs. A file that no language's tree holds is claimed by its
language and by each configured selector whose module or `ts.roots` hold it. So an
SQL seed or a shell script belongs to the module or roots around it, and a JavaScript asset
in the Go module is Go's as well, even under `ts.roots` of `.`. A module at the checkout root
does not claim TypeScript files that `ts.roots` hold, and TypeScript roots inside the module
keep their own TypeScript files.

- A reader that a selector's graph holds selects the tests that import it. If no test
  imports it, that selector runs whole.
- A reader that a selector claims, but that its graph does not hold, runs that selector
  whole. Examples are a script outside `ts.roots`, a Go file outside the module or excluded
  by a build constraint, and an SQL seed inside the module.
- A reader that no selector claims, such as a script outside every module and root, runs
  each suite whole. In the job matrix it must reach a job through `paths`, or the whole
  matrix runs.
- A reader that another selector claims is left to that selector.

In the job matrix, every reader is placed as it would be if it changed alone: it must reach a
job, or the whole matrix runs, and the jobs it reaches run. A change to data therefore never
runs less than a change to one of its readers. A changed file that is not data and that no
selector claims, such as a migration outside every module and root, runs the jobs whose
`paths` match it, or the whole matrix if none do. In the job matrix every changed file that
is not data, and every reader that is not data, is also scanned for readers by name, as data
is, and so are those readers in turn; the jobs they reach run as well. Examples are a CI script
that runs a seed inside the Go module, and a Go test that runs a migration script. Those
readers only add jobs; a reader that is CI configuration adds none and is not followed, and a
reader that is a data schema runs the whole matrix. A Go or TypeScript source that a graph
holds is read wherever a file that imports it is read: a script that bundles an entry point
or checks a package reads every module the entry point or package imports. That language's
own manifest, such as a `package.json` naming `src/index.ts` or a `go.mod`, names the source
without reading it: only the jobs whose `paths` match the manifest run for it. Shared setup
that names a source, such as a `ts.whole` test config naming its global setup module or a
`go.whole` file naming a Go file, reads it: the source runs what the setup runs, in the
matrix and in that setup's suite. So does every module the named file imports, in turn, as
a global setup module's imports run for every spec. A runner config that only mentions a
file, such as a coverage `exclude` naming `src/main.tsx`, cannot be told apart from one that
runs it, so it makes the entry and everything it imports setup. Write such a mention as a
glob, such as `src/main.*`, which names no tracked file. A suite adds, in the same way,
the tests its graph reaches through such readers, such as a test that reads a file another
package embeds, and runs whole for a schema among them. Declare a file that tests read by a folder or a glob as data. A reader that is `shipline.json`, a CI workflow or a data schema runs the
whole matrix. A data file inside a selector's module or roots with no reader in its graph
runs that selector's jobs, as it runs its suite whole.

The suites and the matrix differ in one way. A suite runs whole for any changed file its
graph does not hold, whatever its language, so a Go-only change runs the TypeScript suite
whole. The matrix leaves a file another selector claims to that selector's jobs. If browser
specs run against the server, give the browser job the server's `paths`, or name the
server's image job in its `jobs`.
Several files can share a basename, which can select additional readers. The standalone
`data` command returns reader paths and counts distinct readers across configured data files.

Path globs use the same GitHub path syntax as `hot_paths`. For example, `data/**/*.json`
matches JSON files directly under `data` and in its subdirectories.

Use the selectors as existing server or cloud pre-push commands. For example, point
`commands.server_tests_for_changes` and the Go suite's `cloud_pre_push.suites.server.select`
at `shipline select go`. Set the browser suite's `select` to `shipline select ts`. Keep each
suite's existing `run` command and arrange for it to take the returned package or spec paths.

## Job matrix

In `jobs`, keys are GitHub check names. For sharded jobs use the base name. The planner and
result checks stay outside the matrix. A job or shard can name any of these inputs.

| Key | Input |
| --- | --- |
| `paths` | Checkout path globs. A changed path or a mapped data reader can match. |
| `go` | Globs over affected, module-relative Go package arguments such as `./internal/**`. A glob ending in `/**` also covers its own package, as Go's `./internal/...` does: `./internal/**` covers `./internal`, and `./**` covers the root package `.`. |
| `ts` | Globs over affected, checkout-relative spec paths. |
| `jobs` | Other configured job names. If any shard of a named job is selected, this input is reached. |

Matches are additive. Every Go package or spec a change selects must match a job's `go` or
`ts` input, or the whole matrix runs. A selector whose graph cannot be read runs all of its
jobs for any change. List shard inputs in `shards`, in shard number order. Job-level inputs
apply to every shard. A job can also provide an `image` or `service` label in its matrix row.
Declare all build inputs for each image, including its build context, Dockerfile, lockfiles
and shared layers. The image row is included when a declared input is reached. Use
`jobs` to select consumers after their image or service changes.

```sh
shipline select jobs HEAD^1
shipline select jobs HEAD^1 --github
```

The first command returns JSON with `matrix`, `total` (job and shard rows), `whole`,
`reasons` and `skipped`. Give `matrix` directly to GitHub Actions via `fromJSON`. The
second command writes a `matrix` step output and records the tested commit, tree and
skip reasons as planner notices. One notice lists every skipped row, as a JSON list of
`name` and `reason` entries, so a large matrix stays inside GitHub's per-step annotation
limits. Use this form in the CI planner named by `checks.ci_plan`.
For example, a planner step with ID `select` can export `steps.select.outputs.matrix` as
a job output. The matrix job can then use this configuration.

```yaml
if: needs.plan.outputs.matrix != '{"include":[]}'
needs: plan
strategy:
  matrix: ${{ fromJSON(needs.plan.outputs.matrix) }}
name: ${{ matrix.shard && format('{0} ({1} of {2})', matrix.job, matrix.shard, matrix.shards) || matrix.job }}
```

Use a real PR merge checkout for skip evidence. The gate accepts an omitted or skipped row
as unnecessary only with a corresponding notice on that run's tested tree. A missing row
without evidence cannot complete the matrix proof. A skipped job supplies no passing check
for fixing main or inheriting a result. Main and manual workflows run every configured row.
The gate reads the job layout from `shipline.json` on main. A pull request that changes a
job's shards runs that job by its own layout; every row of that one layout, each passed once,
proves the job. A pull request that removes or renames a job waits for the owner.
A job that `sampled_shards` also samples on pull requests leaves its unsampled rows neither
run nor noted as skipped, so only a run of every shard proves it, such as the gate's
whole-run dispatch; with `whole_on_gate: false` the gate cannot prove it.

Keep the existing suite annotations in the planner alongside the matrix. For example, use
`ci_proof.py notes --whole server_tests` when CI runs the whole server suite, including on
the gate's scratch runs. Use `--none server_tests` when the change needs no server tests.
When CI narrows the tests inside a job or shard, record that suite's actual selection with
the existing `--selected` form.

## Backtest before enabling selection

Fetch main and run the comparison with the proposed config before changing CI. Keep the
full suite or observe the planner output while you gather evidence.

```sh
git fetch origin main
shipline select backtest --merged 8
```

The command uses `origin/main` in first-parent order and GitHub's merged PR associations.
It applies today's config to each historical merge's checkout and compares the merge with
its main parent. If GitHub's PR file list reveals missing paths, the replay uses whole runs.
Each line shows the PR head and selected versus whole counts. Historical dependencies
that cannot be resolved also cause whole selections. Provide the necessary cached Go
modules and TypeScript compiler. Historical code and test commands do not run.

The command audits failing check runs recorded on main's merge commits. It includes
failed attempts that later passed on retry. A failing annotation naming a TypeScript
spec or a package's Go test file identifies the test. CI can alternatively add an annotation
titled `Shipline failing test` with a JSON message such as
`{"selector":"ts","test":"web/specs/catalog.spec.ts","name":"lists items"}`. For Go use the
same package argument returned in `tests`. Put the failing test's name in `name`: a note
without one, wherever it sits, is the same for every failure of its package or spec, so it never
counts as a failure main's parent already showed. A note with a name is that failure by its
selector, test and name alone, however its message is spelled and wherever it sits. The exact check name identifies an omitted matrix row or
a selected image build. Record failing test identifiers for test jobs, including rows
selected by path. Check results identify the main commit they ran on. A failure counts
against a merge only when main's parent did not show it: a failure the same check already
showed in every attempt on the parent is printed as `EARLIER` and charged to no merge. Any other note is
the same failure only when the annotation is the same: its path, lines, columns, title and
message. Another test file of the same Go package, another line or another message is a new
failure. A note that gives only its test file, with no line or a generic message, reads the
same for every failing case of that file, so prefer a named `Shipline failing test` note. Every attempt
on main must have failed and shown that note, and an attempt in a suite with no recorded
branch never shows one: one
the parent passed on a re-run, that another attempt failed without naming, or that a
cancelled attempt left open is still the merge's. Checks on other branches are not main's. GitHub's own note on a failed step, "Process completed
with exit code N." or "Docker run failed with exit code N" at `.github`, names no test and is
not counted. A failure whose check has no passing result
on the parent has no established cause, so a selection that ran it is
`UNVERIFIED` rather than a hit, while one that left it out is still a miss.

Misses print first. Exit status `1` means at least one miss, `2` means the history or
some failure evidence could not be verified, and `0` means no known failure was missed.
Review the counts and map any missed input before turning selection on. A window with no
failure evidence measures potential savings and gives no replay coverage of failing tests.
