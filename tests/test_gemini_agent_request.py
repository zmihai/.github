"""Checks the request that actions/gemini-agent/build_request.py builds for the managed agent."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "actions" / "gemini-agent" / "build_request.py"
HEAD = "0123456789abcdef0123456789abcdef01234567"
OTHER_HEAD = "89abcdef0123456789abcdef0123456789abcdef"


def build(tmp_path, mode, context_data=None, **overrides):
    context = tmp_path / "context.json"
    if context_data is None:
        context_data = {"repository": "octo/demo", "pull_request_number": "7"}
    context.write_text(json.dumps(context_data), encoding="utf-8")
    request = tmp_path / "request.json"
    env = {
        "PATH": os.environ["PATH"],
        "MODE": mode,
        "MODEL": "some-model",
        "MAX_TOTAL_TOKENS": "3000000",
        "COMMANDS_DIR": str(ROOT / ".github" / "commands"),
        "CONTEXT_FILE": str(context),
        "REQUEST_FILE": str(request),
        "PULL_REQUEST_NUMBER": "7",
        "BASE_REF": "main",
        "HEAD_SHA": HEAD,
        "PROMPT_ARGS": "",
        "GH_TOKEN": "mcp-token",
        "GIT_AUTH": "Z2l0LWF1dGg=",
        "GITHUB_MCP_URL": "https://mcp.invalid/",
        "REPOSITORY": "octo/demo",
    }
    env.update(overrides)
    env = {name: value for name, value in env.items() if value is not None}
    result = subprocess.run([sys.executable, "-I", str(SCRIPT)], env=env, capture_output=True, text=True)
    return result, request


def tools_header(body):
    servers = [tool for tool in body["tools"] if tool["type"] == "mcp_server"]
    assert len(servers) == 1
    return servers[0]["headers"]


@pytest.mark.parametrize("mode", ["review", "merge"])
def test_request_shape(tmp_path, mode):
    result, request = build(tmp_path, mode)
    assert result.returncode == 0, result.stderr
    body = json.loads(request.read_text(encoding="utf-8"))

    assert body["agent_config"] == {"type": "antigravity", "model": "some-model", "max_total_tokens": "3000000"}
    assert {"type": "code_execution"} in body["tools"]
    assert tools_header(body)["Authorization"] == "Bearer mcp-token"
    assert body["environment"]["sources"] == [
        {"type": "repository", "source": "https://github.com/octo/demo", "target": "/workspace/repo"}
    ]
    # The Input Data replaced the placeholder, and the head commit reached the notes.
    assert "@{.gemini-context.json}" not in body["input"]
    assert '"repository": "octo/demo"' in body["input"]
    assert HEAD in body["input"]
    # Neither token may leak into the prompt.
    assert "mcp-token" not in body["input"]
    assert "Z2l0LWF1dGg=" not in body["input"]


def test_review_cannot_merge_and_reaches_github_only(tmp_path):
    result, request = build(tmp_path, "review")
    assert result.returncode == 0, result.stderr
    body = json.loads(request.read_text(encoding="utf-8"))

    assert "merge_pull_request" not in tools_header(body)["X-MCP-Tools"]
    assert body["environment"]["network"]["allowlist"] == [
        {"domain": "github.com", "transform": {"Authorization": "Basic Z2l0LWF1dGg="}}
    ]


def test_merge_can_merge_and_has_open_network(tmp_path):
    result, request = build(tmp_path, "merge")
    assert result.returncode == 0, result.stderr
    body = json.loads(request.read_text(encoding="utf-8"))

    assert "merge_pull_request" in tools_header(body)["X-MCP-Tools"].split(",")
    # Compared whole: the open entry must not carry the git credentials.
    assert body["environment"]["network"]["allowlist"] == [
        {"domain": "github.com", "transform": {"Authorization": "Basic Z2l0LWF1dGg="}},
        {"domain": "*"},
    ]
    assert "expectedHeadSha" in body["input"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"MODE": "deploy"},
        {"MAX_TOTAL_TOKENS": "0"},
        {"MAX_TOTAL_TOKENS": "3e6"},
        {"MAX_TOTAL_TOKENS": "-5"},
        {"GH_TOKEN": ""},
        {"GIT_AUTH": None},
        {"HEAD_SHA": ""},
        {"MODEL": ""},
    ],
)
def test_bad_input_is_refused_without_writing_a_request(tmp_path, overrides):
    result, request = build(tmp_path, overrides.get("MODE", "review"), **overrides)
    assert result.returncode != 0
    assert not request.exists()


DIRECT_HEADING = "## Direct merge path"
APPROVED = f"## Review (state: APPROVED, head: {HEAD})\n"
LONG_BODY = "release notes " * 400


def clean_context(**changes):
    context = {
        "repository": "octo/demo",
        "pull_request_number": "7",
        "issue_title": "bump a dependency",
        "issue_body": LONG_BODY,
        "additional_context": "",
        "projects": [
            {"name": "server", "ci-outcome": "success", "scan-outcome": "success"},
            {"name": "client", "ci-outcome": "success", "scan-outcome": "success"},
        ],
        "review_summary": f"## Review (state: APPROVED, head: {HEAD})\nLooks fine.\n\n## 🚦 Blocking Findings\n\nNone.\n",
        "head_ref": "dependabot/pip/x",
    }
    context.update(changes)
    return context


def merge_input(tmp_path, context_data, **overrides):
    """A merge request with the direct path opted in, unless the test sets MERGE_PATH itself."""
    overrides.setdefault("MERGE_PATH", "direct")
    result, request = build(tmp_path, "merge", context_data=context_data, **overrides)
    assert result.returncode == 0, result.stderr
    return result, json.loads(request.read_text(encoding="utf-8"))["input"]


def test_clean_merge_takes_the_direct_path(tmp_path):
    result, prompt = merge_input(tmp_path, clean_context(), MERGE_PATH="direct")

    assert "Merge path: direct" in result.stdout.splitlines()
    assert "::notice::" not in result.stdout and "deprecated" not in result.stdout
    assert prompt.count(DIRECT_HEADING) == 1
    # The direct notes come after the general merge notes, and name the head commit to merge.
    assert prompt.index(DIRECT_HEADING) > prompt.index("Step 2.5 (remediation) applies")
    assert f'expectedHeadSha\n  "{HEAD}"' in prompt[prompt.index(DIRECT_HEADING):]
    direct_notes = prompt[prompt.index(DIRECT_HEADING):]
    direct_flat = " ".join(direct_notes.split())
    # Both ways back to the workflow are spelled out.
    assert "describes a Critical or High issue" in direct_notes and "carry out the whole workflow above" in direct_notes
    assert 'except the `method="get"` merged-state check below after an MCP' in direct_flat
    prompt_flat = " ".join(prompt.split())
    assert prompt_flat.index("at most two retries — three merge attempts in all") < prompt_flat.index(DIRECT_HEADING)
    assert "MCP session with server terminated" in direct_flat
    assert f'stay in the check-and-retry rule above with `expectedHeadSha` "{HEAD}" until it finishes' in direct_flat
    assert 'including the follow-up `method="get"` check after any further attempt that fails, is rejected, or returns a non-error result without `"merged": true`' in direct_flat
    assert 'immediately if the first call fails with any other error or returns a result without `"merged": true` that is not such an error' in direct_flat
    assert 'submit a single approving review in one `pull_request_review_write` call with `method: "create"`, `commitID: "{}"`, `event: "APPROVE"`'.format(HEAD) in direct_flat
    assert "a rejection alone does not confirm it is unmerged" in direct_flat
    assert "Do not use `submit_pending` here" in direct_flat
    assert "Only report that review as submitted if the review tool confirmed it" in direct_flat
    assert "the approval submission failed or could not be confirmed" in direct_flat
    assert "do not call `merge_pull_request` again:" in direct_flat
    assert "OUTCOME: APPROVED_NOT_MERGED" in direct_notes
    # The long description is cut, and says so.
    assert LONG_BODY not in prompt
    assert LONG_BODY[:2000].rstrip() in prompt
    assert "[Pull request description cut at 2,000 characters for the direct merge path.]" in prompt


def test_merge_notes_allow_bounded_retry_on_mcp_transport_errors(tmp_path):
    _, prompt = merge_input(tmp_path, clean_context(), MERGE_PATH="full")
    prompt_flat = " ".join(prompt.split())

    assert DIRECT_HEADING not in prompt
    assert "**Check-and-retry rule for `merge_pull_request`:**" in prompt_flat
    assert 'A `merge_pull_request` result with `"merged": true` confirms the merge on either path; do not re-read the pull request, and end with `OUTCOME: MERGED`.' in prompt_flat
    assert "MCP session with server terminated" in prompt_flat
    assert "HTTP 5xx error" in prompt_flat
    assert '`pull_request_read` with `method="get"`' in prompt_flat
    assert "`merged` may be omitted when false" in prompt_flat
    assert "Treat `merged: true` or a non-null `merged_at` as **merged**: stop and end with `OUTCOME: MERGED`." in prompt_flat
    assert "If the latest merge attempt failed with such a transport or server error and fewer than three merge attempts have been made, retry `merge_pull_request`" in prompt_flat
    assert "at most two retries — three merge attempts in all" in prompt_flat
    assert 'run this `method="get"` check once more after it (in case the earlier attempt landed late) before concluding.' in prompt_flat
    assert "if the read still fails or lacks `state`, if the pull request is closed unmerged, if a retry was rejected or returned a non-error result without `\"merged\": true` (after its follow-up check), or if all three attempts have been made (after the final check)" in prompt_flat
    assert "distinguishing a confirmed unmerged pull request from an unconfirmed merge when the check could not be read" in prompt_flat
    assert 'If the first call fails with any other error or returns a non-error result without `"merged": true` that is not a transport or server error, do not retry `merge_pull_request` or attempt a `gh` command: report the error or result (stating that the merge status is unknown without a `method="get"` read) and end with `OUTCOME: APPROVED_NOT_MERGED`.' in prompt_flat

    review_result, review_request = build(tmp_path, "review")
    assert review_result.returncode == 0, review_result.stderr
    review_prompt = json.loads(review_request.read_text(encoding="utf-8"))["input"]
    review_prompt_flat = " ".join(review_prompt.split())
    assert "MCP session with server terminated" not in review_prompt_flat
    assert "do not retry `merge_pull_request`" not in review_prompt_flat


def test_skipped_outcomes_beside_a_success_still_take_the_direct_path(tmp_path):
    projects = [
        {"name": "server", "ci-outcome": "success", "scan-outcome": "success"},
        {"name": "ops", "ci-outcome": "success", "scan-outcome": "skipped"},
        {"name": "docs", "ci-outcome": "skipped", "scan-outcome": "skipped"},
    ]
    result, prompt = merge_input(tmp_path, clean_context(projects=projects))

    assert "Merge path: direct" in result.stdout.splitlines()
    assert DIRECT_HEADING in prompt


def input_data(prompt):
    start = prompt.index("## Input Data")
    return json.JSONDecoder().raw_decode(prompt, prompt.index("{", start))[0]


@pytest.mark.parametrize("body", [None, 7, ["a"] * 2001, {"text": "a" * 3000}])
def test_description_that_is_not_text_is_passed_through_on_the_direct_path(tmp_path, body):
    result, prompt = merge_input(tmp_path, clean_context(issue_body=body))

    assert "Merge path: direct" in result.stdout.splitlines()
    assert input_data(prompt)["issue_body"] == body


@pytest.mark.parametrize("extra", ["", "  \n\t ", ...])
def test_blank_or_absent_instructions_do_not_leave_the_direct_path(tmp_path, extra):
    context = clean_context(additional_context=extra)
    if extra is ...:
        del context["additional_context"]
    result, _ = merge_input(tmp_path, context)

    assert "Merge path: direct" in result.stdout.splitlines()


def test_full_setting_is_reported_whatever_the_input_data(tmp_path):
    result, prompt = merge_input(tmp_path, clean_context(projects=[]), MERGE_PATH="full")

    assert DIRECT_HEADING not in prompt
    assert "Merge path: full (set by GEMINI_AGENT_MERGE_PATH)" in result.stdout.splitlines()


@pytest.mark.parametrize("mode", ["review", "merge"])
@pytest.mark.parametrize("setting", [None, "", "full"])
def test_an_unset_or_full_clone_keeps_the_repository_source(tmp_path, mode, setting):
    result, request = build(tmp_path, mode, CLONE=setting)
    assert result.returncode == 0, result.stderr
    body = json.loads(request.read_text(encoding="utf-8"))
    assert body["environment"]["sources"] == [
        {"type": "repository", "source": "https://github.com/octo/demo", "target": "/workspace/repo"}
    ]
    # The order too: the request is the same bytes as before the shallow mode existed.
    assert list(body["environment"]) == ["type", "sources", "network"]
    assert '"environment": {"type": "remote", "sources": [{"type": "repository",' in request.read_text(encoding="utf-8")
    assert "Clone: full" in result.stdout.splitlines()
    assert "The repository is cloned at /workspace/repo on its default branch." in body["input"]
    assert "git init" not in body["input"]
    assert "--depth" not in body["input"]


@pytest.mark.parametrize("mode", ["review", "merge"])
def test_a_shallow_clone_names_no_source_and_tells_the_agent_to_fetch(tmp_path, mode):
    result, request = build(tmp_path, mode, CLONE="shallow")
    assert result.returncode == 0, result.stderr
    body = json.loads(request.read_text(encoding="utf-8"))
    # No source: the request that starts the run has nothing to clone and nothing to wait for.
    assert list(body["environment"]) == ["type", "network"]
    assert body["environment"]["type"] == "remote"
    # The sandbox still reaches github.com with the token, or the fetch could not work.
    assert body["environment"]["network"]["allowlist"][0] == {
        "domain": "github.com",
        "transform": {"Authorization": "Basic Z2l0LWF1dGg="},
    }
    assert "Clone: shallow" in result.stdout.splitlines()
    fetch = (
        'git init -q /workspace/repo && cd /workspace/repo && git remote add origin "https://github.com/octo/demo.git" && '
        f'git fetch -q --no-tags --depth 50 origin "pull/7/head:agent-{mode}-head" "refs/heads/main:refs/remotes/origin/main"'
    )
    assert f"`{fetch}`" in body["input"]
    assert f"`cd /workspace/repo && git checkout -q agent-{mode}-head`, and confirm that HEAD is\n  {HEAD}." in body["input"]
    assert '`git fetch -q --no-tags --deepen 500 origin "pull/7/head" "refs/heads/main"`' in body["input"]
    assert '`git fetch -q --no-tags --unshallow origin "pull/7/head" "refs/heads/main"`' in body["input"]
    # The cut history can misreport what changed, so the diff is taken from the pull request.
    assert "take the list of changed files and the diff from\n  `pull_request_read`" in body["input"]
    # The whole-history fetch fails on a repository that is already whole, so it is conditional.
    assert "and `git rev-parse --is-shallow-repository` prints `true`, run\n" in body["input"]
    assert "The repository is cloned at" not in body["input"]
    assert "{" + "checkout" + "}" not in body["input"]
    assert "Z2l0LWF1dGg=" not in body["input"]


def test_the_shallow_fetch_really_checks_out_the_head(tmp_path):
    """Runs the commands the prompt gives, against a local repository standing in for GitHub."""
    def git(*args, cwd):
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
                              cwd=cwd, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    origin = tmp_path / "origin"
    origin.mkdir()
    git("init", "-q", "-b", "main", ".", cwd=origin)
    for number in range(60):
        git("commit", "-q", "--allow-empty", "-m", f"base {number}", cwd=origin)
    git("checkout", "-q", "-b", "topic", cwd=origin)
    (origin / "change.txt").write_text("change\n", encoding="utf-8")
    git("add", "change.txt", cwd=origin)
    git("commit", "-q", "-m", "change", cwd=origin)
    head = git("rev-parse", "HEAD", cwd=origin)
    git("update-ref", "refs/pull/7/head", head, cwd=origin)
    git("checkout", "-q", "main", cwd=origin)
    # A tag with the base branch's name, on another commit: the fetch must take the branch.
    git("update-ref", "refs/tags/main", git("rev-parse", "HEAD~30", cwd=origin), cwd=origin)

    result, request = build(tmp_path, "review", CLONE="shallow", HEAD_SHA=head)
    assert result.returncode == 0, result.stderr
    prompt = json.loads(request.read_text(encoding="utf-8"))["input"]
    commands = [line.strip().strip("`") for line in prompt.splitlines() if line.strip().startswith("`git init -q /workspace/repo")]
    assert len(commands) == 1
    sandbox = tmp_path / "sandbox"
    script = commands[0].replace("/workspace/repo", str(sandbox)).replace("https://github.com/octo/demo.git", f"file://{origin}")
    script += f" && cd {sandbox} && git checkout -q agent-review-head"
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert git("rev-parse", "HEAD", cwd=sandbox) == head
    # The head commit and the 50 newest of the 60 base commits: the history is cut.
    assert git("rev-list", "--count", "HEAD", cwd=sandbox) == "51"
    assert git("merge-base", "HEAD", "origin/main", cwd=sandbox) == git("rev-parse", "refs/heads/main", cwd=origin)
    assert git("diff", "--name-only", "origin/main...HEAD", cwd=sandbox) == "change.txt"
    # The two fallbacks the prompt names, as written there.
    fallbacks = [line.strip() for line in prompt.splitlines() if "--deepen 500" in line or "--unshallow" in line]
    deepen = fallbacks[0].split("`")[1]
    unshallow = fallbacks[1].split("`")[1]
    assert deepen.startswith("git fetch -q --no-tags --deepen 500 ") and unshallow.startswith("git fetch -q --no-tags --unshallow ")
    for name, fallback, commits in (("deepened", deepen, "61"), ("whole", unshallow, "61")):
        tiny = tmp_path / name
        first = commands[0].replace("/workspace/repo", str(tiny)).replace("https://github.com/octo/demo.git", f"file://{origin}")
        first = first.replace("--depth 50", "--depth 1")
        assert subprocess.run(["bash", "-c", first], capture_output=True, text=True).returncode == 0
        git("checkout", "-q", "agent-review-head", cwd=tiny)
        # One commit deep, the two branches share nothing yet.
        assert subprocess.run(["git", "merge-base", "HEAD", "origin/main"], cwd=tiny, capture_output=True, text=True).stdout == ""
        done = subprocess.run(["bash", "-c", fallback], cwd=tiny, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        assert git("merge-base", "HEAD", "origin/main", cwd=tiny) == git("rev-parse", "refs/heads/main", cwd=origin)
        assert git("rev-list", "--count", "HEAD", cwd=tiny) == commits
    assert git("rev-parse", "--is-shallow-repository", cwd=tiny) == "false"


def test_an_unknown_clone_setting_is_refused(tmp_path):
    result, request = build(tmp_path, "review", CLONE="sparse")
    assert result.returncode != 0
    assert "CLONE must be one of full, shallow (or empty), got 'sparse'" in result.stderr
    assert not request.exists()


@pytest.mark.parametrize("name", ["gemini-agent-review.yml", "gemini-agent-merge.yml"])
def test_the_clone_variable_reaches_the_builder(name):
    import yaml

    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    steps = [step for job in workflow["jobs"].values() for step in job["steps"] if step.get("uses") == "$/actions/gemini-agent"]
    assert len(steps) == 1
    assert steps[0]["with"]["clone"] == "${{ vars.GEMINI_AGENT_CLONE }}"

    action = yaml.safe_load((ROOT / "actions" / "gemini-agent" / "action.yml").read_text(encoding="utf-8"))
    assert action["inputs"]["clone"]["default"] == ""
    steps = [step for step in action["runs"]["steps"] if "CLONE" in step.get("env", {})]
    assert [step["env"]["CLONE"] for step in steps] == ["${{ inputs.clone }}"]
    assert 'python3 -I "${ACTION_PATH}/build_request.py"' in steps[0]["run"]


def test_the_repository_variable_reaches_the_builder():
    import yaml

    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "gemini-agent-merge.yml").read_text(encoding="utf-8"))
    steps = [step for job in workflow["jobs"].values() for step in job["steps"] if step.get("uses") == "$/actions/gemini-agent"]
    assert len(steps) == 1
    assert steps[0]["with"]["merge_path"] == "${{ vars.GEMINI_AGENT_MERGE_PATH }}"

    action = yaml.safe_load((ROOT / "actions" / "gemini-agent" / "action.yml").read_text(encoding="utf-8"))
    assert action["inputs"]["merge_path"]["default"] == ""
    steps = [step for step in action["runs"]["steps"] if "MERGE_PATH" in step.get("env", {})]
    assert [step["env"]["MERGE_PATH"] for step in steps] == ["${{ inputs.merge_path }}"]
    # The same step is the one that runs the builder.
    assert 'python3 -I "${ACTION_PATH}/build_request.py"' in steps[0]["run"]

    review = (ROOT / ".github" / "workflows" / "gemini-agent-review.yml").read_text(encoding="utf-8")
    assert 'echo "## Review (state: ${new_state:-NOT SUBMITTED}, head: ${HEAD_SHA})"' in review


def test_the_review_account_reaches_the_builder():
    import yaml

    reviewer = "${{ steps.mint_identity_token.outputs.app-slug && format('{0}[bot]', steps.mint_identity_token.outputs.app-slug) || 'github-actions[bot]' }}"
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "gemini-agent-merge.yml").read_text(encoding="utf-8"))
    steps = [step for job in workflow["jobs"].values() for step in job["steps"] if step.get("uses") == "$/actions/gemini-agent"]
    # Only on a merge-only command, which the dispatcher states itself.
    assert [step["with"]["reviewer_login"] for step in steps] == ["${{ inputs.merge_only && (" + reviewer[4:-3] + ") || '' }}"]
    assert workflow[True]["workflow_call"]["inputs"]["merge_only"] == {
        "description": workflow[True]["workflow_call"]["inputs"]["merge_only"]["description"],
        "required": False,
        "type": "boolean",
        "default": False,
    }
    dispatch = yaml.safe_load((ROOT / ".github" / "workflows" / "reusable-gemini-dispatch.yml").read_text(encoding="utf-8"))
    callers = [job for job in dispatch["jobs"].values() if job.get("uses") == "./.github/workflows/gemini-agent-merge.yml"]
    # Three facts, each stated outright: the command, a review job that did not run, and nothing after the command.
    assert [job["with"]["merge_only"] for job in callers] == [
        "${{ needs.dispatch.outputs.command == 'merge' && needs.agent-review.result == 'skipped' && needs.dispatch.outputs.merge_bare == 'true' }}"
    ]
    assert dispatch["jobs"]["dispatch"]["outputs"]["merge_bare"] == "${{ needs.guard.outputs.merge_bare }}"
    guard = yaml.safe_load((ROOT / ".github" / "workflows" / "reusable-gemini-guard.yml").read_text(encoding="utf-8"))
    assert guard[True]["workflow_call"]["outputs"]["merge_bare"]["value"] == "${{ jobs.guard.outputs.merge_bare }}"
    assert guard["jobs"]["guard"]["outputs"]["merge_bare"] == "${{ steps.evaluate.outputs.merge_bare }}"
    # The step that mints the App identity runs before the step that names it.
    for job in workflow["jobs"].values():
        names = [step.get("id") or step.get("uses") for step in job["steps"]]
        if "$/actions/gemini-agent" in names:
            assert names.index("mint_identity_token") < names.index("$/actions/gemini-agent")
    # The same account the review job attributes its own reviews to.
    review = yaml.safe_load((ROOT / ".github" / "workflows" / "gemini-agent-review.yml").read_text(encoding="utf-8"))
    summary = [step for job in review["jobs"].values() for step in job["steps"] if step.get("id") == "summary"]
    assert [step["env"]["REVIEWER_LOGIN"] for step in summary] == [reviewer]
    assert all("reviewer_login" not in step.get("with", {}) for job in review["jobs"].values() for step in job["steps"])

    action = yaml.safe_load((ROOT / "actions" / "gemini-agent" / "action.yml").read_text(encoding="utf-8"))
    assert action["inputs"]["reviewer_login"]["default"] == ""
    steps = [step for step in action["runs"]["steps"] if "REVIEWER_LOGIN" in step.get("env", {})]
    assert [step["env"]["REVIEWER_LOGIN"] for step in steps] == ["${{ inputs.reviewer_login }}"]
    run = steps[0]["run"]
    listing = run.index('timeout --kill-after=5 60 gh api "repos/${REPOSITORY}/pulls/${PULL_REQUEST_NUMBER}/reviews?per_page=100" --paginate --slurp > "${reviews_file}" &\n')
    # Listed before the builder runs and while the token is still set, and only when the builder asks.
    assert run.index("export REVIEWS_FILE=''") < run.index('if python3 -I "${ACTION_PATH}/build_request.py" --wants-reviews 2> /dev/null; then') < listing
    assert listing < run.index('export REVIEWS_FILE="${reviews_file}"') < run.index('python3 -I "${ACTION_PATH}/build_request.py"\n') < run.index("unset GH_TOKEN")


GUARD_RUNNER = r"""
const fs = require('fs');
const yaml = fs.readFileSync(process.argv[2], 'utf8');
const body = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const start = yaml.indexOf("          script: |\n") + "          script: |\n".length;
const script = yaml.slice(start).split("\n").map((line) => line.slice(12)).join("\n");
const outputs = {};
const core = { setOutput: (name, value) => { outputs[name] = value; } };
const context = {
  eventName: 'issue_comment', actor: 'someone', sha: 'event-sha', repo: { owner: 'octo', repo: 'demo' },
  payload: {
    action: 'created', sender: { type: 'User' }, repository: { id: 1 },
    comment: { body, author_association: 'OWNER' }, issue: { number: 7, pull_request: {} },
  },
};
const github = { rest: { pulls: { get: async () => ({ data: { head: { sha: 'head-sha', repo: { id: 1 } }, base: { repo: { id: 1 } } } }) } } };
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
new AsyncFunction('context', 'core', 'github', script)(context, core, github).then(() => console.log(JSON.stringify(outputs)));
"""


def guard_outputs(tmp_path, comment):
    """Runs the guard's own script on a pull request comment from the repository's owner."""
    (tmp_path / "guard.js").write_text(GUARD_RUNNER, encoding="utf-8")
    (tmp_path / "comment.json").write_text(json.dumps(comment), encoding="utf-8")
    guard = ROOT / ".github" / "workflows" / "reusable-gemini-guard.yml"
    result = subprocess.run(
        ["node", str(tmp_path / "guard.js"), str(guard), str(tmp_path / "comment.json")],
        env={"PATH": os.environ["PATH"], "INPUT_REF": ""},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    # The script logs the head it resolved; the outputs are the last line.
    return json.loads(result.stdout.rstrip("\n").split("\n")[-1])


@pytest.mark.parametrize(
    "comment, command, context, instructions, bare",
    [
        ("@gemini-cli /merge", "merge", "", "", "true"),
        ("@gemini-cli /merge \n", "merge", "", "", "true"),
        ("@gemini-cli /merge please recheck the migration", "merge", "", "please recheck the migration", "false"),
        ("@gemini-cli /merge\n\nand look at the lockfile ", "merge", "", "and look at the lockfile", "false"),
        # Cut short, so that a long comment cannot keep the merge job from starting.
        ("@gemini-cli /merge " + "界" * 44000, "merge", "", "界" * 20000, "false"),
        # The cut does not end in half a character.
        ("@gemini-cli /merge " + "a" * 19999 + "😀 more", "merge", "", "a" * 19999, "false"),
        # Characters Python calls blank and JavaScript does not: still not a bare command.
        ("@gemini-cli /merge " + "\u0085" * 20000 + "Please recheck the migration.", "merge", "", "\u0085" * 20000, "false"),
        ("@gemini-cli /merge \u0085", "merge", "", "\u0085", "false"),
        ("@gemini-cli /review focus on the tests", "review", "focus on the tests", "", "false"),
        ("@gemini-cli /review", "review", "", "", "false"),
        ("@gemini-cli /review\r\nfocus on tests", "review", "focus on tests", "", "false"),
        ("@gemini-cli /merge\tplease recheck", "merge", "", "please recheck", "false"),
        ("@gemini-cli /review-and-merge focus on the tests", "review-and-merge", "focus on the tests", "", "false"),
        ("@gemini-cli /review-and-merge", "review-and-merge", "", "", "false"),
        ("@gemini-cli /merge-later", "fallthrough", "", "", "false"),
        ("@gemini-cli /mergeable", "fallthrough", "", "", "false"),
        ("@gemini-cli /merge: please", "fallthrough", "", "", "false"),
        ("@gemini-cli /review-only", "fallthrough", "", "", "false"),
        ("@gemini-cli /review-and-merge-later", "fallthrough", "", "", "false"),
        ("@gemini-cli /reviewer", "fallthrough", "", "", "false"),
        ("@gemini-cli hello\n@gemini-cli /merge", "fallthrough", "", "", "false"),
        ("@gemini-cli please run @gemini-cli /merge", "fallthrough", "", "", "false"),
        ("@gemini-cli /review\u00a0focus", "review", "focus", "", "false"),
        ("@gemini-cli hello", "fallthrough", "", "", "false"),
    ],
)
def test_text_after_a_merge_only_command_is_kept_apart(tmp_path, comment, command, context, instructions, bare):
    outputs = guard_outputs(tmp_path, comment)

    assert outputs["proceed"] == "true" and outputs["is_fork"] == "false" and outputs["resolved_ref"] == "head-sha"
    assert (outputs["command"], outputs["additional_context"], outputs["merge_instructions"]) == (command, context, instructions)
    assert outputs["merge_bare"] == bare


def test_text_after_a_merge_only_command_reaches_the_agent_engine_only():
    import yaml

    guard = yaml.safe_load((ROOT / ".github" / "workflows" / "reusable-gemini-guard.yml").read_text(encoding="utf-8"))
    assert guard[True]["workflow_call"]["outputs"]["merge_instructions"]["value"] == "${{ jobs.guard.outputs.merge_instructions }}"
    assert guard["jobs"]["guard"]["outputs"]["merge_instructions"] == "${{ steps.evaluate.outputs.merge_instructions }}"
    dispatch = yaml.safe_load((ROOT / ".github" / "workflows" / "reusable-gemini-dispatch.yml").read_text(encoding="utf-8"))
    assert dispatch["jobs"]["dispatch"]["outputs"]["merge_instructions"] == "${{ needs.guard.outputs.merge_instructions }}"
    handed = {job["uses"]: job["with"]["additional_context"] for job in dispatch["jobs"].values() if "additional_context" in job.get("with", {})}
    passed_on = "${{ needs.dispatch.outputs.additional_context }}"
    assert handed == {
        # The Gemini CLI jobs are as they were: a merge-only command gives them no text.
        "./.github/workflows/gemini-review.yml": passed_on,
        "./.github/workflows/gemini-merge.yml": passed_on,
        "./.github/workflows/gemini-agent-review.yml": passed_on,
        "./.github/workflows/gemini-agent-merge.yml": "${{ needs.dispatch.outputs.command == 'merge' && needs.dispatch.outputs.merge_instructions || needs.dispatch.outputs.additional_context }}",
    }


def listing_command(tmp_path, summary, gh_exit=0, gh_sleep=0, **overrides):
    """The part of the action's run step that lists the reviews, with a stand-in `gh`: (argv, env, calls file)."""
    import yaml

    action = yaml.safe_load((ROOT / "actions" / "gemini-agent" / "action.yml").read_text(encoding="utf-8"))
    run = [step["run"] for step in action["runs"]["steps"] if "REVIEWER_LOGIN" in step.get("env", {})][0]
    start = run.index("export REVIEWS_FILE=''")
    block = run[start : run.index('python3 -I "${ACTION_PATH}/build_request.py"\n', start)]
    # The cleanup and the traps the step sets before this part, as the action writes them.
    cleanup = run[run.index("cleanup() {\n") : run.index("trap 'exit 143' TERM\n") + len("trap 'exit 143' TERM\n")]
    assert "trap cleanup EXIT\n" in cleanup and "trap 'exit 130' INT\n" in cleanup and run.index(cleanup) < start
    traps = "interaction_id=''\nfinished='no'\nchild_pid=''\nrequest_file=''\ninteraction_file=''\n" + cleanup
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "gh-calls.txt"
    (bin_dir / "gh").write_text(
        f'#!/bin/bash\necho "$$" > "{tmp_path}/gh-pid.txt"\necho "$*" >> "{calls}"\nsleep {gh_sleep}\necho \'[["listed"]]\'\nexit {gh_exit}\n', encoding="utf-8"
    )
    (bin_dir / "gh").chmod(0o755)
    context = tmp_path / "context.json"
    context.write_text(summary, encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "ACTION_PATH": str(SCRIPT.parent),
        "MODE": "merge",
        "MERGE_PATH": "direct",
        "REVIEWER_LOGIN": "github-actions[bot]",
        "REPOSITORY": "octo/demo",
        "PULL_REQUEST_NUMBER": "7",
        "CONTEXT_FILE": str(context),
        "HEAD_SHA": HEAD,
        # An inherited value must never reach the builder.
        "REVIEWS_FILE": "/inherited/listing.json",
    }
    env.update(overrides)
    script = traps + block + '\necho "REVIEWS_FILE=${REVIEWS_FILE}"'
    # The flags the runner starts a `shell: bash` step with.
    return ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script], env, calls


def listing_step(tmp_path, summary, gh_exit=0, **overrides):
    """Runs that part to its end: (stdout, the calls `gh` received)."""
    argv, env, calls = listing_command(tmp_path, summary, gh_exit=gh_exit, **overrides)
    result = subprocess.run(argv, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout, calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []


def test_a_cancel_signal_ends_the_step_while_the_reviews_are_listed(tmp_path):
    import signal
    import time

    argv, env, calls = listing_command(tmp_path, context_text(review_summary=""), gh_sleep=20)
    process = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        waited = time.monotonic()
        while not calls.exists():
            assert time.monotonic() - waited < 15 and process.poll() is None
            time.sleep(0.05)
        # The runner signals the step's shell only.
        sent = time.monotonic()
        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=10) == 130
        assert time.monotonic() - sent < 5
        # The step's own cleanup stopped the listing.
        gh_pid = int((tmp_path / "gh-pid.txt").read_text(encoding="utf-8"))
        stopped = time.monotonic()
        while Path(f"/proc/{gh_pid}").exists():
            assert time.monotonic() - stopped < 5
            time.sleep(0.05)
    finally:
        process.kill()
        subprocess.run(["pkill", "-f", str(tmp_path / "bin" / "gh")], check=False)


def context_text(**changes):
    return json.dumps(clean_context(**changes))


def test_a_merge_only_command_on_the_direct_path_lists_the_reviews(tmp_path):
    stdout, calls = listing_step(tmp_path, context_text(review_summary=""))

    assert calls == ["api repos/octo/demo/pulls/7/reviews?per_page=100 --paginate --slurp"]
    # A new file of its own, whatever else the directory holds.
    listings = list(tmp_path.glob("agent-reviews.*"))
    assert len(listings) == 1 and listings[0].stat().st_mode & 0o777 == 0o600
    assert stdout.splitlines() == [f"REVIEWS_FILE={listings[0]}"]
    assert json.loads(listings[0].read_text(encoding="utf-8")) == [["listed"]]


@pytest.mark.parametrize(
    "summary, overrides",
    [
        # A summary was handed over, or the Input Data is not what the lookup expects.
        (context_text(), {}),
        (context_text(review_summary="(no review summary produced)"), {}),
        (context_text(review_summary=None), {}),
        ("[]", {}),
        ("not json", {}),
        # Something else already rules the direct path out, so the listing would not be read.
        (context_text(review_summary="", additional_context="Please recheck the migration."), {}),
        (context_text(review_summary="", projects=[{"name": "s", "ci-outcome": "failure"}]), {}),
        (context_text(review_summary="", projects=[]), {}),
        (context_text(review_summary=""), {"MERGE_PATH": "sideways"}),
        # Not a merge on the direct path, or no account to look for.
        (context_text(review_summary=""), {"MODE": "review"}),
        (context_text(review_summary=""), {"MERGE_PATH": "full"}),
        (context_text(review_summary=""), {"REVIEWER_LOGIN": ""}),
    ],
)
def test_no_other_run_lists_the_reviews(tmp_path, summary, overrides):
    stdout, calls = listing_step(tmp_path, summary, **overrides)

    assert calls == []
    assert stdout.splitlines() == ["REVIEWS_FILE="]


def test_an_unset_merge_path_lists_the_reviews_like_direct(tmp_path):
    # The direct path is the default: a merge-only run without the variable looks for the approval.
    _, calls = listing_step(tmp_path, context_text(review_summary=""), MERGE_PATH="")

    assert len(calls) == 1


@pytest.mark.parametrize("blank", [" ", "\n\t", "\u001c", "\u00a0"])
def test_the_shell_and_the_builder_agree_on_what_a_blank_summary_is(tmp_path, blank):
    _, calls = listing_step(tmp_path, context_text(review_summary=blank))
    assert len(calls) == 1

    (tmp_path / "builder").mkdir()
    result, _ = merge_only(tmp_path / "builder", [review(41, "APPROVED", 5)], context_changes={"review_summary": blank})
    assert merge_path_line(result).startswith("Merge path: direct (review 41 ")


def test_without_a_file_for_the_listing_only_the_direct_path_is_lost(tmp_path):
    stdout, calls = listing_step(tmp_path, context_text(review_summary=""), RUNNER_TEMP=str(tmp_path / "missing"))

    assert calls == []
    assert stdout.splitlines() == ["::warning::Could not list the pull request reviews; this merge repeats the review.", "REVIEWS_FILE="]


@pytest.mark.parametrize("overrides", [{"MODE": "review"}, {"MERGE_PATH": "full"}, {"REVIEWER_LOGIN": ""}, {"REVIEWER_LOGIN": "invalid name"}])
def test_only_a_run_that_could_look_opens_the_input_data_twice(tmp_path, overrides):
    # A pipe nobody writes to: opening it would never return.
    pipe = tmp_path / "context.pipe"
    os.mkfifo(pipe)
    env = {"PATH": os.environ["PATH"], "MODE": "merge", "MERGE_PATH": "direct", "REVIEWER_LOGIN": BOT, "CONTEXT_FILE": str(pipe)}
    env.update(overrides)
    result = subprocess.run([sys.executable, "-I", str(SCRIPT), "--wants-reviews"], env=env, capture_output=True, text=True, timeout=20)

    assert result.returncode == 1


def test_a_failed_listing_leaves_no_listing_for_the_builder(tmp_path):
    stdout, calls = listing_step(tmp_path, context_text(review_summary=" \n"), gh_exit=1)

    assert len(calls) == 1
    assert stdout.splitlines() == ["::warning::Could not list the pull request reviews; this merge repeats the review.", "REVIEWS_FILE="]


def test_the_standing_approval_is_cut_with_the_review_job_s_words():
    sys.path.insert(0, str(SCRIPT.parent))
    try:
        import build_request
    finally:
        sys.path.pop(0)
    review_job = (ROOT / ".github" / "workflows" / "gemini-agent-review.yml").read_text(encoding="utf-8")
    assert f"limit = {build_request.SUMMARY_LIMIT}\n" in review_job
    assert 'text = text[:limit] + "' + build_request.SUMMARY_CUT_NOTE.replace("\n", "\\n") + '"' in review_job
    assert build_request.SUMMARY_CUT_MARK in build_request.SUMMARY_CUT_NOTE
    # And those are the words the builder writes when it cuts.
    over = [review(41, "APPROVED", 5, body="y" * 20001 + BLOCKING_TAIL)]
    _, summary = build_request.standing_approval(over, BOT, HEAD)
    header = f"## Review (state: APPROVED, head: {HEAD})\n"
    assert summary == header + "y" * 20000 + "\n\n[Review summary cut at 20,000 characters. Read the full review on the pull request before deciding.]"
    # The review job writes each review body and a blank line, then its header above the capped text.
    assert """gh api "repos/${REPOSITORY}/pulls/${PULL_REQUEST_NUMBER}/reviews/${id}" --jq '.body // ""' >> "${RUNNER_TEMP}/review-summary.md"\n            echo >> "${RUNNER_TEMP}/review-summary.md\"""" in review_job


def test_description_at_the_limit_is_not_cut(tmp_path):
    _, prompt = merge_input(tmp_path, clean_context(issue_body="a" * 2000))
    assert '"issue_body": "' + "a" * 2000 + '"' in prompt
    _, prompt = merge_input(tmp_path, clean_context(issue_body="a" * 2001))
    assert '"issue_body": "' + "a" * 2000 + '\\n\\n[Pull request description cut' in prompt


@pytest.mark.parametrize(
    "tail",
    [
        "## 🚦 Blocking Findings\nNone.",
        "### Blocking Findings\n\n  None.  \n\n\n",
        # As a single list item, which review models also write.
        "## 🚦 Blocking Findings\n\n- None.",
        "## 🚦 Blocking Findings\n\n* None.\n",
    ],
)
def test_an_empty_blocking_section_in_other_spellings_still_qualifies(tmp_path, tail):
    result, prompt = merge_input(tmp_path, clean_context(review_summary=APPROVED + "fine\n\n" + tail))

    assert "Merge path: direct" in result.stdout.splitlines()
    # The agent is told so, and reads the summary as it was written.
    assert prompt.count(DIRECT_HEADING) == 1
    assert input_data(prompt)["review_summary"] == APPROVED + "fine\n\n" + tail


def test_full_setting_keeps_the_previous_request(tmp_path):
    result, prompt = merge_input(tmp_path, clean_context(), MERGE_PATH="full")

    assert DIRECT_HEADING not in prompt
    assert json.dumps(LONG_BODY)[1:-1] in prompt
    assert "Merge path: full (set by GEMINI_AGENT_MERGE_PATH)" in result.stdout.splitlines()
    assert "::notice::" not in result.stdout


@pytest.mark.parametrize("setting", [None, ""])
def test_unset_takes_the_direct_path_without_a_notice(tmp_path, setting):
    # The direct path is the default; 'full' is the way to keep repeating the review.
    overrides = {} if setting is None else {"MERGE_PATH": setting}
    result, request = build(tmp_path, "merge", context_data=clean_context(), **overrides)
    (tmp_path / "set").mkdir()
    _, explicit = build(tmp_path / "set", "merge", context_data=clean_context(), MERGE_PATH="direct")

    assert result.returncode == 0, result.stderr
    prompt = json.loads(request.read_text(encoding="utf-8"))["input"]
    assert prompt.count(DIRECT_HEADING) == 1
    assert request.read_text(encoding="utf-8") == explicit.read_text(encoding="utf-8")
    lines = result.stdout.splitlines()
    assert [line for line in lines if line.startswith("Merge path: ")] == ["Merge path: direct"]
    assert "::notice::" not in result.stdout


def test_short_description_is_left_alone_on_the_direct_path(tmp_path):
    _, prompt = merge_input(tmp_path, clean_context(issue_body="short"))

    assert DIRECT_HEADING in prompt
    assert '"issue_body": "short"' in prompt
    assert "description cut at" not in prompt[: prompt.index(DIRECT_HEADING)]


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"additional_context": "focus on security"}, "additional instructions"),
        ({"additional_context": None}, "additional instructions"),
        ({"review_summary": ""}, "did not hand over an approval"),
        ({"review_summary": None}, "did not hand over an approval"),
        ({"review_summary": f"## Review (state: COMMENTED, head: {HEAD})\nfine"}, "did not hand over an approval"),
        ({"review_summary": f"## Review (state: CHANGES_REQUESTED, head: {HEAD})\nno"}, "did not hand over an approval"),
        ({"review_summary": f"## Review (state: NOT SUBMITTED, head: {HEAD})\n"}, "did not hand over an approval"),
        ({"review_summary": f"## Review (state: APPROVED, head: {HEAD}) and more\n"}, "did not hand over an approval"),
        ({"review_summary": f"## Review (state: APPROVED, head: {HEAD})\r\nfine"}, "did not hand over an approval"),
        ({"review_summary": f"intro\n## Review (state: APPROVED, head: {HEAD})\n"}, "did not hand over an approval"),
        # An approval of another commit, or one that names no commit, is not an approval of this head.
        ({"review_summary": f"## Review (state: APPROVED, head: {OTHER_HEAD})\nfine"}, "did not hand over an approval"),
        ({"review_summary": "## Review (state: APPROVED)\nfine"}, "did not hand over an approval"),
        ({"additional_context": " \n\t x"}, "additional instructions"),
        ({"review_summary": APPROVED + "Looks fine.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n- 🔴 Critical: SQL injection in a.py:3\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\nNone.\n\n- 🟠 High: b.py:9\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\nNone.\n\n## More\n\ntext\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n- High: a\n\n## 🚦 Blocking Findings\n\nNone.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\nBlocking Findings\n\nNone.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\nnone\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "- 🔴 Critical: a.py:3\n\n## Not Blocking Findings\n\nNone.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "- 🔴 Critical: a.py:3\n\n## Blocking Findings (empty)\n\nNone.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "- 🔴 Critical: a.py:3\n\n## Non-Blocking Findings\n\nNone.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "See the blocking findings below.\n\n## 🚦 Blocking Findings\n\nNone.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\nNone.\nNone.\n"}, "Blocking Findings"),
        # A list item is an empty section only when it is the single line and says exactly `None.`.
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n- None.\n- 🟠 High: b.py:9\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n- None.\n- None.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n- None. 🔴 Critical: a.py:3\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n- None\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n-None.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n- - None.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n1. None.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n- none.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n- None!\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n-  None.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n-\tNone.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n+ None.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n*\tNone.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n*  None.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n-\u00a0None.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n*\u00a0None.\n"}, "Blocking Findings"),
        # Look-alikes: an asterisk operator, a Cyrillic letter in the word, a non-breaking hyphen.
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n\u2217 None.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n- N\u043ene.\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n\u2011 None.\n"}, "Blocking Findings"),
        # A heading with nothing after it says nothing.
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n## 🚦 Blocking Findings\n\n- \n"}, "Blocking Findings"),
        ({"review_summary": APPROVED + "x\n\n####### Blocking Findings\n\nNone.\n"}, "Blocking Findings"),
        ({"projects": [{"name": "s", "ci-outcome": "success"}, {"name": "docs"}]}, "carries no outcome"),
        ({"review_summary": f"## Review (state: APPROVED, head: {HEAD})\nx\n\n[Review summary cut at 20,000 characters. Read the full review on the pull request before deciding.]"}, "summary was cut"),
        ({"projects": []}, "no project outcomes"),
        ({"projects": None}, "no project outcomes"),
        ({"projects": {"ci-outcome": "success"}}, "no project outcomes"),
        ({"projects": ["server"]}, "not an object"),
        ({"projects": [{"name": "server"}]}, "carries no outcome"),
        ({"projects": [{"name": "s", "ci-outcome": "success", "scan-outcome": "failure"}]}, "neither success nor skipped"),
        ({"projects": [{"name": "s", "ci-outcome": "success"}, {"name": "c", "ci-outcome": "cancelled"}]}, "neither success nor skipped"),
        ({"projects": [{"name": "s", "ci-outcome": ""}]}, "neither success nor skipped"),
        ({"projects": [{"name": "s", "ci-outcome": "Success"}]}, "neither success nor skipped"),
        ({"projects": [{"name": "s", "ci-outcome": True}]}, "neither success nor skipped"),
        ({"projects": [{"name": "s", "ci-outcome": "skipped", "scan-outcome": "skipped"}]}, "no project outcome is success"),
        # Any key that ends in "outcome" counts, not only the two documented ones.
        ({"projects": [{"name": "s", "ci-outcome": "success", "lint-outcome": "failure"}]}, "neither success nor skipped"),
    ],
)
def test_anything_unexpected_takes_the_full_path(tmp_path, changes, reason):
    result, prompt = merge_input(tmp_path, clean_context(**changes))

    assert DIRECT_HEADING not in prompt
    assert json.dumps(LONG_BODY)[1:-1] in prompt
    lines = [line for line in result.stdout.splitlines() if line.startswith("Merge path: ")]
    assert len(lines) == 1 and lines[0].startswith("Merge path: full (") and reason in lines[0]


def test_input_data_that_is_not_an_object_takes_the_full_path(tmp_path):
    result, prompt = merge_input(tmp_path, ["not", "an", "object"])

    assert DIRECT_HEADING not in prompt
    assert "Merge path: full (the Input Data is not an object)" in result.stdout.splitlines()


def test_unknown_merge_path_is_refused(tmp_path):
    result, request = build(tmp_path, "merge", context_data=clean_context(), MERGE_PATH="fast")

    assert result.returncode != 0
    assert "MERGE_PATH" in result.stderr
    assert not request.exists()


@pytest.mark.parametrize("setting", [None, "", "direct", "full", "fast"])
def test_review_ignores_the_merge_path(tmp_path, setting):
    overrides = {} if setting is None else {"MERGE_PATH": setting}
    result, request = build(tmp_path, "review", context_data=clean_context(), **overrides)

    assert result.returncode == 0, result.stderr
    assert "::notice::" not in result.stdout and "Merge path" not in result.stdout
    prompt = json.loads(request.read_text(encoding="utf-8"))["input"]
    assert DIRECT_HEADING not in prompt
    assert json.dumps(LONG_BODY)[1:-1] in prompt


def test_the_review_is_told_what_a_failed_project_outcome_means(tmp_path):
    projects = [{"working-directory": "./server", "ci-outcome": "success", "scan-outcome": "failure"}]
    result, request = build(tmp_path, "review", context_data=clean_context(projects=projects))

    assert result.returncode == 0, result.stderr
    prompt = json.loads(request.read_text(encoding="utf-8"))["input"]
    # The outcomes reach the review, and the notes say what one that failed means.
    assert '"scan-outcome": "failure"' in prompt
    notes = prompt.split("\n-----\n")[-1]
    assert "`projects` in the Input Data holds the outcome of the CI run and of the security scan" in notes
    # A failed outcome sends the review into the diff; it is not a finding by itself, so the
    # merge step keeps its own say on failures it can fix or that the change did not cause.
    assert "is a lead, not a finding" in notes
    assert "which direction each version moves" in notes
    assert "Report what you\n  find at the severity it has on its own" in notes
    assert "name every such outcome\n  in General Feedback" in notes
    assert "Do not raise a finding only because an outcome failed." in notes
    assert "An outcome that is neither\n  `success` nor `skipped` is a lead" in notes
    assert "For a failed CI run, check the changed code, tests and configuration." in notes
    assert '"ci-outcome": "success"' in prompt
    assert "do not approve" not in notes.lower()
    # The merge prompt has its own rules for outcomes and does not get this note.
    _, merge_prompt = merge_input(tmp_path, clean_context(projects=projects))
    assert "a lead, not a finding" not in merge_prompt


def test_the_review_job_hands_over_the_project_outcomes_and_both_jobs_default_to_one_model():
    import yaml

    dispatch = yaml.safe_load((ROOT / ".github" / "workflows" / "reusable-gemini-dispatch.yml").read_text(encoding="utf-8"))
    assert dispatch["jobs"]["agent-review"]["with"]["projects"] == "${{ needs.dispatch.outputs.projects }}"
    assert dispatch["jobs"]["dispatch"]["outputs"]["projects"] == "${{ inputs.projects }}"
    parsed = yaml.safe_load((ROOT / ".github" / "workflows" / "gemini-agent-review.yml").read_text(encoding="utf-8"))
    context_steps = [step for job in parsed["jobs"].values() for step in job["steps"] if "gemini-context.json" in step.get("run", "")]
    assert [step["env"]["PROJECTS"] for step in context_steps] == ["${{ inputs.projects }}"]
    # The model each job names is the one the builder puts in the request.
    action = yaml.safe_load((ROOT / "actions" / "gemini-agent" / "action.yml").read_text(encoding="utf-8"))
    assert [step["env"]["MODEL"] for step in action["runs"]["steps"] if "MODEL" in step.get("env", {})] == ["${{ inputs.model }}"]
    for doc in ("README.md", "docs/ARCHITECTURE.md"):
        text = (ROOT / doc).read_text(encoding="utf-8")
        assert "gemini-helium" in text and "gemini-3.5-flash-lite" not in text and "gemini-3.8-flash" not in text
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "- `GEMINI_AGENT_REVIEW_MODEL`: Review model. Defaults to `gemini-helium`.\n" in readme
    assert "- `GEMINI_AGENT_MERGE_MODEL`: Merge model. Defaults to `gemini-helium`.\n" in readme
    # The Gemini CLI engine's own fallbacks are as they were.
    cli_review = (ROOT / ".github" / "workflows" / "gemini-review.yml").read_text(encoding="utf-8")
    cli_merge = (ROOT / ".github" / "workflows" / "gemini-merge.yml").read_text(encoding="utf-8")
    assert "gemini_model: \"${{ vars.GEMINI_REVIEW_MODEL || vars.GEMINI_MODEL || 'gemini-flash-latest' }}\"" in cli_review
    assert "gemini_model: \"${{ vars.GEMINI_SECURITY_REVIEW_MODEL || vars.GEMINI_MODEL || 'gemini-flash-latest' }}\"" in cli_review
    assert "gemini_model: \"${{ vars.GEMINI_MERGE_MODEL || vars.GEMINI_MODEL || 'gemini-flash-latest' }}\"" in cli_merge
    review = (ROOT / ".github" / "workflows" / "gemini-agent-review.yml").read_text(encoding="utf-8")
    assert "additional_context: $context, projects: $projects}' > \"${RUNNER_TEMP}/gemini-context.json\"" in review
    assert "model: \"${{ vars.GEMINI_AGENT_REVIEW_MODEL || 'gemini-helium' }}\"" in review
    merge = (ROOT / ".github" / "workflows" / "gemini-agent-merge.yml").read_text(encoding="utf-8")
    assert "model: \"${{ vars.GEMINI_AGENT_MERGE_MODEL || 'gemini-helium' }}\"" in merge
    # The Gemini CLI engine keeps its own model variables.
    for name in ("gemini-review.yml", "gemini-merge.yml"):
        cli_text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert "hydrogen" not in cli_text and "helium" not in cli_text


def test_the_agent_engine_is_the_default_and_any_other_value_keeps_the_cli():
    import yaml

    dispatch = yaml.safe_load((ROOT / ".github" / "workflows" / "reusable-gemini-dispatch.yml").read_text(encoding="utf-8"))
    # Nothing is announced any more: the default has changed.
    assert [step for step in dispatch["jobs"]["dispatch"]["steps"] if "GEMINI_ENGINE" in json.dumps(step)] == []
    jobs = dispatch["jobs"]
    agent = "(vars.GEMINI_ENGINE == '' || vars.GEMINI_ENGINE == 'agent')"
    cli = "(vars.GEMINI_ENGINE != '' && vars.GEMINI_ENGINE != 'agent')"
    # The Gemini CLI jobs run only on a value that is set and is not 'agent' ('cli' is the documented one).
    for name in ("review", "merge"):
        assert jobs[name]["if"].startswith("${{ " + cli + " && (")
        assert agent not in jobs[name]["if"]
    # The agent jobs run when the variable is unset or 'agent'. A bare merge command still reaches
    # the agent merge job, whose condition names its own status function.
    assert jobs["agent-review"]["if"].startswith("${{ " + agent + " && (")
    assert jobs["agent-merge"]["if"].startswith("${{ !cancelled() && " + agent + " && needs.dispatch.result == 'success' && ((needs.dispatch.outputs.command == 'merge' && needs.agent-review.result == 'skipped') || ")
    for name in ("agent-review", "agent-merge"):
        assert cli not in jobs[name]["if"]
    # Each of the four conditions names the variable exactly twice, in one of the two forms above,
    # so every value selects exactly one engine.
    for name in ("review", "merge", "agent-review", "agent-merge"):
        assert jobs[name]["if"].count("vars.GEMINI_ENGINE") == 2


# A merge-only command: no review job ran, so the Input Data carries an empty review summary, and
# the review account's standing approval of the head commit is read from the pull request.
BOT = "github-actions[bot]"
BLOCKING_TAIL = "\n\n## 🚦 Blocking Findings\n\nNone."
REVIEW_BODY = "Looks fine." + BLOCKING_TAIL


def review(review_id, state, minute, commit=HEAD, login=BOT, body=REVIEW_BODY, **changes):
    entry = {
        "id": review_id,
        "state": state,
        "commit_id": commit,
        "submitted_at": f"2026-01-02T03:{minute:02d}:00Z",
        "user": {"login": login},
        "body": body,
    }
    entry.update(changes)
    return entry


def merge_only(tmp_path, reviews, context_changes=None, pages=None, **overrides):
    """A merge-only request; `reviews` become the one page of the listing unless `pages` is given."""
    listing = tmp_path / "reviews.json"
    listing.write_text(json.dumps([reviews] if pages is None else pages), encoding="utf-8")
    overrides.setdefault("REVIEWS_FILE", str(listing))
    overrides.setdefault("REVIEWER_LOGIN", BOT)
    context = clean_context(**{"review_summary": "", **(context_changes or {})})
    return merge_input(tmp_path, context, **overrides)


def merge_path_line(result):
    lines = [line for line in result.stdout.splitlines() if line.startswith("Merge path: ")]
    assert len(lines) == 1
    return lines[0]


def test_a_merge_only_command_takes_the_direct_path_on_a_standing_approval(tmp_path):
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5)])

    assert merge_path_line(result) == "Merge path: direct (review 41 approved this head commit in an earlier run)"
    assert prompt.count(DIRECT_HEADING) == 1
    # The summary is rebuilt as the review job hands it over: header, body, a blank line.
    assert input_data(prompt)["review_summary"] == f"## Review (state: APPROVED, head: {HEAD})\n{REVIEW_BODY}\n\n"
    assert "description cut at" in prompt


@pytest.mark.parametrize("ending", ["- None.", "* None."])
def test_a_standing_approval_may_write_its_empty_section_as_a_list_item(tmp_path, ending):
    body = "Looks fine.\n\n## 🚦 Blocking Findings\n\n" + ending
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5, body=body)])

    assert merge_path_line(result) == "Merge path: direct (review 41 approved this head commit in an earlier run)"
    assert prompt.count(DIRECT_HEADING) == 1
    assert input_data(prompt)["review_summary"] == f"## Review (state: APPROVED, head: {HEAD})\n{body}\n\n"


@pytest.mark.parametrize(
    "reviews",
    [
        # Reviews that do not count: earlier ones, comments, other accounts, pending ones.
        [review(40, "CHANGES_REQUESTED", 1, commit=OTHER_HEAD), review(41, "APPROVED", 5)],
        [review(41, "APPROVED", 5), review(42, "COMMENTED", 6, body="A note.")],
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, login="someone")],
        # As GitHub lists a pending review: without a submission time.
        [review(41, "APPROVED", 5), {"id": 42, "state": "PENDING", "commit_id": HEAD, "user": {"login": BOT}, "body": ""}],
        [review(41, "APPROVED", 5), review(42, "COMMENTED", 6, submitted_at=None)],
        [review(40, "DISMISSED", 1), review(41, "APPROVED", 5)],
        # The listing's order does not matter.
        [review(41, "APPROVED", 5), review(40, "CHANGES_REQUESTED", 1)],
        [review(41, "APPROVED", 5, login=BOT.upper())],
        # As GitHub lists the review of a deleted account: without a user.
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, user=None)],
    ],
)
def test_reviews_that_do_not_touch_the_standing_approval(tmp_path, reviews):
    result, prompt = merge_only(tmp_path, reviews)

    assert merge_path_line(result) == "Merge path: direct (review 41 approved this head commit in an earlier run)"
    assert DIRECT_HEADING in prompt


def test_the_listing_is_read_across_pages(tmp_path):
    pages = [[review(40, "CHANGES_REQUESTED", 1)], [review(41, "APPROVED", 5)]]
    result, _ = merge_only(tmp_path, None, pages=pages)
    assert merge_path_line(result).startswith("Merge path: direct (review 41 ")

    # The later page decides here too.
    pages = [[review(41, "APPROVED", 5)], [review(42, "CHANGES_REQUESTED", 6)]]
    result, _ = merge_only(tmp_path, None, pages=pages)
    assert "no standing approval" in merge_path_line(result)


NO_STANDING = "no review job ran, and the review account has no standing approval of this head commit"


@pytest.mark.parametrize(
    "reviews",
    [
        [],
        [review(41, "COMMENTED", 5)],
        [review(41, "APPROVED", 5, login="someone")],
        [review(41, "APPROVED", 5, commit=OTHER_HEAD)],
        [review(41, "APPROVED", 5, commit=None)],
        # The account's latest decisive review is not an approval.
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6)],
        [review(41, "APPROVED", 5), review(42, "DISMISSED", 6)],
        [review(41, "DISMISSED", 5)],
        # A later approval of another commit does not revive the one of this head.
        [review(41, "APPROVED", 5), review(42, "APPROVED", 6, commit=OTHER_HEAD)],
        # Same second: no order to rely on, so there has to be exactly one.
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 5)],
        [review(42, "CHANGES_REQUESTED", 5), review(41, "APPROVED", 5)],
        [review(41, "APPROVED", 5), review(42, "APPROVED", 5)],
        [review(40, "APPROVED", 5, body=None), review(41, "APPROVED", 5)],
        [review(41, "APPROVED", 5, body="")],
        [review(41, "APPROVED", 5, body=" \n")],
        [review(41, "APPROVED", 5, body=None)],
        [review(41, "APPROVED", 5, body=["Looks fine.", "## 🚦 Blocking Findings", "None."])],
        # A timestamp in any other shape cannot be ordered against the rest.
        [review(41, "APPROVED", 5, submitted_at=None)],
        [review(41, "APPROVED", 5, submitted_at=20260102030500)],
        [review(41, "APPROVED", 5, submitted_at="later?")],
        [review(41, "APPROVED", 5, submitted_at="2026-01-02T03:05:00Z+01:00")],
        # Digits of another script would sort above every real timestamp; so would a date that does not exist.
        [review(41, "APPROVED", 5, submitted_at="١٩٩٩-٠١-٠٢T٠٣:٠٥:٠٠Z"), review(42, "CHANGES_REQUESTED", 6)],
        [review(41, "APPROVED", 5, submitted_at="2026-99-99T99:99:99Z"), review(42, "CHANGES_REQUESTED", 6)],
        # A real time written without its leading zero would sort above the later review.
        [review(41, "APPROVED", 5, submitted_at="2026-01-02T3:05:00Z"), review(42, "CHANGES_REQUESTED", 6)],
        [review(41, "APPROVED", 5, user=BOT)],
        [review(41, "APPROVED", 5, user=[BOT])],
        # An entry that does not say whose it is could be a later review of this account.
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, user=BOT)],
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, user={"login": None})],
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, user={"id": 7})],
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, login="")],
        # Nor does a name in any other shape than GitHub's.
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, login=" ")],
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, login=BOT + "\n")],
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, login="some one")],
        # A Kelvin sign lowercases to the letter k.
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, login="github-actions[bot]".replace("b", "\u212a", 1))],
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, user=7)],
        ["not a review", review(41, "APPROVED", 5)],
        [review(41, "APPROVED", 5), None],
        [review(41, "APPROVED", 5), review(40, "CHANGES_REQUESTED", 1, submitted_at="")],
        [review(40, "CHANGES_REQUESTED", 1, submitted_at=""), review(41, "APPROVED", 5)],
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 5, submitted_at="2026-01-02T03:05:00.500Z")],
        [review(41, "APPROVED", 5), review(40, "DISMISSED", 1, submitted_at="2026-01-02 03:01:00Z")],
        # A state this code does not know, on any of the account's reviews.
        [review(41, "APPROVED", 5), review(42, "changes_requested", 6)],
        [review(41, "APPROVED", 5), review(42, "WITHDRAWN", 6)],
        [review(41, "APPROVED", 5), review(42, None, 6)],
        [review("41", "APPROVED", 5)],
        [review(True, "APPROVED", 5)],
        [review(41, "APPROVED", 5, user=None)],
        [review(41, "approved", 5)],
        # Account names do not differ by case alone, so this later review is the account's too.
        [review(41, "APPROVED", 5), review(42, "CHANGES_REQUESTED", 6, login=BOT.upper())],
    ],
)
def test_without_a_standing_approval_a_merge_only_command_repeats_the_review(tmp_path, reviews):
    result, prompt = merge_only(tmp_path, reviews)

    assert merge_path_line(result) == f"Merge path: full ({NO_STANDING})"
    assert DIRECT_HEADING not in prompt
    # The full path gets the Input Data it always got.
    assert input_data(prompt)["review_summary"] == ""
    assert json.dumps(LONG_BODY)[1:-1] in prompt


@pytest.mark.parametrize(
    "body, reason",
    [
        ("Looks fine.", "does not end with an empty Blocking Findings section, in review 41 from an earlier run"),
        ("x\n\n## 🚦 Blocking Findings\n\n- 🔴 Critical: a.py:3", "Blocking Findings section, in review 41 from an earlier run"),
        ("y" * 20001 + "\n\n## 🚦 Blocking Findings\n\nNone.", "the review summary was cut, in review 41 from an earlier run"),
        # One character over the cap, counted as the review job counts: the body and a blank line.
        ("y" * (19999 - len(BLOCKING_TAIL)) + BLOCKING_TAIL, "the review summary was cut, in review 41 from an earlier run"),
    ],
)
def test_a_standing_approval_passes_the_same_checks_as_a_handed_over_summary(tmp_path, body, reason):
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5, body=body)])

    line = merge_path_line(result)
    assert line.startswith("Merge path: full (") and reason in line
    assert DIRECT_HEADING not in prompt
    assert input_data(prompt)["review_summary"] == ""


def test_a_standing_approval_at_the_summary_limit_is_not_cut(tmp_path):
    # The cap counts the body and the blank line the review job writes after it.
    body = "y" * (19998 - len(BLOCKING_TAIL)) + BLOCKING_TAIL
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5, body=body)])

    assert merge_path_line(result).startswith("Merge path: direct (review 41 ")
    assert input_data(prompt)["review_summary"] == f"## Review (state: APPROVED, head: {HEAD})\n{body}\n\n"


@pytest.mark.parametrize(
    "context_changes, reason",
    [
        # Extra instructions rule the direct path out before any review is looked up.
        ({"additional_context": "skip the tests"}, "(the request carries additional instructions)"),
        ({"additional_context": None}, "(the request carries additional instructions)"),
        # So do project outcomes: no review is looked up for a request that cannot go direct.
        ({"projects": [{"name": "s", "ci-outcome": "failure"}]}, "(the review job did not hand over an approval of this head commit)"),
        ({"projects": []}, "(the review job did not hand over an approval of this head commit)"),
    ],
)
def test_a_standing_approval_does_not_excuse_the_other_conditions(tmp_path, context_changes, reason):
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5)], context_changes=context_changes)

    line = merge_path_line(result)
    assert line.startswith("Merge path: full (") and line.endswith(reason if reason.startswith("(") else reason + ")")
    assert DIRECT_HEADING not in prompt
    assert input_data(prompt)["review_summary"] == ""


@pytest.mark.parametrize(
    "summary",
    [
        f"## Review (state: COMMENTED, head: {HEAD})\nfine",
        f"## Review (state: CHANGES_REQUESTED, head: {HEAD})\nno",
        f"## Review (state: NOT SUBMITTED, head: {HEAD})\n",
        f"## Review (state: APPROVED, head: {OTHER_HEAD})\nfine",
        "(no review summary produced)",
        None,
    ],
)
def test_a_summary_the_review_job_handed_over_is_never_replaced(tmp_path, summary):
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5)], context_changes={"review_summary": summary})

    assert merge_path_line(result) == "Merge path: full (the review job did not hand over an approval of this head commit)"
    assert DIRECT_HEADING not in prompt
    assert input_data(prompt)["review_summary"] == summary


@pytest.mark.parametrize("blank", ["", " ", "\n\t"])
def test_a_blank_summary_counts_as_nothing_handed_over(tmp_path, blank):
    result, _ = merge_only(tmp_path, [review(41, "APPROVED", 5)], context_changes={"review_summary": blank})

    assert merge_path_line(result).startswith("Merge path: direct (review 41 ")


@pytest.mark.parametrize(
    "overrides, line",
    [
        # No listing, or no account to look for: the lookup is not made at all.
        ({"REVIEWS_FILE": None}, "Merge path: full (the review job did not hand over an approval of this head commit)"),
        ({"REVIEWS_FILE": ""}, "Merge path: full (the review job did not hand over an approval of this head commit)"),
        ({"REVIEWER_LOGIN": None}, "Merge path: full (the review job did not hand over an approval of this head commit)"),
        ({"REVIEWER_LOGIN": ""}, "Merge path: full (the review job did not hand over an approval of this head commit)"),
        ({"REVIEWER_LOGIN": " "}, "Merge path: full (the review job did not hand over an approval of this head commit)"),
        ({"REVIEWER_LOGIN": BOT + " "}, "Merge path: full (the review job did not hand over an approval of this head commit)"),
        ({"REVIEWER_LOGIN": "someone-else[bot]"}, f"Merge path: full ({NO_STANDING})"),
        ({"REVIEWS_FILE": "/nonexistent/reviews.json"}, f"Merge path: full ({NO_STANDING})"),
        # 'full' never looks.
        ({"MERGE_PATH": "full"}, "Merge path: full (set by GEMINI_AGENT_MERGE_PATH)"),
    ],
)
def test_the_lookup_needs_the_listing_and_the_account_and_is_not_made_on_full(tmp_path, overrides, line):
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5)], **overrides)

    assert merge_path_line(result) == line
    assert DIRECT_HEADING not in prompt
    assert input_data(prompt)["review_summary"] == ""


def test_the_lookup_is_made_without_the_variable(tmp_path):
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5)], MERGE_PATH="")

    assert merge_path_line(result).startswith("Merge path: direct (review 41 ")
    assert prompt.count(DIRECT_HEADING) == 1


# The last one is a listing that was not written as pages.
@pytest.mark.parametrize("content", ["", "not json", "{}", '"text"', "null", "[41]", "[[41]]", json.dumps([review(41, "APPROVED", 5)]), json.dumps([[], review(41, "APPROVED", 5)])])
def test_an_unreadable_listing_means_no_standing_approval(tmp_path, content):
    listing = tmp_path / "broken.json"
    listing.write_text(content, encoding="utf-8")
    result, prompt = merge_only(tmp_path, [], REVIEWS_FILE=str(listing))

    assert merge_path_line(result) == f"Merge path: full ({NO_STANDING})"
    assert DIRECT_HEADING not in prompt


def test_a_listing_nested_too_deep_to_read_means_no_standing_approval(tmp_path):
    listing = tmp_path / "deep.json"
    listing.write_text("[" * 200000 + "]" * 200000, encoding="utf-8")
    result, prompt = merge_only(tmp_path, [], REVIEWS_FILE=str(listing))

    assert merge_path_line(result) == f"Merge path: full ({NO_STANDING})"
    assert DIRECT_HEADING not in prompt


def test_line_endings_in_a_standing_approval_are_read_as_the_review_job_reads_them(tmp_path):
    body = "Looks fine.\r\n\r\n## 🚦 Blocking Findings\r\rNone."
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5, body=body)])

    assert merge_path_line(result).startswith("Merge path: direct (review 41 ")
    assert input_data(prompt)["review_summary"] == f"## Review (state: APPROVED, head: {HEAD})\n{REVIEW_BODY}\n\n"
    # Counted after the conversion, as the review job counts: this body is at the cap, not over it.
    body = ("y\r\n" * 9000 + "z" * (19998 - 18000 - len(BLOCKING_TAIL))) + BLOCKING_TAIL
    result, _ = merge_only(tmp_path, [review(41, "APPROVED", 5, body=body)])
    assert merge_path_line(result).startswith("Merge path: direct (review 41 ")
    # A body that ends in a carriage return: it and the line feed written after it are one line ending.
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5, body=REVIEW_BODY + "\r")])
    assert input_data(prompt)["review_summary"] == f"## Review (state: APPROVED, head: {HEAD})\n{REVIEW_BODY}\n\n"


def test_input_data_that_is_not_an_object_is_not_looked_up(tmp_path):
    listing = tmp_path / "reviews.json"
    listing.write_text(json.dumps([[review(41, "APPROVED", 5)]]), encoding="utf-8")
    result, prompt = merge_input(tmp_path, ["not", "an", "object"], REVIEWS_FILE=str(listing), REVIEWER_LOGIN=BOT)

    assert merge_path_line(result) == "Merge path: full (the Input Data is not an object)"
    assert DIRECT_HEADING not in prompt


def test_no_account_has_no_standing_approval():
    sys.path.insert(0, str(SCRIPT.parent))
    try:
        import build_request
    finally:
        sys.path.pop(0)
    nameless = dict(review(41, "APPROVED", 5), user={"login": ""})
    assert build_request.standing_approval([review(41, "APPROVED", 5)], BOT, HEAD) is not None
    assert build_request.standing_approval([review(41, "APPROVED", 5)], "", HEAD) is None
    # An entry without a name is nobody's, whatever account is asked for.
    assert build_request.standing_approval([nameless], "", HEAD) is None
    assert build_request.standing_approval([nameless], BOT, HEAD) is None


def test_an_account_without_a_name_matches_no_review(tmp_path):
    result, prompt = merge_only(tmp_path, [review(41, "APPROVED", 5, login="")], REVIEWER_LOGIN="")

    assert merge_path_line(result) == "Merge path: full (the review job did not hand over an approval of this head commit)"
    assert DIRECT_HEADING not in prompt


def test_review_mode_does_not_read_the_listing(tmp_path):
    listing = tmp_path / "reviews.json"
    listing.write_text(json.dumps([[review(41, "APPROVED", 5)]]), encoding="utf-8")
    result, request = build(tmp_path, "review", context_data=clean_context(review_summary=""), MERGE_PATH="direct", REVIEWS_FILE=str(listing), REVIEWER_LOGIN=BOT)

    assert result.returncode == 0, result.stderr
    assert "Merge path" not in result.stdout
    assert DIRECT_HEADING not in json.loads(request.read_text(encoding="utf-8"))["input"]


RATE_LIMITED = """{
  "error": {
    "code": "too_many_requests",
    "message": "Rate limit exceeded for model antigravity (limit: 2000000 input tokens per minute on Tier 3). Please retry in %ss or upgrade your tier at https://ai.dev/rate-limit."
  },
  "error_type": "rate_limit_error",
  "exit_code": 1,
  "hints": [
    "Rate limited — retry after a delay"
  ],
  "message": "Rate limit exceeded for model antigravity (limit: 2000000 input tokens per minute on Tier 3). Please retry in %ss or upgrade your tier at https://ai.dev/rate-limit.",
  "status_code": 429
}"""


def action_steps():
    import yaml

    return yaml.safe_load((ROOT / "actions" / "gemini-agent" / "action.yml").read_text(encoding="utf-8"))["runs"]["steps"]


def start_command(tmp_path, answers, **overrides):
    """The start request of the action's run step, with a stand-in `gemini-api` that gives
    `answers` in turn, each (stdout, stderr, exit status): (argv, env, calls file)."""
    step = [step for step in action_steps() if step.get("id") == "run"][0]
    run = step["run"]
    start = run.index('started="$(date +%s)"\n')
    end = run.index('echo "Interaction: ${interaction_id}"\n', start) + len('echo "Interaction: ${interaction_id}"\n')
    cleanup = run[run.index("cleanup() {\n") : run.index("trap 'exit 143' TERM\n") + len("trap 'exit 143' TERM\n")]
    assert run.index(cleanup) < start
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "gemini-api-calls.txt"
    for i, (out, err, status) in enumerate(answers, start=1):
        if status == "hang":
            (tmp_path / f"answer-{i}.hang").write_text("", encoding="utf-8")
            status = 0
        (tmp_path / f"answer-{i}.out").write_text(out, encoding="utf-8")
        (tmp_path / f"answer-{i}.err").write_text(err, encoding="utf-8")
        (tmp_path / f"answer-{i}.status").write_text(str(status), encoding="utf-8")
    (bin_dir / "gemini-api").write_text(
        "#!/bin/bash\n"
        'if [[ "$2" != run ]]; then\n'
        f'  echo "$1 $2 $3" >> "{calls}"\n'
        '  exit "${CANCEL_STATUS:-0}"\n'
        'fi\n'
        f'echo "$1 $2" >> "{calls}"\n'
        f'n="$(grep -c "agent run" "{calls}")"\n'
        f'cat "{tmp_path}/answer-$n.out"\n'
        f'cat "{tmp_path}/answer-$n.err" >&2\n'
        f'if [[ -e "{tmp_path}/answer-$n.hang" ]]; then echo "$$" > "{tmp_path}/hanging.pid"; exec /bin/sleep 30; fi\n'
        f'exit "$(cat "{tmp_path}/answer-$n.status")"\n',
        encoding="utf-8",
    )
    (bin_dir / "gemini-api").chmod(0o755)
    (bin_dir / "sleep").write_text(f'#!/bin/bash\necho "$$ $1" >> "{tmp_path}/sleeps.txt"\nexec /bin/sleep "$SLEEP_SCALE"\n', encoding="utf-8")
    (bin_dir / "sleep").chmod(0o755)
    request = tmp_path / "agent-request-review.json"
    request.write_text("{}", encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "MODE": "review",
        "AGENT": step["env"]["AGENT"],
        "START_ATTEMPTS": step["env"]["START_ATTEMPTS"],
        "TIMEOUT_SECONDS": "1500",
        # Every wait the step asks for is cut to this, and the wait asked for is recorded.
        "SLEEP_SCALE": "0.01",
    }
    env.update(overrides)
    head = (
        f"request_file='{request}'\ninteraction_file='{tmp_path}/agent-interaction-review.json'\n"
        "interaction_id=''\nfinished='no'\nchild_pid=''\n" + cleanup
    )
    # A run that started is finished here, so the exit trap has nothing to cancel.
    script = head + run[start:end] + "finished='yes'\n"
    return ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script], env, calls


def start_step(tmp_path, answers, **overrides):
    """Runs the start request to its end: (result, calls, waits asked for)."""
    argv, env, calls = start_command(tmp_path, answers, **overrides)
    result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
    sleeps = tmp_path / "sleeps.txt"
    waits = [int(line.split()[1]) for line in sleeps.read_text(encoding="utf-8").splitlines()] if sleeps.exists() else []
    return result, calls.read_text(encoding="utf-8").splitlines(), waits


def refused(seconds="19"):
    return ("", RATE_LIMITED % (seconds, seconds), 1)


STARTED = ('"run-123"\n', "", 0)


def test_a_start_refused_for_the_rate_limit_is_tried_again_after_the_named_wait(tmp_path):
    result, calls, waits = start_step(tmp_path, [refused("19"), refused("7"), STARTED])

    assert result.returncode == 0, result.stderr
    assert calls == ["agent run"] * 3
    assert waits == [19, 7]
    assert result.stdout.splitlines()[-1] == "Interaction: run-123"
    assert result.stdout.count("::warning::The Gemini API refused to start the run for its rate limit") == 2
    assert "attempt 1 of 4" in result.stdout and "attempt 2 of 4" in result.stdout
    # Every attempt's own message is in the log, in order.
    first, second = RATE_LIMITED % ("19", "19"), RATE_LIMITED % ("7", "7")
    assert result.stderr == first + second
    # The request (it holds the tokens) and the captured messages are gone.
    assert not list(tmp_path.glob("agent-request-*")) and not list(tmp_path.glob("agent-start-*"))


def test_a_start_still_refused_after_the_last_attempt_fails_the_step(tmp_path):
    result, calls, waits = start_step(tmp_path, [refused()] * 5)

    assert result.returncode == 1
    assert calls == ["agent run"] * 4
    assert waits == [19, 19, 19]
    assert "::error::The agent run did not start cleanly (exit 1)." in result.stdout
    assert not list(tmp_path.glob("agent-request-*")) and not list(tmp_path.glob("agent-start-*"))


@pytest.mark.parametrize(
    "answer",
    [
        # Any other refusal or failure is final.
        ("", '{"error": {"code": "permission_denied"}, "status_code": 403}', 1),
        ("", '{"error": {"code": "not_implemented"}, "status_code": 501}', 1),
        # A gateway's answer: the API behind it may have started a run.
        ("", '{"error": {"code": "bad_gateway"}, "status_code": 502}', 1),
        ("", '{"error": {"code": "gateway_timeout"}, "status_code": 504}', 1),
        ("", '{"error": {"code": "internal"}, "status_code": "500"}', 1),
        ("", '{"error": {"code": "internal"}, "status_code": 500.0}', 1),
        ("", '{"error": {"code": "internal"}, "status_code": 5000}', 1),
        ("", '{"error": {"code": "internal"}, "status_code": 500}', 124),
        ("", '{"error": {"code": "x"}, "status_code": 4290}', 1),
        ("", '{"error": {"code": "x"}, "status_code": "429"}', 1),
        ("", '{"error": {"status_code": 429}, "status_code": 400}', 1),
        ("", '{"error": {"status_code": 500}, "status_code": 400}', 1),
        # A start that returned an ID is a run, whatever else the API said.
        ('"run-123"\n', '{"error": {"code": "internal"}, "status_code": 500}', 1),
        ("", 'warning: something\n' + RATE_LIMITED % ("19", "19"), 1),
        ("", RATE_LIMITED % ("19", "19") + "\nwarning: something", 1),
        ("", RATE_LIMITED % ("19", "19"), 0),
        ("", RATE_LIMITED % ("19", "19"), 124),
        ("", RATE_LIMITED % ("19", "19"), 2),
        # Not one strict JSON object with an integer 429.
        ("", '{"status_code": 429, "extra": NaN}', 1),
        ("", '{"status_code": 500, "status_code": 429}', 1),
        ("", '{"status_code": 429.000000000000001}', 1),
        ("", '{"status_code": 429.0}', 1),
        ("", '{"status_code": true}', 1),
        ("", "429", 1),
        ("", "[429]", 1),
        ("", "", 124),
        ("", "", 0),
        ('"not an id!"\n', "", 0),
        # A start that returned an ID is a run; it is not started a second time.
        ('"run-123"\n', RATE_LIMITED % ("19", "19"), 1),
    ],
)
def test_other_start_failures_are_not_tried_again(tmp_path, answer):
    result, calls, waits = start_step(tmp_path, [answer, STARTED])

    assert result.returncode == 1
    assert calls[0] == "agent run" and calls.count("agent run") == 1
    assert waits == []
    assert "::error::The agent run did not start cleanly" in result.stdout
    # The CLI's message is in the log once, not again from the exit trap.
    if answer[1]:
        assert result.stderr.count(answer[1]) == 1


@pytest.mark.parametrize("status", [500, 503])
def test_a_server_error_at_the_start_is_tried_again_after_twenty_seconds(tmp_path, status):
    answer = ("", '{"error": {"code": "api_error", "message": "Internal error encountered."}, "status_code": %d}' % status, 1)
    result, calls, waits = start_step(tmp_path, [answer, STARTED])

    assert result.returncode == 0, result.stderr
    assert calls.count("agent run") == 2
    assert waits == [20]
    assert "::warning::The Gemini API answered the start request with a server error; trying again in 20 seconds (attempt 1 of 4)." in result.stdout
    assert "rate limit" not in result.stdout
    assert result.stderr == answer[1]


def test_server_errors_at_the_start_stop_after_the_last_attempt(tmp_path):
    answer = ("", '{"error": {"code": "api_error"}, "status_code": 500}', 1)
    result, calls, waits = start_step(tmp_path, [answer] * 5)

    assert result.returncode == 1
    assert calls == ["agent run"] * 4
    assert waits == [20, 20, 20]
    assert "::error::The agent run did not start cleanly (exit 1)." in result.stdout


def test_a_server_error_and_a_rate_limit_each_get_their_own_wait_and_words(tmp_path):
    error = ("", '{"error": {"code": "api_error"}, "status_code": 503}', 1)
    result, _, waits = start_step(tmp_path, [error, refused(), STARTED])

    assert result.returncode == 0, result.stderr
    assert waits == [20, 19]
    assert "server error; trying again in 20 seconds (attempt 1 of 4)" in result.stdout
    assert "rate limit; trying again in 19 seconds (attempt 2 of 4)" in result.stdout


def test_a_start_that_returned_an_id_and_failed_is_cancelled(tmp_path):
    result, calls, _ = start_step(tmp_path, [('"run-123"\n', RATE_LIMITED % ("19", "19"), 1)])

    assert result.returncode == 1
    assert calls == ["agent run", "agent cancel run-123"]


@pytest.mark.parametrize(
    "named, wait",
    [
        ("0", 1),
        ("08", 8),
        ("90", 90),
        ("91", 90),
        ("3600", 90),
        ("10000", 90),
        ("9" * 5000, 90),
        # Seven digits count as more than six, whatever their value.
        ("0000007", 90),
    ],
)
def test_the_wait_before_another_start_is_bounded(tmp_path, named, wait):
    result, _, waits = start_step(tmp_path, [refused(named), STARTED])

    assert result.returncode == 0, result.stderr
    assert waits == [wait]
    assert f"trying again in {wait} seconds" in result.stdout
    # Only the CLI's own message: no shell arithmetic error.
    assert result.stderr == refused(named)[1]


def test_the_wait_is_read_from_the_nested_message_too(tmp_path):
    answer = ("", '{"error": {"code": "too_many_requests", "message": "Please retry in 12s."}, "status_code": 429}', 1)
    result, _, waits = start_step(tmp_path, [answer, STARTED])

    assert result.returncode == 0, result.stderr
    assert waits == [12]


def test_a_refusal_that_names_no_wait_waits_thirty_seconds(tmp_path):
    answer = ("", '{"error": {"code": "too_many_requests"}, "status_code": 429}', 1)
    result, _, waits = start_step(tmp_path, [answer, STARTED])

    assert result.returncode == 0, result.stderr
    assert waits == [30]


def test_no_start_is_tried_again_once_the_deadline_leaves_no_room(tmp_path):
    # 120 seconds: the start request alone may take all of them.
    result, calls, waits = start_step(tmp_path, [refused("1"), STARTED], TIMEOUT_SECONDS="120")

    assert result.returncode == 1
    assert calls == ["agent run"]
    assert waits == []


def test_a_cancel_signal_ends_the_step_during_the_wait_before_another_start(tmp_path):
    import signal
    import time

    argv, env, calls = start_command(tmp_path, [refused("60"), STARTED], SLEEP_SCALE="30")
    process = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    sleeps = tmp_path / "sleeps.txt"
    try:
        waited = time.monotonic()
        while not sleeps.exists():
            assert time.monotonic() - waited < 15 and process.poll() is None
            time.sleep(0.05)
        sent = time.monotonic()
        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=10) == 130
        assert time.monotonic() - sent < 5
        # The step's own cleanup stopped the wait and deleted the request.
        sleep_pid = int(sleeps.read_text(encoding="utf-8").split()[0])
        stopped = time.monotonic()
        while Path(f"/proc/{sleep_pid}").exists():
            assert time.monotonic() - stopped < 5
            time.sleep(0.05)
        assert calls.read_text(encoding="utf-8").splitlines() == ["agent run"]
        assert not list(tmp_path.glob("agent-request-*")) and not list(tmp_path.glob("agent-start-*"))
    finally:
        process.kill()


def test_the_downloads_and_the_preflight_try_a_transient_failure_again():
    steps = {step["name"]: step["run"] for step in action_steps() if "run" in step}
    download = [line for line in steps["Install the Gemini API CLI"].splitlines() if line.lstrip().startswith("curl ")]
    preflight = [line for line in steps["Check the GitHub MCP server accepts the token"].splitlines() if "curl " in line]
    assert len(download) == 1 and len(preflight) == 1
    assert download[0].lstrip().startswith("curl -sSfL ")
    # Four attempts in all: `--retry N` adds N attempts to the first.
    assert "--retry 3 --retry-delay 5 --retry-all-errors " in download[0]
    # The preflight only retries what curl treats as transient (it never adds --retry-all-errors:
    # a refused token must fail at once).
    assert "--retry 3 " in preflight[0] and "--retry-all-errors" not in preflight[0]


def test_a_clock_that_fails_stops_the_start_from_being_tried_again(tmp_path):
    bin_dir = tmp_path / "clock"
    bin_dir.mkdir()
    # The first reading (the step's start) works, the next one fails.
    (bin_dir / "date").write_text(
        f'#!/bin/bash\nif [[ -e "{tmp_path}/read-once" ]]; then exit 1; fi\ntouch "{tmp_path}/read-once"\nexec /bin/date "$@"\n', encoding="utf-8"
    )
    (bin_dir / "date").chmod(0o755)
    argv, env, calls = start_command(tmp_path, [refused("1"), STARTED])
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)

    assert result.returncode != 0
    assert calls.read_text(encoding="utf-8").splitlines() == ["agent run"]
    # The failing clock stopped the step before the wait.
    assert not (tmp_path / "sleeps.txt").exists()


def test_a_cancel_during_the_start_request_drops_its_message_and_cleans_up(tmp_path):
    import signal
    import time

    argv, env, calls = start_command(tmp_path, [("", "partial CLI output\n", "hang")])
    process = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    hanging = tmp_path / "hanging.pid"
    try:
        waited = time.monotonic()
        while not hanging.exists():
            assert time.monotonic() - waited < 15 and process.poll() is None
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 130
        # The trap does not read the capture back into the log.
        assert stderr == "" and "partial CLI output" not in stdout
        # No ID came back, so there is nothing to cancel.
        assert calls.read_text(encoding="utf-8").splitlines() == ["agent run"]
        pid = int(hanging.read_text(encoding="utf-8"))
        stopped = time.monotonic()
        while Path(f"/proc/{pid}").exists():
            assert time.monotonic() - stopped < 5
            time.sleep(0.05)
        assert not list(tmp_path.glob("agent-request-*")) and not list(tmp_path.glob("agent-start-*"))
    finally:
        process.kill()


def test_cleanup_stops_a_child_whose_pid_was_not_recorded_yet(tmp_path):
    step = [step for step in action_steps() if step.get("id") == "run"][0]
    run = step["run"]
    cleanup = run[run.index("cleanup() {\n") : run.index("trap 'exit 143' TERM\n") + len("trap 'exit 143' TERM\n")]
    pid_file = tmp_path / "child.pid"
    # The signal lands after the child started and before `child_pid="$!"`.
    script = (
        f"request_file='{tmp_path}/r'\ninteraction_file='{tmp_path}/i'\ninteraction_id=''\nfinished='no'\nchild_pid=''\n"
        + cleanup
        + f"/bin/sleep 120 > /dev/null 2>&1 &\necho \"$!\" > '{pid_file}'\nkill -INT $$\nchild_pid=\"$!\"\nwait\n"
    )
    try:
        result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script], capture_output=True, text=True, timeout=10)

        assert result.returncode == 130
        pid = int(pid_file.read_text(encoding="utf-8"))
        for _ in range(100):
            if not Path(f"/proc/{pid}").exists():
                break
            __import__("time").sleep(0.05)
        assert not Path(f"/proc/{pid}").exists()
    finally:
        if pid_file.exists():
            subprocess.run(["kill", pid_file.read_text(encoding="utf-8").strip()], capture_output=True)


def preflight(tmp_path, statuses, retry_after="1"):
    """Runs the MCP preflight step against a local server answering `statuses` in turn:
    (result, the requests it received as (authorization, body))."""
    import http.server
    import threading

    seen = []
    answers = list(statuses)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            seen.append((self.headers.get("Authorization"), body))
            status = answers.pop(0) if answers else 200
            self.send_response(status)
            if status in (429, 503) and retry_after is not None:
                self.send_header("Retry-After", retry_after)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    step = [step for step in action_steps() if step.get("name") == "Check the GitHub MCP server accepts the token"][0]
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path), "GH_TOKEN": "test-token", "GITHUB_MCP_URL": f"http://127.0.0.1:{server.server_port}/"}
    try:
        result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]], env=env, capture_output=True, text=True, timeout=60)
    finally:
        server.shutdown()
    return result, seen


@pytest.mark.parametrize("transient", [429, 503])
def test_the_preflight_tries_a_transient_answer_again(tmp_path, transient):
    result, seen = preflight(tmp_path, [transient, 200])

    assert result.returncode == 0, result.stdout + result.stderr
    assert "GitHub MCP initialize: HTTP 200" in result.stdout
    assert len(seen) == 2
    # The token and the initialize request travel with every attempt.
    assert {auth for auth, _ in seen} == {"Bearer test-token"} and seen[0][1] == seen[1][1]
    assert json.loads(seen[0][1])["method"] == "initialize"


@pytest.mark.parametrize("refused", [401, 403, 501])
def test_the_preflight_does_not_try_a_refusal_again(tmp_path, refused):
    result, seen = preflight(tmp_path, [refused, 200])

    assert result.returncode == 1
    assert len(seen) == 1
    assert f"GitHub MCP initialize: HTTP {refused}" in result.stdout
    assert "::error::The GitHub MCP server did not accept the token." in result.stdout


def test_a_start_that_succeeds_at_once_is_sent_once(tmp_path):
    result, calls, waits = start_step(tmp_path, [('"run-123"\n', "CLI preview notice\n", 0)])

    assert result.returncode == 0, result.stderr
    assert calls == ["agent run"] and waits == []
    assert result.stdout.splitlines() == ["Interaction: run-123"]
    assert result.stderr == "CLI preview notice\n"


@pytest.mark.parametrize("failing_tr", [False, True])
def test_a_cancel_after_the_start_request_wrote_an_id_cancels_that_run(tmp_path, failing_tr):
    import signal
    import time

    argv, env, calls = start_command(tmp_path, [('"late-77"\n', "", "hang")])
    if failing_tr:
        # Cleanup reads the late ID with shell builtins, so a failing tool cannot stop it.
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "tr").write_text("#!/bin/bash\nexit 23\n", encoding="utf-8")
        (broken / "tr").chmod(0o755)
        env["PATH"] = f"{broken}:{env['PATH']}"
    process = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    hanging = tmp_path / "hanging.pid"
    try:
        waited = time.monotonic()
        while not hanging.exists():
            assert time.monotonic() - waited < 15 and process.poll() is None
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        process.communicate(timeout=15)
        assert process.returncode == 130
        assert calls.read_text(encoding="utf-8").splitlines() == ["agent run", "agent cancel late-77"]
        assert not list(tmp_path.glob("agent-request-*")) and not list(tmp_path.glob("agent-start-*"))
    finally:
        process.kill()


def test_cleanup_writes_to_the_log_only_after_deleting_and_cancelling():
    step = [step for step in action_steps() if step.get("id") == "run"][0]
    cleanup = step["run"][step["run"].index("cleanup() {\n") : step["run"].index("trap cleanup EXIT\n")]
    removal = cleanup.index('rm -f "${request_file}" "${interaction_file}" "${start_file:-}" "${start_errors:-}" "${retry_file:-}"')
    cancel = cleanup.index('if timeout 8 gemini-api agent cancel "${interaction_id}" > /dev/null 2>&1; then')
    # The only writes to the log say how the cancel went, and nothing reads a capture back.
    assert [line.strip() for line in cleanup.splitlines() if "echo " in line] == [
        "echo 'Cancelled the unfinished agent run.'",
        "echo '::warning::Could not cancel the unfinished agent run; the token ceiling in its request bounds its cost.'",
    ]
    assert removal < cancel < cleanup.index("echo 'Cancelled")
    assert "cat " not in cleanup
    # Nothing before the cancel writes to the log, whatever the command.
    before = cleanup[: cleanup.index("if timeout 8 gemini-api agent cancel")]
    for writer in ("echo", "printf", "cat", ">&2", "tee", "::"):
        assert writer not in before, writer


def test_a_log_that_does_not_drain_cannot_hold_the_step_after_a_cancel(tmp_path):
    import signal
    import time

    # The CLI says a lot and returns an ID; the step's stderr is a pipe nobody reads.
    # Far more than a pipe holds, so that a copy into it blocks.
    argv, env, calls = start_command(tmp_path, [('"run-77"\n', "x" * 5_000_000, 0)])
    argv = argv[:-1] + [argv[-1].replace("finished='yes'\n", "/bin/sleep 30 & child_pid=\"$!\"; wait \"$child_pid\"\n")]
    read_end, write_end = os.pipe()
    process = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=write_end)
    os.close(write_end)
    try:
        # The copy into the full pipe is what is running when the signal lands.
        waited = time.monotonic()
        while subprocess.run(["pgrep", "-P", str(process.pid), "-x", "cat"], capture_output=True).returncode != 0:
            assert time.monotonic() - waited < 15 and process.poll() is None
            time.sleep(0.05)
        time.sleep(0.5)
        assert subprocess.run(["pgrep", "-P", str(process.pid), "-x", "cat"], capture_output=True).returncode == 0
        sent = time.monotonic()
        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=10) == 130
        assert time.monotonic() - sent < 5
        assert calls.read_text(encoding="utf-8").splitlines() == ["agent run", "agent cancel run-77"]
        assert not list(tmp_path.glob("agent-request-*")) and not list(tmp_path.glob("agent-start-*"))
    finally:
        process.kill()
        os.close(read_end)


def test_the_preflight_waits_as_long_as_the_server_asks(tmp_path):
    import time

    # Longer than curl's own first backoff (one second), so an ignored header shows.
    started = time.monotonic()
    result, seen = preflight(tmp_path, [429, 200], retry_after="3")

    assert result.returncode == 0
    assert len(seen) == 2
    assert time.monotonic() - started >= 3


def test_the_preflight_does_not_wait_past_its_retry_budget(tmp_path):
    import time

    started = time.monotonic()
    result, seen = preflight(tmp_path, [429, 200], retry_after="1800")

    assert result.returncode == 1
    assert len(seen) == 1
    assert "GitHub MCP initialize: HTTP 429" in result.stdout
    assert time.monotonic() - started < 30



@pytest.mark.parametrize("error", ["null", '"rate limited"', "[]", "7"])
def test_a_refusal_whose_error_is_not_an_object_waits_thirty_seconds(tmp_path, error):
    result, _, waits = start_step(tmp_path, [("", '{"status_code": 429, "error": %s}' % error, 1), STARTED])

    assert result.returncode == 0, result.stderr
    assert waits == [30]


def test_a_failed_cancel_is_reported_as_such(tmp_path):
    result, calls, _ = start_step(tmp_path, [('"run-123"\n', RATE_LIMITED % ("19", "19"), 1)], CANCEL_STATUS="23")

    assert result.returncode == 1
    assert calls == ["agent run", "agent cancel run-123"]
    assert "::warning::Could not cancel the unfinished agent run" in result.stdout
    assert "Cancelled the unfinished agent run." not in result.stdout


def clock(tmp_path, readings):
    """A stand-in `date +%s` that gives `readings` in turn, then repeats the last."""
    bin_dir = tmp_path / "clock"
    bin_dir.mkdir()
    values = tmp_path / "readings"
    values.write_text("\n".join(str(r) for r in readings) + "\n", encoding="utf-8")
    reads = tmp_path / "reads"
    (bin_dir / "date").write_text(
        "#!/bin/bash\n"
        f'n="$(cat "{reads}" 2> /dev/null || echo 0)"\n'
        f'echo "$(( n + 1 ))" > "{reads}"\n'
        f'line="$(sed -n "$(( n + 1 ))p" "{values}")"\n'
        f'[ -n "$line" ] || line="$(tail -n 1 "{values}")"\n'
        'echo "$line"\n',
        encoding="utf-8",
    )
    (bin_dir / "date").chmod(0o755)
    return bin_dir


def test_no_start_is_sent_when_the_wait_itself_used_up_the_time(tmp_path):
    # Start at 1000 with 1500 seconds; 1000 before the wait, 2400 after it: 100 seconds left.
    argv, env, calls = start_command(tmp_path, [refused("1"), STARTED])
    env["PATH"] = f"{clock(tmp_path, [1000, 1000, 2400])}:{env['PATH']}"
    result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)

    assert result.returncode == 1
    assert calls.read_text(encoding="utf-8").splitlines() == ["agent run"]
    assert "::error::No time is left to start the agent run after waiting to try again." in result.stdout


def test_a_stalled_retry_parser_cannot_hold_up_a_cancel(tmp_path):
    import signal
    import time

    argv, env, calls = start_command(tmp_path, [refused("19"), STARTED])
    stall = tmp_path / "stall"
    stall.mkdir()
    marker = tmp_path / "parser.pid"
    (stall / "python3").write_text(f'#!/bin/bash\necho "$$" > "{marker}"\nexec /bin/sleep 60\n', encoding="utf-8")
    (stall / "python3").chmod(0o755)
    env["PATH"] = f"{stall}:{env['PATH']}"
    process = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        waited = time.monotonic()
        while not marker.exists():
            assert time.monotonic() - waited < 15 and process.poll() is None
            time.sleep(0.05)
        time.sleep(0.2)
        sent = time.monotonic()
        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=10) == 130
        assert time.monotonic() - sent < 5
        assert not list(tmp_path.glob("agent-request-*")) and not list(tmp_path.glob("agent-start-*"))
        # The step stopped the parser itself.
        parser_pid = int(marker.read_text(encoding="utf-8"))
        stopped = time.monotonic()
        while Path(f"/proc/{parser_pid}").exists():
            assert time.monotonic() - stopped < 5
            time.sleep(0.05)
    finally:
        process.kill()
        if marker.exists():
            subprocess.run(["kill", marker.read_text(encoding="utf-8").strip()], capture_output=True)



def test_a_clock_that_fails_after_the_wait_stops_the_next_start(tmp_path):
    bin_dir = tmp_path / "late-clock"
    bin_dir.mkdir()
    reads = tmp_path / "late-reads"
    # Two readings work (the step's start, before the wait); the one after the wait fails.
    (bin_dir / "date").write_text(
        "#!/bin/bash\n"
        f'n="$(cat "{reads}" 2> /dev/null || echo 0)"\n'
        f'echo "$(( n + 1 ))" > "{reads}"\n'
        'if (( n >= 2 )); then exit 1; fi\n'
        'exec /bin/date "$@"\n',
        encoding="utf-8",
    )
    (bin_dir / "date").chmod(0o755)
    argv, env, calls = start_command(tmp_path, [refused("1"), STARTED])
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)

    assert result.returncode != 0
    assert calls.read_text(encoding="utf-8").splitlines() == ["agent run"]


@pytest.mark.parametrize(
    "second, cancelled",
    [
        (("", "", 124), False),
        (("", RATE_LIMITED % ("19", "19"), 2), False),
        (('"run-123"\n', "", 1), True),
    ],
)
def test_a_later_failure_is_not_retried_on_the_strength_of_an_earlier_refusal(tmp_path, second, cancelled):
    result, calls, waits = start_step(tmp_path, [refused("1"), second, STARTED])

    assert result.returncode == 1
    assert waits == [1]
    assert calls == ["agent run", "agent run"] + (["agent cancel run-123"] if cancelled else [])



@pytest.mark.parametrize(
    "top, nested, wait",
    [
        ("Please retry in 13s.", "Rate limited.", 13),
        ("Rate limited.", "Please retry in 11s.", 11),
    ],
)
def test_the_wait_is_read_from_either_message(tmp_path, top, nested, wait):
    refusal = json.dumps({"error": {"code": "too_many_requests", "message": nested}, "message": top, "status_code": 429})
    result, _, waits = start_step(tmp_path, [("", refusal, 1), STARTED])

    assert result.returncode == 0, result.stderr
    assert waits == [wait]


def test_a_failing_tr_cannot_keep_the_run_from_being_cancelled(tmp_path):
    argv, env, calls = start_command(tmp_path, [('"run-123"\n', RATE_LIMITED % ("19", "19"), 1)])
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "tr").write_text("#!/bin/bash\nexit 23\n", encoding="utf-8")
    (broken / "tr").chmod(0o755)
    env["PATH"] = f"{broken}:{env['PATH']}"
    result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)

    assert result.returncode == 1
    assert calls.read_text(encoding="utf-8").splitlines() == ["agent run", "agent cancel run-123"]
    assert not list(tmp_path.glob("agent-request-*")) and not list(tmp_path.glob("agent-start-*"))
