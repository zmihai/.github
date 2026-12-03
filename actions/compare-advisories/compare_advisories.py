"""Decide a dependency audit of a pull request's head against an audit of its base.

Each tree is audited under its own settings. The head audit's own exit status comes first:
when it passed, the scan passes, exactly as the strict scan would. When it failed, the scan
passes only on positive proof that the pull request added nothing: the head's report is
readable and names at least one finding, the base's audit failed too, and every finding the
head names is also in the base's readable report. A base audit that passed has nothing
already there. Anything short of that
(no base, an unreadable report, a report shape this script does not know, a failure with
no finding it can read) fails the scan, as the strict scan would. Findings the base
already has are reported as warnings.

This is a convenience for pull requests, not a defence against a deliberately crafted
report: the reports come from the audit tools run in this job.

Exit status: 0 pass, 1 fail.
"""

import argparse
import json
import math
import os
import sys

# The strict npm scan fails from these levels up (`npm audit --audit-level=moderate`).
NPM_LEVELS = {"moderate", "high", "critical"}
NPM_ALL_LEVELS = NPM_LEVELS | {"info", "low"}
# How an abandoned Composer package is listed; an advisory may not use it as its ID.
ABANDONED = "abandoned"
# Annotations shown per kind; the job summary lists more, within GitHub's 1 MiB limit.
ANNOTATION_LIMIT = 20
SUMMARY_LIMIT = 200
CELL_LIMIT = 300
# Multi-byte text can outgrow the row and cell caps, so the summary has a byte budget too.
SUMMARY_BYTES = 900_000


class Unreadable(Exception):
    pass


def finding(package, advisory):
    if not isinstance(package, str) or not package or not isinstance(advisory, (str, int)) or isinstance(advisory, bool) or str(advisory) == "":
        raise Unreadable("a finding without a package or an advisory")
    return (package, str(advisory))


def only_keys(report, allowed, tool):
    if not isinstance(report, dict):
        raise Unreadable(f"not a {tool} report")
    unknown = sorted(set(report) - allowed)
    if unknown:
        raise Unreadable(f"unexpected {tool} report fields: {', '.join(unknown)}")


def npm_findings(report):
    """For each vulnerable package at or above the threshold, one finding per advisory at or
    above it (package, advisory) and one per vulnerable package it depends on (package,
    `via` that package), as for the other tools: a version bump that keeps an advisory keeps
    its finding. npm lists advisories per package, not per install location."""
    only_keys(report, {"auditReportVersion", "vulnerabilities", "metadata"}, "npm audit")
    # npm 7 and later write version 2; any other version or a malformed envelope is a
    # report this script does not know.
    version = report.get("auditReportVersion")
    if type(version) is not int or version != 2:
        raise Unreadable("an npm audit report of an unknown version")
    if not isinstance(report.get("metadata"), dict):
        raise Unreadable("an npm audit report without its metadata")
    vulnerabilities = report.get("vulnerabilities")
    if not isinstance(vulnerabilities, dict):
        raise Unreadable("not an npm audit report")
    found = set()
    for name, entry in vulnerabilities.items():
        if not name or not isinstance(entry, dict) or not isinstance(entry.get("via"), list) or not entry["via"]:
            raise Unreadable(f"an unreadable npm audit entry for {name}")
        severity, affected, nodes = entry.get("severity"), entry.get("range", ""), entry.get("nodes")
        if not isinstance(severity, str) or severity not in NPM_ALL_LEVELS or not isinstance(affected, str):
            raise Unreadable(f"an unreadable npm audit entry for {name}")
        # Where the package is installed: a new install of a vulnerable version is new.
        if not isinstance(nodes, list) or not nodes or any(not isinstance(node, str) or not node for node in nodes):
            raise Unreadable(f"an npm audit entry for {name} without the places it is installed")
        counted = severity in NPM_LEVELS
        before = len(found)
        for via in entry["via"]:
            # A string names another vulnerable package, which has its own entry.
            if isinstance(via, str):
                if via not in vulnerabilities:
                    raise Unreadable(f"an npm audit entry for {name} points at a package the report does not have")
                # A dependency below the threshold fails nothing (npm rates it on its own).
                if counted and vulnerabilities[via].get("severity") in NPM_LEVELS:
                    found.add(finding(name, f"via {via}"))
                continue
            if not isinstance(via, dict) or not isinstance(via.get("severity"), str) or via["severity"] not in NPM_ALL_LEVELS:
                raise Unreadable(f"an unreadable npm audit advisory for {name}")
            source, url, via_range = via.get("source"), via.get("url", ""), via.get("range", "")
            if source is None or isinstance(source, bool) or not isinstance(source, (int, str)) or str(source) == "":
                raise Unreadable(f"an npm audit advisory for {name} without an ID")
            if not isinstance(via_range, str) or not isinstance(url, str):
                raise Unreadable(f"an npm audit advisory for {name} with an unreadable range or URL")
            advisory = f"{url} (#{source})" if url else f"#{source}"
            finding(via.get("name"), advisory)
            if counted and via["severity"] in NPM_LEVELS:
                found.add(finding(name, advisory))
        # npm rates a package by its worst advisory or dependency, so a counted entry names
        # at least one counted finding; one that does not is a report this script misreads.
        if counted and len(found) == before:
            raise Unreadable(f"an npm audit entry for {name} at {severity} with nothing at that level")
    return found


def pip_audit_findings(report):
    only_keys(report, {"dependencies", "fixes"}, "pip-audit")
    if not isinstance(report.get("fixes"), list):
        raise Unreadable("an unreadable pip-audit fixes list")
    dependencies = report.get("dependencies")
    if not isinstance(dependencies, list):
        raise Unreadable("not a pip-audit report")
    found = set()
    for dependency in dependencies:
        if not isinstance(dependency, dict):
            raise Unreadable("an unreadable pip-audit dependency")
        name = dependency.get("name")
        # Either audited (`vulns`) or skipped (`skip_reason`), never both or neither.
        if ("vulns" in dependency) == ("skip_reason" in dependency):
            raise Unreadable("a pip-audit dependency neither audited nor skipped, or both")
        if "vulns" in dependency:
            vulns = dependency["vulns"]
        elif isinstance(dependency["skip_reason"], str):
            vulns = []
        else:
            raise Unreadable("an unreadable pip-audit skip reason")
        if not isinstance(vulns, list) or not isinstance(name, str) or not name:
            raise Unreadable("an unreadable pip-audit dependency")
        for vuln in vulns:
            if not isinstance(vuln, dict):
                raise Unreadable("an unreadable pip-audit vulnerability")
            found.add(finding(name.lower(), vuln.get("id")))
    return found


def composer_findings(report):
    # Composer adds kinds of audit failure over time; a report holding one this script does
    # not know cannot prove anything.
    # `ignored-advisories` lists what the project's own audit.ignore setting skipped; those
    # did not fail the audit, and the settings are compared separately.
    # Composer 2.11 always adds `filter` (filter-list matches) and `cooldown` (packages
    # released too recently); this script reads them only when they are empty.
    only_keys(report, {"advisories", "abandoned", "ignored-advisories", "filter", "cooldown", "unreachable-repositories"}, "composer audit")
    # With `ignore-unreachable`, the repositories Composer could not reach (a warning, as in
    # the strict scan's text output).
    if not isinstance(report.get("unreachable-repositories", []), list):
        raise Unreadable("an unreadable composer audit list of unreachable repositories")
    # Composer 2.6 and later write both, empty or not, except that 2.11 leaves out a kind
    # its policy ignores (an empty list would read as "checked, nothing found").
    if "advisories" not in report and "abandoned" not in report:
        raise Unreadable("a composer audit report without advisories or abandoned packages")
    for kind in ("filter", "cooldown"):
        if report.get(kind, []) not in ([], {}):
            raise Unreadable(f"a composer audit {kind} finding, which this comparison does not read")
    if not isinstance(report.get("ignored-advisories", []), (list, dict)):
        raise Unreadable("an unreadable composer ignored-advisories list")
    advisories = report.get("advisories", {})
    if advisories == []:
        advisories = {}
    if not isinstance(advisories, dict):
        raise Unreadable("not a composer audit report")
    found = set()
    for package, entries in advisories.items():
        if isinstance(entries, dict):
            entries = list(entries.values())
        if not isinstance(entries, list):
            raise Unreadable(f"unreadable composer advisories for {package}")
        for entry in entries:
            if not isinstance(entry, dict):
                raise Unreadable(f"an unreadable composer advisory for {package}")
            if entry.get("advisoryId") == ABANDONED:
                raise Unreadable(f"a composer advisory for {package} whose ID reads as an abandoned package")
            found.add(finding(package, entry.get("advisoryId")))
    abandoned = report.get("abandoned", {})
    if abandoned == []:
        abandoned = {}
    if not isinstance(abandoned, dict) or any(not (replacement is None or isinstance(replacement, str)) for replacement in abandoned.values()):
        raise Unreadable("an unreadable composer abandoned list")
    # Listed abandoned packages count whether or not they failed this audit: counting more
    # can only fail a scan the strict audit failed too.
    found.update(finding(package, ABANDONED) for package in abandoned)
    return found


def trivy_findings(report):
    # Trivy has written schema version 2 since 0.20.
    if not isinstance(report, dict):
        raise Unreadable("not a Trivy report")
    if type(report.get("SchemaVersion")) is not int or report["SchemaVersion"] != 2:
        raise Unreadable("a Trivy report of an unknown schema version")
    results = report.get("Results", [])
    if not isinstance(results, list):
        raise Unreadable("not a Trivy report")
    found = set()
    for result in results:
        if not isinstance(result, dict):
            raise Unreadable("an unreadable Trivy result")
        # The same advisory in another file (a new module's lockfile) is a new finding.
        target = result.get("Target")
        if not isinstance(target, str) or not target:
            raise Unreadable("a Trivy result without a target")
        vulnerabilities = result.get("Vulnerabilities")
        if vulnerabilities is None:
            vulnerabilities = []
        if not isinstance(vulnerabilities, list):
            raise Unreadable("an unreadable Trivy result")
        for vuln in vulnerabilities:
            if not isinstance(vuln, dict):
                raise Unreadable("an unreadable Trivy vulnerability")
            package, version = vuln.get("PkgName"), vuln.get("InstalledVersion", "")
            if not isinstance(package, str) or not package or not isinstance(version, str):
                raise Unreadable("a Trivy vulnerability without a package")
            # The package in its file, not its version: a bump that keeps an advisory keeps
            # the finding. JSON-quoted, so that no package or target can read as another's.
            label = f"{json.dumps(package, ensure_ascii=False)} in {json.dumps(target, ensure_ascii=False)}"
            found.add(finding(label, vuln.get("VulnerabilityID")))
    return found


def file_bytes(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None
    except OSError:
        # A directory or an unreadable file: settings nobody can read.
        return b""


def composer_audit_settings(directory):
    raw = file_bytes(os.path.join(directory, "composer.json"))
    if raw is None:
        return None
    try:
        manifest = json.loads(raw, object_pairs_hook=strict_json, parse_constant=no_constant, parse_float=finite_float)
    except (ValueError, RecursionError):
        # Unreadable settings prove nothing; this value never equals another tree's.
        return ("unreadable", os.path.realpath(directory))
    if not isinstance(manifest, dict):
        # Composer refuses a composer.json that is not an object; so does this comparison.
        return ("unreadable", os.path.realpath(directory))
    config = manifest.get("config")
    if not isinstance(config, dict):
        config = {}
    # Composer 2.11 reads `config.policy` besides `config.audit`.
    return json.dumps([config.get("audit"), config.get("policy")], sort_keys=True)


def settings(tool, directory):
    """The settings an audit read that its report does not reflect: Composer lists abandoned
    packages whether or not its `config.audit` or `config.policy` makes them fail the audit."""
    return composer_audit_settings(directory) if tool == "composer" else None


TOOLS = {
    "npm": npm_findings,
    "pip-audit": pip_audit_findings,
    "composer": composer_findings,
    "trivy": trivy_findings,
}


def strict_json(pairs):
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def no_constant(name):
    raise ValueError(f"not JSON: {name}")


def finite_float(text):
    # `1e400` is valid JSON that Python reads as infinity, equal to `1e401`.
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"not JSON: a number out of range ({text[:40]})")
    return value


def read(tool, path):
    """The findings in a report, or Unreadable."""
    try:
        with open(path, encoding="utf-8") as handle:
            report = json.load(handle, object_pairs_hook=strict_json, parse_constant=no_constant, parse_float=finite_float)
        # A lone surrogate (`\ud800`) is valid JSON but no text the log or summary can hold.
        json.dumps(report, ensure_ascii=False).encode("utf-8")
    except (OSError, ValueError, RecursionError) as error:
        raise Unreadable(type(error).__name__ if isinstance(error, RecursionError) else str(error)) from error
    try:
        return TOOLS[tool](report)
    except Unreadable:
        raise
    except Exception as error:  # A shape no check above expected: it proves nothing.
        raise Unreadable(f"unexpected report shape ({type(error).__name__})") from error


def accounted_for(tool, status, found):
    """A failed Composer audit exits with 1, 2 or 3 (which bit an abandoned package sets
    differs between Composer 2.9 and 2.10); any other status (a network error, say) is no
    audit result, whatever the report holds."""
    if tool == "composer" and status not in (1, 2, 3):
        raise Unreadable(f"a composer audit exit status of {status}, which is no audit result")


def read_status(path):
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read().strip()
    except (OSError, ValueError):
        return None
    # A process exit status is 0 to 255; anything else was not written by the steps.
    if not (text.isascii() and text.isdigit() and len(text) <= 3) or int(text) > 255:
        return None
    return int(text)


def escape(text):
    """Text for a workflow command: no line break or `%` can end or bend the command."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def cell(text):
    """Text for a Markdown table cell, shown as code. A pipe, which no escape keeps inside a
    table cell everywhere, and a backtick, which would end the code span, are replaced."""
    flat = " ".join(text.replace("`", "'").replace("|", "\u00a6").split())
    if len(flat) > CELL_LIMIT:
        flat = flat[:CELL_LIMIT] + "\u2026"
    return "`" + flat + "`"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", required=True, choices=sorted(TOOLS))
    parser.add_argument("--head", required=True, help="The head's report (JSON).")
    parser.add_argument("--head-status", required=True, help="A file holding the head audit's exit status.")
    parser.add_argument("--base", default="", help="The base's report (JSON); empty when there is no base.")
    parser.add_argument("--base-status", default="", help="A file holding the base audit's exit status.")
    parser.add_argument("--head-dir", default=".", help="The head's scanned directory.")
    parser.add_argument("--base-dir", default="", help="The base's scanned directory.")
    args = parser.parse_args(argv)

    status = read_status(args.head_status)
    if status is None:
        print("::error::The head audit's exit status is missing or unreadable.")
        return 1
    if status == 0:
        print("The audit of this commit passed.")
        return 0

    try:
        head = read(args.tool, args.head)
        accounted_for(args.tool, status, head)
    except Unreadable as error:
        print(f"::error::The audit of this commit failed and its report is unreadable ({escape(str(error))}).")
        return 1
    if not head:
        print("::error::The audit of this commit failed, and its report names no finding this comparison can read.")
        return 1

    base = None
    if not args.base:
        print("No pull request base to compare with; every finding counts as new.")
    elif not args.base_dir or settings(args.tool, args.head_dir) != settings(args.tool, args.base_dir):
        print("::warning::The pull request changes the audit's own settings (or the base's cannot be read); every finding counts as new.")
    else:
        base_status = read_status(args.base_status) if args.base_status else None
        if base_status is None:
            print("::warning::The base audit's exit status is missing or unreadable; every finding counts as new.")
        elif base_status == 0:
            print("The audit of the base passed, so nothing was already there; every finding counts as new.")
            base = set()
        else:
            try:
                found = read(args.tool, args.base)
                accounted_for(args.tool, base_status, found)
                # Only a base that passed every check is one.
                base = found
            except Unreadable as error:
                print(f"::warning::The audit of the base gave no readable report ({escape(str(error))}); every finding counts as new.")

    new = sorted(head - base) if base is not None else sorted(head)
    known = sorted(head & base) if base is not None else []
    fixed = sorted(base - head) if base is not None else []

    for kind, findings in (("New", new), ("Pre-existing", known)):
        level = "error" if kind == "New" else "warning"
        for package, advisory in findings[:ANNOTATION_LIMIT]:
            print(f"::{level} title={kind} finding::{escape(package)}: {escape(advisory)}")
        if len(findings) > ANNOTATION_LIMIT:
            print(f"::{level}::{len(findings) - ANNOTATION_LIMIT} more {kind.lower()} findings are listed in the job summary.")
    # The head may not report a finding because a change fixed it or because the head's
    # settings suppress it; the comparison cannot tell which.
    print(f"Findings: {len(new)} new, {len(known)} already on the base, {len(fixed)} no longer reported.")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        lines = ["### Dependency audit compared with the base", ""]
        if base is None:
            lines += ["No usable base report: every finding counts as new.", ""]
        lines += ["| Finding | Package | Advisory |", "|---|---|---|"]
        size = sum(len(line.encode("utf-8")) + 1 for line in lines)
        for kind, findings in (("new", new), ("already on the base", known), ("no longer reported", fixed)):
            shown = 0
            for package, advisory in findings[:SUMMARY_LIMIT]:
                row = f"| {kind} | {cell(package)} | {cell(advisory)} |"
                if size + len(row.encode("utf-8")) + 1 > SUMMARY_BYTES:
                    break
                lines.append(row)
                size += len(row.encode("utf-8")) + 1
                shown += 1
            if len(findings) > shown:
                lines.append(f"| {kind} | {len(findings) - shown} more | |")
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")

    return 1 if new else 0


if __name__ == "__main__":
    sys.exit(main())
