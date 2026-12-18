#!/usr/bin/env python3
# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent

# ``PINNED_ACTIONS`` (the action@tag -> action@sha map for generated CI
# templates) lives in ``pipeline_systems/_base.py``. It used to live in
# ``pipeline_templates.py``; that module now only re-exports it, so the
# scanner reads the file that actually holds the dict literal.
TEMPLATES_PATH = REPO_ROOT / "fluid_build" / "forge" / "core" / "pipeline_systems" / "_base.py"

WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

GITHUB_API_HOST = "api.github.com"

#: A release younger than this is not proposed as the latest one, and a draft or a
#: pre-release never is. A release that was compromised or pulled is usually caught in its
#: first days, so a pin waits them out (the idea behind Renovate's ``minimumReleaseAge``
#: and Dependabot's ``cooldown``). The pin the monthly check asks for is the newest
#: release past this age.
MIN_RELEASE_AGE_HOURS = 72

# A `uses:` reference inside a workflow file. Captures the action ref
# (``owner/repo`` plus optional ``/subpath``) and whatever follows the ``@``.
# Local actions (``./path``) and reusable-workflow refs to the same repo are
# intentionally not matched — only external ``owner/repo@ref`` forms.
WORKFLOW_USES_RE = re.compile(
    r"^\s*-?\s*uses:\s*"
    r"(?P<action>[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9._/-]+)"
    r"@(?P<ref>[^\s#]+)",
    re.MULTILINE,
)

# A fully pinned ref is a 40-character lowercase hex commit SHA.
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: urllib would send the Authorization header to the
    new host, past the host check."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        raise urllib.error.HTTPError(newurl, code, f"refusing redirect: {msg}", headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirect)


def _github_api_json(url: str) -> object:
    """Fetch JSON from the GitHub API after enforcing the expected origin."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != GITHUB_API_HOST:
        raise ValueError(f"Refusing non-GitHub API URL: {url}")
    req = urllib.request.Request(url, headers=_gh_headers())
    with _OPENER.open(req, timeout=15) as resp:  # nosec B310
        return json.loads(resp.read())


# Regex to parse PINNED_ACTIONS entries (single line, inside the dict):
#   "owner/repo@vTag": "owner/repo@sha",  # vX.Y.Z
ENTRY_RE = re.compile(
    r'^\s*"(?P<owner>[A-Za-z0-9_-]+)/(?P<repo>[A-Za-z0-9_/-]+)@(?P<tag>v[\w.]+)"'
    r"\s*:\s*"
    r'"[A-Za-z0-9_/-]+@(?P<sha>[0-9a-f]{40})"'
    r"\s*,?\s*#\s*(?P<pinned_version>v[\S]+)",
    re.MULTILINE,
)


# A ``PINNED_IMAGES`` entry (single line, inside the dict):
#   "name:tag": "name:tag@sha256:<64 hex>",  # resolved date
IMAGE_ENTRY_RE = re.compile(
    r'^\s*"(?P<name>[a-z0-9][a-z0-9._/-]*):(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]*)"'
    r"\s*:\s*"
    r'"[^"@]+@sha256:(?P<digest>[0-9a-f]{64})"',
    re.MULTILINE,
)

DOCKER_AUTH_HOST = "auth.docker.io"
DOCKER_REGISTRY_HOST = "registry-1.docker.io"
#: Accept the multi-arch index first: its digest is the one pinned.
_MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


def _https(url: str, host: str, headers: dict, method: str = "GET"):
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != host:
        raise ValueError(f"Refusing URL outside {host}: {url}")
    req = urllib.request.Request(url, headers=headers, method=method)
    return _OPENER.open(req, timeout=15)  # nosec B310


def get_image_digest(name: str, tag: str) -> str | None:
    """The digest Docker Hub serves for ``name:tag`` now, or None when the
    image is not on Docker Hub or cannot be read. Anonymous pull token."""
    first = name.split("/", 1)[0]
    if "." in first or ":" in first:  # another registry: not checked here
        return None
    repo = name if "/" in name else f"library/{name}"
    try:
        token_url = (
            f"https://{DOCKER_AUTH_HOST}/token?service=registry.docker.io"
            f"&scope=repository:{repo}:pull"
        )
        with _https(token_url, DOCKER_AUTH_HOST, {}) as resp:
            token = json.loads(resp.read())["token"]
        manifest_url = f"https://{DOCKER_REGISTRY_HOST}/v2/{repo}/manifests/{tag}"
        headers = {"Authorization": f"Bearer {token}", "Accept": _MANIFEST_ACCEPT}
        with _https(manifest_url, DOCKER_REGISTRY_HOST, headers, method="HEAD") as resp:
            digest = resp.headers.get("Docker-Content-Digest", "")
    except Exception as e:  # noqa: BLE001 - reported as "could not check"
        print(f"  WARNING: Could not resolve {name}:{tag}: {type(e).__name__}")
        return None
    return digest.removeprefix("sha256:") or None


def check_image_pins(source: str) -> list[tuple[str, str, str]]:
    """``(image, pinned, current)`` for every ``PINNED_IMAGES`` entry whose tag
    now serves another digest."""
    entries = IMAGE_ENTRY_RE.findall(source)
    stale = []
    if entries:
        print(f"Checking {len(entries)} pinned images...\n")
    for name, tag, pinned in entries:
        display = f"{name}:{tag}"
        current = get_image_digest(name, tag)
        if current is None:
            print(f"  ? {display:<55} (could not check)")
        elif current == pinned:
            print(f"  OK {display:<54} sha256:{pinned[:12]} (current)")
        else:
            stale.append((display, pinned, current))
            print(f"  STALE {display:<51} pinned={pinned[:12]} current={current[:12]}")
    if entries:
        print()
    return stale


def _gh_headers() -> dict:
    """Build GitHub API headers, including auth token if available."""
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _published_at(release: dict) -> datetime | None:
    """When ``release`` was published (UTC), or None when the API gave no usable time.

    Read with ``strptime``: ``datetime.fromisoformat`` takes the trailing ``Z`` only from
    Python 3.11, and the script runs on older interpreters too.
    """
    value = release.get("published_at")
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _skip_reason(release: dict, now: datetime) -> str | None:
    """Why ``release`` is not a candidate for a pin, or None when it is one."""
    if release.get("draft"):
        return "a draft"
    if release.get("prerelease"):
        return "a pre-release"
    published = _published_at(release)
    if published is None:
        return "published at an unknown time"
    age = now - published
    if age < timedelta(hours=MIN_RELEASE_AGE_HOURS):
        return f"{int(age.total_seconds() // 3600)}h old, under the {MIN_RELEASE_AGE_HOURS}h hold"
    return None


def _candidate_tags(releases: list, major: str, now: datetime, label: str):
    """The tags of ``releases`` in the ``major`` line that may be pinned, in API order.

    A draft, a pre-release and a release younger than ``MIN_RELEASE_AGE_HOURS`` are passed
    over and named, so a reader sees why the newest tag is not the one proposed.
    """
    for release in releases:
        tag = release.get("tag_name", "")
        if not (tag.startswith(major + ".") or tag == major):
            continue
        reason = _skip_reason(release, now)
        if reason is not None:
            print(f"  (passing over {label} {tag}: {reason})")
            continue
        yield tag


def _release_key(tag: str) -> tuple[int, ...]:
    """The numbers of a release tag (``v4.39.7`` -> ``(4, 39, 7)``), to tell which is newer."""
    return tuple(int(part) for part in re.findall(r"\d+", tag.split("-", 1)[0]))


def get_latest_release_sha(
    owner: str, repo: str, tag_prefix: str, now: datetime | None = None
) -> dict | None:
    """Query GitHub API for the latest release matching a major version prefix.

    Only a release :func:`_candidate_tags` accepts is proposed.
    """
    # Strip sub-path from repo (e.g., "codeql-action/upload-sarif" -> "codeql-action")
    base_repo = repo.split("/")[0]
    url = f"https://api.github.com/repos/{owner}/{base_repo}/releases?per_page=30"
    try:
        releases = _github_api_json(url)
    except Exception as e:
        print(f"  WARNING: Could not fetch releases for {owner}/{base_repo}: {e}")
        return None

    # Find the latest release matching the major version prefix (e.g., "v4" matches "v4.3.1")
    major = tag_prefix.split(".")[0]  # "v4.3.1" -> "v4", "v0.35.0" -> "v0"
    if not major:
        major = tag_prefix

    now = now or datetime.now(timezone.utc)
    for tag in _candidate_tags(releases, major, now, f"{owner}/{base_repo}"):
        # Get the commit SHA for this tag
        tag_url = f"https://api.github.com/repos/{owner}/{base_repo}/git/ref/tags/{tag}"
        try:
            tag_data = _github_api_json(tag_url)
            sha = tag_data["object"]["sha"]
            # If it's an annotated tag, dereference to commit
            if tag_data["object"]["type"] == "tag":
                deref_url = tag_data["object"]["url"]
                deref_data = _github_api_json(deref_url)
                sha = deref_data["object"]["sha"]
            return {"tag": tag, "sha": sha}
        except Exception as e:
            print(f"  WARNING: Could not resolve tag {tag} for {owner}/{base_repo}: {e}")
            return None

    return None


def scan_workflows_for_unpinned() -> list[tuple[str, int, str]]:
    """Scan ``.github/workflows/*.yml`` for actions not pinned to a commit SHA.

    Returns a list of ``(filename, line_number, "action@ref")`` tuples, one per
    unpinned ``uses:`` reference. An empty list means every external action in
    every workflow file is SHA-pinned.
    """
    findings: list[tuple[str, int, str]] = []
    if not WORKFLOWS_DIR.is_dir():
        return findings

    for path in sorted(WORKFLOWS_DIR.glob("*.yml")) + sorted(WORKFLOWS_DIR.glob("*.yaml")):
        # Force UTF-8: Windows defaults to the active code page (cp1252)
        # which rejects the non-Latin1 chars maintainers sometimes add to
        # commit messages / step names. The files are committed as UTF-8
        # on every platform.
        text = path.read_text(encoding="utf-8")
        for match in WORKFLOW_USES_RE.finditer(text):
            action = match.group("action")
            ref = match.group("ref")
            # Local composite actions resolve to a path, never owner/repo@ref,
            # so the regex already excludes them. Anything reaching here is an
            # external action and must be pinned to a 40-hex commit SHA.
            if SHA_RE.match(ref):
                continue
            line_no = text.count("\n", 0, match.start()) + 1
            findings.append((path.name, line_no, f"{action}@{ref}"))
    return findings


def check_workflow_pins() -> int:
    """Fail (return 1) if any workflow file references an unpinned action."""
    print("Scanning .github/workflows/ for unpinned actions...\n")
    findings = scan_workflows_for_unpinned()
    if not findings:
        print("  All workflow actions are pinned to a commit SHA.\n")
        return 0

    print(f"  {len(findings)} unpinned action reference(s) found:")
    for filename, line_no, ref in findings:
        print(f"  UNPINNED  {filename}:{line_no}  {ref}")
    print(
        "\nEvery external action must be pinned to a full 40-char commit SHA "
        "(e.g. `uses: actions/checkout@<sha>  # v5.0.1`).\n"
    )
    return 1


def main() -> int:
    strict = "--strict" in sys.argv

    # Correctness gate (always blocking): no workflow file may reference an
    # action by floating tag/branch. This runs regardless of --strict because
    # an unpinned action is a security regression, not a staleness warning.
    workflow_rc = check_workflow_pins()

    source = TEMPLATES_PATH.read_text()
    entries = ENTRY_RE.findall(source)

    if not entries:
        print("ERROR: No PINNED_ACTIONS entries found in pipeline_templates.py")
        return 1

    stale = []
    print(f"Checking {len(entries)} pinned actions...\n")

    for owner, repo, tag, current_sha, pinned_version in entries:
        display = f"{owner}/{repo}@{tag}"
        latest = get_latest_release_sha(owner, repo, pinned_version)

        if latest is None:
            print(f"  ? {display:<55} (could not check)")
            continue

        if latest["sha"].startswith(current_sha) or current_sha.startswith(latest["sha"]):
            print(f"  OK {display:<54} {pinned_version} (current)")
        elif _release_key(latest["tag"]) < _release_key(pinned_version):
            # The pinned release is newer than any that may be proposed: it is still inside
            # its hold, or a pre-release. A pin is never moved back to an older release.
            print(f"  OK {display:<54} {pinned_version} (newer than the latest eligible)")
        else:
            stale.append((display, pinned_version, latest["tag"], latest["sha"]))
            print(f"  STALE {display:<51} pinned={pinned_version} latest={latest['tag']}")

    print()
    if stale:
        print(f"{len(stale)} action(s) are outdated:")
        for display, old_ver, new_ver, new_sha in stale:
            print(f"  {display}: {old_ver} -> {new_ver} ({new_sha[:12]})")
        print("\nUpdate PINNED_ACTIONS in fluid_build/forge/core/pipeline_systems/_base.py")
        stale_rc = 1 if strict else 0
    else:
        print("All pinned actions are up to date.")
        stale_rc = 0

    stale_images = check_image_pins(source)
    if stale_images:
        print(f"{len(stale_images)} image(s) moved:")
        for display, _old, new_digest in stale_images:
            print(f"  {display}: now sha256:{new_digest}")
        print(
            "\nUpdate PINNED_IMAGES in fluid_build/forge/core/pipeline_systems/_base.py "
            "(python:3.12-slim also in BOOTSTRAP_IMAGE, fluid_build/build_runners/dbt/runner.py)"
        )
        stale_rc = max(stale_rc, 1 if strict else 0)

    # An unpinned workflow action is always a hard failure; template staleness
    # is only fatal under --strict. The worse of the two wins.
    return max(workflow_rc, stale_rc)


if __name__ == "__main__":
    sys.exit(main())
