"""Automatically sync Home Assistant add-on versions and source commits from upstream repos."""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

APPS = [
    {
        "slug": "eero_dashboard",
        "source_repo": "Gamerz32/Dashboard_EERO-HA",
        "branch": "main",
        "version_files": [
            ("homeassistant_app/eero_dashboard/config.yaml", r'(?m)^version:\s*["\']?([^"\'\r\n]+)["\']?'),
            ("app/__init__.py", r'__version__\s*=\s*["\']([^"\']+)["\']'),
        ],
        "sync_files": [
            ("homeassistant_app/eero_dashboard/config.yaml", "eero_dashboard/config.yaml"),
            ("homeassistant_app/eero_dashboard/translations/en.yaml", "eero_dashboard/translations/en.yaml"),
            ("homeassistant_app/eero_dashboard/translations/it.yaml", "eero_dashboard/translations/it.yaml"),
        ],
    },
    {
        "slug": "game_server_manager",
        "source_repo": "Gamerz32/Game-Server-Manager-HA",
        "branch": "main",
        "version_files": [
            ("config.yaml", r'(?m)^version:\s*["\']?([^"\'\r\n]+)["\']?'),
            ("VERSION", r'^\s*([0-9]+(?:\.[0-9]+)*)\s*$'),
        ],
        "sync_files": [],
    },
]


def _github_headers(accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {
        "Accept": accept,
        "User-Agent": "Gamerz32-HA-Apps-Sync",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _fetch_text(url: str, accept: str = "application/vnd.github+json") -> str | None:
    req = urllib.request.Request(url, headers=_github_headers(accept))
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def get_latest_commit_sha(repo: str, branch: str) -> str:
    body = _fetch_text(f"https://api.github.com/repos/{repo}/commits/{branch}")
    if not body:
        raise RuntimeError(f"Could not fetch latest commit for {repo}@{branch}")
    data = json.loads(body)
    sha = str(data.get("sha", "")).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError(f"Unexpected commit SHA for {repo}@{branch}: {sha!r}")
    return sha


def fetch_raw_file(repo: str, ref: str, path: str) -> str | None:
    return _fetch_text(
        f"https://api.github.com/repos/{repo}/contents/{path}?ref={ref}",
        accept="application/vnd.github.raw",
    )


def parse_version_tuple(version: str) -> tuple[int, ...]:
    parts = [int(p) for p in re.findall(r"\d+", version)]
    return tuple(parts) if parts else (0,)


def next_version(current: str, upstream: str | None) -> str:
    """Choose the next add-on version when a source commit changes.

    - If upstream declares a strictly newer version, adopt it directly.
    - Otherwise, increment the version so Home Assistant always detects the update:
      * 3-part versions with no upstream version (e.g. 3.0.4) bump patch -> 3.0.5
      * Same upstream version (e.g. hotfix on 1.7.1) bumps 4th component -> 1.7.1.1 -> 1.7.1.2
    """
    cur_tuple = parse_version_tuple(current)
    if upstream:
        up_tuple = parse_version_tuple(upstream)
        if up_tuple > cur_tuple:
            return upstream
        # Same base upstream version but new commit: bump 4th numeric segment
        base = up_tuple[:3]
        if cur_tuple[:3] == base and len(cur_tuple) >= 4:
            return ".".join(str(x) for x in (*base, cur_tuple[3] + 1))
        return ".".join(str(x) for x in (*base, 1))

    # No explicit upstream version file: bump the last numeric segment (e.g. 3.0.4 -> 3.0.5)
    bumped = list(cur_tuple)
    bumped[-1] += 1
    return ".".join(str(x) for x in bumped)


def read_config_version(config_path: Path) -> str:
    text = config_path.read_text(encoding="utf-8")
    match = re.search(r'(?m)^version:\s*["\']?([^"\'\r\n]+)["\']?', text)
    if not match:
        raise RuntimeError(f"No version field found in {config_path}")
    return match.group(1).strip()


def read_dockerfile_commit(dockerfile_path: Path) -> str:
    text = dockerfile_path.read_text(encoding="utf-8")
    match = re.search(r'(?m)^ARG\s+SOURCE_COMMIT=([0-9a-f]+)\s*$', text)
    return match.group(1).strip() if match else ""


def update_config_version(config_path: Path, new_version: str) -> None:
    text = config_path.read_text(encoding="utf-8")
    updated, count = re.subn(
        r'(?m)^(version:\s*)["\']?[^"\'\r\n]+["\']?',
        rf'\g<1>"{new_version}"',
        text,
        count=1,
    )
    if count != 1:
        raise RuntimeError(f"Failed to update version in {config_path}")
    config_path.write_text(updated, encoding="utf-8")


def update_dockerfile(dockerfile_path: Path, new_commit: str, new_version: str) -> None:
    text = dockerfile_path.read_text(encoding="utf-8")
    updated, commit_count = re.subn(
        r'(?m)^(ARG\s+SOURCE_COMMIT=).*$',
        rf'\g<1>{new_commit}',
        text,
        count=1,
    )
    if commit_count != 1:
        raise RuntimeError(f"Failed to update SOURCE_COMMIT in {dockerfile_path}")
    updated, ver_count = re.subn(
        r'(?m)^(ARG\s+APP_VERSION=).*$',
        rf'\g<1>{new_version}',
        updated,
        count=1,
    )
    if ver_count != 1:
        raise RuntimeError(f"Failed to update APP_VERSION in {dockerfile_path}")
    dockerfile_path.write_text(updated, encoding="utf-8")


def sync_app(app: dict[str, Any]) -> str | None:
    slug = app["slug"]
    repo = app["source_repo"]
    branch = app["branch"]

    config_path = REPO_ROOT / slug / "config.yaml"
    dockerfile_path = REPO_ROOT / slug / "Dockerfile"

    current_version = read_config_version(config_path)
    current_commit = read_dockerfile_commit(dockerfile_path)
    latest_commit = get_latest_commit_sha(repo, branch)

    upstream_version: str | None = None
    for rel_path, pattern in app["version_files"]:
        raw = fetch_raw_file(repo, latest_commit, rel_path)
        if raw is not None:
            match = re.search(pattern, raw)
            if match:
                upstream_version = match.group(1).strip()
                break

    version_is_newer = bool(
        upstream_version and parse_version_tuple(upstream_version) > parse_version_tuple(current_version)
    )
    if latest_commit == current_commit and not version_is_newer:
        print(f"[{slug}] Already up to date ({current_version} @ {current_commit[:7]})")
        return None

    target_version = next_version(current_version, upstream_version)

    for src_rel, dst_rel in app["sync_files"]:
        raw = fetch_raw_file(repo, latest_commit, src_rel)
        if raw is not None:
            dst_path = REPO_ROOT / dst_rel
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            dst_path.write_text(raw, encoding="utf-8")

    update_config_version(config_path, target_version)
    update_dockerfile(dockerfile_path, latest_commit, target_version)

    summary = f"{slug} {target_version} ({latest_commit[:7]})"
    print(f"[{slug}] Updated {current_version} -> {target_version} ({latest_commit[:7]})")
    return summary


def main() -> int:
    updates: list[str] = []
    for app in APPS:
        result = sync_app(app)
        if result:
            updates.append(result)

    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as out:
            out.write(f"updated={'true' if updates else 'false'}\n")
            out.write(f"summary={', '.join(updates)}\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
