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
`actions/compare-advisories/compare_advisories.py`). `build_request.py` requires
**Python 3.11+** (`tomllib`); some tests execute inline workflow scripts, so `node`,
`bash`, and `git` must be on `PATH`.

## Local Verification

Match `.github/workflows/self-ci.yml` (see that file for exact pinned tool versions):

```bash
# Template, workflow, lockfile, self-ref, scan, and agent-request tests
# (requires Python 3.11+, pytest, pyyaml, node, bash, git, curl, pgrep, and timeout)
pytest -q tests/

# Workflow and template lint (two documented false-positive ignores)
actionlint -color \
  -ignore 'property "result" is not defined in object type' \
  -ignore 'specifying action "\$/[^"]+" in invalid format because ref is missing' \
  .github/workflows/*.yml workflow-templates/*.yml

# Verify third-party action lockfile coverage and upstream resolution
gh extension install github/gh-actions-lock --pin v0.4.1  # once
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
  scan-base/                       # finds and validates the PR base SHA for fail-on: new
  compare-advisories/              # compare_advisories.py (strict head-vs-base diff)
  setup-{node,python,php,java}-env/ # toolchain setup + caching composite actions
  install-gemini-commands/         # frozen CLI fallback prompt installer
workflow-templates/                # starter workflows: ci, security-scan, gemini (+ *.properties.json)
tests/                             # pytest suite
docs/ARCHITECTURE.md               # workflow/action overview (check action.yml for full gemini-agent / install-gemini-commands specs)
AGENTS.md / CLAUDE.md / GEMINI.md  # agent guidance (CLAUDE.md & GEMINI.md are stubs)
README.md / QUICKSTART.md / CONTRIBUTING.md / examples/
```

## Architecture Summary

Read **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** (and the relevant `action.yml` for
`gemini-agent` or `install-gemini-commands`, which lack full input/output tables there)
before changing any workflow, prompt, composite action, or template.

### Gemini Automation

- **Guard** (`reusable-gemini-guard.yml`): Single source of truth for trigger policy. Allows
  non-fork `pull_request` events, opened/reopened issues, and `@gemini-cli`-prefixed
  comment/review/issue bodies from human `OWNER`/`MEMBER`/`COLLABORATOR` users. Maps
  Dependabot PRs to `review-and-merge`, derives `command` (`review`, `review-and-merge`,
  `merge`, `fallthrough`, `unsupported-fork`), resolves `resolved_ref` (via API for
  `issue_comment`), and computes `is_fork` **failing closed**. Callers run it first;
  dispatch calls it internally so gates cannot drift.
- **Dispatch** (`reusable-gemini-dispatch.yml`): Runs the guard, posts the ack comment, and
  forwards secrets explicitly (`secrets: inherit` is same-owner only). On fork PRs, an
  authorized command can still reach dispatch as `unsupported-fork` (the caller template
  omits `is_fork` on dispatch so it can post the acknowledgement, potentially using
  `APP_PRIVATE_KEY`), while **fork code never builds or receives secrets** and review/merge
  jobs skip. Optional distinct PR identity uses the GitHub App path (`vars.APP_ID` +
  `secrets.APP_PRIVATE_KEY`); otherwise the default token is used. Callers must grant at
  least `contents: write`, `pull-requests: write`, `issues: write`, `id-token: write` (the
  frozen CLI jobs request `id-token: write` regardless of engine); add
  `security-events: write` + `actions: read` only when CodeQL (`scan-code: true`) is enabled.
- **Default managed-agent engine (`v1.0.0+`, dispatch routes here when `vars.GEMINI_ENGINE`
  is unset or `agent`):** Runs `gemini-agent-review.yml` / `gemini-agent-merge.yml` via
  `actions/gemini-agent` (checksum-verified `gemini-api` CLI and preview agent ID pinned in
  `actions/gemini-agent/action.yml`). Needs `secrets.GEMINI_API_KEY`. Default model is
  `gemini-helium` (via `GEMINI_AGENT_REVIEW_MODEL` / `GEMINI_AGENT_MERGE_MODEL`, since
  `v1.1.1`). One run performs the review; merge keeps the pre-run review-ID snapshot,
  active-`CHANGES_REQUESTED` skip, and fail-closed durable-outcome gate. The run step owns
  build/start/poll/cancel — read its header comment before editing.
  - **Direct merge path (`GEMINI_AGENT_MERGE_PATH` unset or `direct`):** Decided in
    `build_request.py`, never by the model. Requires an exact
    `## Review (state: APPROVED, head: <sha>)` header for the current head, an untruncated
    summary ending in an empty `Blocking Findings` section, project outcomes limited to
    `success`/`skipped` (with at least one `success`), and no extra instructions. A bare
    merge-only command can qualify using the review account's standing approval of the head
    under those same checks; the prompt may still send the agent back to the full review.
    `full` always repeats the review.
  - **Clone mode (`GEMINI_AGENT_CLONE`):** Unset or `full` uses the API's full clone.
    `shallow` (opt-in) sends no repository source and instructs the agent to fetch head and
    base 50 commits deep (reviews always; merges only when code is needed).
- **Frozen Gemini CLI fallback (maintainer policy: keep frozen until `2.0.0`):** In
  dispatch, any `vars.GEMINI_ENGINE` value other than empty/`agent` (documented: `cli`)
  routes to `gemini-review.yml` (two separate passes — code-review with GitHub MCP `v0.27.0`
  and security with MCP `v0.18.0`, kept separate to avoid tool collisions) and
  `gemini-merge.yml` (both workflows remain directly callable outside dispatch). Models
  resolve `GEMINI_*_MODEL` -> `GEMINI_MODEL` -> `gemini-flash-latest` (floating alias);
  `GEMINI_CLI_VERSION` defaults to `0.46.0`; supports `GOOGLE_API_KEY` and GCP/Vertex WIF.
  Keep frozen: the engine predicate is the only edit allowed for agent-path work. See
  `docs/ARCHITECTURE.md` before modifying it.

### Variables & Secrets

- **Repository variables (`vars.*`):** `APP_ID`, `GEMINI_ENGINE`,
  `GEMINI_AGENT_REVIEW_MODEL`, `GEMINI_AGENT_MERGE_MODEL`, `GEMINI_AGENT_MERGE_PATH`,
  `GEMINI_AGENT_CLONE`, `SECURITY_SCAN_FAIL_ON`, `DEBUG`, `ACTIONS_STEP_DEBUG`.
  *(Frozen CLI-only: `GEMINI_MODEL`, `GEMINI_REVIEW_MODEL`, `GEMINI_SECURITY_REVIEW_MODEL`,
  `GEMINI_MERGE_MODEL`, `GEMINI_CLI_VERSION`, `GEMINI_DEBUG`, `UPLOAD_ARTIFACTS`,
  `GOOGLE_CLOUD_*`, `GCP_WIF_PROVIDER`, `SERVICE_ACCOUNT_EMAIL`, `GOOGLE_GENAI_USE_*`.)*
- **Secrets (`secrets.*`):** `GEMINI_API_KEY`, `APP_PRIVATE_KEY` (GitHub App identity),
  `CUSTOM_TOKEN` (npm private packages in `ci-npm.yml`), `GOOGLE_API_KEY` (frozen CLI
  fallback).

### CI, Security Scan & Composite Actions

- **`reusable-ci.yml`:** Dispatches required `language` (`javascript`/`python`/`php`/`java`)
  and `language-version` to `ci-{npm,python,php,java}.yml` and outputs `outcome`. Accepts
  `working-directory`, `extensions` (PHP extensions / Java apt packages),
  `run-lint`/`run-test`/`run-build`, `build-before-test` (JS), and `ref`. Note:
  `reusable-ci.yml` declares **no** `secrets:` block and puts `secrets: inherit` on all four
  language jobs (only `ci-npm.yml` declares optional `CUSTOM_TOKEN` -> `NODE_AUTH_TOKEN`,
  same-owner only — the template's explicit-map comment conflicts with that interface).
- **`reusable-security-scan.yml`:** Dependency audits (`npm audit`, `pip-audit`,
  `composer audit --locked`, Trivy for Java) omit a project build step (though `pip-audit`
  can invoke a dependency's build backend for metadata); opt-in CodeQL (`scan-code: true`)
  runs `autobuild` on the selected ref. Outputs `outcome`. Under default `fail-on: new`
  (`all`, by input or `vars.SECURITY_SCAN_FAIL_ON`, is strict), push/schedule runs stay
  strict; PR runs find/validate the PR base SHA via `actions/scan-base`, audit head, and
  check out the base via `actions/checkout` only when usable. A successful head audit passes
  on its recorded status; a failed head passes only with readable reports, a usable failed
  base audit, compatible settings, and **every head finding present on the base** (compared
  strictly via `actions/compare-advisories`; no usable base -> every head finding counts as
  new). The strict step stays byte-for-byte for any other value.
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

Callers run `reusable-gemini-guard.yml` first; gate CI and security-scan jobs on
`proceed && is_pr && !is_fork` (passing `resolved_ref`); aggregate outcomes into a
`projects` JSON array (`working-directory`, `language`, `language-version`, `ci-outcome`,
`scan-outcome`, kept aligned with the jobs); and invoke dispatch gated on `proceed && is_pr`
(no `is_fork` gate so fork acks post) with an explicit `secrets:` map.
`workflow-templates/gemini.yml` is the canonical caller (`pull_request`:
`opened`/`reopened`/`synchronize`, and `issue_comment`: `created` — omits
`pull_request_review*` so Copilot/bot reviews don't queue `action_required` runs —
per-PR `concurrency`, minimum `permissions`).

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
- **Workflow lockfile (`.github/workflows/actions.lock`):** Direct third-party `uses:` lines
  in workflows and composite actions name full release tags (`actions/checkout@v6.0.2`);
  `gh actions-lock` records commits (including transitive refs, which may be floating) and
  the runner resolves from it when these reusable workflows run.
  - After changing any third-party `uses:` (in workflows or `actions/*/action.yml`), run
    `gh actions-lock` and commit both together (`--relock` advances floating refs). Never
    hand-edit or delete the lockfile.
  - Never write a bare commit SHA in direct `uses:` (the runner silently ignores the lockfile
    when refs mismatch, while `gh actions-lock --verify` still passes). Guarded by
    `tests/test_actions_lockfile.py`. The sole exception is the frozen CLI's
    `google-github-actions/run-gemini-cli` commit SHA.
  - The lockfile covers composite actions only when run through these workflows; direct
    callers rely on their own lockfile.
  - Self CI's `lockfile` job runs `gh actions-lock --verify`.

## AI-Agent / Automation Conventions & Gotchas

### Repo Hygiene & Git

- Fetch and reconcile with upstream before committing (Dependabot churn makes stale bases
  costly). If a branch's upstream shows `[gone]`, confirm it was merged before deleting it
  and returning to `master`.
- Inspect/reply to inline PR comments via `gh api repos/{owner}/{repo}/pulls/{n}/comments`
  and `.../comments/{comment_id}/replies`.

### Merge & Prompt Policy (Both Engines)

- **Merge safety policy (prompt policy):** Classify each failure **related** vs
  **unrelated/pre-existing** (when in doubt -> related). Related failures must pass or be
  remediated; unrelated pre-existing failures (including security) do not block. Any
  **Critical / High** review or security finding must block with **REQUEST_CHANGES**
  (never re-enable auto-merging past a Critical without a confirm-fix-on-remote guard).
- **Enforcement boundaries:** Deterministic workflow checks skip the merge model when an
  active `CHANGES_REQUESTED` review exists before the run, and fail closed post-run unless
  the PR became merged after the snapshot or gained an `APPROVED` or `CHANGES_REQUESTED`
  review ID absent from the snapshot (they do not verify which actor caused either outcome).
  `expectedHeadSha` is a prompt instruction (when an expected head is supplied, the action
  verifies before the run that the head equals it), and the remediation token can push to any
  unprotected branch. Direct `git` pushes/merges to the default branch are forbidden; remediations go to
  `head_ref`, while the supported PR merge tool squash-merges into base.
- **Merge mechanism:** Agent engine merges **only** via `merge_pull_request` (no `gh` or
  token in the sandbox), with a prompt-level bounded check-and-retry rule (up to two
  `pull_request_read(method="get")`-checked retries on MCP session, transport, or upstream
  5xx errors; never on GitHub rejections). Frozen CLI fallback tries MCP `merge_pull_request`,
  falling back to `gh pr merge <n> --squash` (token from env). Never pass tokens in argv
  (`curl`).
- **Prompt authoring (`.github/commands/*.toml`):** Write `mcp_github_*`-prefixed tool names
  (`build_request.py` tells the agent they are the `<name>` tools of the hosted `github`
  MCP server and sets `X-MCP-Tools`). Never write literal `@{` or `!{` anywhere outside the
  `@{.gemini-context.json}` placeholder. Inject JSON arrays like `PROJECTS` with
  `jq --argjson`, never `--arg`.

### Frozen Gemini CLI Gotchas (Only When Touching `gemini-{review,merge}.yml`)

- `gemini-flash-latest` is a deliberate floating alias — do not propose upgrading it.
  `GEMINI_CLI_VERSION` defaults to pinned `0.46.0` (newer releases tighten env/MCP
  permissions).
- Keep `GEMINI_DEBUG` off (unset falls back to `ACTIONS_STEP_DEBUG`; multi-MB stderr can
  exceed Actions' template size limit). For observability use `UPLOAD_ARTIFACTS=true`: the
  code-review and merge passes write `.gemini/telemetry.log` and honor `UPLOAD_ARTIFACTS`,
  while the security pass writes `.gemini/telemetry-security.log` and hardcodes artifact
  upload off. (`gemini-merge.yml`'s failure diagnostic still mentions `GEMINI_DEBUG=true`.)
- `tools.core` must list `mcp_github_*` FQNs (acts as a global allowlist) and unscoped
  `"run_shell_command"` (no argument pattern) so YOLO/security passes can run `git diff`.
- `@{file}` silently drops gitignored paths (verified in 0.46.0), so **never move
  `.gemini-context.json` back under `.gemini/`** (consumer repos may gitignore `.gemini/`);
  keep it at repo root guarded by `git check-ignore` (the agent engine uses
  `${RUNNER_TEMP}/gemini-context.json`). Unresolved `/command` names are treated as literal
  prompt text without error; `install-gemini-commands` uses `pr-review`/`pr-merge` so
  `run-gemini-cli` does not overwrite them with bundled `gemini-review.toml`.

### Permissions & Security Scanning

- **Startup permission validation:** GitHub validates every nested job's `permissions:`
  against the caller's grant at startup regardless of `if:`. Jobs needing elevated
  permissions for an opt-in feature (e.g. CodeQL) must omit job-level `permissions:` and
  document the runtime grant opt-in callers must supply.
- **No project build in dependency audits:** Audit jobs must never build the project, run
  installer scripts, or trigger project build hooks (note: `pip-audit` can invoke a
  dependency's build backend for metadata, and opt-in CodeQL runs `autobuild`).
- **Static lockfile auditing:** Audit pre-existing lockfiles or export read-only without
  resolving (e.g. `uv export --frozen --no-emit-project --no-hashes`).
- **Conditional tool installation:** Install auxiliary scanning tools (e.g. `uv`) only when
  needed (e.g. `uv.lock` is present).

### Reviewing PRs

See [.github/copilot-instructions.md](.github/copilot-instructions.md) for PR review
guidance (first-pass completeness, severity priority, intentional patterns, and merge/scan
policy context).
