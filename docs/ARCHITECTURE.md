# Architecture

Deep-dive reference for this project's reusable workflows and internals.
For day-to-day guidance and conventions, see [AGENTS.md](../AGENTS.md).

> This is reference material — read it when working on the relevant subsystem.
> Verify details against the source before relying on them; like any doc it can
> drift from the code.

This repo is `.github` — an organization-level repository of **reusable GitHub
Actions workflows**, **composite actions**, **starter workflow templates**, and a
**Gemini-powered PR review/merge automation**. Other repositories consume it via
references; nothing here builds an app of its own.

---

## 1. Gemini automation (the heart of the repo)

The Gemini automation reviews PRs, runs a security pass, and conditionally squash-merges,
on one of two engines. Sections 1.1 to 1.7 describe the shared gate and dispatch and the Gemini
CLI engine (`google-github-actions/run-gemini-cli` running the GitHub MCP server), which a
consumer selects with `vars.GEMINI_ENGINE == 'cli'`; the default engine, a Gemini API managed
agent with its own two workflows, is section 1.8. For the Gemini CLI engine there are four
workflows plus two prompt files:

```
reusable-gemini-guard.yml      ── trigger policy + command/ref/fork resolution (shared gate)
reusable-gemini-dispatch.yml   ── entry point; runs the guard, fans out
   ├─> reusable-gemini-guard.yml (internal)
   ├─> gemini-review.yml        ── code-review pass + security pass (2 Gemini invocations)
   └─> gemini-merge.yml         ── classify failures, optionally remediate, squash-merge

.github/commands/pr-review.toml       ── the review prompt (loaded via /pr-review)
.github/commands/pr-merge.toml        ── the review-and-merge prompt (loaded via /pr-merge)
```

### 1.0 `reusable-gemini-guard.yml` — the shared gate

The single source of truth for the trigger policy, extracted from the dispatch so
downstream callers can run the **exact same gate before their own CI jobs** (which check
out code and receive secrets). A single `github-script` job:

- **Trigger policy** (`proceed` output): allows non-fork `pull_request` events; `issues`
  opened/reopened; and comments/reviews/issue-bodies that **start with `@gemini-cli`**
  *and* come from an `OWNER`/`MEMBER`/`COLLABORATOR` human user (`sender.type == 'User'`).
  When the policy rejects the event, the job short-circuits: no ref lookup, `is_fork`
  reported `'true'` (fail closed).
- Resolves a **command**: `pull_request` events → `review` (or `review-and-merge` when
  the actor is `dependabot[bot]`); `@gemini-cli /review` → `review`,
  `@gemini-cli /review-and-merge` → `review-and-merge`, `@gemini-cli /merge` → `merge`;
  otherwise `fallthrough`. Text after a review command becomes `additional_context`. Text after
  `/merge` goes to an output of its own (`merge_instructions`, cut at 20,000 UTF-16 code units; `merge_bare`
  says whether there was any) that
  only the agent engine reads, as its `additional_context`: there it is passed to the merge
  agent as instructions and rules out the direct merge path (GitHub drops a job output that
  holds a secret's value; `merge_bare` keeps text lost that way from opening the direct path). The Gemini CLI merge job never
  received that text and still does not. `@gemini-cli` commands are honored **only from authorized
  human authors and only in PR context** — a command on a plain issue stays
  `fallthrough`, since review/merge would otherwise run against the default branch with
  an issue number passed off as a PR number. (The old dispatch gate checked association
  only on the comment/review branch, so a command in a new issue's body ran
  unauthenticated.)
- Resolves the **ref** (`resolved_ref`): the `ref` input if given, else the PR head SHA —
  looked up via the API for `issue_comment` events, whose payload carries **no** PR head
  SHA (without this a caller-side build silently builds the default branch).
- Computes **`is_fork`**, **failing closed** (`is_fork='true'`) if the PR lookup throws,
  to avoid leaking secrets to forks. A fork + real command becomes `unsupported-fork`.
- Reports **`is_pr`** so callers can skip build jobs on plain issues.

**Inputs:** `ref` (optional override).
**Outputs:** `proceed`, `command`, `request`, `additional_context`, `merge_instructions`,
`merge_bare`, `resolved_ref`, `is_fork`, `is_pr`, `issue_number`.

Recommended caller gates: CI/build jobs require `proceed == 'true' && is_pr == 'true' &&
is_fork == 'false'` and check out `resolved_ref`; the dispatch call requires
`proceed == 'true' && is_pr == 'true'` — deliberately **not** `is_fork`, because on fork
PRs the dispatch never checks out code (review/merge skip on `unsupported-fork`) and must
run to post the "forks not supported" acknowledgement. See `workflow-templates/gemini.yml`
for the canonical wiring.

### 1.1 `reusable-gemini-dispatch.yml` — entry point

The canonical caller template wires this to `pull_request` and `issue_comment`
(intentionally omitting `pull_request_review` and `pull_request_review_comment` so bot
reviews like Copilot do not queue `action_required` approval runs; the guard still
supports those events and `issues` if a caller opts in). Jobs:

- **`debugger`** — gated on `vars.DEBUG`/`ACTIONS_STEP_DEBUG`; dumps event context.
- **`guard`** — calls `reusable-gemini-guard.yml` (above) with the `ref` input, so the
  dispatch-side gate can never drift from the caller-side one.
- **`dispatch`** — runs only when the guard's `proceed` is `'true'`; re-exports the
  guard's outputs and posts the acknowledgement comment to the PR/issue (or the
  "forks not supported" comment on `unsupported-fork`).
- **`review`** / **`merge`** — call `gemini-review.yml` / `gemini-merge.yml`, forwarding
  the pipeline secrets explicitly (`secrets: inherit` only carries secrets between
  workflows that share an owner, so it silently delivers nothing to cross-owner callers).
  `merge` runs when the command is `merge`, or when `review`'s output command is
  `review-and-merge`.
- **`fallthrough`** — runs on `failure()` or an unrecognized command; posts a failure
  comment.

**Inputs:** `projects` (optional JSON string, default `[]`), `ref` (optional).
**Secrets (all optional, forwarded explicitly to review/merge):** `GEMINI_API_KEY`,
`GOOGLE_API_KEY`, `APP_PRIVATE_KEY`. The default agent engine needs `GEMINI_API_KEY` and
fails without it. On the Gemini CLI engine at least one Gemini auth method
(`GEMINI_API_KEY`, `GOOGLE_API_KEY`, or Vertex AI via vars-configured WIF) must be
configured or review/merge fail at the Gemini CLI step; the GitHub App path
(`vars.APP_ID` + `APP_PRIVATE_KEY`) is GitHub identity only, not Gemini auth.
**Caller permissions:** the caller's token caps what called reusable workflows can do, and
GitHub validates each nested job's `permissions:` request against the caller's grant — so
every permission a `uses:` job requests becomes part of the mandatory caller contract. The
dispatch chain requires `contents: write`, `pull-requests: write`, `issues: write`,
`id-token: write`. Callers running `reusable-security-scan` with `scan-code: true` (CodeQL)
additionally need `security-events: write` and `actions: read`.

### 1.2 Identity token

Every Gemini workflow first runs a **"Mint identity token"** step
(`actions/create-github-app-token`) gated on `vars.APP_ID`. When a GitHub App is
configured (`vars.APP_ID` + `secrets.APP_PRIVATE_KEY`), the workflows act as that App so
its reviews/merges are attributable to a bot identity. The token fallback chain used
throughout is:

```
steps.mint_identity_token.outputs.token || secrets.GITHUB_TOKEN || github.token
```

### 1.3 `gemini-review.yml` — two sequential Gemini passes

`timeout-minutes: 25` (two passes), `concurrency` keyed per PR with
`cancel-in-progress: true`. Steps:

1. Mint token, checkout the resolved ref.
2. **Prepare prompt context** — writes `.gemini-context.json` (repo root, **not** under
   `.gemini/`: the CLI's `@{file}` include silently drops gitignored paths and some consumer
   repos gitignore `.gemini/`; a `git check-ignore` guard fails the step loudly if the path
   is ever ignored) via `jq`. Note `projects` is injected with **`--argjson`** (not `--arg`)
   so it stays a JSON array (see [AGENTS.md](../AGENTS.md)).
3. **Run Gemini pull request review** — `run-gemini-cli` with the
   `gemini-cli-extensions/code-review` extension and the GitHub MCP server
   **`ghcr.io/github/github-mcp-server:v0.27.0`**. Runs the `/pr-review` prompt.
4. **Run Gemini security analysis** — a **separate** `run-gemini-cli` invocation (loading
   both extensions in one invocation causes tool-registration collisions) using the
   `gemini-cli-extensions/security` extension, pinned to GitHub MCP **`v0.18.0`** (the
   version that extension was authored against). Runs `/security:analyze-github-pr`.
   `upload_artifacts: 'false'` here to avoid colliding with the review step's artifact.
5. **Combine review and security summaries** — folds both into a single `review_summary`
   output (with `## Security Analysis` and `## Code Review` sections, in that order:
   security's routine "no findings" all-clear must not occupy the summary's
   highest-recency position, where it has been observed outweighing blocking code-review
   findings) so the merge gate applies to security findings too.

MCP tool wiring for the review pass: `includeTools` exposes `pull_request_review_write`,
`add_comment_to_pending_review`, `pull_request_read`; `tools.core` lists those same tools
under their `mcp_github_*` FQNs (required for the MCP tools to reach the model — verified
0.42.0–0.46.0) plus `run_shell_command`, `grep_search`, `list_directory`, `read_file`.

The security pass needs **unscoped `run_shell_command`** in `tools.core` because
`/security:analyze-github-pr` runs `git diff` etc.; a scoped allowlist (cat/echo/grep/…)
makes git commands "denied by policy" and fails the step.

### 1.4 `gemini-merge.yml` — review, remediate, merge

`timeout-minutes: 15`, deliberately **no `concurrency` group** — per-PR serialization
comes from the caller's group (a former repo-wide `…-merge-…` group silently evicted
queued merge runs whenever several Dependabot PRs arrived together, since Actions keeps
only one pending run per group). Steps:

1. Mint token, checkout resolved ref.
2. **Resolve PR head ref** — `github-script` returns the PR's `head.ref`. It **validates
   the branch name** against `^[A-Za-z0-9._\/-]+$` and throws otherwise — because the
   branch name is later substituted into `git push origin HEAD:refs/heads/<head_ref>` in a
   shell that holds write credentials, and git permits shell metacharacters in branch
   names.
3. **Prepare prompt context** — writes `.gemini-context.json` including `review_summary`
   and `head_ref` (repo root + `git check-ignore` guard, same rationale as the review job;
   `review_summary` reaches the model **only** through this file — it is deliberately not a
   prompt argument, where it would sit in the prompt's highest-recency position).
4. **Snapshot PR review state** (`pre_state`) — records the set of decisive review IDs
   (`APPROVED`/`CHANGES_REQUESTED`) and the merged state **before** the model runs, by
   **identity (IDs), not timestamps** — immune to clock skew and second-granularity. Also
   computes **`blocking_review`**: whether any reviewer's latest non-dismissed decisive
   review is `CHANGES_REQUESTED`. If so, the merge model, extension pre-install, and
   outcome-verification steps are **skipped deterministically** (the blocking review is the
   durable outcome; the job stays green so the dispatch fallthrough doesn't post a spurious
   failure comment). This gate exists because the merge model was observed approving and
   merging past an active `CHANGES_REQUESTED` review.
5. **Run Gemini pull request merge** — `run-gemini-cli` with the code-review extension and
   GitHub MCP **`v0.27.0`**; `includeTools` adds **`merge_pull_request`** (and its
   `mcp_github_merge_pull_request` FQN in `tools.core`).
   Runs `/pr-merge --merge_strategy=squash …`.
6. **Verify durable merge outcome** — fails the job unless **this run** either merged the
   PR (`merged_at` newly non-null) or added a **new** decisive review not in the
   pre-snapshot. This catches the model narrating "I merged it" without actually invoking
   the tool — the CLI exits 0 either way. Fails **closed** if the snapshot is missing/
   malformed.

### 1.5 The prompt files (`.github/commands/*.toml`)

These are the actual instructions the model follows; the workflow YAML only wires up
tools/extensions/env. They are installed into the consumer workspace's `.gemini/commands/`
by the **`install-gemini-commands` composite action** (token-free: a composite action's
repo files are materialized from the runner's action cache — see the action's header;
its `$/` self repository `uses:` ref resolves at the workflow's own commit, which keeps
prompts version-matched to the workflows). An
unresolved `/command` is passed to the model as literal prompt text with no error, so
this installation is what makes the prompts take effect at all.

- **`pr-review.toml`** — pure review. Posts a pending review, adds severity-tagged
  inline comments (`🔴`/`🟠`/`🟡`/`🟢`), and submits `REQUEST_CHANGES` (on 🔴/🟠),
  `APPROVE`, or `COMMENT`. **Tool-exclusive: no git/gh/shell mutation of repo state.**
- **`pr-merge.toml`** — review **and** conditionally merge. Encodes the merge policy
  (below). Key mechanism rules baked into the prompt:
  - **Merge** via `mcp_github_merge_pull_request` (squash) first; fall back to
    `gh pr merge <n> --squash --repo <owner>/<repo>` (reads `GITHUB_TOKEN` from env).
    **Never** `git merge`/`git push` to merge; **never** `curl`/token-in-argv.
  - **Remediation fix** (Step 2.5): edit, **locally verify**, then
    `git push origin HEAD:refs/heads/<head_ref>` to the PR's **source branch**.
  - **Forbidden:** pushing/merging to the **default branch**; command substitution
    `$(...)`/`<(...)`/`>(...)`; tokens on the command line.
  - After `gh pr merge` exits 0, **re-read the PR to confirm `merged`** (a 0 exit can mean
    "auto-merge enabled / queued", not merged).

### 1.6 Merge safety policy

Encoded in `pr-merge.toml` and summarized in `.github/copilot-instructions.md`:

- Each failing `ci-outcome`/`scan-outcome` is classified **related** vs
  **unrelated/pre-existing**. **When in doubt → related.**
- **Related** failures must pass or be remediated (low-risk fix, locally verified, pushed
  to the source branch); an unremediable related failure **blocks** the merge.
- **Unrelated, pre-existing** failures (including security-scan failures) do **not** block
  the merge, but should be itemized in the approval summary.
- Any **🔴 Critical / 🟠 High** code-review **or** security finding → **REQUEST_CHANGES**
  (block; never auto-merge). Severity is judged by *described meaning*, not just emoji.
- Existing `REQUEST_CHANGES` reviews block the merge.

> A "fix-everything / remediate-then-merge" variant was tried and rolled back because it
> merged an unfixed Critical. Do not re-enable a remediate-then-merge-Critical posture
> without a confirm-fix-on-remote guard.

### 1.7 Gemini model & CLI version selection (Gemini CLI engine)

Resolved per task, each falling back to a shared var, then a literal default:

| Task     | Variable chain                                                        |
|----------|-----------------------------------------------------------------------|
| Review   | `GEMINI_REVIEW_MODEL` → `GEMINI_MODEL` → `gemini-flash-latest`         |
| Security | `GEMINI_SECURITY_REVIEW_MODEL` → `GEMINI_MODEL` → `gemini-flash-latest`|
| Merge    | `GEMINI_MERGE_MODEL` → `GEMINI_MODEL` → `gemini-flash-latest`          |

- **`gemini-flash-latest` is a deliberate, capable default** (a floating alias for the
  current Flash release) — do
  not treat it as weak or "upgrade" it.
- **`GEMINI_CLI_VERSION`** defaults to a **pinned `0.46.0`** (not floating `latest`),
  because newer CLI releases tightened env/MCP permissions and need prompt/action updates
  before they can safely replace the pin.

### 1.8 The agent engine (the default)

With `vars.GEMINI_ENGINE` unset or `agent` (GitHub compares without regard to letter case) in the
consumer repository, dispatch runs two agent jobs in place of the Gemini CLI jobs
(`vars.GEMINI_ENGINE == '' || vars.GEMINI_ENGINE == 'agent'`). Every Gemini CLI job carries the
opposite predicate, so exactly one engine runs: `cli`, like any other value, keeps the Gemini CLI
and the behaviour above. Up to v0.19.0 unset meant the Gemini CLI, with a notice of this change
from v0.18.0. The agent jobs default to `gemini-helium` (`gemini-4-hydrogen` from v0.18.0 through v1.1.0). The
Gemini CLI's README says it is not optimized for Hydrogen, and neither model was run on the CLI
engine here.

```
reusable-gemini-dispatch.yml
   ├─> gemini-agent-review.yml  ── one agent run: code review + security analysis
   └─> gemini-agent-merge.yml   ── one agent run: classify, optionally remediate, squash-merge
          both use actions/gemini-agent (action.yml + build_request.py)
```

- **The action.** Installs the pinned `gemini-api` CLI (version and SHA-256 in the action),
  reads the pull request, checks that its head is the commit the dispatcher resolved
  (`expected_head_sha`), checks that GitHub's hosted MCP server accepts the token, then
  builds the request, starts the run in the background and polls it. `build_request.py`
  takes the prompt from the same `.github/commands/pr-<mode>.toml` file, fills in the Input
  Data and appends a section describing what differs in the sandbox.
- **Lifecycle.** One step builds the request file, submits it and deletes it. A run that is
  still going at `timeout_seconds`, or when the job is cancelled, is cancelled at Google by
  the step's exit trap. Only a terminal status counts as finished; an unreadable poll is
  retried until the deadline.
- **Transient failures before the run.** The CLI download tries up to four times, five
  seconds apart, whatever the failure, and the MCP
  preflight retries what curl treats as transient (a timeout, HTTP 408, 429, 500 and the
  5xx gateway errors, after any `Retry-After` that fits in a minute of retries; never a
  refused token). A start request the API refuses for its
  rate limit is sent again: only when the CLI exits 1 with no run ID and its whole error
  output is one strict JSON object (no duplicate keys, no `NaN`) whose top-level
  `status_code` is the integer 429. It waits the seconds the
  message names ("retry in Ns", 30 when none, more than six digits as 90, kept between 1
  and 90), up to four attempts, and only while the deadline leaves room for the start
  request, checked before and after the wait. The limit counts input
  tokens per Google Cloud project, so runs on several repositories that share a key (Dependabot opens
  its pull requests in a burst) can meet it together. A start the API itself answers with
  HTTP 500 or 503 and no ID is tried again the same way, after 20 seconds. Every other start
  failure is final (a timed-out start, or one a gateway answered with 502 or 504, may have
  created a run), a start that returned an ID is never sent
  again, and the exit trap stops any child the step started, including one whose PID it
  had not recorded yet, deletes the request and cancels the run before it writes to the log
  (the stderr of a start request a cancel interrupts is not shown), and logs whether the
  cancel succeeded.
- **What the agent can reach.** The hosted MCP server, limited by the `X-MCP-Tools` header to
  the pull request read/review tools (plus `merge_pull_request` in merge mode), and git over
  `github.com` with the job token attached by the sandbox's egress proxy. Review mode has
  no other network; merge mode has open network for remediation. Git always uses the job
  token, also under a GitHub App identity: a push made with it starts no workflow run, so a
  remediation push cannot cancel the run that made it.
- **Failed checks in the review.** The review's Input Data carries `projects`. The notes
  `build_request.py` appends tell the review that an outcome that is neither `success` nor
  `skipped` is a lead, not a finding: follow it into the diff (for a failed scan, every
  dependency the change adds, removes or moves to another version, the direction of each
  move and what is known about the version it lands on), report what is found at its own
  severity, and name the outcome in General Feedback. A failed outcome alone raises no
  finding, so a review does not request changes for it and the merge step keeps its
  remediation and its rule for failures the change did not cause.
- **Review.** Before the run, a pending review left by the agent's account is deleted and
  the existing review IDs are snapshotted. Afterwards only a new, submitted review by that
  account on the resolved head counts; its body becomes `review_summary` (capped at 20,000
  characters; several such reviews are joined, and an empty body falls back to the agent's
  final reply). No such review is a failed job.
- **Merge.** Same token minting, blocking-review skip and durable-outcome gate as
  `gemini-merge.yml` (section 1.4). The agent has no other way to merge than
  `merge_pull_request`, and its prompt tells it to pass `expectedHeadSha` so that a commit it
  has not seen is not merged. That part is a prompt instruction, not a deterministic gate. On
  an MCP session, transport, or upstream server error (not a GitHub rejection), the merge
  prompt tells the agent to check `pull_request_read` (`method="get"`) and, if a valid
  response shows `state: "open"` without `merged: true` or a non-null `merged_at` and the latest merge
  attempt hit a transport or server error, retry `merge_pull_request` up to twice with the
  same `expectedHeadSha`. A `"merged": true` result on either path confirms the merge with no
  re-read; after any subsequent failed, rejected, or non-`"merged": true` retry, the agent
  runs one follow-up `method="get"` check before concluding (stopping with `OUTCOME: MERGED`
  if merged, retrying again if that check shows it open and unmerged after a transport or
  server error with fewer than three attempts made, and otherwise ending with
  `OUTCOME: APPROVED_NOT_MERGED`).
- **Direct merge path.** `build_request.py` appends a "Direct merge path" section to the merge
  prompt, and cuts `issue_body` to 2,000 characters, when all of these hold in the Input Data:
  `additional_context` is empty; the first line of `review_summary` is exactly
  `## Review (state: APPROVED, head: <the head commit this run resolved>)` (written by the
  review job, so a review of an earlier head never qualifies),
  the summary was not cut, and the words "Blocking Findings" appear on one line only, a heading
  that holds nothing else (`## 🚦 Blocking Findings`, any heading level, emoji optional), with
  nothing but `None.` after it (alone, or as the single list item `- None.` / `* None.`); `projects` is a non-empty list of objects that each
  carry at least one key ending in `outcome`, every such value is `success` or `skipped`, and
  at least one is `success`. The section tells the
  agent to merge without re-reading the pull request (except the `method="get"` merged-state
  check after an MCP session, transport, or upstream server error) and without a second
  review, and to fall back to the whole workflow when the summary names a Critical or High
  issue, and, when the merge call still fails (immediately on a GitHub rejection or
  non-`"merged": true` result with no preceding transport or server error, or after the
  check-and-retry rule finishes without confirming a merge), to submit a single approving
  review (`method: "create"`, not `submit_pending`) of that head that reports the error or
  result and states whether a `method="get"` read confirmed it unmerged or its merge status
  is unknown. Anything else builds the previous prompt.
  A merge-only command runs no review job and hands over an empty `review_summary`. The
  dispatcher says so itself (`merge_only`: a merge-only command with nothing after it and a
  skipped review job), because an empty summary alone does not prove that no review job ran,
  nor empty instructions that the command carried none; only then does the merge workflow pass `reviewer_login`, the account the
  review job submits as. For that case only, and only when nothing else in the Input Data
  rules the direct path out (`build_request.py --wants-reviews` answers that for the shell),
  the action lists the pull request's reviews (the call is asked to stop after 60 seconds
  and killed 5 seconds later) and
  `build_request.py` looks in that
  listing for a standing approval. Among that account's `APPROVED`, `CHANGES_REQUESTED` and
  `DISMISSED` reviews, exactly one must carry the latest `submitted_at`, and it must be
  `APPROVED` on the head commit with a body (account names are compared without regard to
  case). A review of that account in an unknown state, a timestamp on one of those three
  kinds of review in any other shape than GitHub's whole-second UTC one, or any entry in the listing
  that does not name its author in the shape of a GitHub account name (other than a deleted
  account's, listed without a user) means
  there is none. The
  summary is rebuilt from the body exactly as the review job writes it (same first line, same
  20,000-character cut) and then has to pass every condition above; when it does not, or the
  listing fails, the Input Data keeps the empty summary. A summary the review job did hand over
  is never replaced. An approval the merge agent itself left (approved, not merged) qualifies
  only if its body happens to end with an empty `Blocking Findings` section; its prompt asks
  for none, so a repeated merge-only command after it normally repeats the review. Any
  workflow holding the review account's token can submit such a review; the lookup reads the
  pull request and is not a
  defence against a workflow written to mislead. The log line `Merge path: direct`,
  `Merge path: direct (review <id> approved this head commit in an earlier run)` or
  `Merge path: full (<reason>)` records the choice. The direct path is
  the default: with the variable `GEMINI_AGENT_MERGE_PATH` unset or `direct` it is taken
  whenever the conditions hold. With `full`, every
  merge builds the previous prompt; an unknown value fails the job. The
  path saves tokens; it is not a gate. A blocking review submitted after the pre-run snapshot is
  not seen on this path (on a merge-only command the lookup, a little later, still sees one
  from the review account); the merge call is the agent's first tool call, so that window is
  shorter than the one the full path leaves between its read of the reviews and its merge call.
- **Models.** `GEMINI_AGENT_REVIEW_MODEL` and `GEMINI_AGENT_MERGE_MODEL` (both default to
  `gemini-helium`, and to `gemini-4-hydrogen` from v0.18.0 through v1.1.0: on the direct merge path the review is the only reading of the change, and a
  lighter review model approved a dependency downgrade into a vulnerable range in a trial). The variables in 1.7 do not apply.
- **Preview caveats.** The agent ID and the CLI are preview releases, and the hosted MCP
  server accepting the Actions job token is observed, not documented. Untested so far:
  GitHub App identity and very large pull requests.

---

## 2. Reusable CI (`reusable-ci.yml` + per-language sub-workflows)

`reusable-ci.yml` is a thin dispatcher. A `resolve-ref` job resolves the checkout ref
(PR head SHA → `github.sha`); it is skipped entirely when the caller passes `ref` —
billed jobs round up to a whole minute, so echoing an input back from a dedicated job
charges a minute per call for no work — and the language jobs fall back to
`inputs.ref || needs.resolve-ref.outputs.ref`. Exactly one language job runs based on
`inputs.language`, delegating to a local per-language workflow. The composite `outcome`
output is the result of whichever language job actually ran (`'failure'` otherwise). An
unsupported language hits `ci-unsupported`, which fails explicitly.

| `language`   | Sub-workflow    | Setup action            | Lint                                              | Test            | Build                         |
|--------------|-----------------|-------------------------|---------------------------------------------------|-----------------|-------------------------------|
| `javascript` | `ci-npm.yml`    | `setup-node-env`        | `npm run lint`                                    | `npm test`      | `npm run build`               |
| `python`     | `ci-python.yml` | `setup-python-env`      | `flake8` (syntax-error gate + zero-exit warnings) | `pytest`        | — (no build)                  |
| `php`        | `ci-php.yml`    | `setup-php-env`         | `phpcs`/`php-cs-fixer` if present, else skip      | `phpunit` if present | — (no build)             |
| `java`       | `ci-java.yml`   | `setup-java-env`        | compile main+test; SpotBugs/Checkstyle if configured | `mvn/gradle test` | `mvn package -DskipTests` / `gradle assemble` |

Per-language notes:

- **npm** accepts `build-before-test` (run tests after build) and a `CUSTOM_TOKEN` secret
  (exposed as `NODE_AUTH_TOKEN` for private packages).
- **python** test step is best-effort about installing dev deps: `requirements-dev.txt`,
  then a `pyproject.toml` `[project.optional-dependencies].dev` extra (detected by parsing
  the TOML with `tomllib`/`tomli`), then `pytest`. (Earlier versions did not actually run
  pytest — fixed in v0.8.0.)
- **php** lint/test are conditional on the tool existing in `vendor/bin`; absent tools are
  skipped, not failed.
- **java** `extensions` maps to the setup action's `system-packages` (apt packages such as
  `protobuf-compiler` for `protoc`). Lint always compiles; SpotBugs/Checkstyle run only
  when the plugin/task is configured. Build skips tests so `run-lint`/`run-test` stay in
  control.

---

## 3. Reusable security scan (`reusable-security-scan.yml`)

Independent of CI — it does **not** build the project or generate lockfiles first
(it runs against untrusted PR refs). Same `resolve-ref` pattern (including the skip when
the caller passes `ref`). The `outcome` output is
`success` only if every relevant scan job is `success`/`skipped` (and the unsupported job
did not run).

- **Dependency scan** (`scan-dependencies`, default true), per language:
  - js → `npm audit --audit-level=moderate`
  - python → `pip-audit` over `requirements*.txt`, `requirements/*.txt` and a `uv.lock`
    exported with `uv export --frozen` (never installs the project; fails if none of these
    is present, with guidance to export a lockfile)
  - php → `composer audit --locked`
  - java → **Trivy** filesystem scan (`scanners: vuln`, `severity: MEDIUM,HIGH,CRITICAL`,
    `exit-code: 1`). Trivy's filesystem scan reads `pom.xml` and committed Gradle/SBT
    lockfiles (not built JAR/WAR artifacts); a Gradle project with only `build.gradle` and no lockfile may not be fully
    assessed.
  - unsupported language → `dependency-scan-unsupported` fails.
- **New findings only** (the default; `fail-on: all` or `vars.SECURITY_SCAN_FAIL_ON == 'all'`
  keeps the strict scan;
  each dependency job reads `inputs.fail-on || vars.SECURITY_SCAN_FAIL_ON || 'new'` into
  `SCAN_FAIL_ON`; Actions compares strings without case, so `NEW` is `new` too). The strict
  step above is unchanged and runs whenever `SCAN_FAIL_ON` is not `new`. In `new` mode the
  job runs the strict audit command as JSON on the head (npm with the explicit
  `--audit-level=moderate`, pip-audit including the `uv.lock` export, composer, Trivy through
  the same action with `exit-code: 1` and `continue-on-error`) and records its exit status.
  `actions/scan-base` finds the base (the `pull_request` payload, as of the event, or
  `pulls.get` for a comment on a pull request, as of the scan) and gives its SHA only when
  it is 40 lowercase hex digits and the working directory is relative with no line break.
  What the head step needs later (its report and status, npm's and uv's project scope,
  Composer's `composer.json`, Trivy's database, which the head's scan keeps where the
  strict scan does, in `.cache/trivy`, and which is moved out before the checkout and back
  after the comparison for trivy-action's cache) goes to `RUNNER_TEMP`.
  Then **the base is checked out where the head was**, with `actions/checkout` at the base
  SHA (`continue-on-error`; a failed checkout means no base), and audited the way a strict
  scan of the base would be: every path, link and setting in the base means what it means
  for that scan, with no relocation and no extra privileges. A base without the working
  directory is not audited (an empty working directory is the workspace root, and paths
  are entered as `./<dir>` with `cd -P`, resolving links as the runner's `chdir` does). A
  checkout that leaves anything the base does not track (`git status --porcelain --ignored`
  not empty, such as a submodule directory it could not remove) or where `git status`
  fails gives no base. Trivy's base is also not used when the base has a `.cache/trivy`
  entry (the head's rule) or a root `trivy.yaml` other than the head's, byte for byte (it
  also picks the database, and the base scan uses the head's). The `uv.lock` export is written only inside the workspace and
  never through a symbolic link, on both sides (exit 2 otherwise), so nothing the head
  writes outlives the checkout. setup-node is set up as in the strict job (same cache, same
  failures); the head step records `npm config get cache` run from the workspace root (where setup-node
  asks for it, whatever the working directory), and a
  final `always()` step creates that directory again, empty, when it lies inside the
  workspace and the checkout removed it, since setup-node's post step fails on a missing
  cache path. A base working directory that `cd -P` cannot enter gives no base. Each base audit's exit status is recorded without letting it
  fail the step, and the comparison gets the base's report and status only when the
  checkout succeeded. npm and
  pip-audit (with the pip it resolves through) audit the base with caches of their own,
  Composer with `--no-cache --no-plugins` and every `COMPOSER_CACHE_*_DIR` set to
  `/dev/null` (a project's own `cache-*-dir` settings outrank `--no-cache`), and Trivy with
  the head scan's database (`--skip-db-update --skip-java-db-update`), after removing a
  `trivy_envs.txt` at the workspace root as trivy-action does before every scan (a base
  where that fails is not used). A base
  with a top-level `trivy` entry is not used (setup-trivy removes that directory when it
  installs Trivy, on a cache miss only, so a strict scan of that base may or may not read
  it), and a head with a `.cache/trivy` entry, or a `.cache` that is not a directory, counts
  as failed, its report removed so that no base can clear it (checked before the head's scan:
  a database the head brings would answer for both scans). Files in a submodule's
  directory, which `git status` does not report for an uninitialised one, also leave no
  base. npm and uv
  look upwards for their project, so the npm base is audited only when `npm prefix` and the
  nearest `package.json` (which decides the workspace npm audits) are at the same place in
  both trees, and, when the working directory has a `uv.lock` (uv runs only then), the
  Python base only when the `uv.lock` and `pyproject.toml` files between each tree's root
  and the working directory are at the same paths (their contents may differ: each tree is
  audited with its own); without one, `pyproject.toml` files holding tool settings change
  nothing. A Trivy finding is the package and the file it was found in (`Target`), not its
  installed version: a bump that keeps an advisory keeps the finding, and the same advisory
  in a new module is new.
  `actions/compare-advisories` decides from the head status first (0 passes). A failed head
  passes only when its report is readable and names at least one finding, the base's audit
  failed too, and every (package, advisory) the head names is in the base's readable
  report; a base whose audit passed has nothing already there. Report envelopes are checked
  too (npm `auditReportVersion` 2 and an object `metadata`, a pip-audit `fixes` list, all required, a
  Composer `ignored-advisories` list or object, Trivy `SchemaVersion` 2), Composer reports
  must hold `advisories` or `abandoned` (2.11 leaves out a kind its policy ignores) and a failed Composer audit must have exited
  with 1, 2 or 3 (other statuses, such as a network error, prove nothing), and a status file
  holds 0–255. A Trivy finding's package and target are JSON-quoted in its label, so that
  neither can read as the other. An npm finding is, for each package at or above the
  threshold, each of its advisories at or above it (package, advisory URL and ID) and each
  vulnerable package at or above the threshold it depends on (package, `via` that package), so a version bump that
  keeps an advisory keeps the finding, and a changed range, fix or install location alone
  is no new finding; an entry at or above the threshold that names nothing at that level
  makes the report unreadable. npm lists advisories per package, not per install location,
  so a pull request that brings an advisory the base already reports for a package to
  another install of that package passes. A `composer.json` that is not a JSON object is
  unreadable settings (Composer refuses it too); a Composer advisory whose ID
  reads as the abandoned-package marker makes the report unreadable. Composer is the one tool
  whose report lists entries that need not fail the audit (abandoned packages, under the
  project's `config.audit` and, from Composer 2.11, `config.policy`), so the base is not used
  when either differs; a Composer 2.11 report with a non-empty `filter` or `cooldown` list
  is not read; the `unreachable-repositories` list (`ignore-unreachable`) is a warning, as in
  the strict scan. Any change to the root `trivy.yaml`, a comment included, leaves the Trivy
  head with no base. Reports
  are parsed strictly (no duplicate keys or `NaN`, known top-level fields for npm,
  pip-audit and Composer, an integer `SchemaVersion` for Trivy, every finding with a package
  and an advisory); anything else fails closed. Known gaps against the strict step: the
  head audit's JSON run cannot see a failure of the strict step's text output alone (npm's
  renderer crashing on an `info`-only advisory; a `trivy.yaml` with an invalid report
  format). Annotations and the job summary escape the report text. This mode adds no build
  step: the base is the trusted base branch and the head runs the strict step's commands.
  (pip-audit's own dependency resolution can run a package's build backend while preparing
  metadata; that exposure is the strict scan's too and is unchanged here.)
- **CodeQL** (`scan-code`, default false) — init/autobuild/analyze for `inputs.language`;
  needs `security-events: write` + `actions: read` **at runtime, granted by the caller**.
  The job deliberately has no `permissions:` block: GitHub validates nested permission
  requests against the caller's grant at startup **regardless of `if:` conditions**, so a
  static request here would startup-fail every least-privilege caller with `scan-code`
  off.

---

## 4. Composite actions (`actions/*/action.yml`)

All use `runs.using: composite`, and reference nested actions by full release
tag; the commits are pinned in `.github/workflows/actions.lock`.

| Action             | Key inputs (defaults)                                              | Outputs       | Notes |
|--------------------|-------------------------------------------------------------------|---------------|-------|
| `setup-node-env`   | `node-version` (20), `cache` (npm), `install-dependencies` (true), `working-directory` (.) | `cache-hit` | Installs via `npm ci` / `yarn --frozen-lockfile` / `pnpm --frozen-lockfile` by cache type. |
| `setup-python-env` | `python-version` (3.11), `install-dependencies` (true), `working-directory` (.) | `cache-hit` | pip cache keyed on `requirements.txt`/`pyproject.toml`; installs `pip install .` (pyproject) or `-r requirements.txt`. |
| `setup-php-env`    | `php-version` (8.4), `install-dependencies` (true), `working-directory` (.), `extensions` ('') | — | `extensions` defaults to `json, mbstring, xml, iconv`; composer:v2; composer cache; `composer install`. |
| `setup-java-env`   | `java-version` (21), `distribution` (temurin), `install-dependencies` (true), `working-directory` (.), `system-packages` ('') | `build-tool` | Auto-detects maven/gradle (fails if neither); validates & apt-installs `system-packages`; best-effort dependency warmup; caches `~/.m2` / `~/.gradle` via explicit `actions/cache` with a restore-keys fallback (setup-java's built-in cache has none, so dependency bumps would always miss). |
| `scan-base`        | `working-directory` (.) | `sha` | Used by the scan's `fail-on: new` mode: finds a pull request's base commit; `sha` is empty without a usable base or with an absolute working directory or one holding a line break. The scan then checks the base out with `actions/checkout`. |
| `compare-advisories` | `tool`, `head`, `head-status`, `base`, `base-status`, `head-dir`, `base-dir` | — | Compares two audit reports (`npm`, `pip-audit`, `composer`, `trivy`) by (package, advisory); fails only for findings the base lacks, warns for the rest, writes a job summary. |

---

## 5. Workflow templates (`workflow-templates/`)

Starter workflows shown in repos' Actions tab. Served from the **default branch** (not a
tag), so `workflow-templates/` edits take effect without a release.

- `ci.yml` / `ci.properties.json`, `security-scan.yml` / `security-scan.properties.json`,
  and `gemini.yml` / `gemini.properties.json` (the canonical Gemini caller: guard-first
  gating, `pull_request` (`opened`/`reopened`/`synchronize`) and `issue_comment` (`created`)
  only — omitting `pull_request_review*` so bot reviews don't queue `action_required` runs
  — a per-PR `concurrency` group whose `cancel-in-progress` fires **only for
  `pull_request` events** — concurrency cancellation happens at queue time, before the
  guard can rule an event irrelevant, so an unconditional cancel lets any bot comment kill
  the in-flight build — and the minimum `permissions` grant for the dispatch).
- Templates can't auto-detect language, so they hardcode `language: 'javascript'` and list
  the supported languages in comments.
- `*.properties.json` `filePatterns` are **regexes** (dots escaped, **not** anchored to
  the repo root so monorepo subdirs still match) with one marker file per ecosystem
  (`package.json`, `composer.json`, `requirements.txt`/`pyproject.toml`,
  `pom.xml`/`build.gradle(.kts)`/`settings.gradle(.kts)`).
- `tests/test_workflow_templates.py`, `tests/test_php_support.py`, and
  `tests/test_java_support.py` keep these patterns/inputs in sync with supported languages.

---

## 6. Conventions baked into the source

- **All third-party action refs name a full release tag and are pinned by commit in the
  workflow lockfile** (`.github/workflows/actions.lock`, see AGENTS.md → Versioning);
  `run-gemini-cli` is the one exception, pinned to a commit on `main` that has no tag. Do not
  replace them with floating tags or bare SHAs, and re-run `gh actions-lock` after changing one.
- The workflows reference this repo's own composite actions as `$/actions/<name>` (same
  repository, running commit, no `@ref`); references inside the templates and docs are
  pinned to the release tag and must be bumped on release (see AGENTS.md → Versioning).
- Workflow expressions are quoted deliberately; jobs carry `timeout-minutes`.
- `defaults.run.shell: bash` everywhere.
