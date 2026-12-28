# .github - Common Workflows & Actions

This repository contains reusable workflows, composite actions, and workflow templates that can be used across all repositories in this organization.

## 📋 Contents

- [Reusable Workflows](#reusable-workflows)
- [Gemini AI Workflows](#gemini-ai-workflows)
- [Composite Actions](#composite-actions)
- [Workflow Templates](#workflow-templates)
- [Usage Examples](#usage-examples)

---

## 🔄 Reusable Workflows

Reusable workflows are stored in `.github/workflows/` and can be called from other repositories.

### CI Workflow

**Path:** `.github/workflows/reusable-ci.yml`

A comprehensive CI workflow that handles linting, testing, and building for multiple languages. Use this workflow to generate the `ci-outcome` for the Gemini Review/Merge workflows.

**Inputs:**
- `language` (string, default: 'javascript'): Language to use ('javascript', 'python', 'php', or 'java')
- `language-version` (string): Version of the language to use (examples: '20' for JS, '3.11' for Python, '8.4' for PHP, '21' for Java)
- `working-directory` (string, default: '.'): Working directory for commands
- `extensions` (string, default: ''): Extra extensions or packages to install during environment setup. For **PHP** these are passed as extensions to `shivammathur/setup-php`. For **Java** these are installed as apt system packages before the build (e.g. `protobuf-compiler` to provide `protoc`). Not yet used by JS/Python.
- `run-lint` (boolean, default: true): Run linting. For Java this always compiles main + test sources, and additionally runs SpotBugs/Checkstyle when those plugins are configured.
- `run-test` (boolean, default: true): Run tests
- `run-build` (boolean, default: true): Run build (JS and Java). For Java this runs Maven `package` with tests skipped, or Gradle `assemble` so lint/check tasks remain controlled by `run-lint`.
- `build-before-test` (boolean, default: false): Run build before tests (JS only)
- `ref` (string, optional): The branch, tag or SHA to checkout. Automatically resolves the PR head SHA if available. Defaults to `github.sha` otherwise.

**Outputs:**
- `outcome`: The result of the CI run (`success` or `failure`).

**Secrets:**
- `CUSTOM_TOKEN` (optional): Custom token for private packages (JS only)

**Example Usage:**
```yaml
# The ref-resolution job inside the called workflow requests these reads;
# GitHub validates nested permission requests against this grant at startup.
permissions:
  contents: read
  issues: read
  pull-requests: read

jobs:
  ci:
    uses: zmihai/.github/.github/workflows/reusable-ci.yml@v1.1.1
    with:
      language: 'php'
      language-version: '8.4'
      run-lint: true
```

### Security Scan Workflow

**Path:** `.github/workflows/reusable-security-scan.yml`

Performs security scanning including dependency audits and CodeQL analysis. Supports JavaScript, Python, PHP, and Java. Use this workflow to generate the `scan-outcome` for the Gemini Review/Merge workflows.

Dependency scanning uses the native auditor per language:
- **JavaScript**: Uses `npm audit`.
- **Python**: Uses `pip-audit` against committed `requirements*.txt` or `requirements/*.txt` files. For `uv`-managed projects, if a `uv.lock` is present, it is automatically exported to a temporary requirements file (`uv export --frozen`, read-only, no project build) before running the audit.
- **PHP**: Uses `composer audit`.
- **Java**: Uses a [Trivy](https://github.com/aquasecurity/trivy) filesystem scan (fails on `MEDIUM`/`HIGH`/`CRITICAL` vulnerabilities). Trivy's filesystem scan reads Maven `pom.xml` files and committed Gradle/SBT lockfiles (it does not open built JAR/WAR artifacts); a Gradle project with only `build.gradle`/`build.gradle.kts` may not have its dependencies fully assessed by this reusable workflow.

The security scan workflow is independent from the CI workflow and does not build Java projects or generate dependency lockfiles before scanning. CodeQL (`scan-code: true`) covers Java code analysis natively.

**Failing only on new findings (the default from v1.0.0; opt-in in v0.19.0).** A strict dependency scan fails whenever its audit does, so an advisory published against the default branch turns every pull request red until someone fixes it, and the Gemini agent engine then takes its longer merge path on all of them. To keep the strict scan on pull requests, set `fail-on: all` or the repository variable `SECURITY_SCAN_FAIL_ON=all`. In the default mode (`new`), the head is audited with the strict scan's own command and threshold, and its exit status decides first: when it passes, the scan passes. A pull request run then checks the pull request's base commit out where the head was and audits it as a strict scan of the base would, under the base's own settings and without the head's caches (Trivy shares the head scan's database), and when the head's audit failed, the scan passes only when the base's audit failed too and every finding the head's report names, by package and advisory, is also in the base's report. So a version bump that keeps an advisory (or fixes some of them) keeps the rest as already there. For npm, a package also counts with each vulnerable package it depends on, and only advisories and dependencies at or above the strict threshold (moderate) count; npm lists advisories per package rather than per install location, so an advisory the base already reports for a package passes when the pull request brings it to another install of that package. Those become warnings, and the job summary lists the new, the already present and the no longer reported findings. Anything short of that proof fails the scan, as the strict scan would: no pull request base (a push to the default branch, a schedule), a base that cannot be checked out or audited, a project directory the base does not have, or one where npm or uv would find a different project than on the head (for uv, only when the working directory has a `uv.lock`: then any `uv.lock` or `pyproject.toml` added, removed or moved between it and the repository root, tool settings included), a root `trivy.yaml` that differs from the head's in any way, a `uv.lock` export that would be written through a symbolic link or outside the workspace, a Java head with a `.cache/trivy` entry or a base with a top-level `trivy` entry, a base checkout that leaves files the base does not track (submodule directories included), an unreadable report or one of a shape the comparison does not know (a newer Composer failure kind, for instance), or a failure whose report names no finding. For Trivy, a finding is also the file it was found in (not the installed version), so the same advisory in a new module counts as new. Findings the head no longer reports are listed as such (fixed, or suppressed by the head's own settings). For Composer, whose report lists abandoned packages whether or not they fail the audit, a pull request that changes `config.audit` or `config.policy` is compared with no base, and a report with filter-list or cooldown findings (Composer 2.11) fails as the strict scan would. A branch that lacks a fix the base has counts that finding as new until it is rebased. The head is audited with JSON output, so a failure of the strict scan's text report alone (an npm crash rendering an `info`-only advisory, a `trivy.yaml` with an invalid report format) does not fail this mode. CodeQL is unaffected.

**Inputs:**
- `scan-dependencies` (boolean, default: true): Scan dependencies for vulnerabilities
- `scan-code` (boolean, default: false): Run CodeQL analysis
- `language` (string, default: 'javascript'): Language for CodeQL ('javascript', 'python', 'php', or 'java')
- `language-version` (string, optional): Language version to use (20, 3.11, 8.4, etc)
- `working-directory` (string, default: '.'): Working directory
- `ref` (string, optional): The branch, tag or SHA to checkout. Automatically resolves the PR head SHA if available. Defaults to `github.sha` otherwise.
- `fail-on` (string, default: ''): `new` or `all` (see above). Empty reads the repository variable `SECURITY_SCAN_FAIL_ON`, then `new`; any value other than `new` (in any case) is strict.

**Outputs:**
- `outcome`: The overall result of the security scans (`success` or `failure`).

**Example Usage:**
```yaml
permissions:
  contents: read
  issues: read
  pull-requests: read
  # Needed only because scan-code is true below (CodeQL):
  security-events: write
  actions: read

jobs:
  security:
    uses: zmihai/.github/.github/workflows/reusable-security-scan.yml@v1.1.1
    with:
      scan-dependencies: true
      scan-code: true
      language: 'php'
      language-version: '8.4'
```

---

## 🤖 Gemini AI Workflows

These workflows integrate Google Gemini for automated PR reviews and merging. From v1.0.0 the reviews and merges run on the [Gemini agent engine](#gemini-agent-engine-the-default-from-v100) unless the repository variable `GEMINI_ENGINE` is set to `cli`; the model and CLI version variables in the next section, and the Gemini Review and Gemini Test & Merge sections, describe the Gemini CLI engine.

### Gemini Model Selection (Gemini CLI engine)

The agent engine has its own model variables (see its section). The Gemini CLI workflows select models from task-specific variables first, then fall back to the shared `GEMINI_MODEL` variable. If neither is set, the workflow uses `gemini-flash-latest`.

- `GEMINI_REVIEW_MODEL`: Pull request review model.
- `GEMINI_SECURITY_REVIEW_MODEL`: Security-focused review model.
- `GEMINI_MERGE_MODEL`: Merge workflow model.
- `GEMINI_MODEL`: Shared fallback model for all Gemini tasks.
- `GEMINI_CLI_VERSION`: Optional Gemini CLI version override. If unset, the
  Gemini workflows pin to `0.46.0` instead of floating `latest`, because newer
  CLI releases tightened environment/MCP permissions and require prompt/action
  updates before they can safely replace the pinned default.

### Gemini Guard

**Path:** `.github/workflows/reusable-gemini-guard.yml`

The single source of truth for the Gemini trigger policy. Run it as the **first job** of your caller workflow — before any job that checks out code or receives secrets — and gate everything downstream on its outputs. `reusable-gemini-dispatch` calls it internally too, so your gate and the dispatch's gate can never drift apart.

It validates the trigger (non-fork `pull_request` events; `issues` opened/reopened; comments/reviews starting with `@gemini-cli` from an `OWNER`/`MEMBER`/`COLLABORATOR` human user — and `@gemini-cli` commands in *any* event, including issue bodies, are honored only from such authors), resolves the PR head SHA (via the API for `issue_comment` events, whose payload carries no PR head — without this a caller-side build silently builds the default branch), and computes `is_fork` **failing closed**.

**Inputs:**
- `ref` (string, optional): Overrides PR-head resolution.

**Outputs:**
- `proceed` (`'true'`/`'false'`): Whether the event passes the trigger policy. Gate every downstream job on this.
- `resolved_ref`: The PR head SHA (or the `ref` input, or the event SHA). Pass it as the `ref` input of `reusable-ci`, `reusable-security-scan`, and `reusable-gemini-dispatch` so every job builds and reviews the same commit.
- `is_fork` (`'true'`/`'false'`): Fails closed — never build or expose secrets to the ref when `'true'`.
- `is_pr` (`'true'`/`'false'`): Whether the event relates to a PR. Use it to skip build jobs on plain issues.
- `command`, `request`, `additional_context`, `merge_instructions`, `merge_bare`, `issue_number`: The parsed `@gemini-cli` command and its context (`merge_instructions` is the text after a merge-only command, which only the agent engine reads; `merge_bare` is `true` when there was none).

**Recommended caller-side gates:**

```yaml
jobs:
  guard:
    uses: zmihai/.github/.github/workflows/reusable-gemini-guard.yml@v1.1.1

  ci:
    needs: guard
    if: >-
      needs.guard.outputs.proceed == 'true' &&
      needs.guard.outputs.is_pr == 'true' &&
      needs.guard.outputs.is_fork == 'false'
    uses: zmihai/.github/.github/workflows/reusable-ci.yml@v1.1.1
    with:
      language: 'javascript'
      language-version: '20'
      ref: ${{ needs.guard.outputs.resolved_ref }}
```

See `workflow-templates/gemini.yml` for the full caller pattern.

### Gemini Dispatch

**Path:** `.github/workflows/reusable-gemini-dispatch.yml`

The entry point for Gemini commands. It parses comments like `@gemini-cli /review` (via the Gemini Guard workflow above) and dispatches to the appropriate workflow.

**Inputs:**
- `projects` (string, optional, default `[]`): JSON list of projects.
- `ref` (string, optional): The branch, tag or SHA to checkout. Automatically resolves the PR head SHA if available. Defaults to `github.sha` otherwise.

**Caller permissions:** the caller's `GITHUB_TOKEN` caps what called reusable workflows can do, so the calling workflow must grant at least:

```yaml
permissions:
  contents: write        # gemini-merge pushes remediation commits and merges
  pull-requests: write   # reviews, review comments, merging
  issues: write          # acknowledgement / failure comments
  id-token: write        # GCP Workload Identity Federation (Vertex AI), if used
```

Callers that also run `reusable-security-scan` with `scan-code: true` (CodeQL) additionally need `security-events: write` and `actions: read` — CodeQL uploads SARIF and reads workflow metadata at runtime. (The `codeql-scan` job deliberately carries no `permissions:` block: GitHub validates nested permission requests against the caller's grant at startup regardless of `if:` conditions, so a static request would startup-fail every least-privilege caller that leaves `scan-code` off.)

### Gemini Review

**Path:** `.github/workflows/gemini-review.yml`

Performs an AI-powered review of a Pull Request, providing feedback and suggestions.

**Inputs:**
- `command` (string, required): The command used to call this workflow.
- `issue_number` (string, required): The issue/pull request number.
- `projects` (string, optional): JSON list of projects.
- `additional_context` (string, optional): Any additional context from the request.
- `ref` (string, optional): The branch, tag or SHA to checkout. Inherited when called via `reusable-gemini-dispatch`. Defaults to the event's ref or PR head SHA for other invocations.

### Gemini Test & Merge

**Path:** `.github/workflows/gemini-merge.yml`

Uses Gemini to analyze CI/Security results and merge the PR when the changes are sound and every failure related to the PR has passed or been remediated; unrelated, pre-existing failures do not block the merge. It can also apply and push a fix for a related failure before merging. It expects a JSON list of projects, each including the `ci-outcome` and `scan-outcome`.

**Inputs:**
- `pull_request_number` (string, required): The PR number.
- `projects` (string, optional, default `[]`): A JSON array of project objects. Each object must follow this schema:
  ```json
  {
    "working-directory": "./python-server",
    "language": "python",
    "language-version": "3.11",
    "ci-outcome": "success",
    "scan-outcome": "failure"
  }
  ```
- `review_summary` (string, optional): Summary from a previous review step.
- `ref` (string, optional): The branch, tag or SHA to checkout. Inherited when called via `reusable-gemini-dispatch`. Defaults to the event's ref or PR head SHA for other invocations.

### Gemini Agent Engine (the default from v1.0.0)

**Paths:** `.github/workflows/gemini-agent-review.yml`, `.github/workflows/gemini-agent-merge.yml`, `actions/gemini-agent`

The engine that handles the `@gemini-cli` commands unless a repository chooses the Gemini CLI. Instead of running the Gemini CLI on the runner, the dispatch workflow starts a Gemini API managed agent (through the pinned `gemini-api` CLI) that works in a sandbox hosted by Google. The trigger policy, the commands, the prompts in `.github/commands/`, the merge policy and the merge gates are the same.

It runs when the consumer repository's variable `GEMINI_ENGINE` is unset or `agent`. Setting the variable to `cli` keeps the repository on the Gemini CLI workflows; nothing else needs to change, and the caller workflow and its permissions are identical for both engines. Up to v0.19.0 the Gemini CLI was the default and this engine was opt-in.

- `GEMINI_ENGINE`: unset or `agent` (in any letter case) selects this engine; `cli`, or any other value, selects the Gemini CLI. A repository that authenticates through Vertex AI or `GOOGLE_API_KEY` only must set `cli`, because this engine needs `GEMINI_API_KEY`. The reason for the default is the model: both agent jobs default to `gemini-helium`, which succeeds `gemini-4-hydrogen`, and Gemini CLI's own README says it is not optimized for Gemini 4 models (it runs them with its legacy prompts and tool definitions). This repository has run neither model on the Gemini CLI engine.
- `GEMINI_AGENT_REVIEW_MODEL`: Review model. Defaults to `gemini-helium`.
- `GEMINI_AGENT_MERGE_MODEL`: Merge model. Defaults to `gemini-helium`.
  Both defaulted to `gemini-4-hydrogen` from v0.18.0 through v1.1.0; set either variable to that ID to keep it.
- `GEMINI_AGENT_MERGE_PATH`: Unset or `direct`, a clean merge skips the second review (see below). Set to `full`, every merge run repeats the review first. A value other than `direct` or `full` fails the merge job. (From v0.17.1 to v0.19.0, unset meant `full`.)
- `GEMINI_AGENT_CLONE`: Unset or `full`, the API clones the whole repository with all of its history before the run starts, and the request that starts the run waits for that clone (it is given two minutes). Set to `shallow`, the request names no repository and the agent fetches only the pull request head and its base branch, 50 commits deep: a review does so as its first step, a merge only when it needs the code (remediation, or a change it cannot judge without the surrounding code). Meant for a large repository, where the full clone is slow. A value other than `full` or `shallow` fails the job. New in v1.1.0, and opt-in while it is being tried.
- `GEMINI_API_KEY` (secret): Required. This engine does not use Vertex AI or `GOOGLE_API_KEY`. For Dependabot pull requests the key must also exist as a Dependabot secret.

What differs from the Gemini CLI engine:

- **One review instead of two.** The code review and the security analysis are a single agent run that posts one pull request review. Its summary ends with a `Security Analysis` and a `Blocking Findings` section, which is what the merge step reads. The review also receives the CI and scan outcomes in `projects`: one that is neither `success` nor `skipped` is a lead to follow into the diff and to name in the summary, and whatever the review finds is reported at its own severity. A failed outcome alone is not a finding; what it means for the merge is the merge step's decision.
- **A clean merge skips the second review (unless `GEMINI_AGENT_MERGE_PATH=full`).** When the review job approved the head commit and its summary ends with an empty `Blocking Findings` section, every outcome in `projects` (any key ending in `outcome`) is `success` or `skipped`, with at least one `success`, and the command carried no extra instructions, the merge agent is told to call the merge tool directly: no second reading of the diff, no second approving review, and a pull request description cut to 2,000 characters. The runner decides this from the data it hands over; the agent is told to fall back to the whole workflow when the review summary names a Critical or High issue, and, when the merge call still fails (immediately on a GitHub rejection or non-`"merged": true` result with no preceding transport or server error, or after the check-and-retry rule — used on every agent merge, see `docs/ARCHITECTURE.md`: up to two `method="get"`-checked retries on MCP session, transport, or upstream 5xx errors — finishes without confirming a merge), to post a single approving review that reports the error or result and states whether a `method="get"` read confirmed it unmerged or its merge status is unknown. Text after a merge-only command (`@gemini-cli /merge <text>`) counts as extra instructions on this engine and is passed to the merge agent (GitHub drops a job output that holds a secret's value; text lost that way still rules out the direct path). A merge-only command (`@gemini-cli /merge`) runs no review job, so the runner reads the review account's own reviews from the pull request instead: when the latest of its approvals, requests for changes and dismissed reviews is an approval of the head commit (and no other of them carries the same timestamp), that review's summary is held to the same conditions. Every other case (a failed or cancelled outcome, a merge-only command without such an approval, a review that only commented, a review summary cut at 20,000 characters, no `projects`) runs the whole workflow as before (unless a blocking review is active, which skips the merge model on either path). The job log says which path a run took (`Merge path: ...`). This saves tokens and is not a merge gate.
- **Where the code runs.** The agent clones the repository in its sandbox. It reaches GitHub only through GitHub's hosted MCP server (limited to the pull request read and review tools, plus the merge tool in a merge run) and through git over `github.com`. Two tokens travel to Google inside the request: the one for the MCP server (the GitHub App token when an App identity is configured, otherwise the job token) and the job token for git, which the sandbox's egress proxy attaches to those git requests. Neither is placed in the sandbox.
- **Network.** A review run can reach `github.com` only. A merge run has open network access, because a remediation installs dependencies and runs the project's checks.
- **What stays a model instruction.** As with the Gemini CLI engine, the model itself calls the merge tool and, for a remediation, runs `git push` with a token that can write to the repository. The prompt tells it to merge only the commit it examined (`expectedHeadSha`) and to push only to the pull request's branch, but neither is enforced outside the model. The workflow checks the head before the run and, with the caller template's concurrency settings, a new push to the pull request cancels the run in flight. Protect the default branch and release tags with branch and tag rules, as for any workflow that holds `contents: write`.
- **Preview dependencies.** The agent and the `gemini-api` CLI are preview software, and the hosted MCP server accepting the Actions job token is observed behaviour that GitHub does not document. A preflight step fails the job early when that stops working.
- **Not available:** `GEMINI_DEBUG`, `UPLOAD_ARTIFACTS`, `GEMINI_CLI_VERSION`, `GEMINI_MODEL`, `GEMINI_REVIEW_MODEL`, `GEMINI_SECURITY_REVIEW_MODEL` and `GEMINI_MERGE_MODEL` have no effect on this engine.

---

## 🎬 Composite Actions

Composite actions are reusable action steps that can be used in any workflow.

### Setup Node Environment

**Path:** `actions/setup-node-env/action.yml`

Sets up Node.js environment with caching and automatic dependency installation.

**Inputs:**
- `node-version` (default: '20'): Node.js version
- `cache` (default: 'npm'): Package manager (npm, yarn, pnpm)
- `install-dependencies` (default: 'true'): Auto-install dependencies
- `working-directory` (default: '.'): Working directory

**Outputs:**
- `cache-hit`: Whether cache was hit


**Example Usage:**
```yaml
steps:
  - uses: actions/checkout@v6
  - uses: zmihai/.github/actions/setup-node-env@v1.1.1
    with:
      node-version: '20'
      cache: 'npm'
```

### Setup PHP Environment

**Path:** `actions/setup-php-env/action.yml`

Sets up PHP environment with composer caching and automatic dependency installation.

**Inputs:**
- `php-version` (default: '8.4'): PHP version
- `install-dependencies` (default: 'true'): Auto-install dependencies
- `working-directory` (default: '.'): Working directory
- `extensions` (default: ''): PHP extensions to install. Defaults to 'json, mbstring, xml, iconv' if not specified.

**Example Usage:**
```yaml
steps:
  - uses: actions/checkout@v6
  - uses: zmihai/.github/actions/setup-php-env@v1.1.1
    with:
      php-version: '8.2'
      extensions: 'gd, intl, zip'
      install-dependencies: 'false'
```

### Setup Python Environment

**Path:** `actions/setup-python-env/action.yml`

Sets up Python environment with pip caching and automatic dependency installation from `requirements.txt` and `pyproject.toml`.

**Inputs:**
- `python-version` (default: '3.11'): Python version
- `install-dependencies` (default: 'true'): Auto-install dependencies
- `working-directory` (default: '.'): Working directory

**Example Usage:**
```yaml
steps:
  - uses: actions/checkout@v6
  - uses: zmihai/.github/actions/setup-python-env@v1.1.1
    with:
      python-version: '3.11'
```

### Setup Java Environment

**Path:** `actions/setup-java-env/action.yml`

Sets up a JDK (Temurin by default) and auto-detects the build tool (Maven via `pom.xml`, Gradle via `build.gradle(.kts)`/`settings.gradle(.kts)`). The action fails if no supported build tool is found. Caches the dependency store (`~/.m2/repository` / `~/.gradle/caches` + `~/.gradle/wrapper`) with a `restore-keys` fallback, so a PR that changes a build file (e.g. a dependency bump) restores the closest previous cache and downloads only the delta. Performs best-effort dependency resolution.

**Inputs:**
- `java-version` (default: '21'): Java version
- `distribution` (default: 'temurin'): JDK distribution (temurin, zulu, corretto, etc.)
- `install-dependencies` (default: 'true'): Auto-resolve/download dependencies (non-fatal warmup; real errors surface during the build)
- `working-directory` (default: '.'): Working directory
- `system-packages` (default: ''): Comma- or space-separated apt package names to install before building (e.g. `protobuf-compiler` to provide `protoc`). Package names are validated and option-like or shell-like values are rejected. When called via the reusable CI workflow this maps to the `extensions` input.

**Outputs:**
- `build-tool`: Detected build tool (`maven` or `gradle`)

**Example Usage:**
```yaml
steps:
  - uses: actions/checkout@v6
  - uses: zmihai/.github/actions/setup-java-env@v1.1.1
    with:
      java-version: '21'
      distribution: 'temurin'
      system-packages: 'protobuf-compiler'
```

---

## 📝 Workflow Templates

Workflow templates are starter workflows that appear in the "Actions" tab of your repositories.

Available templates:
- **CI Workflow** (`workflow-templates/ci.yml`) - Complete CI pipeline
- **Security Scan** (`workflow-templates/security-scan.yml`) - Security scanning
- **Gemini Review & Merge** (`workflow-templates/gemini.yml`) - AI review/merge automation with the guard → CI/scan → dispatch wiring, least-privilege `permissions`, and a per-PR `concurrency` group

Templates are served from the repository's **default branch** (not a version tag), so changes to the `workflow-templates/` directory take effect without a new release.

### Auto-suggestion (`filePatterns`)

Each template has a `*.properties.json` whose `filePatterns` decide when GitHub suggests the template for a repository. The entries are **regexes** matched against the repo's file paths, with one marker file per supported ecosystem (`package.json`, `composer.json`, `requirements.txt`/`pyproject.toml`, `pom.xml`/`build.gradle(.kts)`/`settings.gradle(.kts)`).

Two intentional conventions:
- **Dots are escaped** (`package\.json$`) so they match a literal `.` rather than any character.
- **Patterns are not anchored to the repo root** (no leading `^`). A marker file therefore matches anywhere in the tree, so a monorepo's `frontend/package.json` still triggers the suggestion. The trade-off — a rare stray match like `my-package.json` — is harmless because the pattern only *suggests* a template.

Because templates can't auto-detect language, they hardcode `language: 'javascript'`; the inline comments list the supported languages so users adjust `language`/`language-version` for their project. The `tests/test_workflow_templates.py` suite keeps these patterns in sync with the supported languages.

---

## 💡 Usage Examples

### Gemini Merge Workflow (Multi-Project)

To use the Gemini Merge workflow, you'll need to provide a JSON list of projects as input. Here's how to call it by capturing outputs from the reusable workflows:

```yaml
name: Merge Request

on:
  pull_request:
    types: [opened, synchronize, reopened]

# Union of what the called workflows' jobs request (validated at startup):
# the reads for ref resolution, plus gemini-merge's write set.
permissions:
  contents: write
  pull-requests: write
  issues: write
  id-token: write

# Per-PR serialization — load-bearing for the merge step: the reusable merge
# workflow has no concurrency group of its own and relies on the caller's.
concurrency:
  group: gemini-${{ github.event.pull_request.number || github.event.issue.number || github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

jobs:
  ci_project_a:
    name: CI - Project A
    uses: zmihai/.github/.github/workflows/reusable-ci.yml@v1.1.1
    with:
      language: 'python'
      language-version: '3.11'
      working-directory: './project_a'

  security_project_a:
    name: Security - Project A
    uses: zmihai/.github/.github/workflows/reusable-security-scan.yml@v1.1.1
    with:
      language: 'python'
      language-version: '3.11'
      working-directory: './project_a'

  ci_project_b:
    name: CI - Project B
    uses: zmihai/.github/.github/workflows/reusable-ci.yml@v1.1.1
    with:
      language: 'javascript'
      language-version: '20'
      working-directory: './project_b'

  security_project_b:
    name: Security - Project B
    uses: zmihai/.github/.github/workflows/reusable-security-scan.yml@v1.1.1
    with:
      language: 'javascript'
      language-version: '20'
      working-directory: './project_b'

  aggregate:
    name: Aggregate Results
    runs-on: ubuntu-latest
    needs: [ci_project_a, security_project_a, ci_project_b, security_project_b]
    if: always()
    outputs:
      projects_json: ${{ steps.build_json.outputs.projects }}

    steps:
      - name: Build Projects JSON
        id: build_json
        run: |
          PROJECTS=$(cat <<EOF
          [
            {
              "working-directory": "./project_a",
              "language": "python",
              "language-version": "3.11",
              "ci-outcome": "${{ needs.ci_project_a.outputs.outcome }}",
              "scan-outcome": "${{ needs.security_project_a.outputs.outcome }}"
            },
            {
              "working-directory": "./project_b",
              "language": "javascript",
              "language-version": "20",
              "ci-outcome": "${{ needs.ci_project_b.outputs.outcome }}",
              "scan-outcome": "${{ needs.security_project_b.outputs.outcome }}"
            }
          ]
          EOF
          )
          # Escape for GitHub Actions output
          echo "projects=$(echo "$PROJECTS" | jq -c .)" >> $GITHUB_OUTPUT

  gemini_merge:
    name: Gemini Merge
    needs: aggregate
    uses: zmihai/.github/.github/workflows/gemini-merge.yml@v1.1.1
    with:
      pull_request_number: ${{ github.event.pull_request.number }}
      projects: ${{ needs.aggregate.outputs.projects_json }}
    # Explicit — `secrets: inherit` only carries secrets between same-owner workflows.
    secrets:
      GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
```

### Complete CI Pipeline (PHP)

```yaml
name: CI

on:
  push:
    branches: [ master ]
  pull_request:
    branches: [ master ]

permissions:
  contents: read
  issues: read
  pull-requests: read
  # Needed only because scan-code is true below (CodeQL):
  security-events: write
  actions: read

jobs:
  ci:
    uses: zmihai/.github/.github/workflows/reusable-ci.yml@v1.1.1
    with:
      language: 'php'
      language-version: '8.5'

  security:
    uses: zmihai/.github/.github/workflows/reusable-security-scan.yml@v1.1.1
    with:
      language: 'php'
      language-version: '8.5'
      scan-dependencies: true
      scan-code: true
```

### Complete CI Pipeline (Python)

```yaml
name: CI

on:
  push:
    branches: [ master ]
  pull_request:
    branches: [ master ]

permissions:
  contents: read
  issues: read
  pull-requests: read
  # Needed only because scan-code is true below (CodeQL):
  security-events: write
  actions: read

jobs:
  ci:
    uses: zmihai/.github/.github/workflows/reusable-ci.yml@v1.1.1
    with:
      language: 'python'
      language-version: '3.13'

  security:
    uses: zmihai/.github/.github/workflows/reusable-security-scan.yml@v1.1.1
    with:
      language: 'python'
      language-version: '3.13'
      scan-dependencies: true
      scan-code: true
```

### Complete CI Pipeline (Java)

```yaml
name: CI

on:
  push:
    branches: [ master ]
  pull_request:
    branches: [ master ]

permissions:
  contents: read
  issues: read
  pull-requests: read
  # Needed only because scan-code is true below (CodeQL):
  security-events: write
  actions: read

jobs:
  ci:
    uses: zmihai/.github/.github/workflows/reusable-ci.yml@v1.1.1
    with:
      language: 'java'
      language-version: '21'
      # Install apt packages the build needs (e.g. protoc). Omit if not needed.
      extensions: 'protobuf-compiler'

  security:
    uses: zmihai/.github/.github/workflows/reusable-security-scan.yml@v1.1.1
    with:
      language: 'java'
      language-version: '21'
      scan-dependencies: true
      scan-code: true
```

> **protoc note:** apt installs `protoc` to `/usr/bin/protoc`. If your `pom.xml` hardcodes a different path, either align the build to use `protoc` from `PATH` or add a step to symlink it.

> **Java dependency scan note:** the reusable security workflow runs independently from the reusable CI workflow, so it does not reuse Java build outputs. Maven projects are scanned from `pom.xml`; Gradle projects should commit dependency lockfiles or use a custom security workflow that builds artifacts before running Trivy.

---

## 🚀 Getting Started

### Using Reusable Workflows

1. In your repository, create a workflow file (e.g., `.github/workflows/ci.yml`)
2. Reference reusable workflows using `uses: zmihai/.github/.github/workflows/<name>.yml@v1.1.1`
3. Reference composite actions using `uses: zmihai/.github/actions/<name>@v1.1.1`
4. Pass required inputs and secrets

---

## 📚 Best Practices

1. **Pin versions**: Use specific tags (like `@v1.1.1`) or commit SHAs in production.
2. **Security**: Use GitHub Secrets for all sensitive information.
3. **Testing**: Test workflow changes in a separate branch before merging to master
4. **Documentation**: Keep this README updated when adding new workflows or actions
5. **Timeouts**: All jobs should have a `timeout-minutes` set.

---

## 🤝 Contributing

When adding new workflows or actions:

1. Follow the existing structure and naming conventions
2. Add comprehensive documentation to this README
3. Include usage examples
4. Test thoroughly before merging

---

## 📄 License

This repository is provided as-is. Keep in mind it was built for personal/internal use, so support may or may not be provided.

---

## 📞 Support

For questions or issues, please open an issue in this repository.
