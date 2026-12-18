# AGENTS.md

This file provides guidance to AI agents when working with code in this repository.

> **This is the single source of truth for AI-agent guidance.** Tool-specific files
> such as `CLAUDE.md` link here rather than duplicating content — please keep all
> guidance in this file and update it in the same commit as any related code change.

## Project Overview

This is `.github` — an **organization-level repository of reusable GitHub Actions
workflows, composite actions, and starter workflow templates**. Its centerpiece is a
**Gemini-powered automation** that reviews pull requests, runs a security pass, and
conditionally squash-merges them. There is no application to build here; everything in this
repo is consumed by *other* repositories via pinned references.

Because changes here drive automation that runs in other repositories, **correctness and
security matter far more than style.** A bad change can mis-merge or block PRs org-wide.

The executable code in-repo is the Python test suite under `tests/`, which validates
the workflow templates and language-support matrix (run with `pytest`), and the Python
scripts the composite actions run (`actions/gemini-agent/build_request.py`,
`actions/compare-advisories/compare_advisories.py`), which the suite also covers. Some tests
execute the workflows' inline scripts, so `node`, `bash` and `git` must be on `PATH`. Do **not** run
builds — there is no app build.

## Repository Layout

```
.github/
  workflows/
    reusable-gemini-guard.yml      # trigger policy + PR-head ref resolution (shared gate)
    reusable-gemini-dispatch.yml   # entry point: guard, then fan out on the command
    gemini-review.yml              # code-review pass + security pass (2 Gemini calls)
    gemini-merge.yml               # classify failures, optionally remediate, squash-merge
    gemini-agent-review.yml        # default engine (vars.GEMINI_ENGINE unset or 'agent'): one review run
    gemini-agent-merge.yml         # default engine: merge run, same gates as gemini-merge.yml
    reusable-ci.yml                # language dispatcher → ci-{npm,python,php,java}.yml
    ci-npm.yml / ci-python.yml / ci-php.yml / ci-java.yml   # per-language CI
    reusable-security-scan.yml     # dependency audit + optional CodeQL
  commands/
    pr-review.toml                 # the review prompt
    pr-merge.toml                  # the review-and-merge prompt (encodes merge policy)
  copilot-instructions.md          # review guidance for AI reviewers of THIS repo
actions/
  setup-node-env/ setup-python-env/ setup-php-env/ setup-java-env/   # composite actions
  gemini-agent/                    # runs a prompt on the Gemini API managed agent (default engine)
  scan-base/ compare-advisories/   # the security scan's fail-on: new mode (the default)
workflow-templates/                # starter workflows (ci, security-scan) + *.properties.json
tests/                             # pytest suite validating templates + language support
docs/ARCHITECTURE.md               # deep-dive on every workflow/action (see below)
GEMINI.md                          # links to AGENTS.md (single source of truth)
README.md / QUICKSTART.md / CONTRIBUTING.md / examples/
```

## Architecture Overview / Workflow Catalog

The full per-workflow, per-action, per-input catalog lives in
**[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** — read it before changing any workflow,
prompt, composite action, or template. The summary below is enough for orientation.

### Reusable Workflows & Composite Actions (what each does)

**Gemini automation** (`reusable-gemini-dispatch.yml` → `gemini-review.yml` /
`gemini-merge.yml`, driven by `.github/commands/*.toml`):

- **Guard** (`reusable-gemini-guard.yml`) is the single source of truth for the trigger
  policy. It allows only non-fork `pull_request` events, opened/reopened issues, and
  `@gemini-cli`-prefixed comments from an `OWNER`/`MEMBER`/`COLLABORATOR` human user; it
  derives the command (`review`, `review-and-merge`, `merge`, `fallthrough`,
  `unsupported-fork`), resolves the PR head ref (via the API for `issue_comment` events,
  whose payload has no PR head SHA), and computes `is_fork` **failing closed** (fork PRs
  are unsupported and never receive secrets). Dependabot PRs map to `review-and-merge`.
  Downstream callers run it as their **first job** — before any job that checks out code
  or receives secrets — gate CI on `proceed`/`is_pr`/`is_fork`, and feed `resolved_ref`
  to their CI/scan/dispatch calls. Dispatch calls it internally too, so caller-side and
  dispatch-side gates cannot drift.
  - Inputs: `ref` (optional override). Outputs: `proceed`, `command`, `request`,
    `additional_context`, `merge_instructions`, `merge_bare`, `resolved_ref`, `is_fork`, `is_pr`,
    `issue_number`.
- **Dispatch** runs the guard, then (for allowed events) posts the acknowledgement
  comment and fans out to review/merge.
  - Inputs: `projects` (optional JSON string, default `[]`), `ref` (optional).
  - Secrets (all optional, forwarded explicitly to review/merge — `secrets: inherit`
    only works between same-owner workflows): `GEMINI_API_KEY`, `GOOGLE_API_KEY`,
    `APP_PRIVATE_KEY`. A distinct identity for PR updates comes from the GitHub App
    path (`vars.APP_ID` + `APP_PRIVATE_KEY`); otherwise the default token is used.
  - Callers must grant at least `contents: write`, `pull-requests: write`,
    `issues: write`, `id-token: write` — the caller's token caps what called reusable
    workflows can do, and GitHub validates nested `permissions:` requests against it.
    `security-events: write` + `actions: read` are needed only when CodeQL is enabled
    (`reusable-security-scan` with `scan-code: true`).
- **Review** runs two *separate* Gemini invocations in one job: a code-review pass
  (code-review extension, GitHub MCP `v0.27.0`) and a security pass (security extension,
  GitHub MCP `v0.18.0`, `/security:analyze-github-pr`). They must stay separate —
  loading both extensions in one invocation causes tool-registration collisions. Their
  outputs are folded into one `review_summary`.
- **Merge** classifies each CI/security failure, may apply+push a low-risk remediation to
  the PR's source branch, then squash-merges — subject to the merge policy below. A
  post-run gate verifies the run left a **durable** outcome (actually merged, or actually
  submitted a new decisive review), comparing against a pre-run snapshot of review IDs.
- **Agent engine (the default since v1.0.0).** With the consumer variable `GEMINI_ENGINE` unset or
  `agent`, dispatch routes the same commands to `gemini-agent-review.yml` /
  `gemini-agent-merge.yml`, which run the same prompt files on a Gemini API managed agent
  through `actions/gemini-agent` (pinned `gemini-api` CLI, checksum-verified). Any other value (`cli`
  is the documented one) keeps the Gemini CLI jobs, which behave as before — keep it that way: the
  engine predicate is the only edit the agent path may make to the Gemini CLI jobs. One agent run replaces the two review
  passes; the merge workflow keeps the pre-run snapshot, the blocking-review skip and the
  durable-outcome gate. The run step owns the whole lifecycle (build request, start, poll,
  cancel on timeout or job cancellation) — read its header comment before changing it.
  Models: `GEMINI_AGENT_REVIEW_MODEL` / `GEMINI_AGENT_MERGE_MODEL`; needs `GEMINI_API_KEY`.
  A clean merge (approving review of the head, no failed project outcome, no extra
  instructions) gets a "direct merge path" prompt section that skips the second review; the
  choice is made in `build_request.py`, never by the model. A merge-only command hands over
  no review, so the review account's standing approval of the head commit is read from the
  pull request and held to the same checks. It is the default
  (`GEMINI_AGENT_MERGE_PATH` unset or `direct`); `full` repeats the review.
  `GEMINI_AGENT_CLONE=shallow` (opt-in) sends no repository source: the agent is told to
  fetch the pull request head and base itself, 50 commits deep (a review always, a merge
  only when it needs the code), so the start request has no clone to wait for. Unset or
  `full` keeps the API's full clone.
- Repo-vars consulted: `APP_ID`/`APP_PRIVATE_KEY` (GitHub App identity),
  `GEMINI_*_MODEL`/`GEMINI_MODEL`, `GEMINI_CLI_VERSION`, `GEMINI_DEBUG`,
  `UPLOAD_ARTIFACTS`, and the GCP/Vertex vars (`GOOGLE_CLOUD_*`, `GCP_WIF_PROVIDER`,
  `SERVICE_ACCOUNT_EMAIL`, `GOOGLE_GENAI_USE_*`).

**`reusable-ci.yml`** — dispatches on `language` (javascript/python/php/java) to a
per-language sub-workflow; exposes a single `outcome` output. Key inputs: `language`*,
`language-version`*, `working-directory`, `extensions` (PHP extensions / Java apt
packages), `run-lint`/`run-test`/`run-build`, `build-before-test` (JS), `ref`. Optional
`CUSTOM_TOKEN` secret (JS private packages).

**`reusable-security-scan.yml`** — dependency audit per language (`npm audit`,
`pip-audit`, `composer audit --locked`, Trivy for Java) plus optional CodeQL
(`scan-code`). Runs independently of CI and against untrusted refs, so it never builds the
project. Exposes an `outcome` output. The default `fail-on: new` mode (`all`, by input or `vars.SECURITY_SCAN_FAIL_ON`, is strict)
audits the head, then checks the base out where the head was (`actions/checkout`) and audits it under its own settings, and passes a failed head audit only when
the base's audit failed too and every finding the head names is also on the base (head exit
status first, strict parsing, fail closed); the strict step stays byte-for-byte and runs for
any other value.

**Composite actions** (`actions/<name>`) — `setup-node-env`, `setup-python-env`,
`setup-php-env`, `setup-java-env`: set up the toolchain with caching and best-effort
dependency install. `setup-java-env` auto-detects Maven/Gradle and outputs `build-tool`;
its dependency cache is an explicit `actions/cache` with a `restore-keys` prefix fallback
(not setup-java's built-in cache, which has none), so build-file changes restore the
closest previous cache instead of downloading everything cold.

## How Downstream Repos Consume These

Downstream repos reference this repo by **pinned release tag**:

```yaml
# Reusable workflow (note the doubled .github/.github path)
uses: zmihai/.github/.github/workflows/reusable-ci.yml@vX.Y.Z
# Composite action
uses: zmihai/.github/actions/setup-node-env@vX.Y.Z
```

To wire up the Gemini automation, a downstream repo runs `reusable-gemini-guard.yml` as
its first job, then `reusable-ci.yml` and `reusable-security-scan.yml` per project (gated
on the guard's `proceed`/`is_pr`/`is_fork` and checking out the guard's `resolved_ref`),
aggregates their `outcome`s into a `projects` JSON array (`working-directory`, `language`,
`language-version`, `ci-outcome`, `scan-outcome` per project), and passes it to the Gemini
workflows with an explicit `secrets:` map (inherit does not cross owners). `workflow-templates/gemini.yml` is the canonical caller
(trigger set including `pull_request: synchronize`, per-PR `concurrency` group, and the
minimum `permissions` grant); see also `README.md` / `QUICKSTART.md` / `examples/`.

**Operational practice:** merge serialization is **per PR**, via the caller template's
`concurrency` group; the merge workflow deliberately has no group of its own. (A former
repo-wide merge group let queued merge runs be silently evicted — Actions keeps only one
pending run per group — leaving simultaneous Dependabot PRs reviewed but unmerged.)
Merges of different PRs may race; the losing merge fails visibly, and Dependabot
auto-rebases when the base moves, triggering a fresh run.

## Versioning & Release

- The repo is released as semver tags. All in-repo `@vX.Y.Z` references (README, QUICKSTART,
  examples, templates) point at that same tag.
- **The workflows reference this repo's own composite actions as `$/actions/<name>`** — the
  self repository reference, which resolves to this repository at the commit the workflow is
  running from and takes no `@ref`. A consumer calling `reusable-ci.yml@vX.Y.Z` therefore
  gets the composite actions from that same tag, and a consumer pointed at a branch of this
  repo gets that branch's copies.
  Never write `zmihai/.github/actions/...@vX.Y.Z` inside `.github/workflows/` (the tag does
  not exist until the release is published), and never use `$/` in `workflow-templates/` (in
  a consumer it resolves to the consumer's repo). `tests/test_self_repository_refs.py`
  guards both against honest mistakes.
- **A release is not just a tag.** Cutting a new version requires sweeping every in-repo
  `@vX.Y.Z` reference to the new tag — the README, QUICKSTART, examples and templates
  contain many. Bump them all in the release commit, then tag. The workflow files
  themselves carry no version and need no sweep.
- **Workflow templates are served from the default branch, not a tag** — edits to
  `workflow-templates/` take effect immediately without a release. (The `uses:` lines
  *inside* the templates still carry a pinned tag that must be bumped on release.)
- **Third-party actions are pinned by the workflow lockfile**, `.github/workflows/actions.lock`
  (generated by GitHub's `gh actions-lock` extension). The `uses:` lines name a full release
  tag (`actions/checkout@v6.0.2`); the lockfile records the commit for each of them and for
  every action they pull in transitively, and the runner resolves actions from it — also
  when a consumer calls these workflows, with no lockfile of its own.
  - After changing any third-party `uses:` (in a workflow or in `actions/*/action.yml`), run
    `gh actions-lock` and commit the workflow and the lockfile together. Never edit the
    lockfile by hand and never delete it to clear an error. `gh actions-lock --relock`
    advances floating refs.
  - **Do not write a bare commit SHA in a `uses:` line.** The tool keys the lockfile by tag,
    and when a workflow's `uses:` lines do not match its lockfile entries the runner
    silently ignores the lockfile for that workflow, while `gh actions-lock --verify` still
    reports it valid. `tests/test_actions_lockfile.py` guards this. The one exception is
    `google-github-actions/run-gemini-cli`, pinned to a commit on `main` because the commit
    we need has no release tag; its lockfile entry is keyed by that SHA.
  - The lockfile covers the composite actions only when they run through these workflows. A
    consumer that calls `actions/<name>` directly is covered by its own lockfile, if it has one.
  - Self CI's `lockfile` job runs `gh actions-lock --verify`.

## AI-Agent / Automation Conventions & Gotchas

These are durable rules, several learned the hard way. Verify against the current source
before relying on them.

**Remotes & branching:**

- **`git fetch` and reconcile against upstream before committing.** Dependabot churn
  makes stale local copies costly to rebase later.
- If a branch's upstream shows `[gone]`, it was almost certainly squash-merged — switch to
  `master` and delete the dead branch.

**Gemini / merge automation:**

- **`gemini-flash-latest` is a deliberate, capable choice** (a floating alias for the current
  Flash release). Do
  not treat it as weak or propose "upgrading" it. On the Gemini CLI engine, model selection is
  `GEMINI_*_MODEL` → `GEMINI_MODEL` → `gemini-flash-latest`.
- **Keep `GEMINI_DEBUG` `false`/unset.** Debug-on emits multi-MB stderr that exceeds GitHub
  Actions' template object-size limit and fails the job. For observability use
  `UPLOAD_ARTIFACTS=true` (uploads `stdout.log`/`stderr.log`/`telemetry.log`) — note that
  **MCP tool calls appear only in `telemetry.log`, not `stdout.log`**.
- **`GEMINI_CLI_VERSION` defaults to a pinned `0.46.0`, not floating `latest`** — newer CLI
  releases tightened env/MCP permissions and need prompt/action updates first.
- **`tools.core` must list the MCP tools by their `mcp_github_*` FQNs** for the GitHub MCP
  tools to reach the model (it acts as a global allowlist that also filters MCP tools).
- **The security pass needs UNSCOPED `run_shell_command`** in `settings.tools.core` — it
  runs `git diff` etc. A scoped allowlist (cat/echo/grep/…) makes every git command
  "denied by policy" and fails the step.
- **Merge mechanism:** merge via the MCP `merge_pull_request` tool, falling back to
  `gh pr merge <n> --squash` (token from env). **Never** `curl` with a token in argv (it
  leaks into telemetry), and **never** push/merge to the default branch — remediation fixes
  go to the **PR's source branch** (`head_ref`).
- **Merge safety policy:** classify each failure
  **related** vs **unrelated/pre-existing** (when in doubt → related); related failures
  must pass or be remediated, unrelated pre-existing failures (including security) do not
  block; any **🔴 Critical / 🟠 High** review or security finding → **REQUEST_CHANGES**
  (block, never auto-merge). A "remediate-then-merge everything" variant was tried and
  **rolled back** because it merged an unfixed Critical — do not re-enable a posture that
  auto-merges past a Critical without a confirm-fix-on-remote guard.

**Gemini prompt-authoring & sandbox conventions:**

- **GitHub MCP Tool Naming:** Use the exact **`mcp_github_*`-prefixed** tool names in prompt templates (e.g., `mcp_github_pull_request_review_write`). Bare names are wrong.
- **Parsing JSON Arrays with `jq`:** Inject JSON-array variables (like `PROJECTS`) into `.gemini-context.json` with `jq --argjson` instead of `--arg` (which stringifies it and breaks array-typed schemas).
- **Custom /commands must be installed, with non-colliding names:** the CLI treats an unresolved `/command` as literal prompt text (no error), and run-gemini-cli copies its own bundled commands (including a `gemini-review.toml`) into `.gemini/commands/` right before the CLI runs, overwriting same-named files. Hence the `install-gemini-commands` composite action and the `pr-review`/`pr-merge` names.
- **`@{file}` includes silently drop gitignored paths:** the Gemini CLI's at-file include filters through `.gitignore`/`.geminiignore` (verified in 0.46.0) — an ignored file vanishes from the prompt with no error. That's why the prompt context file lives at the repo root as `.gemini-context.json` (several consumer repos gitignore `.gemini/`) and why the Prepare-prompt-context steps guard it with `git check-ignore`. Never move it back under `.gemini/`.
- **YOLO Mode Tool Policy:** To allow unrestricted shell execution in YOLO mode, specify `"run_shell_command"` with **no** arguments (specifying an argument like `"run_shell_command(echo)"` restricts execution only to that command).

**Permissions in reusable workflows:**

- **GitHub validates every nested job's `permissions:` request against the caller's grant
  at startup, regardless of `if:` conditions.** A conditionally-skipped job with a
  `permissions:` block exceeding the documented caller baseline startup-fails every
  least-privilege caller — even though the job would never run. Jobs whose permissions
  exceed the baseline for an opt-in feature (e.g. CodeQL) must carry **no** job-level
  `permissions:` block; document the runtime needs instead and have opt-in callers grant
  them.

**Reusable security scan & dependency auditing rules:**

- **No Build on Untrusted PRs:** Workflows or steps triggered on untrusted PR refs (such as dependency scans) must **never build the project, run installer scripts, or trigger build hooks** (e.g., running `pip install .` on a custom `setup.py`/`pyproject.toml` or compiling Java projects during audit jobs). This prevents untrusted PRs from executing arbitrary code on our runners.
- **Static Lockfile/Manifest Auditing:** Perform dependency audits on static, pre-existing lockfiles or generate them using strictly read-only, non-resolving commands (such as `uv export --frozen --no-emit-project --no-hashes`).
- **Conditional Tool Installation:** Install auxiliary scanning tools (such as `uv`) conditionally inside workflows (e.g., only if `uv.lock` is present in the working directory). Do not install them unconditionally to avoid unnecessary package-download runtime, dependency overhead, and supply-chain security surface area to repositories that do not use them.

**Inline PR review & comment management via `gh` CLI:**

- When requested to check inline PR review comments or reply to them, use the GitHub REST API via the `gh` CLI for direct and accurate interaction:
  * **Fetch all inline comments:**
    ```bash
    gh api repos/{owner}/{repo}/pulls/{pull_number}/comments
    ```
  * **Reply to an inline comment thread:**
    ```bash
    gh api --method POST -H "Accept: application/vnd.github+json" \
      /repos/{owner}/{repo}/pulls/{pull_number}/comments/{comment_id}/replies \
      -f body="Your reply text"
    ```
    *(Note: Use single quotes for inner strings in PowerShell to avoid escaping issues).*

**Reviewing PRs against this repo** (see `.github/copilot-instructions.md`):

- Be comprehensive on the first pass; prioritize correctness/security over style.
- **Respect intentional patterns:** release-tag `uses:` refs backed by the lockfile and
  deliberately quoted workflow expressions are intentional — do not flag them.
- Review merge-automation changes against the **related/unrelated** policy, not an "all
  checks must pass" assumption. The durable-outcome gate intentionally fails closed and
  detects this run's outcome by snapshotting review IDs (not timestamps).

## Key Files Reference

- `.github/workflows/reusable-gemini-guard.yml` — shared trigger policy + ref/fork resolution.
- `.github/workflows/reusable-gemini-dispatch.yml` — entry point / command router.
- `.github/workflows/gemini-review.yml` — code-review + security passes; builds `review_summary`.
- `.github/workflows/gemini-merge.yml` — merge policy execution + durable-outcome gate.
- `.github/workflows/gemini-agent-review.yml` / `gemini-agent-merge.yml` — the default agent engine.
- `actions/gemini-agent/action.yml` + `build_request.py` — agent run lifecycle and request builder.
- `.github/commands/pr-merge.toml` — the prompt encoding the merge/remediation policy.
- `.github/commands/pr-review.toml` — the review prompt (severity levels, comment format).
- `.github/workflows/reusable-ci.yml` + `ci-{npm,python,php,java}.yml` — reusable CI.
- `.github/workflows/reusable-security-scan.yml` — dependency audits + CodeQL.
- `actions/setup-{node,python,php,java}-env/action.yml` — composite setup actions.
- `workflow-templates/` — starter workflows + `*.properties.json` auto-suggestion patterns.
- `tests/` — pytest suite validating templates and language support.
- `GEMINI.md` — links to `AGENTS.md` as the single source of truth.
- `.github/copilot-instructions.md` — review guidance for AI reviewers of this repo.
- `README.md` / `QUICKSTART.md` — downstream consumption examples and full input/secret docs.
- `docs/ARCHITECTURE.md` — the full deep-dive catalog.
