"""The 'new findings only' mode of the dependency scan (the default; 'all' is the strict scan)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import zlib

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPARE = ROOT / "actions" / "compare-advisories" / "compare_advisories.py"
WORKFLOW = ROOT / ".github" / "workflows" / "reusable-security-scan.yml"
JOBS = ["dependency-scan-javascript", "dependency-scan-python", "dependency-scan-php", "dependency-scan-java"]
TOOLS = {
    "dependency-scan-javascript": "npm",
    "dependency-scan-python": "pip-audit",
    "dependency-scan-php": "composer",
    "dependency-scan-java": "trivy",
}
STRICT = {
    "dependency-scan-javascript": "Run npm audit",
    "dependency-scan-python": "Run pip audit",
    "dependency-scan-php": "Run composer audit",
    "dependency-scan-java": "Run Trivy filesystem scan",
}


def workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


# Where `npm_report` says each package is installed (fixed, so hostile names stay in one place).
NODE = "node_modules/fixture"


def npm_report(*findings):
    """An `npm audit --json` report holding (package, advisory URL, severity) findings."""
    vulnerabilities = {}
    for package, url, severity in findings:
        entry = vulnerabilities.setdefault(package, {"name": package, "severity": severity, "via": [], "nodes": [NODE]})
        entry["via"].append({"name": package, "url": url, "severity": severity, "source": zlib.crc32(url.encode())})
    return {"auditReportVersion": 2, "vulnerabilities": vulnerabilities, "metadata": {}}


def npm_key(finding):
    """How the comparison names a finding `npm_report` built."""
    package, url, severity = finding
    return f"{url} (#{zlib.crc32(url.encode())})"


WS = ("ws", "https://github.com/advisories/GHSA-37g9-w4hg-h9qr", "high")
GLOB = ("glob", "https://github.com/advisories/GHSA-3g3m-2fjr-6pw4", "moderate")
CROSS_SPAWN = ("cross-spawn", "https://github.com/advisories/GHSA-ghv9-86vm-4v8m", "critical")


def compare(tmp_path, tool, head, base=None, head_status=1, summary=True, trees=None, base_status=1):
    """Runs the comparison on a head audit that exited with `head_status` and a base audit that
    exited with `base_status`: (exit status, stdout, job summary). `trees` maps head-dir and
    base-dir to directories; by default both are empty directories, so their settings match."""
    if trees is None:
        trees = {}
        for name in ("head", "base"):
            (tmp_path / f"{name}-tree").mkdir(exist_ok=True)
            trees[f"{name}-dir"] = str(tmp_path / f"{name}-tree")
    if base is not None and base_status is not None:
        (tmp_path / "base.status").write_text(f"{base_status}\n", encoding="utf-8")
        trees = dict(trees, **{"base-status": str(tmp_path / "base.status")})
    status_file = tmp_path / "head.status"
    if head_status is not None:
        status_file.write_text(f"{head_status}\n", encoding="utf-8")
    args = [sys.executable, "-I", str(COMPARE), "--tool", tool, "--head-status", str(status_file)]
    for name, report in (("head", head), ("base", base)):
        if report is None:
            continue
        path = tmp_path / f"{name}.json"
        path.write_text(report if isinstance(report, str) else json.dumps(report), encoding="utf-8")
        args += [f"--{name}", str(path)]
    for option, directory in trees.items():
        args += [f"--{option}", directory]
    env = {"PATH": os.environ["PATH"]}
    if summary:
        env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary.md")
    # A hang (a loop in the comparison) fails the test rather than the suite.
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=60)
    written = (tmp_path / "summary.md").read_text(encoding="utf-8") if (tmp_path / "summary.md").exists() else ""
    return result.returncode, result.stdout, written


def test_findings_the_base_already_has_do_not_fail_the_scan(tmp_path):
    status, out, summary = compare(tmp_path, "npm", npm_report(WS, GLOB), npm_report(WS, GLOB, CROSS_SPAWN))

    assert status == 0
    assert "::error" not in out
    assert out.count("::warning title=Pre-existing finding::") == 2
    assert "Findings: 0 new, 2 already on the base, 1 no longer reported." in out
    assert f"| no longer reported | `cross-spawn` | `{npm_key(CROSS_SPAWN)}` |" in summary


def test_a_finding_the_base_does_not_have_fails_the_scan(tmp_path):
    status, out, summary = compare(tmp_path, "npm", npm_report(WS, CROSS_SPAWN), npm_report(WS))

    assert status == 1
    assert f"::error title=New finding::cross-spawn: {npm_key(CROSS_SPAWN)}" in out
    assert f"::warning title=Pre-existing finding::ws: {npm_key(WS)}" in out
    assert "| new | `cross-spawn` |" in summary


def test_the_same_advisory_on_another_package_is_new(tmp_path):
    other = ("glob-parent", GLOB[1], "moderate")
    status, out, _ = compare(tmp_path, "npm", npm_report(GLOB, other), npm_report(GLOB))

    assert status == 1
    assert "::error title=New finding::glob-parent:" in out


def test_no_base_means_every_finding_is_new(tmp_path):
    status, out, summary = compare(tmp_path, "npm", npm_report(WS))

    assert status == 1
    assert "No pull request base to compare with; every finding counts as new." in out
    assert "::error title=New finding::ws:" in out
    assert "No usable base report: every finding counts as new." in summary


@pytest.mark.parametrize("base", ["", "not json", json.dumps({"error": {"code": "ENOLOCK"}}), json.dumps([])])
def test_an_unreadable_base_report_means_every_finding_is_new(tmp_path, base):
    status, out, _ = compare(tmp_path, "npm", npm_report(WS), base)

    assert status == 1
    assert "::warning::The audit of the base gave no readable report" in out
    assert "::error title=New finding::ws:" in out


@pytest.mark.parametrize(
    "head",
    [
        "",
        "not json",
        json.dumps({"error": {"code": "ENOLOCK", "summary": "no lockfile"}}),
        json.dumps({"vulnerabilities": []}),
        # npm reporting an error alongside an empty list did not audit anything.
        json.dumps({"error": {"code": "ENOAUDIT"}, "vulnerabilities": {}}),
    ],
)
def test_a_failed_head_audit_with_an_unreadable_report_fails_the_scan(tmp_path, head):
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))

    assert status == 1
    assert "::error::The audit of this commit failed and its report is unreadable" in out


@pytest.mark.parametrize("change, message", [
    # Each report is the base's own but for the one thing, so only its guard can reject it.
    (lambda text: text.replace('"metadata": {}', '"metadata": {}, "metadata": {}'), "duplicate key"),
    (lambda text: text.replace('"metadata": {}', '"metadata": {"x": NaN}'), "not JSON: NaN"),
    (lambda text: text.replace('"metadata": {}', '"metadata": {"x": Infinity}'), "not JSON: Infinity"),
])
def test_json_that_python_alone_would_accept_is_unreadable(tmp_path, change, message):
    text = json.dumps(npm_report(WS))
    head = change(text)
    assert head != text
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))

    assert status == 1
    assert f"report is unreadable ({message})" in out


def test_a_missing_head_report_fails_the_scan(tmp_path):
    (tmp_path / "head.status").write_text("1\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", str(COMPARE), "--tool", "npm", "--head-status", str(tmp_path / "head.status"), "--head", str(tmp_path / "absent.json")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "report is unreadable" in result.stdout


def test_a_failed_head_audit_naming_no_finding_fails_the_scan(tmp_path):
    # npm failed for a reason its report does not show as a finding.
    status, out, _ = compare(tmp_path, "npm", npm_report(), npm_report(WS))

    assert status == 1
    assert "names no finding this comparison can read" in out


@pytest.mark.parametrize("head_status", [None, "", "x", "-1", "1000", "\u00b2", b"\xff\xfe1"])
def test_an_unknown_head_status_fails_the_scan(tmp_path, head_status):
    if head_status is None:
        status, out, _ = compare(tmp_path, "npm", npm_report(WS), npm_report(WS), head_status=None)
    else:
        if isinstance(head_status, bytes):
            (tmp_path / "head.status").write_bytes(head_status)
        else:
            (tmp_path / "head.status").write_text(head_status, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-I", str(COMPARE), "--tool", "npm", "--head-status", str(tmp_path / "head.status"), "--head", str(tmp_path / "x"), "--base", str(tmp_path / "y")],
            capture_output=True,
            text=True,
        )
        status, out = result.returncode, result.stdout
    assert status == 1
    assert "exit status is missing or unreadable" in out


@pytest.mark.parametrize("tool", ["npm", "pip-audit", "composer", "trivy"])
def test_a_head_audit_that_passed_passes_whatever_its_report_says(tmp_path, tool):
    # The strict scan would pass, so this one does too (Composer's empty lock prints nothing).
    status, out, _ = compare(tmp_path, tool, "", None, head_status=0)

    assert status == 0
    assert out.strip() == "The audit of this commit passed."


def test_npm_low_findings_are_not_counted(tmp_path):
    low = ("debug", "https://github.com/advisories/GHSA-low", "low")
    info = ("ms", "https://github.com/advisories/GHSA-info", "info")
    status, out, _ = compare(tmp_path, "npm", npm_report(WS, low, info), npm_report(WS))

    assert status == 0
    assert "Findings: 0 new, 1 already on the base, 0 no longer reported." in out


def test_npm_findings_are_keyed_by_advisory_id_first(tmp_path):
    head = npm_report(WS)
    base = npm_report(WS)
    base["vulnerabilities"]["ws"]["via"][0]["source"] = 2
    status, out, _ = compare(tmp_path, "npm", head, base)

    # Same package and URL, another advisory ID: new.
    assert status == 1


def odd(**overrides):
    entry = {"name": "odd", "severity": "high", "nodes": ["node_modules/odd"], "via": [{"name": "odd", "severity": "high", "source": 1}]}
    entry.update(overrides)
    return entry


def odd_via(**overrides):
    return odd(via=[dict({"name": "odd", "severity": "high", "source": 1}, **overrides)])


ENTRY = "an unreadable npm audit entry for odd"
ADVISORY = "an unreadable npm audit advisory for odd"
NO_ID = "an npm audit advisory for odd without an ID"
RANGE_OR_URL = "an npm audit advisory for odd with an unreadable range or URL"


@pytest.mark.parametrize(
    "entry, message",
    [
        ("a string entry", ENTRY),
        (odd(via=None), ENTRY),
        (odd(via=[]), ENTRY),
        (odd(severity="severe"), ENTRY),
        (odd(range=1), ENTRY),
        (odd(nodes=None), "an npm audit entry for odd without the places it is installed"),
        (odd(nodes=[]), "an npm audit entry for odd without the places it is installed"),
        (odd(nodes=[""]), "an npm audit entry for odd without the places it is installed"),
        (odd(nodes=[1]), "an npm audit entry for odd without the places it is installed"),
        (odd(severity="low", nodes=[1], via=[{"name": "odd", "severity": "low", "source": 1}]), "an npm audit entry for odd without the places it is installed"),
        (odd(severity=["high"]), ENTRY),
        (odd(via=[7]), ADVISORY),
        (odd_via(severity=["high"]), ADVISORY),
        (odd_via(severity="severe"), ADVISORY),
        (odd_via(name=""), "a finding without a package or an advisory"),
        (odd_via(name=123), "a finding without a package or an advisory"),
        (odd_via(source=None), NO_ID),
        (odd_via(source=True), NO_ID),
        (odd_via(source=""), NO_ID),
        (odd_via(source=[1]), NO_ID),
        (odd_via(range=1), RANGE_OR_URL),
        (odd_via(url={"href": "x"}), RANGE_OR_URL),
        (odd(via=["missing"]), "an npm audit entry for odd points at a package the report does not have"),
        # Below the threshold, but still an advisory the report must identify.
        (odd(severity="low", via=[{"name": "odd", "severity": "low"}]), NO_ID),
        (odd(severity="info", via=[{"severity": "info", "source": 1}]), "a finding without a package or an advisory"),
    ],
)
def test_malformed_npm_entries_make_a_report_unreadable(tmp_path, entry, message):
    head = npm_report(WS)
    head["vulnerabilities"]["odd"] = entry
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))
    assert status == 1 and f"report is unreadable ({message})" in out
    # As a base, the same report cannot prove anything either.
    status, out, _ = compare(tmp_path, "npm", npm_report(WS), head)
    assert status == 1 and "::warning::The audit of the base gave no readable report" in out


def test_an_entry_under_an_empty_name_is_unreadable(tmp_path):
    head = npm_report(WS)
    head["vulnerabilities"][""] = odd()
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))
    assert status == 1 and "report is unreadable (an unreadable npm audit entry for )" in out


def test_another_install_of_a_package_with_the_same_advisory_is_already_there(tmp_path):
    # npm lists advisories per package, not per install location (documented).
    base, head = npm_report(WS), npm_report(WS)
    head["vulnerabilities"]["ws"]["nodes"] = [NODE, "packages/b/node_modules/ws"]
    status, out, _ = compare(tmp_path, "npm", head, base)

    assert status == 0
    assert "Findings: 0 new, 1 already on the base" in out


def test_an_npm_bump_that_drops_some_advisories_keeps_the_rest_already_there(tmp_path):
    other = ("ws", "https://github.com/advisories/GHSA-other", "high")
    base, head = npm_report(WS, other), npm_report(WS)
    base["vulnerabilities"]["ws"]["range"] = "<=8.17.0"
    head["vulnerabilities"]["ws"]["range"] = "<=8.17.1"
    status, out, _ = compare(tmp_path, "npm", head, base)

    assert status == 0, out
    assert "Findings: 0 new, 1 already on the base, 1 no longer reported" in out


def test_a_dependency_below_the_threshold_is_no_finding(tmp_path):
    # ws (counted) also depends on a low-severity vulnerable package, new on the head.
    low = ("lowdep", "https://github.com/advisories/GHSA-lowdep", "low")
    head = npm_report(WS, low)
    head["vulnerabilities"]["ws"]["via"].append("lowdep")
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))

    assert status == 0, out
    assert "Findings: 0 new, 1 already on the base" in out


def test_a_low_advisory_below_the_threshold_is_no_finding(tmp_path):
    # The strict threshold is moderate: a low advisory added to ws fails nothing by itself.
    low = ("ws", "https://github.com/advisories/GHSA-low", "low")
    status, out, _ = compare(tmp_path, "npm", npm_report(WS, low), npm_report(WS))

    assert status == 0, out
    assert "Findings: 0 new, 1 already on the base" in out


def test_an_npm_entry_counted_with_nothing_at_its_level_is_unreadable(tmp_path):
    head = npm_report(("ws", WS[1], "low"))
    head["vulnerabilities"]["ws"]["severity"] = "high"
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))

    assert status == 1 and "an npm audit entry for ws at high with nothing at that level" in out


def test_a_package_that_pulls_in_a_vulnerable_package_counts_with_its_advisory(tmp_path):
    # The pull request adds engine.io, which depends on the ws the base already has.
    head = npm_report(WS)
    head["vulnerabilities"]["engine.io"] = {"name": "engine.io", "severity": "high", "via": ["ws"], "nodes": ["node_modules/engine.io"]}
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))

    assert status == 1
    assert "::error title=New finding::engine.io: via ws" in out
    assert "Findings: 1 new, 1 already on the base" in out

    # Already on the base: nothing new.
    status, out, _ = compare(tmp_path, "npm", head, head)
    assert status == 0
    assert "Findings: 0 new, 2 already on the base" in out


def test_advisories_are_reached_through_chains_and_cycles(tmp_path):
    head = npm_report(WS)
    head["vulnerabilities"]["a"] = {"name": "a", "severity": "high", "via": ["b"], "nodes": ["node_modules/a"]}
    head["vulnerabilities"]["b"] = {"name": "b", "severity": "high", "via": ["a", "ws"], "nodes": ["node_modules/b"]}
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))

    assert status == 1
    assert "::error title=New finding::a: via b" in out
    assert "::error title=New finding::b: via a" in out
    assert "::error title=New finding::b: via ws" in out


def pip_report(*findings):
    dependencies = {}
    for package, vuln in findings:
        dependencies.setdefault(package, {"name": package, "version": "1.0", "vulns": []})["vulns"].append({"id": vuln, "fix_versions": []})
    return {"dependencies": list(dependencies.values()) + [{"name": "skipped", "skip_reason": "not on PyPI"}], "fixes": []}


@pytest.mark.parametrize(
    "report, message",
    [
        ({"fixes": [], "dependencies": [{"name": "a", "vulns": 3}]}, "an unreadable pip-audit dependency"),
        ({"fixes": [], "dependencies": [{"vulns": [{"id": "X"}]}]}, "an unreadable pip-audit dependency"),
        ({"fixes": [], "dependencies": [{"name": "a", "vulns": [{"aliases": []}]}]}, "a finding without a package or an advisory"),
        ({"fixes": [], "dependencies": ["a"]}, "an unreadable pip-audit dependency"),
        ({"fixes": [], "dependencies": [], "unexpected": 1}, "unexpected pip-audit report fields: unexpected"),
        ({"fixes": [], "dependencies": [{}]}, "a pip-audit dependency neither audited nor skipped, or both"),
        ({"fixes": [], "dependencies": [{"name": "", "vulns": []}]}, "an unreadable pip-audit dependency"),
        ({"fixes": [], "dependencies": [{"name": "a", "version": "1.0"}]}, "a pip-audit dependency neither audited nor skipped, or both"),
        ({"fixes": [], "dependencies": [{"name": "a", "vulns": [], "skip_reason": "not on PyPI"}]}, "a pip-audit dependency neither audited nor skipped, or both"),
    ],
)
def test_malformed_pip_audit_reports_are_unreadable(tmp_path, report, message):
    status, out, _ = compare(tmp_path, "pip-audit", report, pip_report())
    assert status == 1 and "report is unreadable" in out and message in out


def test_pip_audit_reports_compare_by_package_and_id(tmp_path):
    status, out, _ = compare(tmp_path, "pip-audit", pip_report(("Requests", "PYSEC-1"), ("urllib3", "GHSA-x")), pip_report(("requests", "PYSEC-1")))

    assert status == 1
    assert "::warning title=Pre-existing finding::requests: PYSEC-1" in out
    assert "::error title=New finding::urllib3: GHSA-x" in out


@pytest.mark.parametrize("unreachable, readable", [(["curl error 7 while downloading https://repo.example/packages.json"], True), ([], True), ("down", False)])
def test_composer_reports_name_unreachable_repositories_as_a_warning(tmp_path, unreachable, readable):
    report = composer_report({"a/b": [{"advisoryId": "PKSA-1"}]})
    report["unreachable-repositories"] = unreachable
    status, out, _ = compare(tmp_path, "composer", report, report)

    if readable:
        assert status == 0 and "Findings: 0 new, 1 already on the base" in out
    else:
        assert status == 1 and "an unreadable composer audit list of unreachable repositories" in out


def composer_report(advisories, abandoned=None):
    # Composer 2.6 and later always write both.
    return {"advisories": advisories, "abandoned": {} if abandoned is None else abandoned}


def test_composer_reports_compare_by_package_and_advisory(tmp_path):
    head = composer_report({"guzzlehttp/guzzle": [{"advisoryId": "PKSA-1"}], "symfony/http-kernel": {"0": {"advisoryId": "PKSA-2"}}})
    base = composer_report({"guzzlehttp/guzzle": [{"advisoryId": "PKSA-1"}]})
    status, out, _ = compare(tmp_path, "composer", head, base)

    assert status == 1
    assert "::error title=New finding::symfony/http-kernel: PKSA-2" in out


def test_composer_reports_may_list_ignored_advisories(tmp_path):
    report = composer_report({"guzzlehttp/guzzle": [{"advisoryId": "PKSA-1"}]})
    report["ignored-advisories"] = {"monolog/monolog": [{"advisoryId": "PKSA-9"}]}
    status, out, _ = compare(tmp_path, "composer", report, report)

    assert status == 0
    assert "Findings: 0 new, 1 already on the base" in out


def test_composer_pre_existing_advisories_pass(tmp_path):
    report = composer_report({"guzzlehttp/guzzle": [{"advisoryId": "PKSA-1"}]})
    status, _, _ = compare(tmp_path, "composer", report, report)
    assert status == 0


# Composer 2.10 fails an abandoned package with exit status 1, 2.9 with 2; the status is not read.
@pytest.mark.parametrize("head_status", [1, 2, 3])
def test_composer_abandoned_packages_count_as_findings(tmp_path, head_status):
    status, out, _ = compare(tmp_path, "composer", composer_report([], {"old/package": None}), composer_report([]), head_status=head_status)

    assert status == 1
    assert "::error title=New finding::old/package: abandoned" in out


def test_composer_abandoned_packages_already_on_the_base_pass(tmp_path):
    report = composer_report([], {"old/package": "new/package"})
    status, _, _ = compare(tmp_path, "composer", report, report)
    assert status == 0


@pytest.mark.parametrize(
    "report",
    [
        # A kind of audit failure this script does not know (Composer 2.11 adds filter lists).
        {"advisories": [], "filter": {"a/b": ["x"]}},
        {"advisories": [], "filter": [], "cooldown": {"a/b": {"released": "today"}}},
        {},
        {"advisories": {"a/b": "PKSA-1"}},
        {"advisories": {"a/b": [{"title": "no id"}]}},
        {"advisories": [], "abandoned": ["a/b"]},
        {"advisories": [], "abandoned": {"a/b": {"name": "c/d"}}},
        {"advisories": "none"},
    ],
)
def test_malformed_or_unknown_composer_reports_are_unreadable(tmp_path, report):
    status, out, _ = compare(tmp_path, "composer", report, composer_report([]))
    assert status == 1 and "report is unreadable" in out


def trivy_report(*findings):
    return {
        "SchemaVersion": 2,
        "Results": [{"Target": "pom.xml", "Vulnerabilities": [{"PkgName": p, "VulnerabilityID": v, "Severity": "HIGH"} for p, v in findings]}, {"Target": "x"}],
    }


def test_trivy_reports_compare_by_package_and_id(tmp_path):
    status, out, _ = compare(tmp_path, "trivy", trivy_report(("log4j-core", "CVE-1"), ("jackson", "CVE-2")), trivy_report(("log4j-core", "CVE-1")))

    assert status == 1
    assert '::error title=New finding::"jackson" in "pom.xml": CVE-2' in out


def test_a_trivy_version_bump_that_keeps_an_advisory_keeps_it_already_there(tmp_path):
    def report(version, *ids):
        return {"SchemaVersion": 2, "Results": [{"Target": "pom.xml", "Vulnerabilities": [
            {"PkgName": "log4j-core", "InstalledVersion": version, "VulnerabilityID": i} for i in ids]}]}
    status, out, _ = compare(tmp_path, "trivy", report("2.15.0", "CVE-2"), report("2.14.1", "CVE-1", "CVE-2"))

    assert status == 0, out
    assert "Findings: 0 new, 1 already on the base, 1 no longer reported" in out


def trivy_with_schema(report):
    return dict(report, SchemaVersion=2)


TRIVY_RESULT = "an unreadable Trivy result"
NO_FINDING = "a finding without a package or an advisory"


@pytest.mark.parametrize(
    "report, message",
    [
        ({}, "a Trivy report of an unknown schema version"),
        ({"error": "failed"}, "a Trivy report of an unknown schema version"),
        ([], "not a Trivy report"),
        ({"SchemaVersion": None, "Results": []}, "a Trivy report of an unknown schema version"),
        ({"SchemaVersion": "2", "Results": []}, "a Trivy report of an unknown schema version"),
        ({"SchemaVersion": True, "Results": []}, "a Trivy report of an unknown schema version"),
        ({"SchemaVersion": 2.0, "Results": []}, "a Trivy report of an unknown schema version"),
        ({"SchemaVersion": 2, "Results": None}, "not a Trivy report"),
        ({"SchemaVersion": 2, "Results": [{"Target": "pom.xml", "Vulnerabilities": 3}]}, TRIVY_RESULT),
        ({"SchemaVersion": 2, "Results": [{"Target": "pom.xml", "Vulnerabilities": 0}]}, TRIVY_RESULT),
        ({"SchemaVersion": 2, "Results": [{"Target": "pom.xml", "Vulnerabilities": {}}]}, TRIVY_RESULT),
        ({"SchemaVersion": 2, "Results": [{"Target": "pom.xml", "Vulnerabilities": ""}]}, TRIVY_RESULT),
        ({"SchemaVersion": 2, "Results": ["x"]}, TRIVY_RESULT),
        ({"SchemaVersion": 2, "Results": [{"Target": "pom.xml", "Vulnerabilities": [{"PkgName": "a"}]}]}, NO_FINDING),
        ({"SchemaVersion": 2, "Results": [{"Target": "pom.xml", "Vulnerabilities": [{"PkgName": "a", "VulnerabilityID": True}]}]}, NO_FINDING),
        ({"SchemaVersion": 2, "Results": [{"Target": "pom.xml", "Vulnerabilities": [{"PkgName": "a", "VulnerabilityID": ""}]}]}, NO_FINDING),
        ({"SchemaVersion": 2, "Results": [{"Target": "pom.xml", "Vulnerabilities": [{"PkgName": "", "VulnerabilityID": "CVE-1"}]}]}, "a Trivy vulnerability without a package"),
    ],
)
def test_malformed_trivy_reports_are_unreadable(tmp_path, report, message):
    status, out, _ = compare(tmp_path, "trivy", report, trivy_with_schema(trivy_report(("a", "CVE-1"))))
    assert status == 1 and f"report is unreadable ({message})" in out


def test_a_malformed_trivy_result_beside_matching_ones_is_unreadable(tmp_path):
    report = trivy_report(("a", "CVE-1"))
    head = dict(report, Results=report["Results"] + [{"Target": "extra", "Vulnerabilities": {}}])
    status, out, _ = compare(tmp_path, "trivy", head, report)
    assert status == 1 and f"report is unreadable ({TRIVY_RESULT})" in out


def test_annotation_text_cannot_end_the_workflow_command(tmp_path):
    hostile = ("a%0A::error::forged\nx", "https://example.test/1", "high")
    _, out, _ = compare(tmp_path, "npm", npm_report(hostile), npm_report())

    assert "a%250A::error::forged%0Ax" in out
    assert "\n::error::forged" not in out


def test_summary_cells_show_report_text_literally(tmp_path):
    hostile = ("x\r| new | [link](https://evil.test) `y`", "https://example.test/1", "high")
    _, _, summary = compare(tmp_path, "npm", npm_report(hostile), npm_report())

    rows = [line for line in summary.splitlines() if line.startswith("| new |")]
    advisory = f"`{npm_key(hostile)}`"
    assert rows == ["| new | `x \u00a6 new \u00a6 [link](https://evil.test) 'y'` | " + advisory + " |"]


def test_a_backslash_before_a_pipe_cannot_leave_the_cell(tmp_path):
    hostile = ("a\\|b", "https://example.test/2", "high")
    _, _, summary = compare(tmp_path, "npm", npm_report(hostile), npm_report())

    row = [line for line in summary.splitlines() if line.startswith("| new |")][0]
    # Four cell borders, and no pipe inside a cell.
    assert row.count("|") == 4


def test_a_carriage_return_cannot_end_the_workflow_command(tmp_path):
    hostile = ("a\r::error::forged", "https://example.test/3", "high")
    _, out, _ = compare(tmp_path, "npm", npm_report(hostile), npm_report())

    assert "a%0D::error::forged" in out and "\r" not in out


def test_long_lists_are_capped_in_annotations_and_complete_in_the_summary(tmp_path):
    many = [(f"p{i:02}", f"https://github.com/advisories/GHSA-{i}", "high") for i in range(25)]
    status, out, summary = compare(tmp_path, "npm", npm_report(*many), npm_report())

    assert status == 1
    assert out.count("::error title=New finding::") == 20
    assert "::error::5 more new findings are listed in the job summary." in out
    assert summary.count("| new |") == 25


# The workflow


def test_the_mode_is_read_from_the_input_then_the_repository_variable():
    data = workflow()
    assert data[True]["workflow_call"]["inputs"]["fail-on"] == {
        "description": data[True]["workflow_call"]["inputs"]["fail-on"]["description"],
        "required": False,
        "type": "string",
        "default": "",
    }
    for job in JOBS:
        # 'new' is the default; the input or the variable set to 'all' keeps the strict scan.
        assert data["jobs"][job]["env"] == {"SCAN_FAIL_ON": "${{ inputs.fail-on || vars.SECURITY_SCAN_FAIL_ON || 'new' }}"}


# The strict steps as they were before the mode existed.
STRICT_BEFORE = {'dependency-scan-javascript': {'name': 'Run npm audit', 'run': 'npm audit --audit-level=moderate'}, 'dependency-scan-python': {'name': 'Run pip audit', 'run': 'pip install pip-audit\nshopt -s nullglob\n\n# uv-managed projects ship a uv.lock instead of a requirements file.\n# Export it so the audit covers the locked deps. --frozen is\n# read-only: it never updates the lock, re-resolves, or builds the\n# project, so the no-build guarantee for untrusted PR refs holds.\nif [ -f uv.lock ]; then\n  pip install uv\n  uv export --frozen --no-emit-project --no-hashes \\\n    --format requirements-txt -o requirements-uv-lock.txt\nfi\n\n# Audit static dependency manifests only; never build/install the\n# project, since this workflow runs against untrusted PR refs.\nreq_args=()\nfor f in requirements*.txt requirements/*.txt; do\n  req_args+=(-r "$f")\ndone\nif [ ${#req_args[@]} -gt 0 ]; then\n  pip-audit "${req_args[@]}"\nelse\n  echo "No requirements file found (looked for requirements.txt, requirements*.txt, requirements/*.txt, uv.lock)." >&2\n  echo "Export your locked dependencies so the audit can run without building the project," >&2\n  echo "e.g. \'pip freeze > requirements.txt\' or your tool\'s lock export (poetry/pdm)." >&2\n  exit 1\nfi\n'}, 'dependency-scan-php': {'name': 'Run composer audit', 'run': 'composer audit --locked'}, 'dependency-scan-java': {'name': 'Run Trivy filesystem scan', 'uses': 'aquasecurity/trivy-action@v0.36.0', 'with': {'scan-type': 'fs', 'scan-ref': '${{ inputs.working-directory }}', 'scanners': 'vuln', 'severity': 'MEDIUM,HIGH,CRITICAL', 'exit-code': '1'}}}


@pytest.mark.parametrize("job", JOBS)
def test_the_strict_scan_is_unchanged_and_runs_unless_the_mode_is_new(job):
    steps = workflow()["jobs"][job]["steps"]
    strict = [s for s in steps if s.get("name") == STRICT[job]]
    assert len(strict) == 1
    # Any value but 'new' (in any case: Actions compares strings without case), a typo
    # included, keeps the strict scan.
    assert strict[0]["if"] == "${{ env.SCAN_FAIL_ON != 'new' }}"
    assert {k: v for k, v in strict[0].items() if k != "if"} == STRICT_BEFORE[job]


NEW = "${{ env.SCAN_FAIL_ON == 'new' }}"
CHECKED_OUT = "${{ env.SCAN_FAIL_ON == 'new' && steps.base-checkout.outcome == 'success' }}"
HAS_BASE = "${{ env.SCAN_FAIL_ON == 'new' && steps.base.outputs.sha != '' }}"
# After the strict step: find the base, audit the head, check the base out where the head
# was, audit the base, compare.
EXPECTED_STEPS = {
    "dependency-scan-javascript": [("Find the pull request base", NEW), ("Run npm audit on the head", NEW), ("Check out the base", HAS_BASE), ("Run npm audit on the base", CHECKED_OUT), ("Compare with the base", NEW), ("Put npm's cache directory back for setup-node", "${{ always() && env.SCAN_FAIL_ON == 'new' }}")],
    "dependency-scan-python": [("Find the pull request base", NEW), ("Run pip audit on the head", NEW), ("Check out the base", HAS_BASE), ("Run pip audit on the base", CHECKED_OUT), ("Compare with the base", NEW)],
    "dependency-scan-php": [("Find the pull request base", NEW), ("Run composer audit on the head", NEW), ("Check out the base", HAS_BASE), ("Run composer audit on the base", CHECKED_OUT), ("Compare with the base", NEW)],
    "dependency-scan-java": [("Find the pull request base", NEW), ("Check the head's Trivy cache path", NEW), ("Run Trivy on the head", NEW), ("Record the head scan's status", NEW), ("Check out the base", HAS_BASE), ("Run Trivy on the base", CHECKED_OUT), ("Compare with the base", NEW), ("Put the Trivy database back for its cache", "${{ always() && env.SCAN_FAIL_ON == 'new' }}")],
}
EXPECTED_COMPARE = {
    job: {
        "tool": TOOLS[job],
        "head": "${{ runner.temp }}/audit-head.json",
        "head-status": "${{ runner.temp }}/audit-head.status",
        "head-dir": "${{ runner.temp }}/head-settings",
        "base-dir": "${{ github.workspace }}/${{ inputs.working-directory }}",
        "base-status": "${{ steps.base-checkout.outcome == 'success' && format('{0}/audit-base.status', runner.temp) || '' }}",
        "base": "${{ steps.base-checkout.outcome == 'success' && format('{0}/audit-base.json', runner.temp) || '' }}",
    }
    for job in JOBS
}


OUTCOME_BEFORE = (
    "${{ (jobs.dependency-scan-unsupported.result != 'skipped') && 'failure' || "
    "((jobs.dependency-scan-javascript.result == 'success' || jobs.dependency-scan-javascript.result == 'skipped') && "
    "(jobs.dependency-scan-python.result == 'success' || jobs.dependency-scan-python.result == 'skipped') && "
    "(jobs.dependency-scan-php.result == 'success' || jobs.dependency-scan-php.result == 'skipped') && "
    "(jobs.dependency-scan-java.result == 'success' || jobs.dependency-scan-java.result == 'skipped') && "
    "(jobs.codeql-scan.result == 'success' || jobs.codeql-scan.result == 'skipped') && 'success' || 'failure') }}"
)


def test_the_outcome_output_is_unchanged():
    assert workflow()[True]["workflow_call"]["outputs"]["outcome"]["value"] == OUTCOME_BEFORE


# The base lookup


LOOKUP_RUNNER = r"""
const fs = require('fs');
const script = fs.readFileSync(process.argv[2], 'utf8');
const payload = JSON.parse(process.argv[3]);
const fail = process.argv[4] === 'fail';
const warnings = [];
const core = { warning: (text) => warnings.push(text) };
const context = { repo: { owner: 'octo', repo: 'demo' }, payload };
const github = { rest: { pulls: { get: async ({ pull_number }) => {
  if (fail) throw new Error('boom');
  return { data: { base: { sha: `base-of-${pull_number}` } } };
} } } };
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
new AsyncFunction('context', 'core', 'github', script)(context, core, github).then((result) => console.log(JSON.stringify({ result, warnings })));
"""


@pytest.mark.parametrize(
    "payload, fail, expected",
    [
        ({"pull_request": {"base": {"sha": "payload-base"}}}, False, "payload-base"),
        ({"issue": {"number": 7, "pull_request": {}}}, False, "base-of-7"),
        ({"issue": {"number": 7}}, False, ""),
        ({}, False, ""),
        ({"issue": {"number": 7, "pull_request": {}}}, True, ""),
    ],
)
def test_the_base_lookup(tmp_path, payload, fail, expected):
    action = yaml.safe_load((ROOT / "actions" / "scan-base" / "action.yml").read_text(encoding="utf-8"))
    script = [s for s in action["runs"]["steps"] if s.get("id") == "find"][0]["with"]["script"]
    (tmp_path / "lookup.js").write_text(LOOKUP_RUNNER, encoding="utf-8")
    (tmp_path / "script.js").write_text(script, encoding="utf-8")
    result = subprocess.run(["node", str(tmp_path / "lookup.js"), str(tmp_path / "script.js"), json.dumps(payload), "fail" if fail else ""], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    outcome = json.loads(result.stdout)
    assert outcome["result"] == expected
    assert bool(outcome["warnings"]) == fail


# The comparison's settings check, with head and base trees


def tree(tmp_path, name, files):
    root = tmp_path / name
    (root / "app").mkdir(parents=True)
    for rel, content in files.items():
        (root / rel).write_text(content, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    "tool, head_files, base_files, same",
    [
        # Each tree is audited under its own settings, so only what a report does not reflect
        # is compared: Composer lists abandoned packages whatever its config.audit says.
        ("npm", {"app/.npmrc": "omit=dev\n"}, {}, True),
        ("trivy", {"trivy.yaml": "severity: HIGH\n"}, {}, True),
        ("pip-audit", {"app/requirements.txt": "a==1\n"}, {"app/requirements.txt": "a==2\n"}, True),
        ("composer", {"app/composer.json": '{"require": {"a/b": "1"}}'}, {"app/composer.json": '{"require": {"a/b": "2"}}'}, True),
        ("composer", {}, {}, True),
        ("composer", {"app/composer.json": '{"config": {"audit": {"abandoned": "fail"}}}'}, {"app/composer.json": '{"config": {"audit": {"abandoned": "report"}}}'}, False),
        ("composer", {"app/composer.json": '{"config": {"audit": {"ignore": ["PKSA-1"]}}}'}, {"app/composer.json": '{"config": {}}'}, False),
        ("composer", {"app/composer.json": '{"config": {"sort-packages": true}}'}, {"app/composer.json": '{"config": {"sort-packages": false}}'}, True),
        ("composer", {"app/composer.json": '{"config": {"policy": {"abandoned": {"audit": "fail"}}}}'}, {"app/composer.json": '{"config": {}}'}, False),
        ("composer", {"app/composer.json": "not json"}, {"app/composer.json": "not json"}, False),
        ("composer", {"app/composer.json": '{"config": {}, "config": {}}'}, {"app/composer.json": '{"config": {}, "config": {}}'}, False),
        ("composer", {"app/composer.json": '{"config": NaN}'}, {"app/composer.json": '{"config": NaN}'}, False),
    ],
)
def test_the_base_is_used_unless_composer_audit_settings_differ(tmp_path, tool, head_files, base_files, same):
    reports = {
        "npm": (npm_report(WS), npm_report(WS)),
        "composer": (composer_report({"a/b": [{"advisoryId": "PKSA-1"}]}),) * 2,
        "trivy": (trivy_report(("a", "CVE-1")),) * 2,
        "pip-audit": (pip_report(("a", "PYSEC-1")),) * 2,
    }[tool]
    head_root, base_root = tree(tmp_path, "h", head_files), tree(tmp_path, "b", base_files)
    trees = {"head-dir": str(head_root / "app"), "base-dir": str(base_root / "app")}
    status, out, _ = compare(tmp_path, tool, reports[0], reports[1], trees=trees)

    assert status == (0 if same else 1)
    assert ("changes the audit's own settings" in out) == (not same)


def test_without_the_base_directory_the_base_is_not_used(tmp_path):
    status, out, _ = compare(tmp_path, "npm", npm_report(WS), npm_report(WS), trees={"head-dir": str(tmp_path)})

    assert status == 1
    assert "changes the audit's own settings" in out


def test_the_compare_action_passes_the_trees_to_the_script():
    action = yaml.safe_load((ROOT / "actions" / "compare-advisories" / "action.yml").read_text(encoding="utf-8"))
    step = action["runs"]["steps"][0]
    assert step["env"]["HEAD_DIR"] == "${{ inputs.head-dir }}"
    assert step["env"]["BASE_DIR"] == "${{ inputs.base-dir }}"
    assert step["env"]["BASE_STATUS"] == "${{ inputs.base-status }}"
    assert '--base="${BASE_REPORT}" --base-status="${BASE_STATUS}"' in step["run"]
    assert '--head-dir="${HEAD_DIR}" --base-dir="${BASE_DIR}"' in step["run"]


def test_a_base_whose_audit_passed_has_nothing_already_there(tmp_path):
    # Composer's report lists an abandoned package that did not fail the base's audit.
    report = composer_report([], {"old/package": None})
    status, out, _ = compare(tmp_path, "composer", report, report, base_status=0)

    assert status == 1
    assert "The audit of the base passed" in out
    assert "::error title=New finding::old/package: abandoned" in out


@pytest.mark.parametrize("base_status", [None, "", "x", "256", "999"])
def test_an_unknown_base_status_means_every_finding_is_new(tmp_path, base_status):
    if base_status is None:
        status, out, _ = compare(tmp_path, "npm", npm_report(WS), npm_report(WS), base_status=None)
    else:
        (tmp_path / "base.status").write_text(base_status, encoding="utf-8")
        trees = {"head-dir": str(tmp_path), "base-dir": str(tmp_path), "base-status": str(tmp_path / "base.status")}
        status, out, _ = compare(tmp_path, "npm", npm_report(WS), npm_report(WS), trees=trees, base_status=None)
    assert status == 1
    assert "base audit's exit status is missing or unreadable" in out


@pytest.mark.parametrize(
    "report",
    [
        {"advisories": [], "abandoned": {"": None}},
        {"advisories": {"a/b": [{"advisoryId": ""}]}},
        {"advisories": {"a/b": [{"advisoryId": False}]}},
    ],
)
def test_more_malformed_composer_reports_are_unreadable(tmp_path, report):
    status, out, _ = compare(tmp_path, "composer", report, composer_report([]))
    assert status == 1 and "report is unreadable" in out


def test_an_npm_advisory_with_an_empty_id_is_unreadable(tmp_path):
    head = npm_report(WS)
    head["vulnerabilities"]["ws"]["via"][0]["source"] = ""
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))
    assert status == 1 and "report is unreadable" in out


def test_composer_2_11_reports_with_empty_filter_and_cooldown_compare(tmp_path):
    report = composer_report({"guzzlehttp/guzzle": [{"advisoryId": "PKSA-1"}]}, [])
    report["filter"] = []
    report["cooldown"] = {}
    status, out, _ = compare(tmp_path, "composer", report, report)

    assert status == 0
    assert "Findings: 0 new, 1 already on the base" in out


def test_composer_reports_with_an_empty_abandoned_list_compare(tmp_path):
    # Composer writes an empty map as `[]`.
    report = composer_report({"guzzlehttp/guzzle": [{"advisoryId": "PKSA-1"}]}, [])
    status, out, _ = compare(tmp_path, "composer", report, report)

    assert status == 0
    assert "Findings: 0 new, 1 already on the base" in out


def test_a_report_with_a_lone_surrogate_is_unreadable(tmp_path):
    head = json.dumps(npm_report(WS)).replace('"ws"', '"ws\\ud800"', 1)
    assert "\\ud800" in head
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))

    assert status == 1
    assert "report is unreadable" in out


def test_the_summary_stays_within_githubs_limit(tmp_path):
    findings = [(f"pkg-{n}", "PYSEC-" + "9" * 5000) for n in range(1000)]
    status, out, summary = compare(tmp_path, "pip-audit", pip_report(*findings), None)

    assert status == 1
    assert len(summary.encode("utf-8")) < 1024 * 1024
    # Each bound holds on its own: 200 rows, and no cell longer than 300 characters.
    rows = [line for line in summary.splitlines() if line.startswith("| new | `pkg-")]
    assert len(rows) == 200
    assert "| new | 800 more | |" in summary
    assert all(len(row) < 400 for row in rows)


def test_multi_byte_text_cannot_push_the_summary_past_githubs_limit(tmp_path):
    # Within the row and cell caps, but four bytes a character.
    # All three lists full: new, already on the base, fixed.
    def group(name):
        return [(f"{name}-{n}-" + "\U0001F600" * 300, "PYSEC-" + "\U0001F600" * 300) for n in range(250)]
    new, known, fixed = group("new"), group("known"), group("fixed")
    status, _, summary = compare(tmp_path, "pip-audit", pip_report(*new, *known), pip_report(*known, *fixed))

    assert status == 1
    assert len(summary.encode("utf-8")) < 1024 * 1024
    assert " more | |" in summary


def test_a_deeply_nested_report_is_unreadable(tmp_path):
    status, out, _ = compare(tmp_path, "npm", "[" * 100_000 + "]" * 100_000, npm_report(WS))

    assert status == 1
    # Python versions differ on whether this nesting overflows; either way it is no report.
    assert "report is unreadable (RecursionError)" in out or "report is unreadable (not a npm audit report)" in out


def test_the_compare_action_runs_the_script_isolated():
    action = yaml.safe_load((ROOT / "actions" / "compare-advisories" / "action.yml").read_text(encoding="utf-8"))
    assert 'python3 -I "${ACTION_PATH}/compare_advisories.py"' in action["runs"]["steps"][0]["run"]


@pytest.mark.parametrize(
    "tool, report, message",
    [
        ("pip-audit", {"fixes": [], "dependencies": {"a": []}}, "not a pip-audit report"),
        ("pip-audit", {"fixes": [], "dependencies": [{"name": "a", "vulns": ["X"]}]}, "an unreadable pip-audit vulnerability"),
        ("composer", {"abandoned": {}, "advisories": {"a/b": ["PKSA-1"]}}, "an unreadable composer advisory for a/b"),
        ("trivy", {"SchemaVersion": 2, "Results": [{"Target": "a", "Vulnerabilities": ["CVE-1"]}]}, "an unreadable Trivy vulnerability"),
        ("trivy", {"SchemaVersion": 2, "Results": ["x"]}, "an unreadable Trivy result"),
        ("npm", [], "not a npm audit report"),
        ("npm", {"vulnerabilities": {}, "extra": 1}, "unexpected npm audit report fields: extra"),
        ("composer", {"abandoned": {}, "advisories": [], "filter": {"a/b": ["x"]}}, "a composer audit filter finding, which this comparison does not read"),
        ("composer", {"abandoned": {}, "advisories": [], "cooldown": {"a/b": {}}}, "a composer audit cooldown finding, which this comparison does not read"),
        ("composer", {"advisories": [], "abandoned": ["a/b"]}, "an unreadable composer abandoned list"),
        ("npm", {"metadata": {}, "auditReportVersion": 2, "vulnerabilities": []}, "not an npm audit report"),
        ("npm", {"metadata": {}, "vulnerabilities": {}}, "an npm audit report of an unknown version"),
        ("npm", {"metadata": {}, "auditReportVersion": None, "vulnerabilities": {}}, "an npm audit report of an unknown version"),
        ("npm", {"metadata": {}, "auditReportVersion": True, "vulnerabilities": {}}, "an npm audit report of an unknown version"),
        ("npm", {"metadata": {}, "auditReportVersion": 2.0, "vulnerabilities": {}}, "an npm audit report of an unknown version"),
        ("npm", {"metadata": {}, "auditReportVersion": 1, "vulnerabilities": {}}, "an npm audit report of an unknown version"),
        ("npm", {"auditReportVersion": 2, "vulnerabilities": {}, "metadata": False}, "an npm audit report without its metadata"),
        ("pip-audit", {"dependencies": [], "fixes": 42}, "an unreadable pip-audit fixes list"),
        ("pip-audit", {"dependencies": []}, "an unreadable pip-audit fixes list"),
        ("npm", {"auditReportVersion": 2, "vulnerabilities": {}}, "an npm audit report without its metadata"),
        ("composer", {"abandoned": {}, "advisories": {}, "ignored-advisories": 0}, "an unreadable composer ignored-advisories list"),
        ("trivy", {"SchemaVersion": -1, "Results": []}, "a Trivy report of an unknown schema version"),
        ("trivy", {"SchemaVersion": 3, "Results": []}, "a Trivy report of an unknown schema version"),
        ("npm", {"metadata": {}, "auditReportVersion": 2, "vulnerabilities": {"x": {"via": {}}}}, "an unreadable npm audit entry for x"),
        ("npm", {"metadata": {}, "auditReportVersion": 2, "vulnerabilities": {"x": "bad"}}, "an unreadable npm audit entry for x"),
        ("pip-audit", {"fixes": [], "dependencies": [{"name": "a", "version": "1.0"}]}, "a pip-audit dependency neither audited nor skipped, or both"),
        ("pip-audit", {"fixes": [], "dependencies": [{"name": "a", "vulns": [], "skip_reason": "x"}]}, "a pip-audit dependency neither audited nor skipped, or both"),
        ("npm", {"metadata": {}, "auditReportVersion": 2, "vulnerabilities": {"x": {"severity": "high", "nodes": ["node_modules/x"], "via": ["y"]}}}, "an npm audit entry for x points at a package the report does not have"),
        ("pip-audit", {"fixes": [], "dependencies": [{"name": "a", "vulns": ""}]}, "an unreadable pip-audit dependency"),
        ("pip-audit", {"fixes": [], "dependencies": [{"name": "a", "vulns": {}}]}, "an unreadable pip-audit dependency"),
        ("pip-audit", {"fixes": [], "dependencies": ["a"]}, "an unreadable pip-audit dependency"),
        ("composer", {"abandoned": {}, "advisories": "none"}, "not a composer audit report"),
        ("composer", {"abandoned": {}, "advisories": {"a/b": "PKSA-1"}}, "unreadable composer advisories for a/b"),
        ("composer", {"abandoned": {}, "advisories": {"a/b": [{"advisoryId": "abandoned"}]}}, "a composer advisory for a/b whose ID reads as an abandoned package"),
        ("trivy", {"SchemaVersion": 2, "Results": {}}, "not a Trivy report"),
        ("trivy", {"SchemaVersion": 2, "Results": [{"Vulnerabilities": []}]}, "a Trivy result without a target"),
        ("trivy", {"SchemaVersion": 2, "Results": [{"Target": "", "Vulnerabilities": []}]}, "a Trivy result without a target"),
        ("trivy", {"SchemaVersion": 2, "Results": [{"Target": "a", "Vulnerabilities": [{"VulnerabilityID": "CVE-1"}]}]}, "a Trivy vulnerability without a package"),
        ("trivy", {"SchemaVersion": 2, "Results": [{"Target": "a", "Vulnerabilities": [{"PkgName": "p", "InstalledVersion": 1, "VulnerabilityID": "CVE-1"}]}]}, "a Trivy vulnerability without a package"),
        ("pip-audit", {"fixes": [], "dependencies": [{"name": "a", "skip_reason": None}]}, "an unreadable pip-audit skip reason"),
        ("pip-audit", {"fixes": [], "dependencies": [{"name": 1, "vulns": []}]}, "an unreadable pip-audit dependency"),
        ("pip-audit", {"fixes": [], "dependencies": [{"name": 1, "skip_reason": "not on PyPI"}]}, "an unreadable pip-audit dependency"),
    ],
)
def test_malformed_shapes_name_what_is_wrong(tmp_path, tool, report, message):
    status, out, _ = compare(tmp_path, tool, report, None)

    assert status == 1
    assert f"report is unreadable ({message})" in out


def npm_entry(severity, affected, via):
    return {"name": "parent", "severity": severity, "range": affected, "via": via, "nodes": ["node_modules/parent"]}


@pytest.mark.parametrize(
    "base_entry, head_entry",
    [
        # The parent was low on the base (not counted), high on the head.
        (npm_entry("low", "<2.0.0", ["ws"]), npm_entry("high", "<2.0.0", ["ws"])),
        # The parent now also points at another vulnerable package.
        (npm_entry("high", "<2.0.0", ["ws"]), npm_entry("high", "<2.0.0", ["ws", "glob"])),
    ],
)
def test_a_new_advisory_or_dependency_of_an_npm_entry_is_new(tmp_path, base_entry, head_entry):
    base, head = npm_report(WS, GLOB), npm_report(WS, GLOB)
    base["vulnerabilities"]["parent"] = base_entry
    head["vulnerabilities"]["parent"] = head_entry
    status, out, _ = compare(tmp_path, "npm", head, base)

    assert status == 1
    assert "::error title=New finding::parent: " in out


@pytest.mark.parametrize("field, base_value, head_value", [
    ("fixAvailable", {"name": "ws", "version": "8.17.1", "isSemVerMajor": False}, True),
    ("fixBlockedByReleaseAge", {"version": "8.17.1", "before": "2016-12-05T08:22:41.080Z"}, {"version": "8.17.1", "before": "2016-12-05T08:22:42.767Z"}),
])
def test_an_npm_entry_whose_fix_alone_changed_is_already_there(tmp_path, field, base_value, head_value):
    base, head = npm_report(WS), npm_report(WS)
    base["vulnerabilities"]["ws"][field] = base_value
    head["vulnerabilities"]["ws"][field] = head_value
    status, out, _ = compare(tmp_path, "npm", head, base)

    assert status == 0, out
    assert "Findings: 0 new, 1 already on the base" in out


def test_an_identical_npm_entry_is_already_there(tmp_path):
    report = npm_report(WS)
    report["vulnerabilities"]["parent"] = npm_entry("high", "<2.0.0", ["ws"])
    status, out, _ = compare(tmp_path, "npm", report, report)

    assert status == 0
    assert "Findings: 0 new, 2 already on the base" in out


def test_an_advisory_range_change_keeps_the_advisory_already_there(tmp_path):
    base, head = npm_report(WS), npm_report(WS)
    base["vulnerabilities"]["ws"]["via"][0]["range"] = "<8.0.0"
    head["vulnerabilities"]["ws"]["via"][0]["range"] = "<9.0.0"
    status, _, _ = compare(tmp_path, "npm", head, base)

    assert status == 0


def test_a_composer_advisory_named_like_the_abandoned_marker_cannot_match_one(tmp_path):
    base = composer_report({"demo/other": [{"advisoryId": "PKSA-1"}]}, {"demo/package": None})
    head = composer_report({"demo/package": [{"advisoryId": "abandoned"}]})
    status, out, _ = compare(tmp_path, "composer", head, base)

    assert status == 1
    assert "report is unreadable" in out


def test_option_values_starting_with_a_dash_stay_values():
    action = yaml.safe_load((ROOT / "actions" / "compare-advisories" / "action.yml").read_text(encoding="utf-8"))
    run = action["runs"]["steps"][0]["run"]
    for option in ("--tool", "--head", "--head-status", "--base", "--base-status", "--head-dir", "--base-dir"):
        assert f'{option}="$' in run, option
        assert f'{option} "$' not in run, option


def test_a_dependency_that_becomes_direct_keeps_its_advisory_already_there(tmp_path):
    base, head = npm_report(WS), npm_report(WS)
    base["vulnerabilities"]["ws"]["isDirect"] = False
    head["vulnerabilities"]["ws"]["isDirect"] = True
    status, out, _ = compare(tmp_path, "npm", head, base)

    assert status == 0
    assert "Findings: 0 new, 1 already on the base" in out


@pytest.mark.parametrize("manifest", ["[" * 100_000 + "]" * 100_000, "[]", '"composer"', None])
def test_composer_settings_nobody_can_read_are_unreadable(tmp_path, manifest):
    head_root, base_root = tree(tmp_path, "h", {}), tree(tmp_path, "b", {})
    if manifest is None:
        (head_root / "app" / "composer.json").mkdir()
        (base_root / "app" / "composer.json").mkdir()
    else:
        (head_root / "app" / "composer.json").write_text(manifest, encoding="utf-8")
        (base_root / "app" / "composer.json").write_text(manifest, encoding="utf-8")
    report = composer_report({"a/b": [{"advisoryId": "PKSA-1"}]})
    trees = {"head-dir": str(head_root / "app"), "base-dir": str(base_root / "app")}
    status, out, _ = compare(tmp_path, "composer", report, report, trees=trees)

    assert status == 1
    assert "changes the audit's own settings" in out
    assert "Traceback" not in out


def test_the_same_trivy_advisory_in_another_file_is_new(tmp_path):
    def report(*targets):
        return {"SchemaVersion": 2, "Results": [
            {"Target": target, "Vulnerabilities": [{"PkgName": "log4j-core", "InstalledVersion": "2.14.1", "VulnerabilityID": "CVE-2021-44228"}]}
            for target in targets
        ]}

    status, out, _ = compare(tmp_path, "trivy", report("gradle.lockfile", "module/gradle.lockfile"), report("gradle.lockfile"))

    assert status == 1
    assert '::error title=New finding::"log4j-core" in "module/gradle.lockfile": CVE-2021-44228' in out
    assert "Findings: 1 new, 1 already on the base" in out


def test_a_finding_the_head_no_longer_reports_is_not_called_fixed(tmp_path):
    status, out, summary = compare(tmp_path, "npm", npm_report(WS), npm_report(WS, GLOB))

    assert status == 0
    assert "1 no longer reported" in out
    assert "fixed" not in out + summary


def steps_of(job):
    return {s.get("name"): s for s in workflow()["jobs"][job]["steps"]}


@pytest.mark.parametrize("job", JOBS)
def test_the_new_mode_steps_run_only_in_that_mode_in_order(job):
    steps = workflow()["jobs"][job]["steps"]
    names = [s.get("name") for s in steps]
    added = steps[names.index(STRICT[job]) + 1 :]
    assert [(step["name"], step["if"]) for step in added] == EXPECTED_STEPS[job]
    by_name = {step["name"]: step for step in added}
    find = by_name["Find the pull request base"]
    assert find["id"] == "base" and find["uses"] == "$/actions/scan-base"
    assert find["with"] == {"working-directory": "${{ inputs.working-directory }}"}
    # The base goes where the head was, with the strict scan's own checkout action.
    checkout = by_name["Check out the base"]
    assert checkout["id"] == "base-checkout" and checkout["uses"] == "actions/checkout@v6.0.2"
    assert checkout["with"] == {"ref": "${{ steps.base.outputs.sha }}"}
    assert checkout["continue-on-error"] is True
    names = [step["name"] for step in added]
    base_audit = added[names.index("Compare with the base") - 1]
    assert base_audit["working-directory"] == "${{ github.workspace }}"
    # An empty working directory is the workspace root, as the runner takes it.
    assert base_audit["env"] == {"SCAN_DIRECTORY": "${{ inputs.working-directory || '.' }}"}
    comparison = by_name["Compare with the base"]
    assert comparison["uses"] == "$/actions/compare-advisories"
    assert comparison["with"] == EXPECTED_COMPARE[job]
    # Only the comparison decides: nothing before it fails the job by itself.
    for step in added[: names.index("Compare with the base")]:
        assert "|| true }}" not in step["if"]
    # The checkout is the only step allowed to fail; the head's Trivy scan reports through
    # its outcome.
    allowed = {"Check out the base", "Run Trivy on the head"}
    assert {step["name"] for step in added if step.get("continue-on-error")} <= allowed


def test_the_java_head_scan_is_the_strict_scan_and_its_outcome_is_the_status():
    steps = steps_of("dependency-scan-java")
    head = steps["Run Trivy on the head"]
    assert head["continue-on-error"] is True and head["id"] == "trivy-head"
    strict = dict(STRICT_BEFORE["dependency-scan-java"]["with"])
    assert {k: v for k, v in head["with"].items() if k not in ("format", "output")} == strict
    assert head["with"]["format"] == "json"
    assert head["with"]["output"] == "${{ runner.temp }}/audit-head.json"
    assert "cache-dir" not in head["with"]
    assert steps["Record the head scan's status"]["env"] == {"HEAD_OUTCOME": "${{ steps.trivy-head.outcome }}"}
    base = steps["Run Trivy on the base"]["run"]
    for flag in ("--scanners vuln", "--severity MEDIUM,HIGH,CRITICAL", "--format json", "--exit-code 1",
                 '--cache-dir "${RUNNER_TEMP}/trivy-cache"', "--skip-db-update", "--skip-java-db-update"):
        assert flag in base, flag
    assert '"${SCAN_DIRECTORY}" || status=$?' in base


@pytest.mark.parametrize("outcome, status", [("success", "0"), ("failure", "1"), ("", "1"), ("cancelled", "1")])
def test_the_java_head_status_is_the_head_scans_outcome(tmp_path, outcome, status):
    step = steps_of("dependency-scan-java")["Record the head scan's status"]
    (tmp_path / "workspace" / ".cache" / "other").mkdir(parents=True)
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path), "HEAD_OUTCOME": outcome, "GITHUB_WORKSPACE": str(tmp_path / "workspace")}
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "audit-head.status").read_text(encoding="utf-8") == f"{status}\n"


@pytest.mark.parametrize("job, step_name, base_cmd", [
    ("dependency-scan-javascript", "Run npm audit on the base", 'npm audit --json --audit-level=moderate --cache="${RUNNER_TEMP}/npm-cache-base" > "${RUNNER_TEMP}/audit-base.json" || status=$?'),
    ("dependency-scan-python", "Run pip audit on the base", 'audit_tree "${RUNNER_TEMP}/audit-base.json" "${RUNNER_TEMP}/pip-audit-cache-base" || status=$?'),
    ("dependency-scan-php", "Run composer audit on the base", 'composer audit --locked --format=json --no-cache --no-plugins > "${RUNNER_TEMP}/audit-base.json" || status=$?'),
    ("dependency-scan-java", "Run Trivy on the base", '-- "${SCAN_DIRECTORY}" || status=$?'),
])
def test_a_failing_base_audit_never_fails_the_step_and_its_status_is_kept(job, step_name, base_cmd):
    run = steps_of(job)[step_name]["run"]
    assert base_cmd in run
    assert 'echo "${status}" > "${RUNNER_TEMP}/audit-base.status"' in run
    # A base without the working directory has nothing to compare with.
    assert 'if [ ! -d "./${SCAN_DIRECTORY}" ]; then\n  echo \'The base has no such working directory; every finding counts as new.\'\n  exit 0\nfi' in run


def test_the_composer_base_audit_runs_no_plugins_and_no_cache():
    run = steps_of("dependency-scan-php")["Run composer audit on the base"]["run"]
    for variable in ("COMPOSER_CACHE_REPO_DIR", "COMPOSER_CACHE_FILES_DIR", "COMPOSER_CACHE_VCS_DIR"):
        assert f"{variable}=/dev/null" in run, variable
    # The head's audit is the strict command, and its settings are kept for the comparison.
    head = steps_of("dependency-scan-php")["Run composer audit on the head"]["run"]
    assert 'composer audit --locked --format=json > "${RUNNER_TEMP}/audit-head.json"' in head
    assert 'cp composer.json "${RUNNER_TEMP}/head-settings/composer.json"' in head


def test_the_base_pip_audit_resolves_with_its_own_caches():
    run = steps_of("dependency-scan-python")["Run pip audit on the base"]["run"]
    assert 'cache_args=(--cache-dir "$2/pip-audit")' in run
    assert 'export PIP_CACHE_DIR="$2/pip"' in run


def test_uv_is_installed_only_when_the_head_has_a_lock():
    run = steps_of("dependency-scan-python")["Run pip audit on the head"]["run"]
    assert "if [ -f uv.lock ]; then\n  pip install uv\nfi" in run


def test_the_missing_requirements_message_names_no_path():
    for name in ("Run pip audit on the head", "Run pip audit on the base"):
        run = steps_of("dependency-scan-python")[name]["run"]
        assert 'echo "No requirements file found (looked for' in run
        assert "found in $" not in run


# The scan-base action's checks.

def check_step():
    action = yaml.safe_load((ROOT / "actions" / "scan-base" / "action.yml").read_text(encoding="utf-8"))
    return [s for s in action["runs"]["steps"] if s.get("id") == "check"][0]["run"]


def run_check(tmp_path, base_sha, working_directory="app"):
    output = tmp_path / "output.txt"
    output.write_text("", encoding="utf-8")
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output), "BASE_SHA": base_sha, "WORKING_DIRECTORY": working_directory}
    result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", check_step()], cwd=tmp_path, env=env, capture_output=True, text=True)
    return result, dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())


def test_a_usable_base_is_passed_on(tmp_path):
    result, outputs = run_check(tmp_path, "a" * 40)
    assert result.returncode == 0, result.stderr
    assert outputs == {"sha": "a" * 40}


@pytest.mark.parametrize("base_sha", ["", "main", "0123", "A" * 40, "$(touch pwned)" + "0" * 30, "0" * 40 + "\n::error::forged"])
def test_no_usable_base_sha_leaves_it_empty(tmp_path, base_sha):
    result, outputs = run_check(tmp_path, base_sha)

    assert result.returncode == 0, result.stderr
    assert outputs == {"sha": ""}
    assert not (tmp_path / "pwned").exists()
    # The value itself is never echoed into the log.
    assert "forged" not in result.stdout


@pytest.mark.parametrize("working_directory", ["app\nextra=1", "app\r", "/app", "/"])
def test_a_working_directory_that_is_absolute_or_holds_a_line_break_leaves_it_empty(tmp_path, working_directory):
    result, outputs = run_check(tmp_path, "a" * 40, working_directory)
    assert result.returncode == 0, result.stderr
    assert outputs == {"sha": ""}


def test_scan_base_says_only_the_base_sha():
    action = yaml.safe_load((ROOT / "actions" / "scan-base" / "action.yml").read_text(encoding="utf-8"))
    assert action["outputs"] == {"sha": {"description": action["outputs"]["sha"]["description"], "value": "${{ steps.check.outputs.sha }}"}}
    assert not (ROOT / "actions" / "scan-base" / "at-workspace.sh").exists()


# The steps themselves, with stand-in tools: the workspace holds the head for the head step and
# the base for the base step, as after the checkout.

def stub(bin_dir, name, body):
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / name).write_text("#!/bin/bash\n" + body, encoding="utf-8")
    (bin_dir / name).chmod(0o755)


def commit_all(workspace):
    """The workspace as a checkout leaves it: everything in it tracked and committed."""
    git_env = {"PATH": os.environ["PATH"], "HOME": str(workspace.parent), "GIT_CONFIG_NOSYSTEM": "1"}
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "base"]):
        subprocess.run(["git", *args], cwd=workspace, env=git_env, check=True, capture_output=True)


def run_step(job, name, workspace, temp, bin_dir, cwd, extra_env=None, checkout=True):
    step = steps_of(job)[name]
    # A base step runs after the checkout, in a workspace the base fully tracks.
    if checkout and name.endswith("on the base") and not (workspace / ".git").exists():
        commit_all(workspace)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "RUNNER_TEMP": str(temp), "GITHUB_WORKSPACE": str(workspace), "SCAN_DIRECTORY": "app"}
    env.update(extra_env or {})
    return subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=cwd, env=env, capture_output=True, text=True)


def tree_with(root, files):
    for rel in files:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("{}" if rel.endswith(".json") else "", encoding="utf-8")


def npm_round(tmp_path, head_files, base_files, prefix=lambda tree: tree / "app", base_dir=True, lockfile=True):
    """The npm head step on a head tree, then the npm base step on a base tree, each at
    the same workspace path (as after the checkout)."""
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    temp.mkdir()
    stub(bin_dir, "npm",
         'if [ "$1" = prefix ]; then p="$(cat "$GITHUB_WORKSPACE/.prefix" 2> /dev/null)"; [ -n "$p" ] || exit 1; echo "$p"; exit 0; fi\n'
         'echo "{\\"from\\": \\"$(cat "$GITHUB_WORKSPACE/.which")\\", \\"args\\": \\"$*\\"}"\nexit 1\n')
    results = []
    for which, files, step, has_dir in (("head", head_files, "Run npm audit on the head", True), ("base", base_files, "Run npm audit on the base", base_dir)):
        if workspace.exists():
            subprocess.run(["rm", "-rf", str(workspace)], check=True)
        workspace.mkdir()
        if has_dir:
            (workspace / "app").mkdir()
        (workspace / ".which").write_text(which, encoding="utf-8")
        target = prefix(workspace) if callable(prefix) else prefix[which](workspace)
        (workspace / ".prefix").write_text(str(target) if target else "", encoding="utf-8")
        tree_with(workspace, files + (["app/package-lock.json"] if which == "head" and lockfile else []))
        cwd = workspace / "app" if which == "head" else workspace
        results.append(run_step("dependency-scan-javascript", step, workspace, temp, bin_dir, cwd))
    return results, temp


def test_the_npm_steps_write_both_reports_and_their_status(tmp_path):
    (head, base), temp = npm_round(tmp_path, ["app/package.json"], ["app/package.json"])

    assert head.returncode == 0 and base.returncode == 0, head.stderr + base.stderr
    assert json.loads((temp / "audit-head.json").read_text(encoding="utf-8")) == {"from": "head", "args": "audit --json --audit-level=moderate"}
    assert (temp / "audit-head.status").read_text(encoding="utf-8") == "1\n"
    assert json.loads((temp / "audit-base.json").read_text(encoding="utf-8")) == {"from": "base", "args": f"audit --json --audit-level=moderate --cache={temp}/npm-cache-base"}
    assert (temp / "audit-base.status").read_text(encoding="utf-8") == "1\n"


def test_a_base_without_the_working_directory_is_not_audited(tmp_path):
    (head, base), temp = npm_round(tmp_path, ["app/package.json"], [], base_dir=False)
    assert base.returncode == 0, base.stderr
    assert not (temp / "audit-base.status").exists()
    assert "The base has no such working directory" in base.stdout


@pytest.mark.parametrize("head_files, base_files, prefix", [
    # npm finds the project at the root on the base, in app on the head.
    (["app/package.json"], ["package.json"], {"head": lambda w: w / "app", "base": lambda w: w}),
    # One workspace on both sides, but the head adds the member's package.json: npm audits
    # the member there and the whole workspace on the base.
    (["package.json", "app/package.json"], ["package.json"], {"head": lambda w: w, "base": lambda w: w}),
    # npm cannot say where the head's project is.
    (["app/package.json"], ["app/package.json"], {"head": lambda w: None, "base": lambda w: w / "app"}),
    # Nor the base's.
    (["app/package.json"], ["app/package.json"], {"head": lambda w: w / "app", "base": lambda w: None}),
])
def test_an_npm_base_with_its_project_elsewhere_is_not_audited(tmp_path, head_files, base_files, prefix):
    (head, base), temp = npm_round(tmp_path, head_files, base_files, prefix=prefix)

    assert head.returncode == 0 and base.returncode == 0, head.stderr + base.stderr
    assert (temp / "audit-head.status").read_text(encoding="utf-8") == "1\n"
    assert not (temp / "audit-base.status").exists()
    assert "::warning::npm finds the project at another place in the base" in base.stdout


def test_one_workspace_with_the_member_on_both_sides_is_compared(tmp_path):
    files = ["package.json", "app/package.json"]
    (head, base), temp = npm_round(tmp_path, files, files, prefix={"head": lambda w: w, "base": lambda w: w})
    assert (temp / "audit-base.status").read_text(encoding="utf-8") == "1\n"


def python_round(tmp_path, head_files, base_files, uv_exit=0):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    temp.mkdir()
    stub(bin_dir, "pip", "exit 0\n")
    stub(bin_dir, "uv", f'while [ "$1" != -o ]; do shift; done\n: > "$2"\nexit {uv_exit}\n')
    stub(bin_dir, "pip-audit", 'while [ "$1" != -o ]; do shift; done\necho "{\\"dependencies\\": []}" > "$2"\nexit 1\n')
    results = []
    for files, step in ((head_files, "Run pip audit on the head"), (base_files, "Run pip audit on the base")):
        if workspace.exists():
            subprocess.run(["rm", "-rf", str(workspace)], check=True)
        (workspace / "app").mkdir(parents=True)
        tree_with(workspace, ["app/requirements.txt"] + files)
        cwd = workspace / "app" if step.endswith("head") else workspace
        results.append(run_step("dependency-scan-python", step, workspace, temp, bin_dir, cwd))
    return results, temp


@pytest.mark.parametrize("head_files, base_files", [
    # The head is a standalone project; on the base, a parent workspace's lock would be read.
    (["app/uv.lock", "app/pyproject.toml"], ["app/uv.lock", "app/pyproject.toml", "uv.lock", "pyproject.toml"]),
    (["app/uv.lock", "app/pyproject.toml", "pyproject.toml"], ["app/uv.lock", "app/pyproject.toml", "pyproject.toml", "uv.lock"]),
    (["app/uv.lock", "app/pyproject.toml"], ["app/uv.lock", "app/pyproject.toml", "pyproject.toml"]),
    ([], ["app/uv.lock"]),
])
def test_a_python_base_with_other_uv_files_is_not_audited(tmp_path, head_files, base_files):
    (head, base), temp = python_round(tmp_path, head_files, base_files)

    assert head.returncode == 0 and base.returncode == 0, head.stderr + base.stderr
    assert not (temp / "audit-base.status").exists()
    assert "::warning::The base has other uv project files above the working directory" in base.stdout


@pytest.mark.parametrize("head_files, base_files", [
    # No uv.lock in the working directory: uv does not run, tool settings change nothing.
    ([], ["pyproject.toml"]),
    (["app/pyproject.toml"], []),
    (["uv.lock", "pyproject.toml"], ["uv.lock", "pyproject.toml", "app/pyproject.toml"]),
])
def test_a_python_project_without_uv_is_audited_whatever_its_pyproject_files(tmp_path, head_files, base_files):
    (head, base), temp = python_round(tmp_path, head_files, base_files)

    assert head.returncode == 0 and base.returncode == 0, head.stderr + base.stderr
    assert (temp / "audit-base.status").read_text(encoding="utf-8") == "1\n"


@pytest.mark.parametrize("files", [[], ["app/uv.lock", "app/pyproject.toml"], ["uv.lock", "pyproject.toml", "app/uv.lock"]])
def test_a_python_base_with_the_same_uv_files_is_audited(tmp_path, files):
    (head, base), temp = python_round(tmp_path, files, files)
    assert (temp / "audit-base.status").read_text(encoding="utf-8") == "1\n"


def test_a_failed_head_export_gives_no_report_and_a_failed_status(tmp_path):
    (head, _), temp = python_round(tmp_path, ["app/uv.lock"], ["app/uv.lock"], uv_exit=5)

    assert head.returncode == 0, head.stderr
    assert (temp / "audit-head.status").read_text(encoding="utf-8") == "2\n"
    assert not (temp / "audit-head.json").exists()


def test_the_composer_head_step_keeps_its_settings_for_the_comparison(tmp_path):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    temp.mkdir()
    (workspace / "app" / "composer.json").write_text('{"config": {"audit": {"abandoned": "fail"}}}', encoding="utf-8")
    stub(bin_dir, "composer", 'echo "{\\"advisories\\": []}"\nexit 0\n')
    result = run_step("dependency-scan-php", "Run composer audit on the head", workspace, temp, bin_dir, workspace / "app")

    assert result.returncode == 0, result.stderr
    assert (temp / "head-settings" / "composer.json").read_text(encoding="utf-8") == '{"config": {"audit": {"abandoned": "fail"}}}'
    assert (temp / "audit-head.status").read_text(encoding="utf-8") == "0\n"


def test_the_trivy_base_step_scans_the_working_directory_with_the_heads_database(tmp_path):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    temp.mkdir()
    stub(bin_dir, "trivy", 'echo "$PWD|$*" > "$RUNNER_TEMP/trivy-call"\n[ -e trivy_envs.txt ] && echo seen > "$RUNNER_TEMP/envs-seen"\nexit 1\n')
    # trivy-action removes this before a strict scan, so the base scan never reads it either.
    (workspace / "trivy_envs.txt").write_text("export TRIVY_IGNOREFILE=x\n", encoding="utf-8")
    result = run_step("dependency-scan-java", "Run Trivy on the base", workspace, temp, bin_dir, workspace)
    assert not (temp / "envs-seen").exists()

    assert result.returncode == 0, result.stderr
    assert (temp / "audit-base.status").read_text(encoding="utf-8") == "1\n"
    where, args = (temp / "trivy-call").read_text(encoding="utf-8").rstrip("\n").split("|")
    assert where == str(workspace)
    assert f"--cache-dir {temp}/trivy-cache " in args and args.endswith(" app")



def test_the_composer_base_audit_runs_in_the_working_directory(tmp_path):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    temp.mkdir()
    stub(bin_dir, "composer", 'echo "$PWD" > "$RUNNER_TEMP/composer-cwd"\necho "{\\"advisories\\": []}"\nexit 1\n')
    result = run_step("dependency-scan-php", "Run composer audit on the base", workspace, temp, bin_dir, workspace)

    assert result.returncode == 0, result.stderr
    assert (temp / "composer-cwd").read_text(encoding="utf-8").strip() == str(workspace / "app")
    assert (temp / "audit-base.status").read_text(encoding="utf-8") == "1\n"


def test_a_failed_base_export_gives_no_report_and_a_failed_status(tmp_path):
    (_, base), temp = python_round(tmp_path, ["app/uv.lock"], ["app/uv.lock"], uv_exit=5)

    assert base.returncode == 0, base.stderr
    assert (temp / "audit-base.status").read_text(encoding="utf-8") == "2\n"
    assert not (temp / "audit-base.json").exists()


@pytest.mark.parametrize("step", ["Run pip audit on the head", "Run pip audit on the base"])
def test_the_uv_export_is_never_written_through_a_link(tmp_path, step):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    temp.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched\n", encoding="utf-8")
    tree_with(workspace, ["app/uv.lock", "app/requirements.txt"])
    (workspace / "app" / "requirements-uv-lock.txt").symlink_to(outside)
    stub(bin_dir, "pip", "exit 0\n")
    stub(bin_dir, "uv", 'while [ "$1" != -o ]; do shift; done\necho exported > "$2"\n')
    stub(bin_dir, "pip-audit", 'while [ "$1" != -o ]; do shift; done\necho "{\\"dependencies\\": []}" > "$2"\n')
    cwd = workspace / "app" if step.endswith("head") else workspace
    # The head's scope, as its step records it: the base is audited.
    (temp / "scope-head").write_text("app/uv.lock\nend\n", encoding="utf-8")
    result = run_step("dependency-scan-python", step, workspace, temp, bin_dir, cwd)

    assert result.returncode == 0, result.stderr
    assert outside.read_text(encoding="utf-8") == "untouched\n"
    side = "head" if step.endswith("head") else "base"
    assert (temp / f"audit-{side}.status").read_text(encoding="utf-8") == "2\n"
    assert "is a symbolic link" in result.stdout


@pytest.mark.parametrize("side", ["head", "base"])
def test_the_uv_export_is_never_written_outside_the_workspace(tmp_path, side):
    workspace, temp, bin_dir, elsewhere = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin", tmp_path / "elsewhere"
    workspace.mkdir()
    elsewhere.mkdir()
    temp.mkdir()
    (workspace / "app").symlink_to(elsewhere)
    tree_with(elsewhere, ["uv.lock", "requirements.txt"])
    stub(bin_dir, "pip", "exit 0\n")
    stub(bin_dir, "uv", 'while [ "$1" != -o ]; do shift; done\necho exported > "$2"\n')
    stub(bin_dir, "pip-audit", 'while [ "$1" != -o ]; do shift; done\necho "{\\"dependencies\\": []}" > "$2"\n')
    # The scope the head step records for this tree, so that the base is audited.
    (temp / "scope-head").write_text("../elsewhere/uv.lock\nend\n", encoding="utf-8")
    cwd = workspace / "app" if side == "head" else workspace
    result = run_step("dependency-scan-python", f"Run pip audit on the {side}", workspace, temp, bin_dir, cwd)

    assert result.returncode == 0, result.stderr
    assert not (elsewhere / "requirements-uv-lock.txt").exists()
    assert (temp / f"audit-{side}.status").read_text(encoding="utf-8") == "2\n"
    assert "outside the workspace" in result.stdout


@pytest.mark.parametrize("job, step", [
    ("dependency-scan-javascript", "Run npm audit on the base"),
    ("dependency-scan-python", "Run pip audit on the base"),
    ("dependency-scan-php", "Run composer audit on the base"),
])
def test_a_working_directory_named_like_an_option_is_entered(tmp_path, job, step):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "-").mkdir(parents=True)
    temp.mkdir()
    stub(bin_dir, "npm", 'if [ "$1" = prefix ]; then echo "$PWD"; exit 0; fi\necho "{}"; exit 1\n')
    stub(bin_dir, "composer", 'echo "{}"; exit 1\n')
    stub(bin_dir, "pip-audit", 'while [ "$1" != -o ]; do shift; done\necho "{}" > "$2"\nexit 1\n')
    (workspace / "-" / "requirements.txt").write_text("", encoding="utf-8")
    (temp / "scope-head").write_text("prefix=-\nmanifest=none\n" if "npm" in step else "no uv.lock\n", encoding="utf-8")
    result = run_step(job, step, workspace, temp, bin_dir, workspace, {"SCAN_DIRECTORY": "-"})

    assert result.returncode == 0, result.stderr
    assert (temp / "audit-base.status").read_text(encoding="utf-8") == "1\n"



def test_no_expression_picks_an_empty_string_in_its_true_branch():
    # `${{ c && '' || x }}` always gives x: an empty string is falsy.
    import re
    files = list((ROOT / ".github" / "workflows").glob("*.yml")) + list((ROOT / "actions").glob("*/action.yml"))
    offenders = [str(f) for f in files if re.search(r"&&\s*''\s*\|\|", f.read_text(encoding="utf-8"))]
    assert offenders == []



@pytest.mark.parametrize("layout", ["cache-file", "cache-link", "trivy-file", "trivy-dir", "trivy-link"])
def test_a_head_with_a_trivy_cache_entry_counts_as_failed(tmp_path, layout):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "audit-head.json").write_text('{"SchemaVersion": 2}', encoding="utf-8")
    if layout == "cache-file":
        (workspace / ".cache").write_text("", encoding="utf-8")
    elif layout == "cache-link":
        (workspace / ".cache").symlink_to(tmp_path)
    else:
        (workspace / ".cache").mkdir()
        target = workspace / ".cache" / "trivy"
        {"trivy-file": lambda: target.write_text("", encoding="utf-8"), "trivy-dir": target.mkdir,
         "trivy-link": lambda: target.symlink_to(tmp_path / "missing")}[layout]()
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path), "HEAD_OUTCOME": "success", "GITHUB_WORKSPACE": str(workspace)}
    check = steps_of("dependency-scan-java")["Check the head's Trivy cache path"]
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", check["run"]], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "where the strict scan keeps its Trivy database" in result.stdout
    record = steps_of("dependency-scan-java")["Record the head scan's status"]
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", record["run"]], env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "audit-head.status").read_text(encoding="utf-8") == "1\n"
    # No report: the comparison cannot clear the failure with the base's findings.
    assert not (tmp_path / "audit-head.json").exists()


@pytest.mark.parametrize("link", [False, True])
def test_a_base_with_a_top_level_trivy_entry_is_not_compared(tmp_path, link):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    temp.mkdir()
    if link:
        (workspace / "trivy").symlink_to(tmp_path / "missing")
    else:
        (workspace / "trivy").mkdir()
    stub(bin_dir, "trivy", "exit 1\n")
    result = run_step("dependency-scan-java", "Run Trivy on the base", workspace, temp, bin_dir, workspace)

    assert result.returncode == 0, result.stderr
    assert not (temp / "audit-base.status").exists()
    assert "top-level trivy entry" in result.stdout



def test_a_base_whose_trivy_envs_file_cannot_be_removed_is_not_compared(tmp_path):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    (workspace / "trivy_envs.txt").mkdir()
    temp.mkdir()
    stub(bin_dir, "trivy", "exit 1\n")
    result = run_step("dependency-scan-java", "Run Trivy on the base", workspace, temp, bin_dir, workspace)

    assert result.returncode == 0, result.stderr
    assert not (temp / "audit-base.status").exists()
    assert "trivy_envs.txt that cannot be removed" in result.stdout



@pytest.mark.parametrize("job, step", [
    ("dependency-scan-javascript", "Run npm audit on the base"),
    ("dependency-scan-python", "Run pip audit on the base"),
    ("dependency-scan-php", "Run composer audit on the base"),
    ("dependency-scan-java", "Run Trivy on the base"),
])
@pytest.mark.parametrize("leftover", ["untracked", "ignored", "no-repository"])
def test_a_checkout_that_left_untracked_files_is_not_compared(tmp_path, job, step, leftover):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "requirements.txt").write_text("", encoding="utf-8")
    temp.mkdir()
    for tool in ("npm", "composer", "pip-audit", "trivy"):
        stub(bin_dir, tool, 'touch "$RUNNER_TEMP/tool-ran"\nexit 1\n')
    if leftover != "no-repository":
        (workspace / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        commit_all(workspace)
        # What a submodule directory the checkout could not remove leaves behind.
        target = workspace / "app" / ("node_modules" if leftover == "ignored" else "residue")
        target.mkdir()
        (target / "package.json").write_text("{}", encoding="utf-8")
    result = run_step(job, step, workspace, temp, bin_dir, workspace, checkout=False)

    assert result.returncode == 0, result.stderr
    assert not (temp / "audit-base.status").exists()
    assert not (temp / "tool-ran").exists()
    assert "The base checkout left files the base does not track" in result.stdout


def test_the_base_working_directory_is_entered_as_the_runner_enters_it(tmp_path):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "deep" / "leaf").mkdir(parents=True)
    (workspace / "deep" / "app").mkdir()
    (workspace / "app").mkdir()
    (workspace / "route").symlink_to("deep/leaf")
    (workspace / "deep" / "app" / "composer.json").write_text("{}", encoding="utf-8")
    temp.mkdir()
    stub(bin_dir, "composer", 'pwd -P > "$RUNNER_TEMP/composer-cwd"\necho "{}"\nexit 1\n')
    result = run_step("dependency-scan-php", "Run composer audit on the base", workspace, temp, bin_dir, workspace, {"SCAN_DIRECTORY": "route/../app"})

    assert result.returncode == 0, result.stderr
    # chdir("route/../app") resolves the link first: deep/app, not the top-level app.
    assert (temp / "composer-cwd").read_text(encoding="utf-8").strip() == str((workspace / "deep" / "app").resolve())
    # The npm and pip-audit base steps enter it the same way.
    for job, step in (("dependency-scan-javascript", "Run npm audit on the base"), ("dependency-scan-python", "Run pip audit on the base")):
        assert '\nif ! cd -P "./${SCAN_DIRECTORY}"; then\n' in steps_of(job)[step]["run"]


@pytest.mark.parametrize("layout", ["cache-file", "cache-link", "trivy-link", "trivy-dir"])
def test_a_base_with_a_trivy_cache_entry_is_not_compared(tmp_path, layout):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    if layout == "cache-file":
        (workspace / ".cache").write_text("x", encoding="utf-8")
    elif layout == "cache-link":
        (workspace / ".cache").symlink_to(tmp_path)
    elif layout == "trivy-link":
        (workspace / ".cache").mkdir()
        (workspace / ".cache" / "keep").write_text("", encoding="utf-8")
        (workspace / ".cache" / "trivy").symlink_to(tmp_path / "missing")
    else:
        (workspace / ".cache" / "trivy").mkdir(parents=True)
        (workspace / ".cache" / "trivy" / "keep").write_text("", encoding="utf-8")
    temp.mkdir()
    stub(bin_dir, "trivy", "exit 1\n")
    result = run_step("dependency-scan-java", "Run Trivy on the base", workspace, temp, bin_dir, workspace)

    assert result.returncode == 0, result.stderr
    assert not (temp / "audit-base.status").exists()
    assert "where the strict scan keeps its Trivy database" in result.stdout


@pytest.mark.parametrize("head, base, compared", [
    (None, None, True),
    ("db:\n  repository: a\n", "db:\n  repository: a\n", True),
    ("db:\n  repository: a\n", "db:\n  repository: b\n", False),
    (None, "db:\n  repository: b\n", False),
    ("db:\n  repository: a\n", None, False),
    ("unreadable", None, False),
])
def test_the_trivy_base_is_compared_only_with_the_heads_trivy_yaml(tmp_path, head, base, compared):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    (temp / "head-settings").mkdir(parents=True)
    if head == "unreadable":
        (temp / "head-settings" / "trivy.yaml.unreadable").write_text("unreadable\n", encoding="utf-8")
    elif head is not None:
        (temp / "head-settings" / "trivy.yaml").write_text(head, encoding="utf-8")
    if base is not None:
        (workspace / "trivy.yaml").write_text(base, encoding="utf-8")
    stub(bin_dir, "trivy", "exit 1\n")
    result = run_step("dependency-scan-java", "Run Trivy on the base", workspace, temp, bin_dir, workspace)

    assert result.returncode == 0, result.stderr
    assert (temp / "audit-base.status").exists() == compared
    assert ("another trivy.yaml than the head" in result.stdout) != compared


@pytest.mark.parametrize("config", [None, "db:\n  repository: a\n"])
def test_the_head_keeps_its_trivy_yaml_for_the_base(tmp_path, config):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if config is not None:
        (workspace / "trivy.yaml").write_text(config, encoding="utf-8")
    step = steps_of("dependency-scan-java")["Record the head scan's status"]
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path), "HEAD_OUTCOME": "success", "GITHUB_WORKSPACE": str(workspace)}
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    kept = tmp_path / "head-settings" / "trivy.yaml"
    assert (kept.read_text(encoding="utf-8") if kept.exists() else None) == config



def gitlink_base(workspace):
    """A base whose app/sub is a submodule that was never initialised."""
    commit_all(workspace)
    git_env = {"PATH": os.environ["PATH"], "HOME": str(workspace.parent), "GIT_CONFIG_NOSYSTEM": "1"}
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=workspace, env=git_env, check=True, capture_output=True, text=True).stdout.strip()
    for args in (["update-index", "--add", "--cacheinfo", f"160000,{head},app/sub"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "submodule"]):
        subprocess.run(["git", *args], cwd=workspace, env=git_env, check=True, capture_output=True)
    (workspace / "app" / "sub").mkdir()


@pytest.mark.parametrize("job, step", [
    ("dependency-scan-javascript", "Run npm audit on the base"),
    ("dependency-scan-python", "Run pip audit on the base"),
    ("dependency-scan-php", "Run composer audit on the base"),
    ("dependency-scan-java", "Run Trivy on the base"),
])
@pytest.mark.parametrize("residue", [False, True])
def test_files_in_a_submodule_directory_leave_no_base(tmp_path, job, step, residue):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "requirements.txt").write_text("", encoding="utf-8")
    temp.mkdir()
    gitlink_base(workspace)
    if residue:
        (workspace / "app" / "sub" / "pom.xml").write_text("<project/>", encoding="utf-8")
    for tool in ("npm", "composer", "pip-audit", "trivy"):
        stub(bin_dir, tool, 'if [ "$1" = prefix ]; then pwd; exit 0; fi\ntouch "$RUNNER_TEMP/tool-ran"\nfor a; do [ "$p" = -o ] && echo "{}" > "$a"; p="$a"; done\necho "{}"\nexit 1\n')
    (temp / "scope-head").write_text("prefix=app\nmanifest=none\n" if "npm" in step else "no uv.lock\n", encoding="utf-8")
    result = run_step(job, step, workspace, temp, bin_dir, workspace, checkout=False)

    assert result.returncode == 0, result.stderr
    assert (temp / "tool-ran").exists() != residue
    assert ("left files in a submodule directory" in result.stdout) == residue


def run_java_step(name, workspace, temp, outcome="success"):
    step = steps_of("dependency-scan-java")[name]
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(temp), "HEAD_OUTCOME": outcome, "GITHUB_WORKSPACE": str(workspace)}
    return subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=workspace, env=env, capture_output=True, text=True)


def test_the_heads_trivy_database_leaves_the_checkout_and_comes_back(tmp_path):
    workspace, temp = tmp_path / "workspace", tmp_path / "temp"
    (workspace / ".cache" / "trivy" / "db").mkdir(parents=True)
    (workspace / ".cache" / "trivy" / "db" / "trivy.db").write_text("db", encoding="utf-8")
    temp.mkdir()
    assert run_java_step("Record the head scan's status", workspace, temp).returncode == 0
    assert (temp / "trivy-cache" / "db" / "trivy.db").read_text(encoding="utf-8") == "db"
    assert not (workspace / ".cache" / "trivy").exists()

    result = run_java_step("Put the Trivy database back for its cache", workspace, temp)
    assert result.returncode == 0, result.stderr
    assert (workspace / ".cache" / "trivy" / "db" / "trivy.db").read_text(encoding="utf-8") == "db"
    assert not (temp / "trivy-cache").exists()


@pytest.mark.parametrize("layout", ["cache-file", "cache-link", "trivy-there", "trivy-dangling"])
def test_the_database_goes_back_only_where_it_cannot_land_elsewhere(tmp_path, layout):
    workspace, temp, elsewhere = tmp_path / "workspace", tmp_path / "temp", tmp_path / "elsewhere"
    workspace.mkdir()
    elsewhere.mkdir()
    (temp / "trivy-cache").mkdir(parents=True)
    if layout == "cache-file":
        (workspace / ".cache").write_text("", encoding="utf-8")
    elif layout == "cache-link":
        (workspace / ".cache").symlink_to(elsewhere)
    elif layout == "trivy-dangling":
        (workspace / ".cache").mkdir()
        (workspace / ".cache" / "trivy").symlink_to(elsewhere / "missing")
    else:
        (workspace / ".cache" / "trivy").mkdir(parents=True)
    result = run_java_step("Put the Trivy database back for its cache", workspace, temp)

    assert result.returncode == 0, result.stderr
    assert (temp / "trivy-cache").exists()
    assert list(elsewhere.iterdir()) == []


def test_a_head_blocked_by_its_cache_path_keeps_the_database_where_it_is(tmp_path):
    workspace, temp = tmp_path / "workspace", tmp_path / "temp"
    (workspace / ".cache" / "trivy").mkdir(parents=True)
    temp.mkdir()
    (temp / "head-trivy-cache-blocked").touch()
    assert run_java_step("Record the head scan's status", workspace, temp).returncode == 0
    assert not (temp / "trivy-cache").exists()
    assert (temp / "audit-head.status").read_text(encoding="utf-8") == "1\n"


@pytest.mark.parametrize("number", ["1e400", "-1e400"])
def test_a_number_out_of_range_is_unreadable(tmp_path, number):
    text = json.dumps(npm_report(WS))
    head = text.replace('"metadata": {}', '"metadata": {"x": ' + number + '}')
    assert head != text
    status, out, _ = compare(tmp_path, "npm", head, npm_report(WS))

    assert status == 1
    assert "report is unreadable (not JSON: a number out of range" in out


@pytest.mark.parametrize("job, step", [
    ("dependency-scan-javascript", "Run npm audit on the base"),
    ("dependency-scan-java", "Run Trivy on the base"),
])
def test_a_base_whose_files_cannot_be_listed_is_not_compared(tmp_path, job, step):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    temp.mkdir()
    commit_all(workspace)
    stub(bin_dir, "git", 'if [ "$1" = ls-files ]; then exit 1; fi\nexec /usr/bin/git "$@"\n')
    for tool in ("npm", "trivy"):
        stub(bin_dir, tool, 'touch "$RUNNER_TEMP/tool-ran"\nexit 1\n')
    result = run_step(job, step, workspace, temp, bin_dir, workspace, checkout=False)

    assert result.returncode == 0, result.stderr
    assert not (temp / "tool-ran").exists()
    assert "could not be listed" in result.stdout


def test_composer_settings_with_a_number_out_of_range_are_unreadable(tmp_path):
    head_dir, base_dir = tmp_path / "h", tmp_path / "b"
    head_dir.mkdir()
    base_dir.mkdir()
    (head_dir / "composer.json").write_text('{"config": {"audit": {"x": 1e400}}}', encoding="utf-8")
    (base_dir / "composer.json").write_text('{"config": {"audit": {"x": 1e401}}}', encoding="utf-8")
    report = composer_report({"a/b": [{"advisoryId": "PKSA-1"}]})
    trees = {"head-dir": str(head_dir), "base-dir": str(base_dir)}
    status, out, _ = compare(tmp_path, "composer", report, report, trees=trees)

    assert status == 1



def test_the_head_records_where_npm_keeps_its_cache_for_the_root_as_setup_node_does(tmp_path):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    temp.mkdir()
    stub(bin_dir, "npm", 'case "$1 $2" in "config get") echo "$PWD/.npm-cache"; exit 0;; esac\nif [ "$1" = prefix ]; then pwd; exit 0; fi\necho "{}"\nexit 0\n')
    result = run_step("dependency-scan-javascript", "Run npm audit on the head", workspace, temp, bin_dir, workspace / "app")

    assert result.returncode == 0, result.stderr
    # setup-node runs `npm config get cache` from the workspace root, not the working directory.
    assert (temp / "npm-cache-path").read_text(encoding="utf-8").strip() == str(workspace / ".npm-cache")


@pytest.mark.parametrize("where, created", [("inside", True), ("outside", False), ("link", False)])
def test_npms_cache_directory_is_put_back_only_inside_the_workspace(tmp_path, where, created):
    workspace, temp, elsewhere = tmp_path / "workspace", tmp_path / "temp", tmp_path / "elsewhere"
    workspace.mkdir()
    temp.mkdir()
    elsewhere.mkdir()
    cache = {"inside": workspace / "app" / ".npm-cache", "outside": elsewhere / "cache", "link": workspace / "linked"}[where]
    if where == "link":
        cache.symlink_to(elsewhere / "missing")
    (temp / "npm-cache-path").write_text(f"{cache}\n", encoding="utf-8")
    step = steps_of("dependency-scan-javascript")["Put npm's cache directory back for setup-node"]
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(temp), "GITHUB_WORKSPACE": str(workspace)}
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=workspace, env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert cache.is_dir() == created
    assert not (elsewhere / "missing").exists() and not (elsewhere / "cache").exists()


@pytest.mark.parametrize("job, step", [
    ("dependency-scan-javascript", "Run npm audit on the base"),
    ("dependency-scan-python", "Run pip audit on the base"),
    ("dependency-scan-php", "Run composer audit on the base"),
])
def test_a_base_directory_that_cannot_be_entered_is_not_compared(tmp_path, job, step):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "keep").write_text("", encoding="utf-8")
    temp.mkdir()
    commit_all(workspace)
    for tool in ("npm", "composer", "pip-audit"):
        stub(bin_dir, tool, 'touch "$RUNNER_TEMP/tool-ran"\nexit 1\n')
    (workspace / "app").chmod(0o600)
    try:
        result = run_step(job, step, workspace, temp, bin_dir, workspace, checkout=False)
    finally:
        (workspace / "app").chmod(0o755)

    assert result.returncode == 0, result.stderr
    assert not (temp / "tool-ran").exists()
    assert "cannot be entered" in result.stdout


@pytest.mark.parametrize("job, step, cwd_app", [
    ("dependency-scan-javascript", "Run npm audit on the head", True),
    ("dependency-scan-python", "Run pip audit on the head", True),
])
def test_a_scope_whose_relative_path_cannot_be_computed_is_no_scope(tmp_path, job, step, cwd_app):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    for name in ("package.json", "uv.lock", "requirements.txt"):
        (workspace / "app" / name).write_text("", encoding="utf-8")
    temp.mkdir()
    # Only npm's prefix (the workspace root here) has no relative path; the manifest has one.
    stub(bin_dir, "realpath", 'rel=no; for a; do case "$a" in --relative-to=*) rel=yes;; esac; last="$a"; done\n'
         'if [ "$rel" = yes ] && { [ "$last" = "$GITHUB_WORKSPACE" ] || [ "${last%/*}" = "$GITHUB_WORKSPACE/app" ]; }; then exit 1; fi\nexec /usr/bin/realpath "$@"\n')
    stub(bin_dir, "npm", 'if [ "$1" = prefix ]; then echo "$GITHUB_WORKSPACE"; exit 0; fi\necho "{}"\nexit 0\n')
    stub(bin_dir, "pip", "exit 0\n")
    stub(bin_dir, "uv", 'while [ "$1" != -o ]; do shift; done\n: > "$2"\n')
    stub(bin_dir, "pip-audit", 'while [ "$1" != -o ]; do shift; done\necho "{}" > "$2"\n')
    result = run_step(job, step, workspace, temp, bin_dir, workspace / "app")

    assert result.returncode == 0, result.stderr
    assert not (temp / "scope-head").exists()


# A checkout creates an uninitialised submodule's directory, so an absent one is a change
# git status reports, and the pristine check leaves no base.
@pytest.mark.parametrize("layout, compared", [("absent", False), ("link", False), ("file", False)])
def test_a_submodule_path_is_compared_only_absent_or_an_empty_directory(tmp_path, layout, compared):
    workspace, temp, bin_dir = tmp_path / "workspace", tmp_path / "temp", tmp_path / "bin"
    (workspace / "app").mkdir(parents=True)
    temp.mkdir()
    gitlink_base(workspace)
    (workspace / "app" / "sub").rmdir()
    if layout == "link":
        (workspace / "app" / "sub").symlink_to(tmp_path)
    elif layout == "file":
        (workspace / "app" / "sub").write_text("", encoding="utf-8")
    stub(bin_dir, "trivy", 'touch "$RUNNER_TEMP/tool-ran"\nexit 1\n')
    result = run_step("dependency-scan-java", "Run Trivy on the base", workspace, temp, bin_dir, workspace, checkout=False)

    assert result.returncode == 0, result.stderr
    assert (temp / "tool-ran").exists() == compared


def test_a_composer_report_without_either_kind_is_unreadable(tmp_path):
    status, out, _ = compare(tmp_path, "composer", {}, composer_report({"a/b": [{"advisoryId": "X"}]}))
    assert status == 1 and "report is unreadable (a composer audit report without advisories or abandoned packages)" in out


@pytest.mark.parametrize("kind", ["advisories", "abandoned"])
def test_a_composer_report_may_leave_out_a_kind_its_policy_ignores(tmp_path, kind):
    # Composer 2.11 leaves out the list of a kind whose audit is set to `ignore`.
    report = composer_report({"a/b": [{"advisoryId": "PKSA-1"}]}, {"c/d": None})
    del report[kind]
    status, out, _ = compare(tmp_path, "composer", report, report, head_status=2 if kind == "advisories" else 1)

    assert status == 0, out
    assert "Findings: 0 new, 1 already on the base" in out


@pytest.mark.parametrize("head_status, base_status, readable", [(100, 1, False), (4, 1, False), (2, 1, True), (3, 100, None)])
def test_a_composer_status_that_is_no_audit_result_proves_nothing(tmp_path, head_status, base_status, readable):
    report = composer_report({"a/b": [{"advisoryId": "PKSA-1"}]})
    status, out, _ = compare(tmp_path, "composer", report, report, head_status=head_status, base_status=base_status)

    if readable is False:
        assert status == 1 and f"exit status of {head_status}, which is no audit result" in out
    elif readable is None:
        assert status == 1 and "exit status of 100, which is no audit result" in out and "The audit of the base gave no readable report" in out
    else:
        assert status == 0


def test_trivy_package_and_target_cannot_read_as_each_other(tmp_path):
    def report(package, target):
        return {"SchemaVersion": 2, "Results": [{"Target": target, "Vulnerabilities": [{"PkgName": package, "InstalledVersion": "1", "VulnerabilityID": "CVE-1"}]}]}
    # Unquoted, both would read `a in b in c`.
    status, out, _ = compare(tmp_path, "trivy", report("a in b", "c"), report("a", "b in c"))
    assert status == 1
    assert "0 already on the base" in out
