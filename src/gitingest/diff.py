"""Generate full-context unified diffs between two git commits."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

import git

from gitingest.output_formatter import _create_summary_prefix, _format_token_count
from gitingest.schemas.filesystem import SEPARATOR
from gitingest.utils.ingestion_utils import _should_exclude, _should_include
from gitingest.utils.logging_config import get_logger

if TYPE_CHECKING:
    from gitingest.schemas import IngestionQuery

logger = get_logger(__name__)

# Full-file context for LLM-friendly unified diffs.
_FULL_CONTEXT_UNIFIED = "999999"
_NAME_STATUS_PATH_COLS = 2
_NAME_STATUS_RENAME_COLS = 3


class DiffStatus(str, Enum):
    """Classification of a changed path between two commits."""

    ADDED = "A"
    DELETED = "D"
    MODIFIED = "M"
    RENAMED = "R"
    COPIED = "C"
    TYPE_CHANGED = "T"


@dataclass(frozen=True)
class ChangedFile:
    """A single path changed between two commits."""

    status: DiffStatus
    path: str
    old_path: str | None = None


def ingest_diff(query: IngestionQuery) -> tuple[str, str, str]:
    """Build a digest of full-context diffs between ``query.diff_a`` and ``query.diff_b``.

    Parameters
    ----------
    query : IngestionQuery
        Parsed query with ``diff_a``, ``diff_b``, and filter settings populated.

    Returns
    -------
    tuple[str, str, str]
        Summary, changed-file tree, and concatenated diff content.

    Raises
    ------
    ValueError
        If compare refs are missing or the local path is not a git repository.

    """
    if not query.diff_a or not query.diff_b:
        msg = "Compare mode requires both diff_a and diff_b refs"
        raise ValueError(msg)

    logger.info(
        "Starting compare ingestion",
        extra={"slug": query.slug, "diff_a": query.diff_a, "diff_b": query.diff_b},
    )

    try:
        repo = git.Repo(str(query.local_path), search_parent_directories=True)
    except git.InvalidGitRepositoryError as exc:
        msg = f"Not a git repository: {query.local_path}"
        raise ValueError(msg) from exc

    diff_a = repo.git.rev_parse(query.diff_a)
    diff_b = repo.git.rev_parse(query.diff_b)
    query.diff_a = diff_a
    query.diff_b = diff_b
    query.commit = f"{diff_a}..{diff_b}"

    changed_files = _list_changed_files(repo, diff_a, diff_b)
    filtered = [item for item in changed_files if _should_include_path(item.path, query)]

    sections: list[str] = []
    tree_lines: list[str] = ["Changed files:", f"└── {query.slug}/"]

    for index, item in enumerate(filtered):
        is_last = index == len(filtered) - 1
        branch = "└── " if is_last else "├── "
        label = _status_label(item.status)
        display = item.path if not item.old_path else f"{item.old_path} → {item.path}"
        tree_lines.append(f"    {branch}{label} {display}")

        section = _format_changed_file(repo, query, item, diff_a=diff_a, diff_b=diff_b)
        if section:
            sections.append(section)

    tree = "\n".join(tree_lines) + "\n"
    content = "\n".join(sections)
    if content and not content.endswith("\n"):
        content += "\n"

    summary = _create_summary_prefix(query)
    summary += f"Files changed: {len(filtered)}\n"

    token_estimate = _format_token_count(tree + content)
    if token_estimate:
        summary += f"\nEstimated tokens: {token_estimate}"

    logger.info(
        "Compare ingestion completed",
        extra={"slug": query.slug, "files_changed": len(filtered)},
    )
    return summary, tree, content


def _list_changed_files(repo: git.Repo, diff_a: str, diff_b: str) -> list[ChangedFile]:
    """Return changed paths classified via ``git diff --name-status``."""
    output = repo.git.diff("--name-status", diff_a, diff_b)
    results: list[ChangedFile] = []

    for line in output.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status_code = parts[0]
        status_letter = status_code[0]
        try:
            status = DiffStatus(status_letter)
        except ValueError:
            status = DiffStatus.MODIFIED

        if status in {DiffStatus.RENAMED, DiffStatus.COPIED} and len(parts) >= _NAME_STATUS_RENAME_COLS:
            results.append(ChangedFile(status=status, path=parts[2], old_path=parts[1]))
        elif len(parts) >= _NAME_STATUS_PATH_COLS:
            results.append(ChangedFile(status=status, path=parts[1]))

    return results


def _should_include_path(rel_path: str, query: IngestionQuery) -> bool:
    """Apply include/exclude patterns to a repo-relative path."""
    path = query.local_path / rel_path
    # Pattern helpers expect paths under local_path; for deleted files the path may not exist.
    if query.include_patterns and not _should_include(path, query.local_path, query.include_patterns):
        return False
    if query.ignore_patterns and _should_exclude(path, query.local_path, query.ignore_patterns):
        return False

    subpath = query.subpath.strip("/")
    if subpath and subpath != ".":
        return rel_path == subpath or rel_path.startswith(f"{subpath}/")
    return True


def _status_label(status: DiffStatus) -> str:
    """Return a human-readable status marker."""
    mapping = {
        DiffStatus.ADDED: "[ADDED]",
        DiffStatus.DELETED: "[DELETED]",
        DiffStatus.MODIFIED: "[MODIFIED]",
        DiffStatus.RENAMED: "[RENAMED]",
        DiffStatus.COPIED: "[COPIED]",
        DiffStatus.TYPE_CHANGED: "[TYPE_CHANGED]",
    }
    return mapping.get(status, "[MODIFIED]")


def _format_changed_file(
    repo: git.Repo,
    query: IngestionQuery,
    item: ChangedFile,
    *,
    diff_a: str,
    diff_b: str,
) -> str:
    """Format one changed file as a labeled full-context unified diff section."""
    label = _status_label(item.status)
    header_path = item.path if not item.old_path else f"{item.old_path} → {item.path}"

    if item.status == DiffStatus.DELETED and query.omit_deleted:
        return "\n".join(
            [
                SEPARATOR,
                f"{label} FILE: {header_path}",
                SEPARATOR,
                "[Deleted file contents omitted]",
                "",
            ],
        )

    if _is_oversized_or_binary(repo, item, diff_a=diff_a, diff_b=diff_b, max_file_size=query.max_file_size):
        return "\n".join(
            [
                SEPARATOR,
                f"{label} FILE: {header_path}",
                SEPARATOR,
                "[Skipped: binary or exceeds size limit]",
                "",
            ],
        )

    try:
        # Prefer the path that exists on the side being diffed.
        path_args = [item.path]
        if item.old_path:
            path_args = [item.old_path, item.path]
        diff_text = repo.git.diff(f"-U{_FULL_CONTEXT_UNIFIED}", diff_a, diff_b, "--", *path_args)
    except git.GitCommandError as exc:
        logger.warning("Failed to diff file", extra={"path": item.path, "error": str(exc)})
        return "\n".join(
            [
                SEPARATOR,
                f"{label} FILE: {header_path}",
                SEPARATOR,
                f"[Error generating diff: {exc}]",
                "",
            ],
        )

    if not diff_text.strip():
        return ""

    return "\n".join(
        [
            SEPARATOR,
            f"{label} FILE: {header_path}",
            SEPARATOR,
            diff_text.rstrip(),
            "",
        ],
    )


def _is_oversized_or_binary(
    repo: git.Repo,
    item: ChangedFile,
    *,
    diff_a: str,
    diff_b: str,
    max_file_size: int,
) -> bool:
    """Return ``True`` if either side of the change is binary or too large."""
    if _is_binary_diff(repo, diff_a, diff_b, item.path):
        return True

    refs_and_paths: list[tuple[str, str]] = []
    if item.status != DiffStatus.ADDED:
        refs_and_paths.append((diff_a, item.old_path or item.path))
    if item.status != DiffStatus.DELETED:
        refs_and_paths.append((diff_b, item.path))

    return any(_blob_exceeds_size(repo, ref, path, max_file_size) for ref, path in refs_and_paths)


def _is_binary_diff(repo: git.Repo, diff_a: str, diff_b: str, path: str) -> bool:
    """Return ``True`` when git reports a binary change for ``path``."""
    try:
        probe = repo.git.diff("--numstat", diff_a, diff_b, "--", path)
    except git.GitCommandError:
        return False
    # Binary files are reported as "-\t-\tpath"
    return probe.strip().startswith("-\t-")


def _blob_exceeds_size(repo: git.Repo, ref: str, path: str, max_file_size: int) -> bool:
    """Return ``True`` if the blob at ``ref:path`` exceeds ``max_file_size``."""
    try:
        size = int(repo.git.cat_file("-s", f"{ref}:{path}").strip())
    except (git.GitCommandError, ValueError):
        return False
    return size > max_file_size
