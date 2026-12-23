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
  - Third-party actions referenced by full release tag and pinned by commit in
    `.github/workflows/actions.lock` (`google-github-actions/run-gemini-cli` alone stays on a
    commit SHA for the frozen CLI fallback).
  - Self-repository references (`$/actions/<name>`, no `@ref`) in `.github/workflows/`, which
    resolve at the workflow's own commit. They are intentionally forbidden in
    `workflow-templates/`.
  - Deliberately quoted workflow expressions.

## Context that affects reviews

- **Default engine (managed agent):** Review and merge automation runs through
  `.github/workflows/gemini-agent-review.yml`, `.github/workflows/gemini-agent-merge.yml`,
  `actions/gemini-agent/` (`action.yml`, `build_request.py`), and the shared prompts in
  `.github/commands/pr-review.toml` and `.github/commands/pr-merge.toml`.
  - Direct merge path selection (`GEMINI_AGENT_MERGE_PATH` unset or `direct`) is decided
    deterministically in `build_request.py`, never by the model.
  - `GEMINI_AGENT_CLONE=shallow` is an opt-in shallow-fetch mode for large repositories.
- **Frozen CLI fallback:** `.github/workflows/gemini-review.yml`,
  `.github/workflows/gemini-merge.yml`, and `actions/install-gemini-commands/` are active only
  when `vars.GEMINI_ENGINE` is set to a non-`agent` value (such as `cli`) and are kept frozen
  until `2.0.0`. Do not flag them as dead code or ask to modernize them unless the PR modifies
  them.
- **Merge policy:** Failures are classified **related** vs **unrelated/pre-existing**; related
  failures must pass or be remediated, while unrelated pre-existing failures (including security)
  do not block the merge. Critical and High findings always block (`REQUEST_CHANGES`). Review
  changes against this policy rather than assuming an "all checks must pass" rule.
- **Durable-outcome gate:** Both `gemini-agent-merge.yml` and `gemini-merge.yml` intentionally
  fail closed and detect this run's outcome by snapshotting review IDs before the model runs —
  not by timestamps.
- **Security scan `fail-on: new`:** The default mode in
  `.github/workflows/reusable-security-scan.yml` (using `actions/scan-base/` and
  `actions/compare-advisories/`) intentionally fails closed: a failed head audit passes only
  when the base audit also failed and every head finding is present on the base.
