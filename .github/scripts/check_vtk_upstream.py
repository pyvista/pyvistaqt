"""
Report VTK commits to the upstream files that ``pyvistaqt/rwi.py`` translates.

``pyvistaqt/rwi.py`` records the VTK commit it is based on
(``_VTK_UPSTREAM_COMMIT``) and the VTK files it translates
(``_VTK_UPSTREAM_FILES``). This script lists the commits on VTK's master that
touch those files and are not ancestors of the recorded commit, and opens (or
updates) a tracking issue on GitHub when there are any.

Run it locally to see what it finds without touching GitHub:

.. code-block:: console

    $ python .github/scripts/check_vtk_upstream.py --dry-run

Detection uses the public GitLab API rather than a clone: VTK's history is
large, and even a blobless clone downloads every tree. For each file, the
commits on master that touch it are listed back to ``--window-days`` before
the recorded commit, and each one is kept only if it is not an ancestor of the
recorded commit (GitLab's merge-base endpoint). So commits merged after the
recorded commit count even when they were authored or committed before it,
and commits already contained in it never count, whatever their dates.

Any network or API failure exits nonzero, so it cannot pass for "no changes".
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

GITLAB_API = "https://gitlab.kitware.com/api/v4/projects/vtk%2Fvtk/repository"
GITLAB_WEB = "https://gitlab.kitware.com/vtk/vtk/-"
GITHUB_API = "https://api.github.com"
BRANCH = "master"
USER_AGENT = "pyvistaqt-vtk-upstream-check"
RWI = Path(__file__).resolve().parents[2] / "pyvistaqt" / "rwi.py"
# The issue is found again by this marker in its body, or failing that by its
# title prefix. No label is needed, so nothing has to be set up in the repo.
TITLE_PREFIX = "VTK upstream changes to files translated in rwi.py"
MARKER = "<!-- check_vtk_upstream -->"
SHA_RE = re.compile(r"[0-9a-f]{40}")
HTTP_RETRIES = 3


class CheckError(RuntimeError):
    """A failure that must fail the job."""


@dataclass
class Commit:
    """A VTK commit that touches tracked files."""

    sha: str
    date: str
    title: str
    paths: list[str] = field(default_factory=list)

    @property
    def url(self) -> str:
        """Return the GitLab page of the commit."""
        return f"{GITLAB_WEB}/commit/{self.sha}"


def parse_rwi(path: Path) -> tuple[str, tuple[str, ...]]:
    """Return the recorded VTK commit and tracked files from rwi.py, without importing it."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as error:
        msg = f"Cannot parse {path}: {error}"
        raise CheckError(msg) from error
    values: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in {"_VTK_UPSTREAM_COMMIT", "_VTK_UPSTREAM_FILES"}:
                if name in values:
                    msg = f"{path}: {name} is assigned more than once"
                    raise CheckError(msg)
                try:
                    values[name] = ast.literal_eval(node.value)
                except ValueError as error:
                    msg = f"{path}: {name} must be a literal"
                    raise CheckError(msg) from error
    commit = values.get("_VTK_UPSTREAM_COMMIT")
    if not isinstance(commit, str) or not SHA_RE.fullmatch(commit):
        msg = f"{path}: _VTK_UPSTREAM_COMMIT must be a full 40-character lowercase hex commit hash, got {commit!r}"
        raise CheckError(msg)
    files = values.get("_VTK_UPSTREAM_FILES")
    if not isinstance(files, tuple) or not files or not all(isinstance(f, str) and f for f in files):
        msg = f"{path}: _VTK_UPSTREAM_FILES must be a non-empty tuple of path strings, got {files!r}"
        raise CheckError(msg)
    return commit, files


def request(url: str, *, method: str = "GET", data: dict | None = None, token: str | None = None) -> tuple[Any, Any]:
    """Return the decoded JSON response and headers, retrying transient failures."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    for attempt in range(1, HTTP_RETRIES + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310 (https URLs built here)
        try:
            with urllib.request.urlopen(req, timeout=60) as response:  # noqa: S310
                return json.loads(response.read().decode()), response.headers
        except urllib.error.HTTPError as error:
            transient = error.code == 429 or error.code >= 500
            detail = error.read().decode(errors="replace")[:500]
            if not transient or attempt == HTTP_RETRIES:
                msg = f"{method} {url} failed: HTTP {error.code}: {detail}"
                raise CheckError(msg) from error
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            if attempt == HTTP_RETRIES:
                msg = f"{method} {url} failed: {error}"
                raise CheckError(msg) from error
        time.sleep(5 * attempt)
    raise AssertionError  # unreachable


def gitlab(endpoint: str, **params: str) -> tuple[Any, Any]:
    """Call the VTK repository API."""
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return request(f"{GITLAB_API}/{endpoint}" + (f"?{query}" if query else ""))


def quote(value: str) -> str:
    """Quote a path or ref for use as one URL path segment."""
    return urllib.parse.quote(value, safe="")


def is_ancestor(candidate: str, base: str) -> bool:
    """Return whether ``candidate`` is an ancestor of (or equal to) ``base``."""
    query = urllib.parse.urlencode([("refs[]", candidate), ("refs[]", base)])
    merge_base, _ = request(f"{GITLAB_API}/merge_base?{query}")
    return merge_base["id"] == candidate


def path_commits(path: str, since: datetime) -> list[dict]:
    """Return every commit on master that touches ``path``, committed after ``since``."""
    commits: list[dict] = []
    page = "1"
    while page:
        batch, headers = gitlab("commits", ref_name=BRANCH, path=path, since=since.isoformat(), per_page="100", page=page)
        if not isinstance(batch, list):
            msg = f"Unexpected response listing commits for {path}: {batch!r}"
            raise CheckError(msg)
        commits.extend(batch)
        page = headers.get("X-Next-Page", "")
    return commits


def find_new_commits(base: str, files: tuple[str, ...], window_days: int) -> tuple[list[Commit], list[str]]:
    """Return the commits to the tracked files that ``base`` lacks, newest first, and the files gone from master."""
    base_info, _ = gitlab(f"commits/{base}")
    if not is_ancestor(base, BRANCH):
        msg = f"The recorded commit {base} is not on VTK's {BRANCH} branch"
        raise CheckError(msg)
    since = datetime.fromisoformat(base_info["committed_date"]) - timedelta(days=window_days)
    found: dict[str, Commit] = {}
    ancestry: dict[str, bool] = {base: True}
    missing = []
    for path in files:
        try:
            gitlab(f"files/{quote(path)}", ref=BRANCH)
        except CheckError as error:
            if "HTTP 404" not in str(error):
                raise
            missing.append(path)  # renamed or deleted: the commit doing it is listed below
        for info in path_commits(path, since):
            sha = info["id"]
            if sha not in ancestry:
                ancestry[sha] = is_ancestor(sha, base)
            if ancestry[sha]:
                continue
            commit = found.setdefault(sha, Commit(sha, info["committed_date"][:10], info["title"]))
            commit.paths.append(path)
    return sorted(found.values(), key=lambda c: c.date, reverse=True), missing


def issue_body(base: str, files: tuple[str, ...], commits: list[Commit], missing: list[str]) -> str:
    """Return the Markdown body of the tracking issue."""
    lines = [
        MARKER,
        (
            f"VTK's `{BRANCH}` has commits to files that `pyvistaqt/rwi.py` translates which are not in the recorded "
            f"base commit [`{base[:10]}`]({GITLAB_WEB}/commit/{base}) (`_VTK_UPSTREAM_COMMIT`)."
        ),
        "",
        f"All changes since the base: {GITLAB_WEB}/compare/{base}...{BRANCH}",
        "",
    ]
    for path in files:
        touching = [c for c in commits if path in c.paths]
        if not touching:
            continue
        note = " (no longer exists on master)" if path in missing else ""
        lines += [f"### [`{path}`]({GITLAB_WEB}/blob/{BRANCH}/{path}){note}", ""]
        lines += [f"- [`{c.sha[:10]}`]({c.url}) {c.date} {c.title}" for c in touching]
        lines.append("")
    lines += [
        "### To resolve",
        "",
        "1. Port the relevant changes to `pyvistaqt/rwi.py` (or decide they do not apply).",
        (
            "2. Set `_VTK_UPSTREAM_COMMIT` in `pyvistaqt/rwi.py` to the newest VTK `master` commit whose changes are now "
            "reflected (and update `_VTK_UPSTREAM_FILES` if files were added, renamed or removed)."
        ),
        "3. Merge that PR and close this issue. The next run opens a new issue if anything is still missing.",
        "",
        "Opened by `.github/scripts/check_vtk_upstream.py`; run it with `--dry-run` to check locally.",
    ]
    return "\n".join(lines)


def find_open_issue(repo: str, token: str | None) -> dict | None:
    """Return the open tracking issue, if any."""
    page = 1
    while True:
        issues, _ = request(f"{GITHUB_API}/repos/{repo}/issues?state=open&per_page=100&page={page}", token=token)
        for issue in issues:
            if "pull_request" in issue:
                continue
            if MARKER in (issue.get("body") or "") or issue["title"].startswith(TITLE_PREFIX):
                return issue
        if len(issues) < 100:
            return None
        page += 1


def report(args: argparse.Namespace, base: str, files: tuple[str, ...], commits: list[Commit], missing: list[str]) -> None:
    """Open or update the tracking issue (or print what would be done)."""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not args.dry_run and not token:
        msg = "GH_TOKEN or GITHUB_TOKEN is required unless --dry-run is given"
        raise CheckError(msg)
    body = issue_body(base, files, commits, missing)
    title = f"{TITLE_PREFIX} ({len(commits)} new commit{'s' * (len(commits) != 1)})"
    issue = find_open_issue(args.repo, token)
    if issue is None:
        if args.dry_run:
            print(f"\n[dry run] Would open an issue in {args.repo}:\n\nTitle: {title}\n\n{body}")
            return
        created, _ = request(f"{GITHUB_API}/repos/{args.repo}/issues", method="POST", data={"title": title, "body": body}, token=token)
        print(f"Opened {created['html_url']}")
        return
    listed = set(SHA_RE.findall(issue.get("body") or ""))
    unlisted = [c for c in commits if c.sha not in listed]
    if not unlisted:
        print(f"{issue['html_url']} is open and already lists every commit found.")
        return
    comment = f"{len(unlisted)} more commit(s) since this issue was last updated (the description now lists all of them):\n\n"
    comment += "\n".join(f"- [`{c.sha[:10]}`]({c.url}) {c.date} {c.title}" for c in unlisted)
    if args.dry_run:
        print(f"\n[dry run] Would update {issue['html_url']}:\n\nTitle: {title}\n\n{body}\n\nand comment:\n\n{comment}")
        return
    issue_url = f"{GITHUB_API}/repos/{args.repo}/issues/{issue['number']}"
    request(issue_url, method="PATCH", data={"title": title, "body": body}, token=token)
    request(f"{issue_url}/comments", method="POST", data={"body": comment}, token=token)
    print(f"Updated {issue['html_url']}")


def run(args: argparse.Namespace) -> None:
    """Find the missing commits and report them."""
    base, files = parse_rwi(args.rwi)
    if args.base:
        if not SHA_RE.fullmatch(args.base):
            msg = f"--base must be a full 40-character lowercase hex commit hash, got {args.base!r}"
            raise CheckError(msg)
        base = args.base
    print(f"Recorded VTK commit: {base}")
    print("Tracked files:\n" + "\n".join(f"  {f}" for f in files))
    commits, missing = find_new_commits(base, files, args.window_days)
    if not commits:
        print(f"No commits to the tracked files on VTK's {BRANCH} are missing from {base[:10]}.")
        return
    print(f"\n{len(commits)} commit(s) to the tracked files are missing from {base[:10]}:")
    for c in commits:
        print(f"  {c.sha[:10]} {c.date} {c.title} [{', '.join(c.paths)}]")
    report(args, base, files, commits, missing)


def main(argv: list[str] | None = None) -> int:
    """Run the check and return the exit status."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument("--dry-run", action="store_true", help="print the issue instead of creating or updating it")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "pyvista/pyvistaqt"), help="GitHub repository (owner/name)")
    parser.add_argument("--rwi", type=Path, default=RWI, help="path to rwi.py (default: %(default)s)")
    parser.add_argument("--base", help="check against this VTK commit instead of the one in rwi.py (testing)")
    parser.add_argument(
        "--window-days",
        type=int,
        default=365,
        help="also consider commits committed up to this many days before the base, in case they were merged after it",
    )
    try:
        run(parser.parse_args(argv))
    except CheckError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
