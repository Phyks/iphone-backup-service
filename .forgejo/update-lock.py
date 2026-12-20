"""Resolve routine updates or apply only fixes identified by uv's OSV audit."""

import json
import os
import subprocess
import sys
import tomllib
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote

from packaging.version import Version

LOCK = Path("uv.lock")
COOLDOWN = "7 days"


def versions():
    result = defaultdict(set)
    for package in tomllib.loads(LOCK.read_text())["package"]:
        result[package["name"]].add(Version(package["version"]))
    return result


def downgrades(before, after):
    return any(
        max(after[name]) < max(locked) or min(after[name]) < min(locked)
        for name, locked in before.items()
        if name in after
    )


def lock(*options, check=True):
    return subprocess.run(["uv", "lock", "--no-build", *options], check=check).returncode


def audit():
    result = subprocess.run(
        ["uv", "audit", "--frozen", "--output-format", "json"],
        stdout=subprocess.PIPE,
        check=False,
    )
    if result.returncode not in (0, 1) or not result.stdout:
        raise RuntimeError(f"uv audit failed (exit {result.returncode})")
    return {
        (item["dependency"]["name"], Version(item["dependency"]["version"]), item["id"]): {
            Version(version) for version in item["fix_versions"]
        }
        for item in json.loads(result.stdout)["vulnerabilities"]
    }


def finalize_lock():
    selected = versions()
    lock()
    if versions() != selected:
        raise RuntimeError("Removing temporary uv options changed the selected versions")
    lock("--check")


def routine():
    previous = LOCK.read_bytes()
    before = versions()
    lock("--upgrade", "--exclude-newer", COOLDOWN)
    # A weekly run must not undo a recent fix merged from the security workflow.
    if downgrades(before, versions()):
        LOCK.write_bytes(previous)
        print("Skipping routine updates: the cooldown would downgrade a locked dependency.")
        return
    finalize_lock()


def security():
    findings = audit()
    candidates = defaultdict(set)
    for (name, installed, _), fixes in findings.items():
        candidates[name].update(fix for fix in fixes if fix > installed and not fix.is_prerelease)

    report = []
    for name, fixes in sorted(candidates.items()):
        if not any(key[0] == name for key in findings):
            continue
        previous = LOCK.read_bytes()
        before = versions()
        for fix in sorted(fixes, reverse=True):
            if lock("--upgrade-package", f"{name}=={fix}", check=False):
                LOCK.write_bytes(previous)
                continue
            finalize_lock()
            after = versions()
            if downgrades(before, after):
                LOCK.write_bytes(previous)
                continue
            remaining = audit()
            resolved = findings.keys() - remaining.keys()
            upgrades = after[name] - before[name]
            if (
                fix not in after[name]
                or not any(key[0] == name for key in resolved)
                or upgrades - {fix}
                or (remaining.keys() - findings.keys())
            ):
                LOCK.write_bytes(previous)
                continue
            links = ", ".join(
                f"[{advisory}](https://osv.dev/vulnerability/{quote(advisory, safe='')})"
                for advisory in sorted({key[2] for key in resolved})
            )
            report.append(f"- `{name}` to `{fix}`: {links}")
            findings = remaining
            break

    for name, version, advisory in sorted(findings):
        print(f"Still affected: {name} {version} ({advisory})")
    report_path = os.environ.get("UPDATECLI_SECURITY_REPORT")
    if report and report_path:
        Path(report_path).write_text("\n".join(report) + "\n")


if __name__ == "__main__":
    original = LOCK.read_bytes()
    try:
        {"routine": routine, "security": security}[sys.argv[1]]()
    except Exception:
        LOCK.write_bytes(original)
        raise
