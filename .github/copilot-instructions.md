# Copilot instructions for this repository

This repository holds reusable GitHub Actions workflows, composite actions, and shared Gemini
command prompts (`.github/commands/*.toml`) that automatically review and merge pull requests
in other repositories. Because changes here drive automation that runs elsewhere, correctness
and security matter far more than style.

## Code review guidance

When reviewing a pull request:

- **Be comprehensive on the first pass.** Surface every issue you can find the first time you
  review a change — correctness, security, logic, and internal consistency — instead of holding
  findings back for later passes. Do not drip-feed feedback across multiple rounds.
- **Prioritize by severity.** Lead with correctness bugs, security issues, and logic errors.
  Treat naming, wording, formatting, and idiom preferences as low priority and label them clearly
  as minor/optional.
- **On re-reviews, focus on what changed.** When you review a branch you have already reviewed,
  comment primarily on whether the latest changes are correct and whether they introduced
  regressions. Do not re-surface pre-existing issues you could have raised in an earlier pass
  unless they are genuine bugs.
- **Be accurate; don't speculate.** Do not raise an issue based on an unverified assumption about
  an API or library. Avoid "this might be undefined / might fail" comments when the documented
  contract already guarantees the behavior — confirm before flagging.
- **No duplicates.** If the same issue appears in several places, raise it once.
- **Respect intentional patterns.** These are intentional and should not be flagged:
  - Direct third-party `uses:` references written as full release tags and pinned by commit in
    `.github/workflows/actions.lock` (transitive entries inside the lockfile may be floating;
    `google-github-actions/run-gemini-cli` alone stays on a commit SHA for the frozen CLI
    fallback).
  - Self-repository references (`$/actions/<name>`, no `@ref`) in `.github/workflows/`, which
    resolve at the workflow's own commit. They are intentionally forbidden in
    `workflow-templates/`.
  - Deliberately quoted workflow expressions.

## Context that affects reviews

- **Default engine (managed agent):** Through `reusable-gemini-dispatch.yml`, review and merge
  automation runs via `.github/workflows/gemini-agent-review.yml`,
  `.github/workflows/gemini-agent-merge.yml`, `actions/gemini-agent/` (`action.yml`,
  `build_request.py`), and the shared prompts in `.github/commands/pr-review.toml` and
  `.github/commands/pr-merge.toml`.
  - Direct merge path selection (`GEMINI_AGENT_MERGE_PATH` unset or `direct`) is decided
    deterministically in `build_request.py`, never by the model.
  - `GEMINI_AGENT_CLONE=shallow` is an opt-in shallow-fetch mode for large repositories.
- **Frozen CLI fallback:** `.github/workflows/gemini-review.yml`,
  `.github/workflows/gemini-merge.yml`, and `actions/install-gemini-commands/` are used only by
  the CLI path, which dispatch selects when `vars.GEMINI_ENGINE` is set to a non-`agent` value
  (such as `cli`), though the two workflows remain directly callable. By maintainer policy they
  stay frozen until `2.0.0` (only the engine predicate may change for agent-path work). Do not
  flag them as dead code or ask to modernize them unless a PR specifically targets the CLI
  fallback.
- **Merge policy vs. deterministic enforcement:** Under the prompt policy, failures are
  classified **related** vs **unrelated/pre-existing**; related failures must pass or be
  remediated (otherwise `REQUEST_CHANGES`), while unrelated pre-existing failures (including
  security) do not block, and Critical/High findings must block with `REQUEST_CHANGES`.
  Deterministically, both `gemini-agent-merge.yml` and `gemini-merge.yml` skip the merge model
  when an active `CHANGES_REQUESTED` review exists before the run and fail closed post-run
  unless the PR became merged after the snapshot or an `APPROVED` or `CHANGES_REQUESTED`
  review ID appeared that was absent from the snapshot (snapshotted before the model runs, not
  by timestamps; they do not verify which actor caused either outcome). Review changes against
  this policy rather than assuming an "all checks must pass" rule.
- **Security scan `fail-on: new`:** Under the default mode in
  `.github/workflows/reusable-security-scan.yml`, push/schedule runs stay strict; PR runs find
  and validate the base SHA with `actions/scan-base/` and check it out with `actions/checkout`
  when usable. A successful head audit passes on its recorded status; a failed head audit
  passes only with readable reports, a usable failed base audit, compatible settings, and
  every head finding present on the base (compared strictly by `actions/compare-advisories/`;
  no usable base -> every head finding counts as new).
