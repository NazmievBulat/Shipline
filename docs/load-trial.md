# Load trial

A repository that merges 20 pull requests an hour puts a load on Shipline that a quiet one
never does: the merge line, the pace of starts and the listing of open pull requests are tried
only at that scale. A load trial tries them before a real repository depends on them. It runs
Shipline as it is, with its real tick, its real merge gate and real CI, on a throwaway
repository, against hundreds of small tickets, with a stand-in in place of the model, and says
whether Shipline merged as fast as the repository needs.

## The rule

A repository moves onto Shipline only in parts, and only after a trial passed at its own scale:
as many tickets as it opens in the time the trial runs, and a target of the merges an hour it
has now. A trial that failed says what held it back; that part is fixed first and the trial run
again.

## What it needs

- The machine Shipline runs on, set up as [`docs/getting-started.md`](getting-started.md) says,
  except Claude Code, which the trial does not call.
- A `gh` login that may create a repository and pull requests in it.
- A throwaway repository: none yet (`--create` makes a private one), an empty one, or one a
  trial seeded before. A repository with any branch at all whose `main` holds no
  `load-trial.json` is refused before anything is written to it, so a trial never opens its
  tickets on a real one. So is a trial's repository seeded for another name than the one given,
  and a name whose `main` on GitHub holds no `load-trial.json`, whatever the checkout's origin.
- Nothing else working on the machine. The machine's memory, the time of its last start and the
  GitHub budget are shared by every installation on it: another repository's starts hold the
  trial's back, and its calls are counted beside the trial's.
- No timer of Shipline's for the trial's repository: the trial runs its own ticks.
- The phone keys, if the machine has them, ring as for any repository: a stand-in that could
  not finish rings the owner's phone, as a blocked session does, and so does a fault the tick
  reports. Remove the keys for the trial to keep it quiet.

## Running it

```sh
shipline load-trial run --create example-owner/load-trial-app \
  --checkout ~/trials/load-trial-app --target-merges-per-hour 20
```

or, on an empty repository made beforehand, `--repository example-owner/load-trial-app` in
place of `--create`. The checkout is cloned when it is missing.

| Option | Default | What it sets |
| --- | --- | --- |
| `--tickets` | 200 | How many tickets the trial opens. |
| `--shared` | 0.1 | The share of tickets that change a shared file instead of one of their own. |
| `--hours` | 2 | How long the ticks run, unless every ticket merged before. |
| `--tick-seconds` | 180 | The time between two ticks, as the timer has it. |
| `--worker-minutes` | 10 | How long a stand-in worker takes before it pushes and marks ready. |
| `--reviewer-minutes` | 5 | How long a stand-in reviewer takes before it waits for CI. |
| `--ci-seconds` | 20 | How long the test job of the quick CI runs; set when the repository is seeded. |
| `--open-seconds` | 3 | The time between two pull requests opened, inside GitHub's limit on creating content. |
| `--poll-seconds` | 60 | How often a stand-in reviewer reads the checks of its head. |
| `--target-merges-per-hour` | none | The merges an hour the run is compared with. |
| `--folder` | `<checkout>/.local/shipline/load-trial-<time>` | Where the notes and the report go. |

`shipline load-trial report <folder> --target-merges-per-hour N` writes the report of a
finished trial again, against another target.

## What it does

1. On a repository with no commit yet it seeds `main`: `load-trial.json`, the mark of a
   trial's repository; a quick CI (`.github/workflows/ci.yml`) with the planner, test and
   result checks the merge gate reads, its test job a `sleep`; a `shipline.json` with the
   session prefix `trial`; and an `AGENTS.md`.
2. It closes the tickets an earlier run left open (pull requests from `ticket/trial-…`
   branches, unmerged; their branches stay): the tick would start them first and they would
   take this run's sessions and merge line. So only one trial runs on a repository at a time.
   It then opens its own: the run's shared files go to `main`, each ticket gets a branch of one
   empty commit and a draft pull request without the label `workflow`, its file under a
   `Files` heading. A shared ticket changes one line of its own in a shared file, between
   lines no ticket changes, so two of them never conflict, yet the tick holds the second back
   while the first is open, as it holds any two tickets that change one file. Each ticket is
   noted in `trial.json` as it opens: a stop (Ctrl-C) while they open still writes a report of
   those opened, and a refusal (GitHub's limit on creating content, past three tries) exits 2
   with them named, for `shipline load-trial report <folder>`.
3. It runs `shipline tick` on the checkout every `--tick-seconds`, with the version of
   Shipline it started with pinned (`SHIPLINE_PIN`) and its stand-in first on the PATH as
   `claude`. The tick starts the tickets at its own pace, starts the sessions, and merges
   through the gate, as for any repository. Only its daily metrics run and daily analyst are
   left out: they are no part of the tickets' load. The caller's own `SHIPLINE_CONFIG`,
   `GH_REPO` and session are not passed on to the tick. The quick CI fetches Shipline's own
   `main` for its planner, not the pinned version: a trial of a change to the CI planner runs
   once that change is on `main`.
4. A stand-in worker waits, changes its ticket's file, pushes and marks the pull request ready,
   then says `worker finished`. A stand-in reviewer waits, then waits for `CI result` on the
   head, publishes a passed round and hands the merge to the tick
   (`shipline merge-when-current --handoff`), then says `review finished`. Each then ends its
   turn through the same `shipline notify` hooks Claude Code runs, so the tick finds it idle as
   it finds a real session, and what the tick types into it starts a turn that ends with the
   same words. The tick's own questions of `claude -p` are answered without a model, and the
   usage figures it reads are the trial's own, at nothing used, marked fixed so that `usage`
   takes them however long a tick runs; the tick gets no Claude sign-in
   (`WORKFLOW_CREDENTIALS` names nothing), so it never reaches the owner's account. What each
   stand-in did goes to
   `events.jsonl`; a stand-in that could not finish says why on its screen and in
   `events.jsonl`, and the tick names it as it names any idle session.
5. It stops when the time is up or no ticket is left open, reads what GitHub holds about the
   run, and writes `report.md` and `report.json` into its folder. Each tick's own output is
   kept in `ticks/`. When GitHub cannot be read at the end, the run says so and exits 2 with
   its notes kept: `shipline load-trial report <folder>` reads GitHub again and writes the
   report.

The sessions still running at the end are stopped with `shipline --repo <checkout> session
stop <name>` (`session list` names them). The repository is deleted by hand once the report
is read.

## What it costs

No model usage: nothing the trial starts calls a model, and nothing reads the owner's
Anthropic account.

GitHub API calls, under the machine's budget:

- the trial's own (`load-trial`): one call a ticket to open it, about one a tick to see which
  are open, and a few to read the results at the end;
- the stand-ins' (`sessions`): two for a worker, and five or more for a reviewer, one each
  `--poll-seconds` while its checks run;
- the tick's and the gate's own, which are what the trial measures.

Opening the tickets takes `--tickets` times `--open-seconds`: 10 minutes for 200. GitHub limits
the content an account creates (about 80 a minute and 500 an hour), so a shorter spacing, or
many tickets, can be throttled; the trial waits and tries again, after looking for a pull
request of that branch first, since a creation that answered with an error may have been made.

CI minutes: each ticket runs the quick CI when it is marked ready, the gate runs it again on its
merge line, and `main` runs its planner and result after each merge. GitHub bills each job by
the started minute, so a ticket costs about 6 to 10 runner minutes, and 200 tickets about 1,200
to 2,000. A private repository spends the account's Actions minutes; a public one spends none.

## Reading the report

- **Merges**: merged tickets an hour over the whole run, and for each half hour. A rate that
  falls in later half hours shows a part that slows down as work piles up.
- **Ready to merged**: from the stand-in worker's ready to the merge, median and worst, and
  the tickets still waiting at the end. A long time here with few tickets started points at the
  merge line, not the starts.
- **Starts**: tickets started (labelled by the tick), workers and reviewers started, each an
  hour, and why starts waited: each ticket's reason as the tick wrote it to `start-status.json`
  on the ticks that wrote it, and the sessions that could not start, as the ticks printed them
  (numbers that change from tick to tick are shown as `N`).
- **Ticks**: how many ran and failed, why they failed (the last line each wrote to standard
  error), and how long they took. A tick that ran for 15 minutes was ended and counts as failed.
- **Merge window**: how many members of the merge line the gate tested at once, lowest and
  highest, and the longest line, for each half hour. A window that stays at 1 means prefixes
  kept failing.
- **GitHub API calls an hour**, by caller, as the machine's GitHub budget counted them, and how
  many calls were throttled.
- **CI**: runs for the run's merges, and runs per merge. Runs that were skipped, as a draft's
  are, are named apart and not counted. A ticket that merged first time takes about two runs:
  its own when it was marked ready, and `main`'s after its merge, with the gate's runs of its
  merge line besides. Well above that means the gate rebuilt its merge line often.
- **Target**: `pass` when the merges an hour met it; `fail` names what held them back: starts
  under the target (with their most frequent reason); workers, reviewers or the merge line
  that still held tickets at the end for longer than their part takes (the stand-ins' minutes
  and two ticks, and for a reviewer or the merge line half an hour more for CI); failed ticks;
  and GitHub's throttling. A run cut short (stopped by hand, killed, or stopped while its
  tickets opened) never passes: only one that kept to its time or merged every ticket can. Nor
  does one whose tickets were closed unmerged (`ended: no ticket left open`), as by hand or by a
  second run on the repository.
  Starts count only this run's tickets.

`run` and `report` exit 0 on a pass or without a target, 1 on a fail, and 2 when the trial was
refused (a repository that is not a trial's, a checkout with changes of its own, options it
cannot run with) or GitHub could not be read at its end. `run` also exits 2 when GitHub refused
its tickets while they opened; `report` on that folder then reports those opened.
