#!/usr/bin/env python3
"""Refresh MC1 verification pins for a Renovate CAD dependency update.

This script runs from the trusted default branch. It reads the pinned
requirements file from the exact pull-request head, installs those pins in an
isolated virtual environment, runs the trusted build scripts, and pushes only
verification.json changes whose sole difference is dependency_pins_sha256.
It never executes files from the pull-request tree.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
API = "https://api.github.com"
REQUIREMENTS = "mechanical/requirements.txt"
VERIFICATIONS = (
    "mechanical/module-carrier/rail-mount/verification.json",
    "mechanical/module-carrier/enclosure-prototype/verification.json",
    "mechanical/module-carrier/external-antenna-prototype/verification.json",
)
BUILDERS = (
    "mechanical/module-carrier/rail-mount/build.py",
    "mechanical/module-carrier/enclosure-prototype/build.py",
    "mechanical/module-carrier/external-antenna-prototype/build.py",
)
ALLOWED_PATHS = {REQUIREMENTS, *VERIFICATIONS}
PIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9][A-Za-z0-9.+!_-]*\Z")
BRANCH = re.compile(r"[A-Za-z0-9_./-]{1,250}\Z")
AUTHOR = {"renovate[bot]", "californiantiramisu"}
COMMIT_NAME = "Californian Tiramisu"
COMMIT_EMAIL = "319626568+californiantiramisu@users.noreply.github.com"
COMMIT_MESSAGE = (
    "chore(deps): refresh CAD verification pins\n\n"
    "Regenerate MC1 verification metadata after the pinned CAD dependency update.\n"
)


class RefreshError(RuntimeError):
    pass


def run(arguments, *, cwd=ROOT, check=True, capture=True):
    completed = subprocess.run(
        arguments,
        cwd=str(cwd),
        check=False,
        capture_output=capture,
        text=True,
    )
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RefreshError(f"{' '.join(arguments)}: {detail or 'exit ' + str(completed.returncode)}")
    return completed


def git_show(commit, path):
    return subprocess.check_output(
        ["git", "show", f"{commit}:{path}"], cwd=str(ROOT)
    )


def request_json(path, token):
    url = path if path.startswith("https://") else API + path
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ha-radio-hub-cad-refresh",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read()), response.headers
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")
        raise RefreshError(f"GitHub API {path}: HTTP {error.code}: {body[:500]}") from None


def paged(path, token):
    rows = []
    url = path + ("&" if "?" in path else "?") + "per_page=100"
    while url:
        page, headers = request_json(url, token)
        if not isinstance(page, list):
            raise RefreshError("GitHub API returned a non-list page for " + url)
        rows.extend(page)
        next_link = ""
        for part in (headers.get("Link") or "").split(","):
            if 'rel="next"' in part:
                match = re.search(r"<([^>]+)>", part)
                if match:
                    next_link = match.group(1)
        url = next_link
    return rows


def find_pull(repo, token, number, expected_branch, expected_head):
    if number:
        pull, _ = request_json(f"/repos/{repo}/pulls/{number}", token)
        return pull
    if not expected_branch:
        raise RefreshError("No pull-request number or head branch was supplied")
    owner = repo.split("/", 1)[0]
    query = urllib.parse.urlencode({"state": "open", "head": f"{owner}:{expected_branch}"})
    rows, _ = request_json(f"/repos/{repo}/pulls?{query}", token)
    matches = [row for row in rows if (row.get("head") or {}).get("sha") == expected_head]
    if len(matches) != 1:
        raise RefreshError("Could not identify one open pull request for the failed head")
    return matches[0]


def validate_requirements(raw):
    text = raw.decode("utf-8")
    for line in text.splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        if not PIN.fullmatch(value):
            raise RefreshError(f"Unsupported requirements line: {value!r}")
    if not any(line.strip() and not line.lstrip().startswith("#") for line in text.splitlines()):
        raise RefreshError("The pull-request requirements file has no pinned dependencies")


def same_metadata(actual, expected, path="metadata"):
    """Compare metadata like the portable checker; ignore export-byte hashes."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{path}: not an object"
        ignored = {"generated_sha256", "sha256"}
        left = {k: v for k, v in actual.items() if k not in ignored}
        right = {k: v for k, v in expected.items() if k not in ignored}
        if set(left) != set(right):
            return f"{path}: keys differ"
        for key in right:
            problem = same_metadata(left[key], right[key], f"{path}.{key}")
            if problem:
                return problem
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return f"{path}: list differs"
        for index, item in enumerate(expected):
            problem = same_metadata(actual[index], item, f"{path}[{index}]")
            if problem:
                return problem
        return None
    if isinstance(expected, float):
        if not isinstance(actual, (int, float)) or not math.isclose(
            actual, expected, rel_tol=1e-6, abs_tol=1e-4
        ):
            return f"{path}: number differs"
        return None
    if actual != expected:
        return f"{path}: value differs"
    return None


def write_summary(message):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(message.rstrip() + "\n")


def skip(message):
    print("::notice::" + message)
    write_summary(message)
    return 0


def refresh(token, number, expected_head, expected_branch, dry_run):
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise RefreshError("GITHUB_REPOSITORY is missing or invalid")
    repository, _ = request_json(f"/repos/{repo}", token)
    default_branch = repository.get("default_branch")
    pull = find_pull(repo, token, number, expected_branch, expected_head)
    number = pull.get("number")
    head, base = pull.get("head") or {}, pull.get("base") or {}
    head_sha, branch = head.get("sha"), head.get("ref")
    author = (pull.get("user") or {}).get("login")
    if pull.get("state") != "open" or pull.get("draft") or pull.get("merged"):
        return skip(f"PR #{number} is not an open ready pull request")
    if head_sha != expected_head and expected_head:
        return skip(f"PR #{number} head moved from the failed attempt")
    if expected_branch and branch != expected_branch:
        return skip(f"PR #{number} head branch moved from the failed attempt")
    if (head.get("repo") or {}).get("full_name") != repo or (base.get("repo") or {}).get("full_name") != repo:
        return skip(f"PR #{number} is not a same-repository pull request")
    if base.get("ref") != default_branch:
        return skip(f"PR #{number} does not target {default_branch}")
    if not isinstance(branch, str) or not BRANCH.fullmatch(branch) or ".." in branch or not branch.startswith("renovate/"):
        return skip(f"PR #{number} is not a Renovate branch")
    if author not in AUTHOR:
        return skip(f"PR #{number} author {author!r} is outside the Renovate refresh policy")
    if not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        return skip(f"PR #{number} head commit is invalid")

    files = paged(f"/repos/{repo}/pulls/{number}/files", token)
    if len(files) != pull.get("changed_files"):
        raise RefreshError(f"PR #{number} changed-file inventory is incomplete")
    paths = [row.get("filename") for row in files]
    if any(row.get("status") != "modified" for row in files):
        return skip(f"PR #{number} changes files or statuses outside the verification refresh policy")
    if any(path not in ALLOWED_PATHS for path in paths):
        return skip(f"PR #{number} changes paths outside {REQUIREMENTS} and the three verification files")
    if REQUIREMENTS not in paths:
        return skip(f"PR #{number} does not update {REQUIREMENTS}")

    if run(["git", "status", "--porcelain", "--untracked-files=no"]).stdout.strip():
        raise RefreshError("The trusted checkout is not clean before generation")
    run(["git", "fetch", "--no-tags", "origin", f"refs/heads/{branch}"])
    fetched = run(["git", "rev-parse", "FETCH_HEAD"]).stdout.strip()
    if fetched != head_sha:
        return skip(f"PR #{number} branch moved while the refresh was starting")

    requirements = git_show(head_sha, REQUIREMENTS)
    validate_requirements(requirements)
    expected_pin = hashlib.sha256(requirements).hexdigest()

    with tempfile.TemporaryDirectory(prefix="cad-verification-refresh-") as temporary:
        work = Path(temporary)
        (ROOT / REQUIREMENTS).write_bytes(requirements)
        venv = work / "venv"
        run([sys.executable, "-m", "venv", str(venv)])
        python = venv / "bin" / "python"
        run([str(python), "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
             "-r", str(ROOT / REQUIREMENTS)])
        for builder in BUILDERS:
            completed = run([str(python), builder])
            print(completed.stdout.strip())

        untracked = run(
            ["git", "ls-files", "--others", "--exclude-standard", "mechanical/module-carrier",
             REQUIREMENTS]
        ).stdout.splitlines()
        if untracked:
            raise RefreshError("Generation created unexpected files: " + ", ".join(untracked))
        generated_changes = run(
            ["git", "diff", "--name-only", head_sha, "--", "mechanical/module-carrier"]
        ).stdout.splitlines()
        extra = [path for path in generated_changes if path not in VERIFICATIONS]
        if extra:
            # Preview images and other regenerated artifacts can differ between
            # machines without changing the geometry hashes recorded in
            # verification.json. Restore them and never commit them.
            run(["git", "checkout", head_sha, "--", *extra])
            print("Restored non-metadata generated files: " + ", ".join(extra))
        changed = [path for path in generated_changes if path in VERIFICATIONS]
        if not changed:
            return skip(f"PR #{number} verification metadata is already current")

        saved = {}
        for path in changed:
            generated = json.loads((ROOT / path).read_text(encoding="utf-8"))
            committed_text = git_show(head_sha, path).decode("utf-8")
            committed = json.loads(committed_text)
            if generated.get("dependency_pins_sha256") != expected_pin:
                raise RefreshError(f"{path}: generated dependency pin does not match the PR requirements")
            if committed.get("dependency_pins_sha256") == expected_pin:
                continue
            left = {k: v for k, v in generated.items() if k != "dependency_pins_sha256"}
            right = {k: v for k, v in committed.items() if k != "dependency_pins_sha256"}
            problem = same_metadata(left, right)
            if problem:
                raise RefreshError(
                    f"{path}: generation changed metadata outside dependency_pins_sha256 ({problem})"
                )
            old_pin = committed["dependency_pins_sha256"]
            if not isinstance(old_pin, str) or committed_text.count(old_pin) != 1:
                raise RefreshError(f"{path}: committed dependency pin is not unique")
            patched = committed_text.replace(old_pin, expected_pin)
            if json.loads(patched).get("dependency_pins_sha256") != expected_pin:
                raise RefreshError(f"{path}: could not write the refreshed dependency pin")
            saved[path] = patched.encode("utf-8")
        if not saved:
            run(["git", "checkout", "--", "."])
            return skip(f"PR #{number} verification metadata is already current")

        run(["git", "checkout", "--", "."])
        if dry_run:
            return skip(
                f"PR #{number}: dry-run refreshed {', '.join(saved)} to pin {expected_pin[:12]}…"
            )

        run(["git", "fetch", "--no-tags", "origin", f"refs/heads/{branch}"])
        if run(["git", "rev-parse", "FETCH_HEAD"]).stdout.strip() != head_sha:
            return skip(f"PR #{number} branch moved before the refresh commit")
        run(["git", "checkout", "--detach", head_sha])
        for path, data in saved.items():
            (ROOT / path).write_bytes(data)
        run(["git", "add", "--", *sorted(saved)])
        if sorted(run(["git", "diff", "--cached", "--name-only"]).stdout.splitlines()) != sorted(saved):
            raise RefreshError("The staged refresh contains unexpected paths")
        run(["git", "-c", f"user.name={COMMIT_NAME}", "-c", f"user.email={COMMIT_EMAIL}",
             "commit", "-m", COMMIT_MESSAGE])
        commit = run(["git", "rev-parse", "HEAD"]).stdout.strip()
        push = run(["git", "push", "origin", f"HEAD:refs/heads/{branch}"], check=False)
        if push.returncode != 0:
            detail = (push.stderr or push.stdout or "").strip()
            raise RefreshError("git push failed: " + (detail or "exit " + str(push.returncode)))
        message = (
            f"PR #{number}: pushed {commit[:12]} with refreshed "
            f"{', '.join(sorted(saved))} (pin {expected_pin[:12]}…)."
        )
        print(message)
        write_summary(message)
        return 0


def main():
    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        raise RefreshError("GH_TOKEN is required")
    number_text = os.environ.get("PR_NUMBER", "").strip()
    if number_text and not number_text.isdigit():
        raise RefreshError("PR_NUMBER must be numeric")
    number = int(number_text) if number_text else None
    expected_head = os.environ.get("EXPECTED_HEAD", "").strip()
    expected_branch = os.environ.get("EXPECTED_BRANCH", "").strip()
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() == "true"
    try:
        return refresh(token, number, expected_head, expected_branch, dry_run)
    except RefreshError as error:
        print("::error::" + str(error), file=sys.stderr)
        write_summary("CAD verification refresh failed: " + str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
