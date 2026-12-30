# Back-to-code Actions

Reusable composite actions for self-hosted ARC runners. Tool install + dep setup that leans on **download caches**: folders mounted from the host on container runners, and `actions/cache` on runners that have their own cache server and on GitHub-hosted runners.

## Why custom actions?

CI on self-hosted container runners (ARC on k3s, dind mode):
- Persistent host-path volumes for tool-cache, npm, composer, general `.cache`
- tmpfs working dir (RAM-backed, fast I/O)
- Limited network bandwidth

On these runners `actions/cache` would upload to and download from GitHub's cloud. We skip it entirely — package-manager download caches live on the runner node and persist across ephemeral pods. Install times: minutes → seconds.

A VM runner has no folder from the host. A runner that has its own cache server sets `RUNWAY_CACHE_URL`, and there the same actions use `actions/cache` — see [Runners with a cache server](#runners-with-a-cache-server).

## Caching philosophy — download cache, not artifacts

These actions **cache downloads, not build artifacts**. Every job runs a fresh `npm ci` / `composer install` / `pub get`, populated from the warm download cache. We do **not** tar `node_modules` / `vendor` / `.dart_tool` and skip install on cache hit.

Rationale (learned the hard way):
- Postinstall scripts run every job → broken postinstalls surface on the PR that introduces them, not N PRs later when the cache finally misses.
- npm workspaces nesting, transitive version conflicts, and similar lockfile quirks can't produce a partial cached tree — there's nothing to go stale.
- A fresh `npm ci` against a warm `~/.npm` is fast (seconds). The tar-restore savings weren't worth the fragility.

**All workflows must use these actions for dep setup.** Never use `actions/cache`, `actions/setup-node` with `cache: 'npm'`, or manual `npm ci`/`composer install`/`pub get` — go through the composite actions so env + cache paths stay consistent.

## Available actions

### setup-node

Installs Node.js, runs `npm ci` against the `~/.npm` download cache.

```yaml
- uses: Back-to-code/actions/setup-node@v1
```

| Input | Default | Description |
|-------|---------|-------------|
| `node-version` | `22.23.4` | Node.js version |
| `working-directory` | `.` | Directory with `package-lock.json` |

On a runner with a cache server and on a GitHub-hosted fallback runner the download cache comes from `actions/cache` instead of the host volume — see [Runners with a cache server](#runners-with-a-cache-server) and [Runner fallback](#runner-fallback). With a cache server it is restored [once per job](#runners-with-a-cache-server). Note that an exact patch pin absent from that image's tool-cache costs a download on every job; a major-only value like `'22'` resolves to the preinstalled build and costs nothing.

`npm ci` runs every invocation with `--prefer-offline --no-audit --no-fund`:
- `--prefer-offline` skips registry metadata lookups when the warm `~/.npm` cache satisfies the lockfile.
- `--no-audit` skips the audit POST to the registry (audit belongs in a dedicated job, not every install).
- `--no-fund` skips funding output.

Postinstall scripts still run every invocation — the flags only affect network round-trips, not script execution.

### setup-pnpm

Installs Node.js, enables pnpm via corepack, runs `pnpm install --frozen-lockfile --prefer-offline` against the pnpm store.

```yaml
- uses: Back-to-code/actions/setup-pnpm@v3
```

| Input | Default | Description |
|-------|---------|-------------|
| `node-version` | `24.22.1` | Node.js version (same ARC tool-cache note as setup-node) |
| `pnpm-version` | `''` | pnpm version, for repos without a `package.json` `"packageManager"` field. Ignored when that field is present — the project pin always wins |
| `working-directory` | `.` | Directory with `package.json` + `pnpm-lock.yaml` |

pnpm comes from **corepack** (bundled with Node <25; installed from npm on 25+), so its version is whatever `package.json` `"packageManager"` pins (e.g. `"pnpm@9.12.0"`); `pnpm-version` is the fallback for repos without that field — a project pin always wins over it. The content-addressable store is a **host-mounted volume on container runners** (btc-runway `pnpm-store`), set as `store-dir` explicitly because pnpm adopts its default store only when it can hard-link from the checkout, and `_work` is a separate mount — no cache action, exactly like `npm-cache` for setup-node: downloaded once, warm across ephemeral pods. On a runner with a cache server and on a GitHub-hosted fallback the store comes from `actions/cache` instead. `pnpm install --frozen-lockfile --prefer-offline` runs every invocation (the `npm ci --prefer-offline` equivalent — fails if the lockfile is out of date), fast on a warm store; install scripts always execute.

### setup-php

Switches PHP version, runs `composer install` against Composer's download cache (the host-mounted `~/.composer/cache` on container runners, `actions/cache` with a cache server and on GitHub-hosted). With a cache server it also restores [PHPStan and Rector results](#phpstan-and-rector-results).

```yaml
- uses: Back-to-code/actions/setup-php@v1
  with:
    working-directory: apps/api
```

| Input | Default | Description |
|-------|---------|-------------|
| `php-version` | `8.4` | PHP version (must be in runner image) |
| `working-directory` | `.` | Directory with `composer.json` |
| `composer-flags` | `''` | Extra flags for `composer install` |
| `extensions` | Laravel-shaped set | **Hosted only.** Extensions for `shivammathur/setup-php`. Ignored on ARC. |
| `coverage` | `none` | `none`, `pcov`, or `xdebug`. On ARC, anything but `xdebug` unloads the image's always-on xdebug (segfaults deep recursion; pcov stays available). Hosted installs the named driver. |

PHP versions pre-installed via ondrej/php PPA. Action uses `update-alternatives` to switch — no download. Composer runs w/ `XDEBUG_MODE=off` for speed. `composer install` runs every invocation.

The `extensions` input is hosted-only because the ARC image already carries every extension; a GitHub-hosted runner installs only what it is told. `coverage` applies on both runner kinds: declare the driver on coverage and mutation jobs (`xdebug` if the job sets `XDEBUG_MODE=coverage`, `pcov` otherwise) — the default `none` keeps xdebug unloaded on ARC (always-loaded xdebug segfaults deep-recursion workloads like Scramble generation) and skips the ~15s driver install on hosted. See [Runner fallback](#runner-fallback).

### setup-go

Installs Go, caches module downloads locally.

```yaml
- uses: Back-to-code/actions/setup-go@v1
  with:
    go-version: '1.26'
```

| Input | Default | Description |
|-------|---------|-------------|
| `go-version` | `1.26` | Go version |
| `working-directory` | `.` | Directory with `go.sum` |

Disables built-in `actions/setup-go` cache. Caches `~/go/pkg/mod` (download cache of immutable module tarballs — safe to tar), via `local-cache`, or via `actions/cache` with a cache server. The Go build cache (`~/.cache/go-build`) persists via a host-path volume on container runners only; with a cache server it is not cached, so a job compiles from cold. `go mod download` runs every invocation.

### setup-dart

Installs Dart SDK, runs `dart pub get` against the pub download cache: the host-mounted `~/.pub-cache` on container runners; with a cache server, `$PUB_CACHE` (or `~/.pub-cache`) through `actions/cache`.

```yaml
- uses: Back-to-code/actions/setup-dart@v1
```

| Input | Default | Description |
|-------|---------|-------------|
| `sdk` | `stable` | Dart SDK version |
| `working-directory` | `.` | Directory with `pubspec.lock` |

`dart pub get` runs every invocation.

### setup-flutter

Installs Flutter SDK, runs `flutter pub get` against the pub download cache: the host-mounted `~/.pub-cache` on container runners; with a cache server, `$PUB_CACHE` (or `~/.pub-cache`) through `actions/cache`.

```yaml
- uses: Back-to-code/actions/setup-flutter@v1
  with:
    flutter-version: stable
```

| Input | Default | Description |
|-------|---------|-------------|
| `flutter-version` | `stable` | Flutter version |
| `channel` | `stable` | Channel (stable, beta, master) |
| `working-directory` | `.` | Directory with `pubspec.lock` |

`flutter pub get` runs every invocation.

The action downloads the SDK archive itself and fails, before extracting it, unless its sha256 matches the one in Flutter's release list. That list comes from the same host, so this catches a damaged or swapped archive, not a host that serves both wrong. The `master` channel is cloned with git and not checked. Linux runners only.

### codeowner-gate

Enforces code-owner approval on a PR, publishing a `Codeowner gate` commit
status on the PR head SHA. Passes when the PR author is a code owner, or when a
code owner's latest review is an approval — letting owners self-merge while
requiring an owner approval for everyone else (native branch rules can't express
the author bypass). Reads CODEOWNERS from the base ref via the API and never
checks out PR code, so a PR can't edit CODEOWNERS or the gate to forge a pass.

Drive it from its own workflow — the trigger and permissions must live in the
calling repo:

```yaml
name: codeowner-gate
on:
  pull_request_target:
    types: [opened, synchronize, reopened]
  pull_request_review:
    types: [submitted, dismissed]
permissions:
  contents: read
  pull-requests: read
  statuses: write
jobs:
  codeowner-gate:
    if: github.event_name == 'pull_request_target' || github.event.review.state != 'commented'
    concurrency:
      group: codeowner-gate-${{ github.event.pull_request.number }}-${{ github.event_name }}
      cancel-in-progress: true
    runs-on: self-hosted-kata
    timeout-minutes: 5
    steps:
      - uses: Back-to-code/actions/codeowner-gate@v1
```

`pull_request_target` (not `pull_request`) so the gate runs the base branch's
trusted workflow + action with a writable token. No inputs — the status context
is fixed to `Codeowner gate` to match the org `protect-internal` ruleset's
required check. Owner matching is global (any `@login` in CODEOWNERS), not
path-scoped.

Concurrency is set on the job, keyed per event, so a review run can never cancel the
`pull_request_target` run (its check would stay cancelled); `if:` skips COMMENTED
reviews, which cannot change the verdict, so a skipped run never joins the group.

### pr-body

Fails a pull request whose description:

- names an issue of the repository (`#12`, `owner/repo#12` or its URL) without `Closes #12`, `Fixes #12` or `Refs #12`;
- has no ticket line holding a clickable Kendo link (`Ticket: [BAL-12](https://backtocode.kendo.dev/projects/balans/issues/BAL-12)`), an issue reference (`Ticket: Closes #12`) or `Ticket: -` for work without a ticket;
- has more visible words than the limit, about a minute of reading;
- lacks a heading of the organisation's template (`What and why`, `Proof`, `Choices`, `Risk`) outside `<details>`.

Text in `<details>` blocks, HTML comments, link targets and bare URLs does not count, so full output
and notes go in `<details>`. The organisation's template in `Back-to-code/.github` passes once filled in.

A pull request opened by a dependency bot, `dependabot[bot]` or `renovate[bot]`, passes without any
rule: the bot writes its own description and cannot follow the template. The author of the pull
request decides, not the actor of the run, so a person's pull request a bot pushed to is still
checked. Every other bot follows the rules.

```yaml
on:
  pull_request:
    types: [opened, edited, reopened, synchronize]
jobs:
  pr-rules:
    runs-on: self-hosted
    timeout-minutes: 5
    permissions:
      pull-requests: read
    steps:
      - uses: Back-to-code/actions/pr-body@v3
      - uses: Back-to-code/actions/pr-size@v3
```

List the job in `ci-passed`'s `needs`, so the one required check covers it.

| Input | Default | Description |
|-------|---------|-------------|
| `ticket-label` | `Ticket` | Label of the ticket line |
| `word-limit` | `200` | Most visible words |
| `headings` | the template's four | Required headings, one per line; empty turns the check off |

### pr-size

Fails a pull request that changes more than 600 lines of functional code, added plus removed, and
lists the largest files. Reads the changed files from the API, so it needs no checkout, only
`pull-requests: read`. These do not count:

- tests: `tests/`, `test/`, `__tests__/`, `__mocks__/`, `fixtures/` and `e2e/` directories at any depth, and files named `*.test.*`, `*.spec.*`, `*.e2e.*` or `*_test.*`;
- documentation: `docs/` at the root and every `*.md`;
- lock files, snapshots, `phpstan-baseline.neon` and `eslint-suppressions.json`.

| Input | Default | Description |
|-------|---------|-------------|
| `limit` | `600` | Most changed lines |
| `exclude` | the list above | One glob per line; replaces the default list |


### tag-release (reusable workflow)

Releases a repository on every push to `main`: it reads the conventional commit titles since the
last tag, creates `vX.Y.Z`, moves the floating `vX` to the same commit and publishes a GitHub
Release with the changelog. `feat:` bumps the minor, `feat!:` or a `BREAKING CHANGE` line the
major, anything else the patch. Squash-merge, so the pull request title is the commit that counts.

```yaml
name: release
on:
  push:
    branches: [main]
jobs:
  release:
    uses: Back-to-code/actions/.github/workflows/tag-release.yml@v3
    permissions:
      contents: write
```

A repository releases only when it adds this file. Where a `v*` tag deploys, adding it deploys
every merge, so leave it out there. The tags are pushed with `GITHUB_TOKEN`, which starts no other
workflow, so a deploy on tag push would not run from them anyway. The `protect-release-tags`
ruleset in `.github-internal` blocks moving or deleting a `vX.Y.Z` tag but not creating one, and
`vX` does not match it, so this workflow works under it.

| Input | Default | Description |
|-------|---------|-------------|
| `runs-on` | `self-hosted` | Runner label |

The output `tag` holds the new `vX.Y.Z`, empty when nothing was released.


### review-label (reusable workflow)

Adds `Agent Review Requested` to a pull request once it is ready for review, so the review agent
picks it up. A draft gets the label when it is marked ready. GitHub creates the label the first time
if the repository does not have it yet.

```yaml
name: review-label
on:
  pull_request_target:
    types: [opened, reopened, ready_for_review]
jobs:
  label:
    uses: Back-to-code/actions/.github/workflows/review-label.yml@v3
    permissions:
      pull-requests: write
```

`pull_request_target` lets the label land on pull requests from forks too; the workflow checks out
no code, so it runs nothing from the pull request.

A public repository uses `pull_request` instead: GitHub blocks `pull_request_target` there by default, and the run ends in `startup_failure`.
See `.github/workflows/request-review.yml` here.

| Input | Default | Description |
|-------|---------|-------------|
| `label` | `Agent Review Requested` | Label to add |
| `runs-on` | `self-hosted` | Runner label |

### peil (reusable workflow)

Shows the [Peil](https://peil.sh) plan as a comment on a pull request that changes `peil.toml`, and
applies the file on a push to the apply branch. The file wins over edits in the dashboard.

```yaml
name: peil
on:
  pull_request:
    paths:
      - peil.toml
      - .github/workflows/peil.yml
  push:
    branches: [main]
    paths:
      - peil.toml
      - .github/workflows/peil.yml
jobs:
  peil:
    uses: Back-to-code/actions/.github/workflows/peil.yml@<sha> # v3
    permissions:
      contents: read
      pull-requests: write
    with:
      apply_branch: main
    secrets:
      PEIL_API_TOKEN: ${{ secrets.PEIL_API_TOKEN }}
```

Inputs, all optional, with their defaults in [the workflow file](.github/workflows/peil.yml):
- `config`: path of the project file. List another path in both `paths` filters too.
- `runner`: runner label for both jobs. The runner needs `git`, `curl` and `jq`.
- `apply_branch`: the branch whose pushes are applied. Keep it equal to `branches` under `push`.

`PEIL_API_TOKEN` is the only secret that reaches `peil`:
- Pass it by name. GitHub documents [`secrets: inherit`](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows) only within one organization or enterprise.
- `${VAR}` in the project file from any other secret is not supported.

Good to know:
- Do not make this a required check: GitHub leaves a workflow that `paths` skips pending. Only because it is not required may it use `paths`, against [Rule 4](#rule-4-use-path-filtering-to-skip-irrelevant-jobs).
- Leave out the `concurrency` block of [Rule 2](#rule-2-set-concurrency-groups): both jobs have their own, and on a push that block can cancel a running apply.
- An edit in the dashboard stays until the next apply, so until a listed file changes again.
- Re-run a failed apply from the Actions tab. It applies the newest file on the branch.
- GitHub skips the workflow when a diff has more than 3,000 files and the listed files are [not among the first 3,000](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax). Push a change to the project file after such a release.
- Pull requests from forks and Dependabot [get no Actions secrets](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets), so the plan fails there when they change the project file. With an unchanged file the job passes.

---

## Runners with a cache server

`RUNWAY_CACHE_URL` non-empty marks a runner that has its own cache server. Such a runner has no
folder from the host. No workflow has to change: `setup-node`, `setup-pnpm`, `setup-php`,
`setup-go`, `setup-dart` and `setup-flutter` restore and save their downloads through
`actions/cache`. The runner points `actions/cache` at a server; the actions never build an address.
The toolchain is still chosen by `runner.environment`.

- **A cache failure means a download.** A missing or broken cache does not fail the job. After a
  restore that found nothing or broke halfway, the action empties that cache folder before the
  install step.
- **Each cache folder is restored once per job.** A later setup step for the same folder, such as
  a second project or `setup-flutter` after `setup-dart`, restores and empties nothing: it keeps
  what the earlier ones installed and downloads only what is missing. The entry saved at the end
  of the job takes its key from the first of those steps (its lock file, or for PHPStan and Rector
  its PHP version, `working-directory` and job) and holds what all of them left in the folder.
  Nothing is saved when that key already had an entry.
- **There is no longest wait.** A cache server that hangs or sends far too slowly can hold a job
  until its own `timeout-minutes`, so set one (Rule 3).
- **`container:` jobs** do not see `RUNWAY_CACHE_URL`. They run the container-runner steps without
  a mounted folder: they install correctly and download everything.
- **Growth** is bounded by the size cap per organisation on the cache server, and by GitHub's own
  eviction where GitHub's cache is used.

### PHPStan and Rector results

`setup-php` restores and saves these four paths:

- `~/.cache/*phpstan*`
- `~/.cache/*rector*`
- `/tmp/phpstan`
- `/tmp/rector_cached_files`

A tool that keeps its results elsewhere still passes, but runs from cold: move its folder to one of
these. Results inside the checkout (such as `storage/phpstan`) are not restored. Each run attempt
saves a new entry and restores the newest earlier one of the same job, PHP version and
`working-directory`. As with every `actions/cache` entry, a job that fails saves nothing.

---

## Runner fallback

`setup-node` and `setup-php` work on GitHub-hosted runners as well as ARC. This is **not** a
relaxation of [Rule 1](#rule-1-always-use-runs-on-self-hosted) — self-hosted stays the default and
the recommendation. It exists so a repo can ride out an ARC outage without rewriting its workflow.

Each action branches on `runner.environment`:

| | Container runner (`self-hosted`) | Runner with a cache server (`self-hosted`) | GitHub-hosted |
|---|---|---|---|
| PHP | `update-alternatives`, image-provided | `update-alternatives`, image-provided | `shivammathur/setup-php` prebuilt binaries (~3-5s) |
| Node | image / tool-cache | image / tool-cache | image-preinstalled Node |
| npm downloads | host-mounted `~/.npm` | `actions/cache` on `~/.npm` | `actions/cache` on `~/.npm` |
| Composer downloads | host-mounted `~/.composer/cache` | `actions/cache` on Composer's `cache-files-dir` | `actions/cache` on Composer's `cache-files-dir` |

The caching philosophy is identical everywhere — **download cache, never a `node_modules` or
`vendor` tarball**. `npm ci` and `composer install` still run on every job, so postinstall breakage
still surfaces on the PR that introduces it.

A repo makes itself flippable by putting the runner in a variable, which needs no merge to change:

```yaml
runs-on: ${{ vars.CI_RUNNER || 'self-hosted' }}
```

```bash
gh variable set CI_RUNNER --body ubuntu-latest   # flip during an outage
gh variable delete CI_RUNNER                     # back to ARC
```

### Expect one cold run per flip

No `actions/cache` entry survives a fleet change in either direction, and this is worth knowing
before someone spends an afternoon on it. The ARC image ships no `zstd`, so `actions/cache` falls
back to gzip there (`cache.tgz -z`) while GitHub runners use zstd
(`cache.tzst --use-compress-program zstdmt`). Compression is part of the cache version, so every key
misses — including bare prefixes with matching entries present.

Measured on kendo's first hosted run: Rector 412s, then 51s once it had saved its own zstd copy. It
self-heals on the second run. Closing the gap properly means adding `zstd` to the **btc-runway
runner image** — GitHub's own docs ask for GNU tar and zstd on self-hosted runners for exactly this
reason.

---

## Writing optimized workflows

### Rule 1: Always use `runs-on: self-hosted`

All CI jobs on self-hosted runners. Never `ubuntu-latest` or GitHub-hosted for CI checks — no cached deps/tools.

Exception: deploy workflows may use `ubuntu-latest` for security (ephemeral, no persistent credentials).

Exception: during an ARC outage, see [Runner fallback](#runner-fallback). The setup actions handle both runner types, so the switch is a variable rather than a workflow rewrite.

### Rule 2: Set concurrency groups

Every PR workflow **must** cancel in-progress runs on new push:

```yaml
concurrency:
  group: ${{ github.workflow }}-${{ github.head_ref }}
  cancel-in-progress: true
```

Deploy workflows — **never** cancel in-progress, queue instead:

```yaml
concurrency:
  group: deploy-production
  cancel-in-progress: false
```

### Rule 3: Set timeout-minutes on every job

Default timeout 6 hours. Hung job silently burns runner capacity. Set ~2x expected duration:

```yaml
jobs:
  lint:
    timeout-minutes: 10    # Expected: ~5 min
  test:
    timeout-minutes: 15    # Expected: ~8 min
```

### Rule 4: Use path filtering to skip irrelevant jobs

Use `dorny/paths-filter@v3` at job level to skip when files unchanged:

```yaml
jobs:
  changes:
    runs-on: self-hosted
    timeout-minutes: 5
    outputs:
      backend: ${{ steps.filter.outputs.backend }}
      frontend: ${{ steps.filter.outputs.frontend }}
    steps:
      - uses: dorny/paths-filter@v3
        id: filter
        with:
          filters: |
            backend:
              - 'src/api/**'
              - 'go.sum'
            frontend:
              - 'src/web/**'
              - 'package-lock.json'

  lint:
    needs: changes
    if: needs.changes.outputs.frontend == 'true'
    # ...
```

**Never** workflow-level `paths:` triggers — skips entire workflow → required status checks stay "Pending" forever.

### Rule 5: Gate job for required checks

Skipped jobs don't satisfy required checks. Use gate job:

```yaml
jobs:
  # ... all your conditional jobs ...

  ci-passed:
    if: always()
    needs: [lint, test, build]  # List ALL conditional jobs
    runs-on: self-hosted
    timeout-minutes: 5
    steps:
      - if: contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')
        run: exit 1
```

Of the jobs in this workflow, a ruleset requires **only** `ci-passed`:
- Skipped jobs (path filtering) → gate passes
- Failed jobs → gate fails
- Cancelled jobs → gate fails

**Keep all CI jobs in one workflow file.** Gate jobs only work within single workflow — `needs:` can't cross workflow boundaries. Split into separate files:
- No single gate watching all jobs
- Workflow-level `paths:` filters → skipped workflows → required checks "Pending" forever
- Multiple gate jobs = more required checks to maintain

The organisation's standard checks are the exception: `secrets` and `security-scan` each have their own workflow without `paths:`, and `ci-passed` does not cover them. The classification rulesets in `Back-to-code/.github-internal` require them by name next to `ci-passed`; how many depends on the classification. A dependency audit is an ordinary job in `ci-passed`, and only in a repository that has a lock file.

Use job-level path filtering (`dorny/paths-filter`) inside one workflow + one gate job. Only split for genuinely different triggers (PR checks vs deploy vs scheduled).

### Rule 6: Service containers work in dind mode

Runners support `services:` containers. Docker images layer-cached on runner — repeated pulls near-instant.

```yaml
jobs:
  test:
    runs-on: self-hosted
    services:
      mysql:
        image: mysql:8.0
        env:
          MYSQL_ROOT_PASSWORD: password
          MYSQL_DATABASE: testing
        ports:
          - 3306:3306
        options: >-
          --health-cmd="mysqladmin ping"
          --health-interval=10s
          --health-timeout=5s
          --health-retries=5
          --health-start-period=30s
```

Use `--health-start-period` for MySQL (10-25s init). Redis/PostgreSQL start faster.

### Rule 7: Sparse checkout for monorepos

Job only needs part of repo → sparse checkout:

```yaml
- uses: actions/checkout@v4
  with:
    sparse-checkout: |
      apps/api
      .github
```

### Rule 8: Minimize permissions

Always declare minimum required:

```yaml
permissions:
  contents: read
```

Add more only when needed (e.g., `pull-requests: write` for posting comments).

### Rule 9: SHA-pin third-party actions

Pin **every** `uses:` to a full commit SHA with the version as a trailing comment. Applies to all suppliers, including ally-controlled (`Back-to-code/actions/*`) — moving tags can be re-pointed silently, SHA cannot.

```yaml
- uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683 # v4.2.2
- uses: Back-to-code/actions/setup-node@<sha> # v1
- uses: dorny/paths-filter@de90cc6fb38fc0963ad72b210f1f284cd68cea36 # v3.0.2
- uses: github/codeql-action/upload-sarif@<sha> # v4
```

Why:
- ISO 27001 A.5.21 requires commit-pinning for supply-chain integrity regardless of supplier trust.
- Tag-pin (`@v4`) re-resolves on each run → upstream tag move (compromise or rewrite) flows in undetected.
- SHA + version comment keeps Dependabot / human review readable.

Dependabot can manage SHA bumps:

```yaml
# .github/dependabot.yml
version: 2
updates:
  - package-ecosystem: github-actions
    directory: /
    schedule:
      interval: weekly
```

### Rule 10: Name workflows, jobs and steps in kebab-case

Names are kebab-case, so a check name is the job id a ruleset requires, such as `ci-passed`:
- A workflow's `name:` equals its file stem: `.github/workflows/pr-checks.yml` has `name: pr-checks`.
- A job has no `name:`, so its check name is its id. The id names the job's purpose, not its tool: `lint`, not `eslint`.
- A step that has a `name:` gets a short kebab-case imperative, such as `composer-install` or `move-major-tag`.

```yaml
name: pr-checks
jobs:
  lint:
    runs-on: self-hosted
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683 # v4.2.2
      - name: install-dependencies
        run: npm ci
      - run: npm run lint
```

> The workflow examples below use moving tags (`@v4`, `@v1`) for readability. **Real workflows must SHA-pin** per Rule 9.

---

## Complete workflow template

```yaml
name: pr-checks

on:
  pull_request:

permissions:
  contents: read

concurrency:
  group: pr-checks-${{ github.head_ref }}
  cancel-in-progress: true

jobs:
  # ── Detect what changed ────────────────────────────────────────
  changes:
    runs-on: self-hosted
    timeout-minutes: 5
    outputs:
      backend: ${{ steps.filter.outputs.backend }}
      frontend: ${{ steps.filter.outputs.frontend }}
    steps:
      - uses: dorny/paths-filter@v3
        id: filter
        with:
          filters: |
            backend:
              - 'src/api/**'
              - 'composer.lock'
            frontend:
              - 'src/web/**'
              - 'package-lock.json'

  # ── Frontend ───────────────────────────────────────────────────
  lint:
    needs: changes
    if: needs.changes.outputs.frontend == 'true'
    runs-on: self-hosted
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-node@v1
      - run: npm run lint

  typecheck:
    needs: changes
    if: needs.changes.outputs.frontend == 'true'
    runs-on: self-hosted
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-node@v1
      - run: npx vue-tsc --noEmit

  test-frontend:
    needs: changes
    if: needs.changes.outputs.frontend == 'true'
    runs-on: self-hosted
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-node@v1
      - run: npm run test -- --coverage

  build:
    needs: changes
    if: needs.changes.outputs.frontend == 'true'
    runs-on: self-hosted
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-node@v1
      - run: npm run build
        env:
          NODE_OPTIONS: '--max-old-space-size=4096'

  # ── Backend ────────────────────────────────────────────────────
  test-backend:
    needs: changes
    if: needs.changes.outputs.backend == 'true'
    runs-on: self-hosted
    timeout-minutes: 15
    services:
      mysql:
        image: mysql:8.0
        env:
          MYSQL_ROOT_PASSWORD: password
          MYSQL_DATABASE: testing
        ports:
          - 3306:3306
        options: >-
          --health-cmd="mysqladmin ping"
          --health-interval=10s
          --health-timeout=5s
          --health-retries=5
          --health-start-period=30s
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-php@v1
      - run: |
          cp .env.example .env
          php artisan key:generate
          php artisan migrate:fresh --force
        env:
          DB_HOST: 127.0.0.1
          DB_DATABASE: testing
          DB_USERNAME: root
          DB_PASSWORD: password
      - run: php vendor/bin/pest
        env:
          DB_HOST: 127.0.0.1
          DB_DATABASE: testing
          DB_USERNAME: root
          DB_PASSWORD: password

  php-style:
    needs: changes
    if: needs.changes.outputs.backend == 'true'
    runs-on: self-hosted
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-php@v1
      - run: composer run pint:ci

  # ── Gate ───────────────────────────────────────────────────────
  ci-passed:
    if: always()
    needs: [lint, typecheck, test-frontend, build, test-backend, php-style]
    runs-on: self-hosted
    timeout-minutes: 5
    steps:
      - if: contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')
        run: exit 1
```

## Go project template

```yaml
name: pr-checks

on:
  pull_request:

permissions:
  contents: read

concurrency:
  group: pr-checks-${{ github.head_ref }}
  cancel-in-progress: true

jobs:
  lint:
    runs-on: self-hosted
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-go@v1
      - uses: golangci/golangci-lint-action@v6
        with:
          version: latest

  test:
    runs-on: self-hosted
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-go@v1
      - run: go test ./...

  build:
    runs-on: self-hosted
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-go@v1
      - run: go build ./...

  ci-passed:
    if: always()
    needs: [lint, test, build]
    runs-on: self-hosted
    timeout-minutes: 5
    steps:
      - if: contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')
        run: exit 1
```

## Dart project template

```yaml
name: pr-checks

on:
  pull_request:

permissions:
  contents: read

concurrency:
  group: pr-checks-${{ github.head_ref }}
  cancel-in-progress: true

jobs:
  analyze:
    runs-on: self-hosted
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-dart@v1
      - run: dart analyze

  test:
    runs-on: self-hosted
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-dart@v1
      - run: dart test

  ci-passed:
    if: always()
    needs: [analyze, test]
    runs-on: self-hosted
    timeout-minutes: 5
    steps:
      - if: contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')
        run: exit 1
```

## Flutter project template

```yaml
name: pr-checks

on:
  pull_request:

permissions:
  contents: read

concurrency:
  group: pr-checks-${{ github.head_ref }}
  cancel-in-progress: true

jobs:
  analyze:
    runs-on: self-hosted
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-flutter@v1
      - run: flutter analyze

  test:
    runs-on: self-hosted
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
      - uses: Back-to-code/actions/setup-flutter@v1
      - run: flutter test

  ci-passed:
    if: always()
    needs: [analyze, test]
    runs-on: self-hosted
    timeout-minutes: 5
    steps:
      - if: contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')
        run: exit 1
```

---

## Common mistakes

| Mistake | Fix |
|---------|-----|
| `ubuntu-latest` for CI | `self-hosted` — cached deps, faster |
| Missing `concurrency` block | Add w/ `cancel-in-progress: true` |
| No `timeout-minutes` | Set on every job (~2x expected) |
| `actions/cache` for dependencies | Use our setup actions (they pick the right cache) |
| `npm install` | `npm ci` (faster, deterministic) |
| Workflow-level `paths:` filter | `dorny/paths-filter` at job level |
| All jobs as required checks | Gate job pattern (only `ci-passed` required, next to the standard checks) |
| Missing health check on MySQL | Add `--health-start-period=30s` |
| `composer update` in CI | `composer install` (reads lockfile) |
| Default 90-day artifact retention | Set `retention-days: 3` or lower |
| Moving-tag pin (`@v4`) | SHA-pin + `# v4` comment (Rule 9) |

## Cache architecture

Container runners mount folders from the host (below). Runners with a cache server and
GitHub-hosted runners have none, and use `actions/cache`.

```
Host node (/opt/runner-cache/)
├── tool-cache/        → /opt/hostedtoolcache   (Node, Go, Dart, Flutter binaries)
├── npm/               → ~/.npm                  (npm download cache)
├── composer/          → ~/.composer/cache       (Composer download cache)
├── pub-cache/         → ~/.pub-cache            (Dart/Flutter pub download cache)
├── local-cache/       → ~/.cache                (general download caches — go-build, puppeteer, etc.)
└── docker/            → /var/lib/docker         (Docker layer cache for service containers)
```

Single-layer strategy: on container runners, package-manager **download caches** live on host volumes. Every job installs fresh against a warm download cache.

| Tool | Cache path | Mounted via |
|------|-----------|-------------|
| npm | `~/.npm` | dedicated `npm` volume |
| composer | `~/.composer/cache` | dedicated `composer` volume |
| dart / flutter | `~/.pub-cache` | dedicated `pub-cache` volume |
| go | `~/go/pkg/mod` | via `local-cache` action (download cache — immutable hashed tarballs) |
| puppeteer | `~/.cache/puppeteer` | `.cache` volume (usually unused — set `PUPPETEER_EXECUTABLE_PATH` to system chrome) |

On container runners all persist across ephemeral runner pods via host-path volumes. Artifact directories (`node_modules`, `vendor`, `.dart_tool`) are never cached — they're reconstructed every job.