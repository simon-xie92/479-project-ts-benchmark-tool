# ts-bench — Human-written vs LLM-generated TypeScript projects

An automated pipeline that measures hand-picked GitHub TypeScript projects (at pinned commits) with the same
toolchain inside Docker, scores them, and compares human vs LLM projects, LLM cohorts, and older vs newer versions.

```
your repos.csv ─▶ check ─▶ run (Docker: install → measure) ─▶ analyze
 (group, cohort,   pre-flight  tsc · ESLint · jscpd · cloc ·    benchmark score, medians, Cliff's δ,
  version, commit)  report     tests + coverage                 Mann-Whitney / Wilcoxon, Holm, figures
        optional discovery helpers: collect ─▶ clone ─▶ provenance ─▶ select
```

## Quick start (you supply the projects)

```bash
pip install -r requirements.txt
(cd tools && npm install)                # once: creates tools/package-lock.json -> commit it
python -m bench build-image              # builds ts-bench:latest (node 20 + pinned tools)
#   (after pulling an update: re-run `npm install` in tools/ so package-lock.json follows package.json)

# 1. your links -> repos.csv   (format below; see data/links.example.txt)
python -m bench import links.txt         # or:  --group llm --cohort llm-2025  for a one-group file
python -m bench check                    # fetches each project, prints a pre-flight report (advisory)
python -m bench pin                      # freezes every row to the exact commit; commit repos.csv to git

# 2. measure
python -m bench run --only OWNER/NAME --skip-tests     # try ONE project first
python -m bench run                      # everything; resumable, finished units are skipped (--force to redo)

# 3. analyse
python -m bench analyze --compare llm-2023 llm-2025       # extra cohort comparison(s) are optional
```

### `links.txt`

One link per line; sections set defaults for the lines below; anything after the URL is optional.

```
[human]
https://github.com/OWNER/old-app                       snapshot_before=2020-12-31
https://github.com/OWNER/mono/tree/main/packages/core  notes="package core only"

[llm cohort=llm-2025]
https://github.com/OWNER/claude-app
git@github.com:OWNER/cursor-app.git
https://github.com/OWNER/evolving/commit/a1b2c3d  cohort=llm-2023 version=early   # same project twice
https://github.com/OWNER/evolving                 cohort=llm-2025 version=late
https://github.com/OWNER/odd-one  human          # a bare human/llm token overrides the section
```

* Accepted links: `https://github.com/o/r[.git]`, `github.com/o/r`, `o/r`, `git@github.com:o/r.git`, and the
  `/tree/<ref>[/<subdir>]`, `/blob/<ref>/<path>`, `/commit/<sha>`, `/releases/tag/<tag>` forms (the ref becomes the
  pinned `commit`, the folder the `subdir`). Other hosts (GitLab, ...) keep their URL.
* Each line needs a group, from a `[human]`/`[llm]` header, a bare token, or `--group`. Keys after the URL are the
  `repos.csv` columns below (`cohort=`, `version=`, `commit=`, `snapshot_before=`, `subdir=`, `notes=`).
* `import` is all-or-nothing: on any error it prints every problem with its line number and writes nothing. It refuses to
  overwrite an existing file unless you pass `--append` (add to it) or `--force`. The same repo twice without distinct
  `version`s is an error.
* `/tree/<branch>/<folder>` is read as branch = first segment; if your branch name contains `/`, fix the row by hand
  (`check` will warn that no package.json was found).
* `pin` records the commit each unpinned row resolves to *today*. Branch links move, so pin before the first full run.

### `data/repos.csv`

| column | required | meaning |
|---|---|---|
| `repo` | yes | `owner/name` on GitHub |
| `group` | yes | `human` or `llm` (your decision; the tool never changes it) |
| `cohort` | no | finer label for comparisons, e.g. `llm-2023`, `llm-2025`. Defaults to `group` |
| `version` | no | label that lets the **same repo appear several times** (e.g. `early`, `late`) |
| `commit` | no | exact SHA / tag to measure. Overrides `snapshot_before` |
| `snapshot_before` | no | measure the last commit before this date (e.g. a pre-LLM snapshot of an old project) |
| `subdir` | no | folder with the package to measure, for monorepos |
| `url` | no | clone URL for non-GitHub repos |
| `notes` | no | free text. Write down *why* you believe a project is human/LLM-written |

Each row is a **unit** = one repo at one pinned commit, kept in `work/trees/<owner>__<name>[@version]` as its
own clone. `check` is advisory: it prints each unit's commit, date, #TS files, #test files, detected test runner and the
share of commits carrying LLM trailers, and warns about things that will bite later (no tests, unsupported runner,
a project labelled `llm` with no LLM evidence in its history, labelled `human` but with LLM trailers, ...).

### Optional: let the tool find candidates (instead of your own links)

`collect` (GitHub search) → `clone` → `provenance` (labels from git-history evidence) → `select -n 10` (size-matched
pairs) produces a `data/repos.csv` for you. You need `GITHUB_TOKEN` only for `collect` (higher rate limit).

## Running in parallel

```bash
python -m bench run --jobs 2 --install-jobs 4
python -m bench status          # pending / installing / measuring / done / failed / interrupted
tail -f results/<unit>/measure.log
python -m bench stop            # kill leftover containers (e.g. from an old Ctrl-C)
```

* **Two stages.** Installs are network-bound (`--install-jobs`, default 4); measuring is CPU-bound (`--jobs`, default 1).
  A project enters the measure queue the moment its install finishes, so the CPUs never wait for downloads.
* **Resources are split, not multiplied.** Each measuring container gets `Docker's CPUs / --jobs` CPUs and ~85 % of
  Docker's memory divided by `--jobs` (override with `--cpus`, `--memory`). `run` prints the plan and warns when
  `jobs x cpus` exceeds what Docker has. On Docker Desktop this is the VM's allowance (Settings → Resources), not your machine's.
* **Contention:** coverage numbers do not depend on timing, but a starved container is slower and more likely to hit the
  per-step time limits (30 min for tests) or be OOM-killed. Keep `jobs x cpus` ≤ physical cores. `summary.csv` records
  `run_jobs` and `run_cpus` so you can see how each unit was run.
* **Failures are visible and retried.** A failed unit prints the reason (timeout, "exit 137: probably out of memory", the last
  log lines) and is retried on the next `run`; finished units are skipped (`--force` redoes them). One unit failing or
  raising never stops the others.
* **Ctrl-C is safe.** Running containers are killed (they use `--init`, so signals work), interrupted units leave no result and
  are resumed next time.

## When installs fail

`python -m bench installs` reads every unit's recorded install errors and prints, per unit, the **cause** and the offending
line, then a summary: counts per cause with advice, and the **success rate per group**. Run it after the first batch.

Install strategy per project (`bench/container_measure.py::install_attempts`), strictest first, stopping at the first success:

| package manager | attempts |
|---|---|
| npm | `npm ci` (or `install` without a lockfile) → `install --legacy-peer-deps` → same with `--ignore-scripts` |
| pnpm | `--frozen-lockfile` → `--no-frozen-lockfile` → with `--ignore-scripts` → npm fallbacks |
| Yarn 1 | frozen → plain (both with `--ignore-engines`) → `--ignore-scripts` → npm fallbacks |
| Yarn Berry (2+) | `--immutable` → mutable → `--mode=skip-build` → npm fallbacks; `nodeLinker` forced to `node-modules` |

Pinned `packageManager` versions (pnpm, Yarn Berry) are fetched with corepack during the install phase and reused offline later.
An install that only works with scripts skipped is recorded as `ok_no_scripts` (`scripts_skipped=true`): tsc, ESLint, complexity
and duplication are still valid, tests may not run. `install_status` and `install_pm` are in `summary.csv`.

| cause shown by `installs` | typical reason | what to do |
|---|---|---|
| `native_build` | node-gyp module (node-sass, old sqlite3/bcrypt/canvas) can't compile on Node 20; common for **pre-2021 snapshots** | newer snapshot / HEAD for that project, or keep it for static metrics only |
| `private_or_missing_package`, `git_dependency` | dependency is private, unpublished, or fetched over SSH | not fixable: replace the project |
| `unsupported_protocol` | `workspace:` deps installed with npm: the project's own package manager didn't work | check `subdir`, lockfile, `install.json` |
| `engine_or_pm_mismatch` | needs a Node/pm version the image lacks (Node 20, npm 10, pnpm 9, Yarn 1) | see below |
| `lockfile_out_of_sync`, `peer_dependency_conflict` | drift between lockfile and package.json | usually handled by the fallbacks; read the detail line if it still fails |
| `network`, `disk_full`, `out_of_memory`, `timeout` | environment | re-run (failed units are retried), `docker system prune`, `--memory`, `--install-timeout` |

**Two things to decide for the study, not just the tooling.** (1) The image has a single Node version (20). Projects from
before ~2021 often need Node 12-16, so pre-2021 *snapshots* fail far more often than their current HEAD would; the tools
themselves (ESLint 9, c8) require Node 18+, so a per-project Node version would also mean running tools and project
under different Node binaries. If the human group fails much more than the LLM group, the surviving human sample is biased
toward well-maintained projects: report the success rate per group (the `installs` summary prints it) and say so. (2) A
`prepare`/`postinstall` that builds the project fails when the code doesn't compile, so "install failed" can secretly mean
"has compile errors". The `--ignore-scripts` last resort exists to keep those two apart.

## Troubleshooting

**`python -m bench status`** shows every unit's state and, for failures, the reason.
**`python -m bench installs`** explains install failures: cause per unit, a summary, and the install success rate per group
(if human and LLM projects fail at different rates, your surviving sample is biased: report it).

### Installs fail

Installs try strategies in order and stop at the first that works: the project's own package manager with its lockfile
(npm / pnpm / Yarn 1 / Yarn Berry; pinned versions from the `packageManager` field are fetched through corepack), then without
the frozen lockfile (`--legacy-peer-deps`, `--ignore-engines`), then **with lifecycle scripts skipped**. A project that installs
only that way gets `install_status = ok_no_scripts`: tsc, ESLint, complexity and duplication are still valid, the tests may not run.
Skipping scripts matters because a `prepare`/`postinstall` that builds the project would otherwise turn "does not compile"
into "cannot be measured".

| cause (`installs`) | usual reason | what to do |
|---|---|---|
| `native_build` | native module (node-sass, old sqlite3/bcrypt/canvas) will not build on Node 20; typical for **pre-2021 snapshots** | choose a later snapshot or HEAD, or accept static metrics only |
| `git_dependency`, `private_or_missing_package` | dependency over SSH, private, unpublished or deleted | not fixable: replace the project |
| `unsupported_protocol` | `workspace:` deps in a yarn/pnpm monorepo | check `subdir` and the lockfile |
| `engine_or_pm_mismatch` | needs another Node / package-manager version | the image has Node 20, npm 10, pnpm 9, Yarn 1 (+ corepack) |
| `lockfile_out_of_sync`, `peer_dependency_conflict` | sloppy lockfiles; usually rescued by the fallbacks | see the detail line |
| `network`, `disk_full`, `out_of_memory`, `timeout` | environment | re-run, `docker system prune`, raise `--memory` / `--install-timeout` |

### `result.json` says `container_failed`

The measuring container died before finishing. The stub now says why and keeps what was already measured:

* `reason`: e.g. `OUT OF MEMORY while running tests (confirmed by Docker)`; `died_during`: the step that was running;
  `oom_killed`: Docker's own verdict (it is read with `docker inspect`, which is why containers are no longer started with `--rm`).
* Everything measured *before* the failure is in the stub (`loc`, `tsc`, `eslint`, ... ) and flows into `summary.csv`
  (`run_status = container_failed`, `died_during`); only the later steps are missing. The unit is retried on the next `run`.
* `results/<unit>/measure.log`, `measure.container.json`, `result.partial.json` (while running) have the details.

Most likely cause is memory: a container limited with `--cpus` still *sees every host core*, so test runners start
(cores - 1) workers. For plain `jest` scripts the pipeline appends `--maxWorkers=<cpus>` (and sets `VITEST_MAX_FORKS` for Vitest); other runners are not capped.
If `died_during` is `tests` and `oom_killed` is true: raise `--memory` or lower `--jobs`.

### Coverage is missing (`cov_status` is not `ok`)

`cov_reason` (and `result.json` → `tests.log_tail`, `tests.command`) say why:

| `cov_reason` / `cov_status` | meaning | what to do |
|---|---|---|
| `no coverage-summary.json was produced (tests: fail)` | the test run died before reporting (config error, a build step the tests need, something that needs the network) | read `tests.log_tail`; the project may simply not run offline |
| `jest: cannot append coverage flags to the test script ...` | the `test` script chains several commands and there is no local `jest` binary | rare; check `node_modules/.bin` and the install log |
| `vitest: @vitest/coverage-v8 is not installed` | the install phase could not add it | see `install.json` → `coverage_provider.error` |
| `no_ts_files` | the report has no production `.ts` files: tests run compiled JS without source maps | fix needs a build with source maps; usually drop the project |
| `skipped` | no `test` script, or run with `--skip-tests` | none |

Tests that *fail* still produce coverage (`tests_status = fail`, coverage present): decide in your analysis whether to include them.

## Comparing older vs newer versions of LLM projects

"Older vs newer" can mean two different studies; the pipeline supports both and they can be combined.

**A. The same project at two points in time** (does LLM-generated code degrade or improve as the project grows?)
Add the repo twice with different `version`s and pin them with `commit` (or leave `late` blank for the latest).
`analyze` pairs them by repo and runs a **paired** comparison (newer minus older, Wilcoxon signed-rank) →
`stats_versions.csv`, `figures/versions.png`. Needs ≥ 6 projects with two versions for any chance of p < 0.05
(with 5 pairs the smallest possible exact p is 0.0625), so aim for 8–10.

**B. Older-generation vs newer-generation LLM projects** (e.g. ChatGPT-3.5-era vs agentic-Claude-era)
Give projects a `cohort` (`llm-2023`, `llm-2025`) and run `analyze --compare llm-2023 llm-2025`
(independent groups, Mann-Whitney) → `stats_llm-2023_vs_llm-2025.csv`. Decide cohort boundaries by evidence (commit
date range, README statements, trailers naming a tool), write the reasoning in `notes`, and fix the rule *before*
looking at results.

Confounds to discuss: later versions are bigger (the per-KLOC metrics help; `src_loc` and `age_days` are in the
comparison tables so you can see imbalance), later versions of an "LLM project" contain more human edits
(`llm_share` = share of commits with LLM trailers is recorded per unit in `summary.csv`), and "model generation"
is confounded with tooling (chat copy-paste vs agentic IDEs).

## Benchmark score (one number per project)

Yes, but treat it as a *summary device*, not a finding. `bench/score.py`:

1. Each metric → **percentile score** vs. the pool of all measured units: "% of the pool that is at least as bad as
   this project" (ties share the best score, so everyone with 0 compile errors gets 100). Used instead of raw
   min-max because the metrics have different scales and heavy tails.
2. Metrics → four **dimension scores** (0–100, higher is better):
   `compilation` (tsc errors/KLOC without "cannot find module"-style environment errors),
   `quality` (ESLint lint + SonarJS smells per KLOC),
   `maintainability` (mean cyclomatic complexity, share of functions with CC > 10, duplicated-lines %),
    `tests` (mean of statement, branch and function coverage). Comment ratio is deliberately not scored (more comments ≠ better code).
3. Two composites: `score_static` (first three dimensions; every installed project) and `score_full` (all four;
   only where coverage was collected). No imputation: a missing dimension means no composite, because missing coverage
   is not random (it depends on the test setup). Compare projects only within the same composite.
4. Weights default to 1/1/1/1 (`analyze --weights compilation=1,quality=1,maintainability=1,tests=2`). They are
   arbitrary, so `analyze` also draws 1000 random weightings and reports (`weight_sensitivity_*.csv`) the
   share of weightings under which each group scores higher. **If that share is ~1.0 the conclusion does not
   depend on the weights; if it is ~0.5 it does, and you should say so.**

Caveats to state in the report: scores are relative to the pool (adding or removing projects changes them, so freeze
the pool before reporting); projects whose dependencies failed to install are not scored; a composite hides trade-offs
(a project can score 70 by being average everywhere or by being perfect on one dimension and poor on another), so always
show the four dimension scores (`figures/scores.png`, `scores_*.csv`) next to it; choose the weights *before* looking
at results.

## Reading the results

**A blank cell means "not measured", never zero.** Raw metrics: lower is better, except `comment_ratio`, `test_to_src_loc`
and everything `cov_*`/`s_*`/`score_*`. `*_per_kloc` = per 1000 lines of TypeScript code (source + tests, as cloc counts them).

`summary.csv` (one row per unit)

| columns | meaning |
|---|---|
| `slug` `repo` `group` `cohort` `version` `basis` | identity: unit id (`owner__name[@version]`), repo, human/llm, finer cohort, version label, how it was labelled (blank for hand-made lists) |
| `commit` `commit_date` `age_days` `llm_share` | measured commit, its date, days since the project's first commit, share of commits up to it with LLM trailers (0-1) |
| `install_ok` `install_status` `install_pm` `tsc_status` `tests_status` `test_runner` `run_status` `died_during` `run_jobs` `run_cpus` | pipeline health and how it was run. `install_ok` is true for `ok` and `ok_no_scripts` installs; false gets no score. `run_status` = `complete` or `container_failed`/`container_timeout` (partial data, `died_during` names the step) |
| `src_loc` `test_loc` `src_files` `test_files` `test_to_src_loc` `comment_ratio` | size and structure (TS only, `.d.ts` excluded); `comment_ratio` = comment lines / code lines in source files |
| `tsc_clean` `tsc_errors` `tsc_errors_per_kloc` `tsc_strict` | compilation: zero errors?, count, density, whether `strict` is on |
| `tsc_env_suspect` `tsc_errors_excl_env_per_kloc` | errors of the "cannot find module/types" kind (likely a missing dependency, not a type error) and the density without them |
| `eslint_total` `eslint_errors` `eslint_warnings` `eslint_fatal` | uniform ESLint run over all TS files incl. tests; `fatal` = files that failed to parse |
| `eslint_per_kloc` `eslint_sonarjs` `eslint_smells_per_kloc` `eslint_lint_per_kloc` | total density; SonarJS code-smell count and density; density of all other violations (the two are disjoint) |
| `functions` `cyc_mean` `cyc_median` `cyc_p90` `cyc_max` `cyc_share_gt10` | cyclomatic complexity per function, production code only; `cyc_share_gt10` = fraction of functions above 10 |
| `dup_pct_lines` `dup_pct_tokens` `dup_clones` | jscpd duplication in production code (min 50 tokens / 5 lines) |
| `cov_status` `cov_engine` `cov_reason` | whether coverage was collected (`ok`, `no_data`, `no_ts_files`, `skipped`), with which engine (`istanbul` = Jest, `v8` = Vitest, `c8` = everything else) and, if not, why |
| `cov_statements` `cov_branches` `cov_functions` `cov_lines` | coverage of production TypeScript, in %, from ONE run of the test suite. Blank = nothing to count (e.g. no branches) or not collected |
| `cov_files` `cov_files_uncovered` `cov_files_fraction` | files in the coverage report, how many of them have 0 % statements, and the share of the project's production files the report knows about (low = files never loaded by a test are missing, inflating coverage) |
| `s_compilation` `s_quality` `s_maintainability` `s_tests` `score_static` `score_full` | benchmark scores 0-100, **higher is better** (see Benchmark score) |

`stats_<A>_vs_<B>.csv` / `scores_<A>_vs_<B>.csv`: `metric`; `n_A`, `n_B` (units with a value); `median_A`, `median_B`;
`cliffs_delta` (-1..1, **positive = B tends to be larger**; |d| < .15 negligible, < .33 small, < .47 medium, else large);
`effect` (that label); `p_mwu` (Mann-Whitney, uncorrected); `p_holm` (corrected across the metrics in the file, quote this one).
The `tsc_clean_share` row holds the share of projects compiling cleanly in the median columns and the Fisher p in `effect`.

`weight_sensitivity_*.csv`: `score`; `n_A`, `n_B`; `delta_equal_weights` (Cliff's delta with equal weights); `delta_min/median/max`
over 1000 random weightings; `share_B_higher`, `share_A_higher` (fraction of weightings favouring each side; near 1.0 = robust);
`rank_corr` (how similar random-weight rankings are to the equal-weight one).

`stats_versions.csv` (same project, older vs newer): `metric`, `n_pairs`, `median_old`, `median_new`, `median_diff` (new - old),
`share_newer_higher`, `p_wilcoxon`, `p_holm`.

## What is measured (your proposal table → implementation)

| Dimension | Tool | Fields in `result.json` / `summary.csv` |
|---|---|---|
| Compilation | `tsc --noEmit` (project's own tsc + tsconfig; bundled TS 5.6 if absent) | `tsc.errors`, `by_category` (syntax/semantic/strictness/config), `env_suspect_errors`, `clean`, `strict` |
| Code quality | ESLint 9 + typescript-eslint + eslint-plugin-sonarjs, one uniform config | `eslint.errors/warnings`, `by_plugin`, `top_rules`, `fatal_parse_errors`; `eslint_lint_per_kloc` / `eslint_smells_per_kloc` in summary |
| Maintainability | ESLint `complexity` rule (cyclomatic, per function) · jscpd (duplication) · cloc (comment ratio) | `eslint.cyclomatic.{mean,median,p90,max,share_gt10}`, `duplication.pct_lines/pct_tokens/clones`, `loc.comment_ratio` |
| Structural testability | cloc test vs source split | `loc.test_to_src_loc`, `loc.test_files` |
| Test coverage | one test run with coverage on: Jest's built-in Istanbul, Vitest's built-in V8, c8 (V8) for everything else | `coverage.statements_pct`, `branches_pct`, `functions_pct`, `lines_pct`, `files_reported`, `engine` |

Coverage totals are recomputed from the per-file report over **production TypeScript files only** (tests, `.d.ts`, JS config
files, `node_modules` and other packages of a monorepo are excluded), so every project is counted the same way.

## Decisions you should know about (and may want to overrule)

1. **SonarQube is replaced by jscpd + ESLint + cloc.** SonarQube needs a running server, tokens and
   a per-project scan, and its Community edition has no CLI-only mode — painful to automate and to
   reproduce for 20 repos. jscpd gives duplication %, ESLint's `complexity` rule gives per-function
   cyclomatic complexity, `eslint-plugin-sonarjs` brings SonarQube's own smell rules, cloc gives the
   comment ratio. If your supervisor insists on SonarQube, run `sonarqube:community` in Docker, scan with
   `sonar-scanner`, and read `ncloc, complexity, cognitive_complexity, duplicated_lines_density,
   comment_lines_density, code_smells` from `/api/measures/component` — it slots in as one more step in
   `container_measure.py`.
2. **"LLM-generated" should rest on evidence, not just dates** (applies to `provenance`/`check`). A 2024 repo is usually still human-written.
   `provenance` labels `llm` only if ≥50 % of commits carry an LLM trailer (`Co-Authored-By: Claude`,
   "Generated with Claude Code", Copilot/aider/Cursor markers). Repos with weaker evidence (e.g. just a
   `CLAUDE.md`) become `mixed`. Your proposal's date-only fallback exists as `--allow-date-only-llm`;
   those repos get `basis=date-only` so you can drop them in a sensitivity analysis.
3. **Pre-2021 repos can be contaminated by later AI edits.** They are excluded unless you pin them with
   `snapshot_before` (e.g. `collect --snapshot-before 2021-01-01`), which checks out the last commit before
   that date. Trade-off: old snapshots have rotting dependencies, so more installs fail.
4. **Two-phase containers.** `install` has network; `measure` runs with `--network none` so tests behave
   deterministically and untrusted repo code can't phone home. Resource limits: 8 GB, 4 CPUs, pids cap.
5. **Coverage instead of mutation testing.** One test run per project (cheap, no sampling or time-boxing). Three engines, because
   plain `c8` around the test command cannot see code that Jest and Vitest run in a sandbox: Jest → its built-in Istanbul
   instrumentation; Vitest → its built-in V8 provider (`@vitest/coverage-v8`, fetched in the install phase because the measure
   phase is offline); everything else (mocha, jasmine, node:test, ava, tap, unknown) → c8 around `npm test`. The project's own
   coverage thresholds are neutralised so they cannot turn passing tests into failures, and files that no test loads are
   included (as 0 %) so coverage is not inflated. Tests that fail still produce coverage; `tests_status` records the failure.
6. **ESLint ignores each repo's own config and inline `eslint-disable`s**, so counts are comparable.
   Type-aware rules are off (they need a working program per repo).

## Threats to validity (put these in your report)

* **n ≈ 10 per group**: use medians + Cliff's δ; p-values are descriptive. Holm correction is applied.
* **Environment noise in `tsc`**: a failed install produces hundreds of "cannot find module" errors.
  `tsc_env_suspect` / `tsc_errors_excl_env_per_kloc` separate these; also filter on `install_ok`.
* **tsc version**: using each project's own TypeScript measures "compiles as its authors intended"; a fixed
  version would be more comparable but fails old projects. `tsc.version` / `tsc.source` are recorded.
* **Survivorship**: repos that don't install or whose coverage cannot be collected yield no coverage score. Expect some to drop out
  (I can't tell you how many until you run it); `analyze` prints per-group counts. Better to over-collect candidates (100+ per group)
  and *pre-filter* on "installs and coverage is collected" than to discover this on the final 20.
* **Coverage is not test quality.** It tells you which code the tests execute, not whether they would notice a bug (that is what
  mutation testing measured). Say so, and don't over-read small differences.
* **Engines differ.** Istanbul (Jest), V8 (Vitest) and c8 agree on what ran but count branches differently, so `cov_engine` is recorded and
  `analyze` warns when a comparison mixes engines. Where it matters, compare within one engine.
* **Source maps.** V8-based engines map compiled code back to `.ts` through source maps; a project whose tests run compiled JS without them
  reports `no_ts_files`, not a wrong number.
* **Confounders**: project size, domain, popularity and author experience differ between eras; size is
  matched, the rest is not. Say so.
* **Provenance is probabilistic**: trailers prove LLM involvement, their absence doesn't prove its absence.
* `cognitive complexity`, type-aware lint rules and the repos' own `build` scripts are not measured.

## Layout

```
bench/parsers.py            pure parsing of tool output (all unit-tested)
bench/container_measure.py  runs inside Docker: install + tsc/ESLint/jscpd/cloc/tests+coverage
bench/installdiag.py        classifies install failures (`bench installs`)
bench/runner.py             per-unit clones, docker, parallel scheduler     bench/provenance.py  evidence, check, matching
bench/importer.py           link list -> repos.csv
bench/installdiag.py        why did installs fail?
bench/score.py              benchmark score + weight sensitivity       bench/analyze.py     stats, versions, plots
bench/stats_util.py         Cliff's delta, Holm                        bench/collect.py     GitHub search (optional)
docker/Dockerfile · tools/{package.json,eslint.config.mjs}             tests/
```

Per unit in `results/<unit>/`: `install.log`, `measure.log`, `state.json`. Outputs in `results/`: `summary.csv` (one row per unit, incl. scores), `stats_<a>_vs_<b>.csv`, `scores_<a>_vs_<b>.csv`,
`weight_sensitivity_<a>_vs_<b>.csv`, `stats_versions.csv`, `figures/{metrics,scores,versions}.png`. Raw artefacts per unit
live in `results/<unit>/` (`tsc_output.txt`, `eslint_raw.json`, `jscpd/`, `coverage/coverage-summary.json`,
`result.json`, `meta.json` with commit SHA/date and provenance evidence).

Run the tests: `python -m unittest discover -s tests -v`
