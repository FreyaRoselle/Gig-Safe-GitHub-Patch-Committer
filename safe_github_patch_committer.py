"""
Safe GitHub Patch Committer

A reusable GitHub Contents API component extracted from AutoPentest Studio.
It commits a pre-approved full-file patch to a NEW isolated branch only after
verifying that the source file has not changed since the patch was generated.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass
from typing import Dict
from urllib.parse import quote

import requests


@dataclass(frozen=True)
class PatchProposal:
    title: str
    target_file: str
    patched_content: str
    expected_sha256: str


class GitHubPatchError(RuntimeError):
    """Raised when the safe patch workflow cannot complete."""


def parse_github_repository(repository_url: str) -> tuple[str, str]:
    match = re.match(
        r"^https?://github\.com/"
        r"([A-Za-z0-9_.-]+)/"
        r"([A-Za-z0-9_.-]+?)(?:\.git)?/?$",
        (repository_url or "").strip(),
        re.I,
    )
    if not match:
        raise GitHubPatchError(
            "Only standard GitHub HTTPS repository URLs are supported."
        )
    return match.group(1), match.group(2)


def sha256_text(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _headers(token: str) -> Dict[str, str]:
    if not token:
        raise GitHubPatchError("A GitHub write token is required.")
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Safe-GitHub-Patch-Committer",
    }


def _raise_github(response: requests.Response, action: str) -> None:
    if 200 <= response.status_code < 300:
        return

    detail = ""
    try:
        detail = response.json().get("message", "")
    except Exception:
        detail = (response.text or "")[:300]

    raise GitHubPatchError(
        f"GitHub could not {action}: "
        f"HTTP {response.status_code} {detail}".strip()
    )


def commit_patch_to_isolated_branch(
    *,
    repository_url: str,
    base_branch: str,
    token: str,
    proposal: PatchProposal,
    branch_name: str,
) -> Dict[str, str]:
    """
    Commit an approved patch to an isolated GitHub branch.

    Safety properties:
    - never writes directly to base_branch
    - creates the patch branch from the current base branch
    - verifies SHA-256 of the target file before writing
    - refuses to reuse a dirty/diverged branch
    """
    if not base_branch.strip():
        raise GitHubPatchError("base_branch is required.")
    if not branch_name.strip():
        raise GitHubPatchError("branch_name is required.")
    if branch_name.strip() == base_branch.strip():
        raise GitHubPatchError(
            "The patch branch must be different from the base branch."
        )

    owner, repo = parse_github_repository(repository_url)
    headers = _headers(token)
    api = f"https://api.github.com/repos/{quote(owner)}/{quote(repo)}"

    # 1. Resolve the exact base commit.
    base_ref = requests.get(
        f"{api}/git/ref/heads/{quote(base_branch, safe='')}",
        headers=headers,
        timeout=15,
    )
    _raise_github(base_ref, "read base branch")
    base_sha = base_ref.json()["object"]["sha"]

    # 2. Create an isolated branch.
    create = requests.post(
        f"{api}/git/refs",
        headers=headers,
        json={
            "ref": f"refs/heads/{branch_name}",
            "sha": base_sha,
        },
        timeout=15,
    )

    if create.status_code == 422:
        # A 422 is not automatically trusted. Confirm the branch really exists
        # and still points at the untouched base commit.
        existing = requests.get(
            f"{api}/git/ref/heads/{quote(branch_name, safe='')}",
            headers=headers,
            timeout=15,
        )
        _raise_github(existing, "verify existing patch branch")
        existing_sha = existing.json()["object"]["sha"]
        if existing_sha != base_sha:
            raise GitHubPatchError(
                "The requested patch branch already exists and is not clean. "
                "Use a new branch name."
            )
    else:
        _raise_github(create, "create patch branch")

    # 3. Read the target file from the patch branch.
    file_url = f"{api}/contents/{quote(proposal.target_file, safe='/')}"
    current = requests.get(
        file_url,
        headers=headers,
        params={"ref": branch_name},
        timeout=15,
    )
    _raise_github(current, "read target file")
    payload = current.json()

    if payload.get("encoding") != "base64" or not payload.get("content"):
        raise GitHubPatchError(
            "GitHub did not return the target file as base64 content."
        )

    try:
        raw = base64.b64decode(payload["content"]).decode("utf-8")
    except Exception as exc:
        raise GitHubPatchError(
            "The target file could not be decoded as UTF-8 text."
        ) from exc

    # 4. Stale-source protection.
    actual_hash = sha256_text(raw)
    if actual_hash != proposal.expected_sha256:
        raise GitHubPatchError(
            "The repository file changed after the patch was generated. "
            "Regenerate/review the patch before committing."
        )

    # 5. Commit the already-approved replacement content to the isolated branch.
    update = requests.put(
        file_url,
        headers=headers,
        json={
            "message": proposal.title,
            "content": base64.b64encode(
                proposal.patched_content.encode("utf-8")
            ).decode("ascii"),
            "sha": payload["sha"],
            "branch": branch_name,
        },
        timeout=20,
    )
    _raise_github(update, "commit approved patch")

    result = update.json()
    return {
        "branch": branch_name,
        "commit_url": str(
            result.get("commit", {}).get("html_url", "")
        ),
        "commit_sha": str(
            result.get("commit", {}).get("sha", "")
        ),
    }
