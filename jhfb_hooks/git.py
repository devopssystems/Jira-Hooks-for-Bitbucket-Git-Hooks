"""Git helper functions for reading commits, branch names, and author info."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

ZERO_SHA = "0000000000000000000000000000000000000000"

# Most file paths sent in one request, summed over all commits; the endpoint rejects more.
MAX_CHANGED_FILES = 5000

# A commit id in the output of ``git diff-tree --stdin`` (SHA-1 or SHA-256).
_COMMIT_ID_PATTERN = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
# A status in ``--name-status`` output, such as ``M``, ``D``, or ``R100``.
_FILE_STATUS_PATTERN = re.compile(r"^[ACDMRTUX][0-9]*$")

# Field separator (ASCII unit-separator) and record separator used in git log output.
_FIELD_SEP = "\x1f"
_RECORD_SEP = "\x1e"


@dataclass(frozen=True)
class CommitInfo:
    """Represents a single git commit relevant for Process Guardian validation."""

    hash: str
    message: str
    author_display_name: str
    files: tuple[str, ...] | None = None
    """Paths the commit changes; ``None`` if unknown, which the endpoint treats as "not sent"."""

    def to_dict(self) -> dict[str, object]:
        """Return the dict representation expected by the endpoint payload."""
        data: dict[str, object] = {
            "hash": self.hash,
            "message": self.message,
            "authorDisplayName": self.author_display_name,
        }
        if self.files is not None:
            data["files"] = list(self.files)
        return data


def get_commits_for_range(range_spec: str) -> list[CommitInfo]:
    """Return all commits covered by *range_spec*.

    *range_spec* can be:
    - A revision range such as ``"abc123..def456"`` (commits between two SHAs)
    - A single SHA (only that commit)

    Multi-line commit messages are handled correctly.
    """
    result = subprocess.run(
        [
            "git", "log",
            f"--format=%H{_FIELD_SEP}%B{_FIELD_SEP}%aN{_RECORD_SEP}",
            range_spec,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return []

    commits: list[CommitInfo] = []
    for record in result.stdout.split(_RECORD_SEP):
        record = record.strip()
        if not record:
            continue
        parts = record.split(_FIELD_SEP, 2)
        if len(parts) == 3:
            commits.append(
                CommitInfo(
                    hash=parts[0].strip(),
                    message=parts[1].strip(),
                    author_display_name=parts[2].strip(),
                )
            )
    return commits


def get_commits_not_on_remotes(revision: str = "HEAD") -> list[CommitInfo]:
    """Return commits reachable from *revision* that are not on any remote ref."""
    result = subprocess.run(
        [
            "git", "log",
            f"--format=%H{_FIELD_SEP}%B{_FIELD_SEP}%aN{_RECORD_SEP}",
            revision,
            "--not",
            "--remotes",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return []

    commits: list[CommitInfo] = []
    for record in result.stdout.split(_RECORD_SEP):
        record = record.strip()
        if not record:
            continue
        parts = record.split(_FIELD_SEP, 2)
        if len(parts) == 3:
            commits.append(
                CommitInfo(
                    hash=parts[0].strip(),
                    message=parts[1].strip(),
                    author_display_name=parts[2].strip(),
                )
            )
    return commits


def get_current_branch() -> str:
    """Return the short branch name of HEAD, or an empty string on detached HEAD."""
    result = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def get_author() -> str:
    """Return the configured ``user.name`` from git config, or an empty string."""
    result = subprocess.run(
        ["git", "config", "user.name"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def abbrev_ref(ref: str) -> str:
    """Resolve a full git ref (e.g. ``refs/heads/main``) to its short name."""
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", ref],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def read_commit_message(path: Path) -> str:
    """Read the commit message from *path*, stripping trailing whitespace."""
    return path.read_text(encoding="utf-8").rstrip()


def parse_name_status(output: str) -> dict[str, list[str]] | None:
    """Parse the ``--name-status -z`` output of ``git diff`` or ``git diff-tree --stdin``.

    Returns the changed paths per commit id; paths before the first commit id,
    as in ``git diff --cached``, are listed under the key ``""``. For a renamed
    file the old and the new path are listed, for a copied file the new path.
    Returns ``None`` if the output has an unexpected format.
    """
    files: dict[str, list[str]] = {}
    current = ""
    tokens = output.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _FILE_STATUS_PATTERN.match(token):
            path_count = 2 if token[0] in "RC" else 1
            paths = tokens[index + 1:index + 1 + path_count]
            if len(paths) != path_count or "" in paths:
                return None
            files.setdefault(current, []).extend(paths if token[0] != "C" else paths[1:])
            index += 1 + path_count
        elif _COMMIT_ID_PATTERN.match(token):
            current = token
            files.setdefault(current, [])
            index += 1
        else:
            return None
    return files


def get_files_for_commits(hashes: list[str]) -> dict[str, list[str]] | None:
    """Return the paths each commit changes, compared with its first parent.

    Merge commits and empty commits get an empty list. Returns ``None`` if git
    fails, its output cannot be read, or a commit is missing from it; then the
    changed files are unknown, never assumed to be empty.
    """
    if not hashes:
        return {}
    # --always prints every commit id, also without changes, so that a commit git cannot read is detected as missing.
    result = subprocess.run(
        ["git", "diff-tree", "--stdin", "--always", "-r", "-M", "--name-status", "-z", "--root"],
        input="\n".join(hashes) + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    files = parse_name_status(result.stdout)
    if files is None or any(commit_hash not in files for commit_hash in hashes):
        return None
    return {commit_hash: files[commit_hash] for commit_hash in hashes}


def get_staged_files() -> list[str] | None:
    """Return the paths staged for the commit being created, or ``None`` if git fails."""
    result = subprocess.run(
        ["git", "diff", "--cached", "--name-status", "-M", "-z"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    files = parse_name_status(result.stdout)
    return None if files is None else files.get("", [])


def with_changed_files(commits: list[CommitInfo], files_by_hash: dict[str, list[str]] | None) -> list[CommitInfo]:
    """Attach the changed paths to *commits*.

    The commits stay without files, so that the endpoint treats the changed
    files as unknown and executes rules with a changed files condition, if the
    paths are unknown or exceed ``MAX_CHANGED_FILES`` in total.
    """
    if files_by_hash is None:
        return commits
    if sum(len(files_by_hash.get(commit.hash, [])) for commit in commits) > MAX_CHANGED_FILES:
        return commits
    return [replace(commit, files=tuple(files_by_hash.get(commit.hash, []))) for commit in commits]


def is_rebase_in_progress() -> bool:
    """Return ``True`` while a rebase runs or is stopped, for example at a conflict.

    Git keeps the state of a rebase in ``rebase-merge`` (merge backend) or ``rebase-apply`` (apply backend) inside
    the Git directory; both are removed when the rebase ends.
    """
    for state_directory in ("rebase-merge", "rebase-apply"):
        result = subprocess.run(
            ["git", "rev-parse", "--git-path", state_directory],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0 and Path(result.stdout.strip()).is_dir():
            return True
    return False
