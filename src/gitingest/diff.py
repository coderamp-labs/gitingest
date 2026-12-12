"""Generate full-codebase digests with embedded full-context unified diffs."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import git

from gitingest.config import MAX_FILES, MAX_TOTAL_SIZE_BYTES
from gitingest.output_formatter import _create_summary_prefix, _format_token_count
from gitingest.schemas import FileSystemNode, FileSystemNodeType
from gitingest.schemas.filesystem import SEPARATOR
from gitingest.utils.file_utils import _decodes, _get_preferred_encodings
from gitingest.utils.ingestion_utils import _should_exclude, _should_include
from gitingest.utils.logging_config import get_logger

if TYPE_CHECKING:
    from gitingest.schemas import IngestionQuery

logger = get_logger(__name__)

# Full-file context for LLM-friendly unified diffs.
_FULL_CONTEXT_UNIFIED = "999999"
_NAME_STATUS_PATH_COLS = 2
_NAME_STATUS_RENAME_COLS = 3
_BLOB_SAMPLE_BYTES = 1024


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
    """Build a digest of ``diff_b`` with changed files as full-context unified diffs.

    By default this is a full-codebase snapshot at ``diff_b`` (same filtering as a normal
    ingest) with changed paths rendered as unified diffs instead of plain file bodies.
    Pass ``query.changed_only=True`` to emit only changed files.

    Parameters
    ----------
    query : IngestionQuery
        Parsed query with ``diff_a``, ``diff_b``, and filter settings populated.

    Returns
    -------
    tuple[str, str, str]
        Summary, directory tree, and concatenated file/diff content.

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
        extra={
            "slug": query.slug,
            "diff_a": query.diff_a,
            "diff_b": query.diff_b,
            "changed_only": query.changed_only,
        },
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

    changed_files, binary_paths = _list_changed_files(repo, diff_a, diff_b)
    changed_by_path = {
        item.path: item for item in changed_files if _should_include_changed_file(item, query)
    }
    deleted_items = [
        item
        for item in changed_files
        if item.status == DiffStatus.DELETED and _should_include_changed_file(item, query)
    ]

    if query.changed_only:
        summary, tree, content = _format_changed_only(
            repo,
            query,
            changed_by_path=changed_by_path,
            deleted_items=deleted_items,
            binary_paths=binary_paths,
            diff_a=diff_a,
            diff_b=diff_b,
        )
    else:
        summary, tree, content = _format_full_snapshot(
            repo,
            query,
            changed_by_path=changed_by_path,
            deleted_items=deleted_items,
            binary_paths=binary_paths,
            diff_a=diff_a,
            diff_b=diff_b,
        )

    logger.info(
        "Compare ingestion completed",
        extra={"slug": query.slug, "files_changed": len(changed_by_path)},
    )
    return summary, tree, content


def _format_full_snapshot(
    repo: git.Repo,
    query: IngestionQuery,
    *,
    changed_by_path: dict[str, ChangedFile],
    deleted_items: list[ChangedFile],
    binary_paths: set[str],
    diff_a: str,
    diff_b: str,
) -> tuple[str, str, str]:
    """Build a snapshot from ``diff_b``'s git tree and embed diffs for changed paths.

    Unchanged file contents are read via git (``ls-tree`` / blob lookup) so a dirty or
    differently-checked-out working tree cannot leak into the digest.
    """
    tree_paths = _list_commit_paths(repo, diff_b, query.subpath)
    included_paths: list[str] = []
    total_size = 0

    for rel_path in tree_paths:
        if not _should_include_path(rel_path, query):
            continue
        size = _blob_size(repo, diff_b, rel_path)
        if size is None:
            continue
        if size > query.max_file_size:
            logger.debug(
                "Skipping blob: exceeds max file size",
                extra={"path": rel_path, "size": size, "max_file_size": query.max_file_size},
            )
            continue
        if len(included_paths) >= MAX_FILES or total_size + size > MAX_TOTAL_SIZE_BYTES:
            logger.warning("Stopping snapshot: file or total size limit reached")
            break
        included_paths.append(rel_path)
        total_size += size

    root_node = _build_tree_from_paths(included_paths, query)

    subpath = query.subpath.strip("/")
    for item in sorted(deleted_items, key=lambda entry: entry.path):
        rel_path = item.path.replace("\\", "/")
        prefix = f"{subpath}/"
        nested = rel_path[len(prefix) :] if subpath and rel_path.startswith(prefix) else rel_path
        parts = PurePosixPath(nested).parts
        if not parts:
            continue
        parent = root_node
        for depth, part in enumerate(parts[:-1]):
            parent = _ensure_directory_child(parent, query, part, depth=depth + 1, root=root_node)
        parent.children.append(
            FileSystemNode(
                name=parts[-1],
                type=FileSystemNodeType.FILE,
                path_str=rel_path,
                path=query.local_path / rel_path,
                file_count=1,
                depth=parent.depth + 1,
            ),
        )
    _recount_snapshot(root_node)

    tree = "Directory structure:\n" + _create_compare_tree(
        query,
        node=root_node,
        changed_by_path=changed_by_path,
    )
    content = _gather_compare_contents(
        repo,
        query,
        node=root_node,
        changed_by_path=changed_by_path,
        binary_paths=binary_paths,
        diff_a=diff_a,
        diff_b=diff_b,
    )
    if content and not content.endswith("\n"):
        content += "\n"

    summary = _create_summary_prefix(query)
    summary += f"Files analyzed: {root_node.file_count}\n"
    summary += f"Files changed: {len(changed_by_path)}\n"
    token_estimate = _format_token_count(tree + content)
    if token_estimate:
        summary += f"\nEstimated tokens: {token_estimate}"
    return summary, tree, content


def _ensure_directory_child(
    parent: FileSystemNode,
    query: IngestionQuery,
    name: str,
    *,
    depth: int,
    root: FileSystemNode,
) -> FileSystemNode:
    """Return the directory child named ``name``, creating it when the parent was deleted too."""
    for child in parent.children:
        if child.type == FileSystemNodeType.DIRECTORY and child.name == name:
            return child
    if parent is root:
        base = query.subpath.strip("/")
    else:
        base = str(parent.path_str).replace("\\", "/")
    path_str = f"{base}/{name}" if base else name
    created = FileSystemNode(
        name=name,
        type=FileSystemNodeType.DIRECTORY,
        path_str=path_str,
        path=query.local_path / path_str,
        depth=depth,
    )
    parent.children.append(created)
    return created


def _recount_snapshot(node: FileSystemNode) -> int:
    """Recompute file and directory counts after inserting deleted paths."""
    if node.type != FileSystemNodeType.DIRECTORY:
        return node.file_count or 1
    total = sum(_recount_snapshot(child) for child in node.children)
    node.file_count = total
    node.dir_count = sum(1 + child.dir_count for child in node.children if child.type == FileSystemNodeType.DIRECTORY)
    node.sort_children()
    return total


def _format_changed_only(
    repo: git.Repo,
    query: IngestionQuery,
    *,
    changed_by_path: dict[str, ChangedFile],
    deleted_items: list[ChangedFile],
    binary_paths: set[str],
    diff_a: str,
    diff_b: str,
) -> tuple[str, str, str]:
    """Emit only changed files (no unchanged snapshot context)."""
    items = sorted(changed_by_path.values(), key=lambda entry: entry.path)
    # Ensure deleted entries are present even if somehow missing from the map values set.
    seen = {item.path for item in items}
    for item in deleted_items:
        if item.path not in seen:
            items.append(item)

    sections: list[str] = []
    tree_lines: list[str] = ["Changed files:", f"└── {query.slug}/"]

    if not items:
        tree_lines.append("    └── (no changed files)")
    else:
        for index, item in enumerate(items):
            is_last = index == len(items) - 1
            branch = "└── " if is_last else "├── "
            label = _status_label(item.status)
            display = item.path if not item.old_path else f"{item.old_path} → {item.path}"
            tree_lines.append(f"    {branch}{label} {display}")

            section = _format_changed_file(
                repo,
                query,
                item,
                binary_paths=binary_paths,
                diff_a=diff_a,
                diff_b=diff_b,
            )
            if section:
                sections.append(section)

    tree = "\n".join(tree_lines) + "\n"
    content = "\n".join(sections)
    if content and not content.endswith("\n"):
        content += "\n"

    summary = _create_summary_prefix(query)
    summary += f"Files changed: {len(items)}\n"
    token_estimate = _format_token_count(tree + content)
    if token_estimate:
        summary += f"\nEstimated tokens: {token_estimate}"
    return summary, tree, content


def _list_commit_paths(repo: git.Repo, ref: str, subpath: str) -> list[str]:
    """Return repo-relative file paths at ``ref`` via ``git ls-tree``."""
    args = ["-r", "--name-only", ref]
    cleaned = subpath.strip("/")
    if cleaned and cleaned != ".":
        args.extend(["--", cleaned])
    try:
        output = repo.git.ls_tree(*args)
    except git.GitCommandError as exc:
        logger.warning("Failed to list tree", extra={"ref": ref, "error": str(exc)})
        return []
    return [line.strip() for line in output.splitlines() if line.strip()]


def _strip_subpath_prefix(rel_path: str, subpath: str) -> str:
    """Return ``rel_path`` relative to ``subpath`` when nested under it."""
    cleaned = subpath.strip("/")
    if not cleaned or cleaned == ".":
        return rel_path
    prefix = f"{cleaned}/"
    if rel_path.startswith(prefix):
        return rel_path[len(prefix) :]
    return rel_path


def _build_tree_from_paths(paths: list[str], query: IngestionQuery) -> FileSystemNode:
    """Build a ``FileSystemNode`` directory tree from repo-relative paths."""
    subpath = query.subpath.strip("/")
    root_name = Path(subpath).name if subpath and subpath != "." else query.slug
    root_path_str = subpath if subpath and subpath != "." else ""
    root = FileSystemNode(
        name=root_name,
        type=FileSystemNodeType.DIRECTORY,
        path_str=root_path_str or query.slug,
        path=query.local_path / root_path_str if root_path_str else query.local_path,
    )

    dir_nodes: dict[str, FileSystemNode] = {"": root}

    for rel_path in sorted(paths):
        nested = _strip_subpath_prefix(rel_path, subpath)
        parts = PurePosixPath(nested).parts
        if not parts:
            continue
        parent_key = ""
        for depth, part in enumerate(parts[:-1]):
            child_key = "/".join(parts[: depth + 1])
            full_dir_path = f"{root_path_str}/{child_key}" if root_path_str else child_key
            if child_key not in dir_nodes:
                parent = dir_nodes[parent_key]
                child = FileSystemNode(
                    name=part,
                    type=FileSystemNodeType.DIRECTORY,
                    path_str=full_dir_path,
                    path=query.local_path / full_dir_path,
                    depth=depth + 1,
                )
                parent.children.append(child)
                dir_nodes[child_key] = child
            parent_key = child_key

        parent = dir_nodes[parent_key]
        parent.children.append(
            FileSystemNode(
                name=parts[-1],
                type=FileSystemNodeType.FILE,
                path_str=rel_path,
                path=query.local_path / rel_path,
                file_count=1,
                depth=len(parts),
            ),
        )

    def _recount(node: FileSystemNode) -> int:
        if node.type != FileSystemNodeType.DIRECTORY:
            return 1
        total = sum(_recount(child) for child in node.children)
        node.file_count = total
        node.dir_count = sum(
            1 + child.dir_count for child in node.children if child.type == FileSystemNodeType.DIRECTORY
        )
        node.sort_children()
        return total

    _recount(root)
    return root


def _create_compare_tree(
    query: IngestionQuery,
    *,
    node: FileSystemNode,
    changed_by_path: dict[str, ChangedFile],
    prefix: str = "",
    is_last: bool = True,
) -> str:
    """Build a directory tree, annotating changed paths with status labels."""
    if not node.name:
        node.name = query.slug

    current_prefix = "└── " if is_last else "├── "
    display_name = node.name
    if node.type == FileSystemNodeType.DIRECTORY:
        display_name += "/"
    else:
        rel = str(node.path_str).replace("\\", "/")
        changed = changed_by_path.get(rel)
        if changed:
            display_name = f"{_status_label(changed.status)} {display_name}"

    tree_str = f"{prefix}{current_prefix}{display_name}\n"

    if node.type == FileSystemNodeType.DIRECTORY and node.children:
        child_prefix = prefix + ("    " if is_last else "│   ")
        for index, child in enumerate(node.children):
            tree_str += _create_compare_tree(
                query,
                node=child,
                changed_by_path=changed_by_path,
                prefix=child_prefix,
                is_last=index == len(node.children) - 1,
            )
    return tree_str


def _gather_compare_contents(
    repo: git.Repo,
    query: IngestionQuery,
    *,
    node: FileSystemNode,
    changed_by_path: dict[str, ChangedFile],
    binary_paths: set[str],
    diff_a: str,
    diff_b: str,
) -> str:
    """Gather blob contents from ``diff_b`` for unchanged files and diffs for changed ones."""
    if node.type == FileSystemNodeType.DIRECTORY:
        return "\n".join(
            _gather_compare_contents(
                repo,
                query,
                node=child,
                changed_by_path=changed_by_path,
                binary_paths=binary_paths,
                diff_a=diff_a,
                diff_b=diff_b,
            )
            for child in node.children
        )

    rel = str(node.path_str).replace("\\", "/")
    changed = changed_by_path.get(rel)
    if changed:
        return _format_changed_file(
            repo,
            query,
            changed,
            binary_paths=binary_paths,
            diff_a=diff_a,
            diff_b=diff_b,
        )
    return _format_unchanged_blob(repo, diff_b, rel)


def _format_unchanged_blob(repo: git.Repo, ref: str, rel_path: str) -> str:
    """Format an unchanged file by reading its blob at ``ref``."""
    body = _read_blob_text(repo, ref, rel_path)
    return "\n".join(
        [
            SEPARATOR,
            f"FILE: {rel_path}",
            SEPARATOR,
            body,
            "",
        ],
    )


def _read_blob_text(repo: git.Repo, ref: str, rel_path: str) -> str:
    """Return decoded blob text at ``ref:rel_path``, or a placeholder on failure."""
    data = _read_blob_bytes(repo, ref, rel_path)
    if data is None:
        return "Error reading file"
    if data == b"":
        return "[Empty file]"
    sample = data[:_BLOB_SAMPLE_BYTES]
    if b"\0" in sample or not _decodes(sample, "utf-8"):
        return "[Binary file]"

    encoding = next(
        (enc for enc in _get_preferred_encodings() if _decodes(sample, encoding=enc)),
        None,
    )
    if encoding is None:
        return "Error: Unable to decode file with available encodings"
    try:
        return data.decode(encoding)
    except UnicodeDecodeError as exc:
        return f"Error reading file with {encoding!r}: {exc}"


def _read_blob_bytes(repo: git.Repo, ref: str, rel_path: str) -> bytes | None:
    """Return raw blob bytes at ``ref:rel_path``, or ``None`` if missing."""
    try:
        result = repo.git.cat_file("-p", f"{ref}:{rel_path}", stdout_as_string=False)
    except git.GitCommandError:
        return None
    if isinstance(result, bytes):
        return result
    if isinstance(result, str):
        return result.encode("utf-8", errors="surrogateescape")
    return None


def _blob_size(repo: git.Repo, ref: str, rel_path: str) -> int | None:
    """Return blob size in bytes, or ``None`` if the path cannot be resolved."""
    try:
        return int(repo.git.cat_file("-s", f"{ref}:{rel_path}").strip())
    except (git.GitCommandError, ValueError):
        return None


def _list_changed_files(repo: git.Repo, diff_a: str, diff_b: str) -> tuple[list[ChangedFile], set[str]]:
    """Return changed paths and a set of binary paths via name-status + one numstat."""
    name_status = repo.git.diff("--name-status", diff_a, diff_b)
    results: list[ChangedFile] = []

    for line in name_status.splitlines():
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

    binary_paths = _binary_paths_from_numstat(repo, diff_a, diff_b)
    return results, binary_paths


def _binary_paths_from_numstat(repo: git.Repo, diff_a: str, diff_b: str) -> set[str]:
    """Return paths git reports as binary via a single ``--numstat`` invocation."""
    binary_paths: set[str] = set()
    try:
        numstat = repo.git.diff("--numstat", diff_a, diff_b)
    except git.GitCommandError:
        return binary_paths

    for line in numstat.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3 or parts[0] != "-" or parts[1] != "-":
            continue
        path_field = parts[2]
        if " => " in path_field:
            old_path, new_path = path_field.split(" => ", 1)
            binary_paths.add(old_path)
            binary_paths.add(new_path)
        else:
            binary_paths.add(path_field)

    return binary_paths


def _should_include_changed_file(item: ChangedFile, query: IngestionQuery) -> bool:
    """Include a change if either the new or old path matches query filters."""
    candidates = [item.path]
    if item.old_path:
        candidates.append(item.old_path)
    return any(_should_include_path(path, query) for path in candidates)


def _should_include_path(rel_path: str, query: IngestionQuery) -> bool:
    """Apply include/exclude patterns to a repo-relative path."""
    path = query.local_path / rel_path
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
    binary_paths: set[str],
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

    if _is_oversized_or_binary(
        repo,
        item,
        binary_paths=binary_paths,
        diff_a=diff_a,
        diff_b=diff_b,
        max_file_size=query.max_file_size,
    ):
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
    binary_paths: set[str],
    diff_a: str,
    diff_b: str,
    max_file_size: int,
) -> bool:
    """Return ``True`` if either side of the change is binary or too large."""
    if item.path in binary_paths or (item.old_path and item.old_path in binary_paths):
        return True

    refs_and_paths: list[tuple[str, str]] = []
    if item.status != DiffStatus.ADDED:
        refs_and_paths.append((diff_a, item.old_path or item.path))
    if item.status != DiffStatus.DELETED:
        refs_and_paths.append((diff_b, item.path))

    return any(_blob_exceeds_size(repo, ref, path, max_file_size) for ref, path in refs_and_paths)


def _blob_exceeds_size(repo: git.Repo, ref: str, path: str, max_file_size: int) -> bool:
    """Return ``True`` if the blob at ``ref:path`` exceeds ``max_file_size``."""
    try:
        size = int(repo.git.cat_file("-s", f"{ref}:{path}").strip())
    except (git.GitCommandError, ValueError):
        return False
    return size > max_file_size
