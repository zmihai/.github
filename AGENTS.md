# AGENTS.md

Guidance for AI agents working in this repository.

> **Single source of truth.** `CLAUDE.md` and `GEMINI.md` point here rather than
> duplicating content — update this file in the same commit as any related code change.

## Project Overview

This is `.github` — an **organization-level repository of reusable GitHub Actions
workflows, composite actions, and starter workflow templates**, centered on
**Gemini-powered PR review, security analysis, and conditional squash-merging**. Everything
here is consumed by *other* repositories via pinned references, so **correctness and
security matter far more than style**: a bad change can mis-merge or block PRs across
consumers.

There is no application build. Executable code consists of the `tests/` pytest suite and
the Python scripts run by composite actions (`actions/gemini-agent/build_request.py`,
`actions/compare-advisories/compare_advisories.py`). Some tests execute inline workflow
scripts, so `node`, `bash`, and `git` must be on `PATH`.

## Local Verification

Match `.github/workflows/self-ci.yml`:

```bash
# Template, workflow, lockfile, self-ref, scan, and agent-request tests
# (requires pytest and pyyaml)
pytest -q tests/

# Workflow and template lint (two documented false-positive ignores)
actionlint -color \
  -ignore 'property "result" is not defined in object type' \
  -ignore 'specifying action "\$/[^"]+" in invalid format because ref is missing' \
  .github/workflows/*.yml workflow-templates/*.yml

# Verify third-party action lockfile coverage and upstream resolution
gh actions-lock --verify
```

## Repository Layout

```
.github/
  workflows/
    reusable-gemini-guard.yml      # trigger policy + PR-head ref resolution (shared gate)
    reusable-gemini-dispatch.yml   # entry point: guard, ack comment, engine fan-out
    gemini-agent-review.yml        # default engine (vars.GEMINI_ENGINE unset or 'agent')
    gemini-agent-merge.yml         # default engine: merge, remediation, durable-outcome gate
    gemini-review.yml              # frozen CLI fallback: code-review + security passes
    gemini-merge.yml               # frozen CLI fallback: remediate + squash-merge
    reusable-ci.yml                # language dispatcher -> ci-{npm,python,php,java}.yml
    ci-npm.yml / ci-python.yml / ci-php.yml / ci-java.yml
    reusable-security-scan.yml     # dependency audit + optional CodeQL
    self-ci.yml                    # actionlint, template tests, lockfile check
    actions.lock                   # pinned commits for third-party actions
  commands/
    pr-review.toml                 # review prompt (shared by agent and CLI engines)
    pr-merge.toml                  # merge & remediation policy prompt (shared)
  copilot-instructions.md          # PR review guidance for THIS repo
actions/
  gemini-agent/                    # action.yml + build_request.py (default engine)
  scan-base/                       # base-branch checkout for fail-on: new scans
  compare-advisories/              # compare_advisories.py (strict head-vs-base diff)
  setup-{node,python,php,java}-env/ # toolchain setup + caching composite actions
  install-gemini-commands/         # frozen CLI fallback prompt installer
workflow-templates/                # starter workflows: ci, security-scan, gemini (+ *.properties.json)
tests/                             # pytest suite
docs/ARCHITECTURE.md               # full per-workflow / per-action / per-input catalog
AGENTS.md / CLAUDE.md / GEMINI.md  # agent guidance (CLAUDE.md & GEMINI.md are stubs)
README.md / QUICKSTART.md / CONTRIBUTING.md / examples/
```

## Architecture Summary

Read **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** before changing any workflow, prompt,
composite action, or template.

### Gemini Automation

- **Guard** (`reusable-gemini-guard.yml`): Single source of truth for trigger policy. Allows
  non-fork `pull_request` events, opened/reopened issues, and `@gemini-cli`-prefixed
  comments from human `OWNER`/`MEMBER`/`COLLABORATOR` users. Maps Dependabot PRs to
  `review-and-merge`, derives `command` (`review`, `review-and-merge`, `merge`,
  `fallthrough`, `unsupported-fork`), resolves `resolved_ref` (via API for
  `issue_comment`), and computes `is_fork` **failing closed** (forks never receive secrets).
  Callers run it first; dispatch calls it internally so gates cannot drift.
- **Dispatch** (`reusable-gemini-dispatch.yml`): Runs the guard, posts the ack comment, and
  forwards secrets explicitly (`secrets: inherit` is same-owner only). Optional distinct PR
  identity comes from the GitHub App path (`vars.APP_ID` + `secrets.APP_PRIVATE_KEY`);
  otherwise the default token is used. Callers must grant at least `contents: write`,
  `pull-requests: write`, `issues: write`, `id-token: write` (the frozen CLI jobs request
  `id-token: write` regardless of engine); add `security-events: write` + `actions: read`
  only when CodeQL (`scan-code: true`) is enabled.
- **Default managed-agent engine (`v1.0.0+`, `vars.GEMINI_ENGINE` unset or `agent`):**
  Routes to `gemini-agent-review.yml` / `gemini-agent-merge.yml` using `actions/gemini-agent`
  (checksum-verified `gemini-api` CLI `v0.4.6`, agent `antigravity-preview-09-2026`). Needs
  `secrets.GEMINI_API_KEY`. Default model is `gemini-helium` (via
  `GEMINI_AGENT_REVIEW_MODEL` / `GEMINI_AGENT_MERGE_MODEL`, since `v1.1.1`). One agent run
  performs the review; merge keeps the pre-run review-ID snapshot, blocking-review skip, and
  fail-closed durable-outcome gate. The run step owns build/start/poll/cancel — read its
  header comment before editing.
  - **Direct merge path (`GEMINI_AGENT_MERGE_PATH` unset or `direct`):** Determined in
    `build_request.py`, never by the model. When the head has an approving review (or, on a
    bare merge-only command, the review account's standing approval of the head), no failed
    project outcome, and no extra instructions, the prompt skips the second review. `full`
    always repeats the review.
  - **Clone mode (`GEMINI_AGENT_CLONE`):** Unset or `full` uses the API's full clone.
    `shallow` (opt-in) sends no repository source and instructs the agent to fetch head and
    base 50 commits deep (reviews always; merges only when code is needed).
- **Frozen Gemini CLI fallback (`vars.GEMINI_ENGINE=cli`, kept until `2.0.0`):** Any value
  other than empty/`agent` routes to `gemini-review.yml` (two separate passes — code-review
  with GitHub MCP `v0.27.0` and security with MCP `v0.18.0`, kept separate to avoid tool
  collisions) and `gemini-merge.yml`. Models resolve `GEMINI_*_MODEL` -> `GEMINI_MODEL` ->
  `gemini-flash-latest` (floating alias); `GEMINI_CLI_VERSION` defaults to `0.46.0`; supports
  `GOOGLE_API_KEY` and GCP/Vertex WIF. Keep frozen: the engine predicate is the only edit
  allowed for agent-path work. See `docs/ARCHITECTURE.md` before modifying it.

### Variables & Secrets

- **Repository variables (`vars.*`):** `APP_ID`, `GEMINI_ENGINE`,
  `GEMINI_AGENT_REVIEW_MODEL`, `GEMINI_AGENT_MERGE_MODEL`, `GEMINI_AGENT_MERGE_PATH`,
  `GEMINI_AGENT_CLONE`, `SECURITY_SCAN_FAIL_ON`, `DEBUG`, `ACTIONS_STEP_DEBUG`.
  *(Frozen CLI-only: `GEMINI_MODEL`, `GEMINI_REVIEW_MODEL`, `GEMINI_SECURITY_REVIEW_MODEL`,
  `GEMINI_MERGE_MODEL`, `GEMINI_CLI_VERSION`, `GEMINI_DEBUG`, `UPLOAD_ARTIFACTS`,
  `GOOGLE_CLOUD_*`, `GCP_WIF_PROVIDER`, `SERVICE_ACCOUNT_EMAIL`, `GOOGLE_GENAI_USE_*`.)*
- **Secrets (`secrets.*`):** `GEMINI_API_KEY`, `APP_PRIVATE_KEY` (GitHub App identity),
  `CUSTOM_TOKEN` (JS CI private packages), `GOOGLE_API_KEY` (frozen CLI fallback).

### CI, Security Scan & Composite Actions

- **`reusable-ci.yml`:** Dispatches `language` (`javascript`/`python`/`php`/`java`) to
  `ci-{npm,python,php,java}.yml` and outputs `outcome`. Accepts `working-directory`,
  `extensions`, `run-lint`/`run-test`/`run-build`, `build-before-test` (JS), `ref`, and
  optional `CUSTOM_TOKEN`.
- **`reusable-security-scan.yml`:** Dependency audits (`npm audit`, `pip-audit`,
  `composer audit --locked`, Trivy for Java) plus optional CodeQL (`scan-code`). Never
  builds untrusted PRs. Outputs `outcome`. Default `fail-on: new` (`all`, by input or
  `vars.SECURITY_SCAN_FAIL_ON`, is strict) audits head, checks out base via
  `actions/scan-base`, audits base under its own settings, and compares strictly via
  `actions/compare-advisories` — failing closed unless base also failed and every head
  finding exists on base. The strict step stays byte-for-byte for any other value.
- **Composite actions (`actions/<name>`):** `setup-{node,python,php,java}-env`
  (`setup-java-env` auto-detects Maven/Gradle, outputs `build-tool`, and uses explicit
  `actions/cache` with `restore-keys` prefix fallback rather than setup-java's built-in
  cache), `gemini-agent`, `scan-base`, `compare-advisories`, and frozen
  `install-gemini-commands`.

## How Downstream Repos Consume These

```yaml
# Reusable workflow (note the doubled .github/.github path)
uses: zmihai/.github/.github/workflows/reusable-ci.yml@vX.Y.Z
# Composite action
uses: zmihai/.github/actions/setup-node-env@vX.Y.Z
```

Callers run `reusable-gemini-guard.yml` first, then `reusable-ci.yml` and
`reusable-security-scan.yml` per project (gated on `proceed`/`is_pr`/`is_fork`, passing
`resolved_ref`), aggregate outcomes into a `projects` JSON array, and invoke dispatch with
an explicit `secrets:` map (`secrets: inherit` does not cross owners).
`workflow-templates/gemini.yml` is the canonical caller (including `pull_request:
synchronize`, per-PR `concurrency`, and minimum `permissions`).

**Merge serialization is per PR** in the caller's `concurrency` group; merge workflows
deliberately omit a concurrency group of their own (a former repo-wide group silently
evicted queued runs). Racing merges across different PRs fail visibly and Dependabot
auto-rebases.

## Versioning, Self-Refs & Workflow Lockfile

- **Releases are manual semver tags.** Sweep every in-repo `@vX.Y.Z` reference (README,
  QUICKSTART, examples, templates) in the release commit, then tag. Workflow files carry no
  version.
- **Workflow templates** are served from the default branch (edits apply immediately without
  a release), though `uses:` lines inside them still pin a release tag.
- **Self repository references (`$/actions/<name>`):** Workflows call this repo's composite
  actions with `$/actions/<name>` (no `@ref`), resolving at the workflow's own commit.
  Never write `zmihai/.github/actions/...@vX.Y.Z` inside `.github/workflows/`, and never use
  `$/` inside `workflow-templates/`. Guarded by `tests/test_self_repository_refs.py`.
- **Workflow lockfile (`.github/workflows/actions.lock`):** Third-party `uses:` lines name
  full release tags (`actions/checkout@v6.0.2`); `gh actions-lock` records commits
  (including transitive actions) for both this repo and callers.
  - After changing any third-party `uses:` (in workflows or `actions/*/action.yml`), run
    `gh actions-lock` and commit both together (`--relock` advances floating refs). Never
    hand-edit or delete the lockfile.
  - Never write a bare commit SHA in `uses:` (the runner silently ignores the lockfile when
    refs mismatch, while `gh actions-lock --verify` still passes). Guarded by
    `tests/test_actions_lockfile.py`. The sole exception is the frozen CLI's
    `google-github-actions/run-gemini-cli` commit SHA.
  - The lockfile covers composite actions only when run through these workflows; direct
    callers rely on their own lockfile.
  - Self CI's `lockfile` job runs `gh actions-lock --verify`.

## AI-Agent / Automation Conventions & Gotchas

### Merge & Prompt Policy (Both Engines)

- **Merge safety policy:** Classify each failure **related** vs **unrelated/pre-existing**
  (when in doubt -> related). Related failures must pass or be remediated; unrelated
  pre-existing failures (including security) do not block. Any **Critical / High** review or
  security finding -> **REQUEST_CHANGES** (never auto-merge past a Critical without a
  confirm-fix-on-remote guard).
- **Merge mechanism:** Agent engine merges **only** via `merge_pull_request` with
  `expectedHeadSha` (no `gh` or token in the sandbox); frozen CLI fallback tries MCP
  `merge_pull_request`, falling back to `gh pr merge <n> --squash` (token from env). Never
  use `curl` with a token in argv, and never push/merge to the default branch — remediations
  go to `head_ref`.
- **Prompt authoring (`.github/commands/*.toml`):** Write `mcp_github_*`-prefixed tool names
  (`build_request.py` maps them to bare `<name>` tools for the hosted MCP server on the
  agent engine). Never write literal `@{` or `!{` anywhere outside the
  `@{.gemini-context.json}` placeholder. Inject JSON arrays like `PROJECTS` with
  `jq --argjson`, never `--arg`.

### Frozen Gemini CLI Gotchas (Only When Touching `gemini-{review,merge}.yml`)

- `gemini-flash-latest` is a deliberate floating alias; `GEMINI_CLI_VERSION` defaults to
  pinned `0.46.0` (newer releases tighten env/MCP permissions).
- Keep `GEMINI_DEBUG` off (multi-MB stderr exceeds Actions' template size limit); use
  `UPLOAD_ARTIFACTS=true` — MCP tool calls appear only in `telemetry.log`.
- `tools.core` must list `mcp_github_*` FQNs (acts as a global allowlist) and unscoped
  `"run_shell_command"` (no argument pattern) so YOLO/security passes can run `git diff`.
- `@{file}` silently drops gitignored paths (verified in 0.46.0), so the CLI context file
  stays at repo root as `.gemini-context.json` guarded by `git check-ignore` (the agent
  engine uses `${RUNNER_TEMP}/gemini-context.json` instead). `install-gemini-commands` uses
  non-colliding `pr-review`/`pr-merge` names because `run-gemini-cli` overwrites
  `gemini-review.toml`.

### Permissions & Security Scanning

- **Startup permission validation:** GitHub validates every nested job's `permissions:`
  against the caller's grant at startup regardless of `if:`. Jobs needing elevated
  permissions for an opt-in feature (e.g. CodeQL) must omit job-level `permissions:` and
  document the runtime grant opt-in callers must supply.
- **No build on untrusted PRs:** Scans/audits must never build the project, run installer
  scripts, or trigger build hooks (e.g. `pip install .` or compiling Java).
- **Static lockfile auditing:** Audit pre-existing lockfiles or export read-only without
  resolving (e.g. `uv export --frozen --no-emit-project --no-hashes`).
- **Conditional tool installation:** Install auxiliary scanning tools (e.g. `uv`) only when
  needed (e.g. `uv.lock` is present).

### Reviewing PRs

See [.github/copilot-instructions.md](.github/copilot-instructions.md) for PR review
guidance (first-pass completeness, severity priority, intentional patterns, and merge/scan
policy context).
