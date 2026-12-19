"""Generate full-codebase digests with embedded full-context unified diffs."""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import git

from gitingest.config import MAX_FILES, MAX_TOTAL_SIZE_BYTES
from gitingest.ingestion import _process_node
from gitingest.output_formatter import _create_summary_prefix, _digest_preamble, _format_token_count
from gitingest.schemas import DiffTarget, FileSystemNode, FileSystemNodeType, FileSystemStats
from gitingest.schemas.filesystem import SEPARATOR
from gitingest.utils.compat_func import readlink
from gitingest.utils.exceptions import InvalidNotebookError
from gitingest.utils.file_utils import _decodes, _get_preferred_encodings
from gitingest.utils.ingestion_utils import _should_exclude, _should_include
from gitingest.utils.logging_config import get_logger
from gitingest.utils.notebook import process_notebook_text

if TYPE_CHECKING:
    from gitingest.schemas import IngestionQuery

logger = get_logger(__name__)

# Full-file context for LLM-friendly unified diffs.
_FULL_CONTEXT_UNIFIED = "999999"
_NAME_STATUS_PATH_COLS = 2
_NAME_STATUS_RENAME_COLS = 3
_NUMSTAT_MIN_COLS = 3
_BLOB_SAMPLE_BYTES = 1024
_SYMLINK_MODE = "120000"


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
    """Build a digest of the compare target with changed files as full-context unified diffs.

    By default this is a full-codebase snapshot at the compare target (commit tree, working
    tree, or index) with changed paths rendered as unified diffs instead of plain file bodies.
    Pass ``query.changed_only=True`` to emit only changed files.

    Parameters
    ----------
    query : IngestionQuery
        Parsed query with ``diff_a``, ``diff_target``, and filter settings populated.

    Returns
    -------
    tuple[str, str, str]
        Summary, directory tree, and concatenated file/diff content.

    Raises
    ------
    ValueError
        If compare refs are missing, the target is invalid for a remote URL, or the local
        path is not a git repository.

    """
    if not query.diff_a:
        msg = "Compare mode requires a base ref (diff_a)"
        raise ValueError(msg)

    target = query.diff_target
    if target is None and query.diff_b:
        target = DiffTarget.COMMIT
        query.diff_target = target
    if target is None:
        msg = "Compare mode requires diff_target (commit, worktree, or index)"
        raise ValueError(msg)
    if target == DiffTarget.COMMIT and not query.diff_b:
        msg = "Commit compare requires both diff_a and diff_b refs"
        raise ValueError(msg)
    if target in {DiffTarget.WORKTREE, DiffTarget.INDEX} and query.url:
        msg = (
            "Working-tree and staged (--cached) compares require a local repository; "
            "remote URLs have no working tree or index"
        )
        raise ValueError(msg)
    _require_commit_range_for_include_commits(query)

    logger.info(
        "Starting compare ingestion",
        extra={
            "slug": query.slug,
            "diff_a": query.diff_a,
            "diff_b": query.diff_b,
            "diff_target": target.value,
            "changed_only": query.changed_only,
        },
    )

    try:
        repo = git.Repo(str(query.local_path), search_parent_directories=True)
    except git.InvalidGitRepositoryError as exc:
        msg = f"Not a git repository: {query.local_path}"
        raise ValueError(msg) from exc

    diff_a = repo.git.rev_parse(query.diff_a)
    query.diff_a = diff_a
    if target == DiffTarget.COMMIT:
        diff_b = repo.git.rev_parse(query.diff_b)
        query.diff_b = diff_b
        query.commit = f"{diff_a}..{diff_b}"
    elif target == DiffTarget.WORKTREE:
        query.diff_b = None
        query.commit = f"{diff_a}..WORKTREE"
    else:
        query.diff_b = None
        query.commit = f"{diff_a}..INDEX"

    changed_files, binary_paths = _list_changed_files(repo, query)
    changed_by_path = {item.path: item for item in changed_files if _should_include_changed_file(item, query)}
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
        )
    else:
        summary, tree, content = _format_full_snapshot(
            repo,
            query,
            changed_by_path=changed_by_path,
            deleted_items=deleted_items,
            binary_paths=binary_paths,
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
) -> tuple[str, str, str]:
    """Build a snapshot from the compare target and embed diffs for changed paths."""
    root_node = _build_snapshot_root(repo, query)
    _append_deleted_nodes(root_node, query, deleted_items)

    tree = _digest_preamble(query) + "Directory structure:\n" + _create_compare_tree(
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
    )
    if content and not content.endswith("\n"):
        content += "\n"
    content = _append_commit_log(repo, query, content)

    summary = _create_summary_prefix(query)
    summary += f"Files analyzed: {root_node.file_count}\n"
    summary += f"Files changed: {len(changed_by_path)}\n"
    token_estimate = _format_token_count(tree + content)
    if token_estimate:
        summary += f"\nEstimated tokens: {token_estimate}"
    return summary, tree, content


def _build_snapshot_root(repo: git.Repo, query: IngestionQuery) -> FileSystemNode:
    """Build the snapshot directory tree for the active compare target."""
    if query.diff_target == DiffTarget.WORKTREE:
        return _build_worktree_root(query)

    if query.diff_target == DiffTarget.COMMIT and query.diff_b:
        tree_entries = _list_commit_entries(repo, query.diff_b, query.subpath)
    else:
        tree_entries = _list_index_entries(repo, query.subpath)

    included_paths: list[str] = []
    symlink_targets: dict[str, str] = {}
    total_size = 0
    for rel_path, is_symlink in tree_entries:
        if not _should_include_path(rel_path, query):
            continue
        size = _target_file_size(repo, query, rel_path)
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
        if is_symlink:
            symlink_targets[rel_path] = _read_symlink_target(repo, query, rel_path)

    return _build_tree_from_paths(included_paths, query, symlink_targets=symlink_targets)


def _append_deleted_nodes(
    root_node: FileSystemNode,
    query: IngestionQuery,
    deleted_items: list[ChangedFile],
) -> None:
    """Insert deleted paths under their parent directories in the snapshot tree."""
    existing = _collect_file_paths(root_node)
    subpath = query.subpath.strip("/")
    for item in sorted(deleted_items, key=lambda entry: entry.path):
        rel_path = item.path.replace("\\", "/")
        if rel_path in existing:
            continue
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


def _build_worktree_root(query: IngestionQuery) -> FileSystemNode:
    """Walk the working tree on disk (same filters as a normal local ingest)."""
    path = query.local_path
    subpath = query.subpath.strip("/")
    if subpath and subpath != ".":
        path = path / subpath

    root_node = FileSystemNode(
        name=path.name if path != query.local_path else query.slug,
        type=FileSystemNodeType.DIRECTORY,
        path_str=str(path.relative_to(query.local_path)) if path != query.local_path else query.slug,
        path=path,
    )
    stats = FileSystemStats()
    _process_node(node=root_node, query=query, stats=stats)
    return root_node


def _collect_file_paths(node: FileSystemNode) -> set[str]:
    """Return all file and symlink path_str values under ``node``."""
    if node.type != FileSystemNodeType.DIRECTORY:
        return {str(node.path_str).replace("\\", "/")}
    paths: set[str] = set()
    for child in node.children:
        paths.update(_collect_file_paths(child))
    return paths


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
            )
            if section:
                sections.append(section)

    tree = _digest_preamble(query) + "\n".join(tree_lines) + "\n"
    content = "\n".join(sections)
    if content and not content.endswith("\n"):
        content += "\n"
    content = _append_commit_log(repo, query, content)

    summary = _create_summary_prefix(query)
    summary += f"Files changed: {len(items)}\n"
    token_estimate = _format_token_count(tree + content)
    if token_estimate:
        summary += f"\nEstimated tokens: {token_estimate}"
    return summary, tree, content


def _list_commit_entries(repo: git.Repo, ref: str, subpath: str) -> list[tuple[str, bool]]:
    """Return ``(path, is_symlink)`` pairs at ``ref`` via ``git ls-tree``."""
    args = ["-r", ref]
    cleaned = subpath.strip("/")
    if cleaned and cleaned != ".":
        args.extend(["--", cleaned])
    try:
        output = repo.git.ls_tree(*args)
    except git.GitCommandError as exc:
        logger.warning("Failed to list tree", extra={"ref": ref, "error": str(exc)})
        return []
    entries: list[tuple[str, bool]] = []
    for line in output.splitlines():
        parsed = _parse_git_mode_path_line(line)
        if parsed:
            entries.append(parsed)
    return entries


def _list_index_entries(repo: git.Repo, subpath: str) -> list[tuple[str, bool]]:
    """Return ``(path, is_symlink)`` pairs currently in the index."""
    try:
        output = repo.git.ls_files("-s")
    except git.GitCommandError as exc:
        logger.warning("Failed to list index", extra={"error": str(exc)})
        return []
    entries: list[tuple[str, bool]] = []
    cleaned = subpath.strip("/")
    prefix = f"{cleaned}/" if cleaned and cleaned != "." else ""
    for line in output.splitlines():
        parsed = _parse_git_mode_path_line(line)
        if not parsed:
            continue
        path, is_symlink = parsed
        if prefix and path != cleaned and not path.startswith(prefix):
            continue
        entries.append((path, is_symlink))
    return entries


def _parse_git_mode_path_line(line: str) -> tuple[str, bool] | None:
    """Parse a git listing line of the form ``mode ...<TAB>path``."""
    if "\t" not in line:
        return None
    meta, path = line.split("\t", 1)
    mode = meta.split(" ", 1)[0]
    path = path.strip()
    if not path:
        return None
    return path, mode == _SYMLINK_MODE


def _strip_subpath_prefix(rel_path: str, subpath: str) -> str:
    """Return ``rel_path`` relative to ``subpath`` when nested under it."""
    cleaned = subpath.strip("/")
    if not cleaned or cleaned == ".":
        return rel_path
    prefix = f"{cleaned}/"
    if rel_path.startswith(prefix):
        return rel_path[len(prefix) :]
    return rel_path


def _build_tree_from_paths(
    paths: list[str],
    query: IngestionQuery,
    *,
    symlink_targets: dict[str, str] | None = None,
) -> FileSystemNode:
    """Build a ``FileSystemNode`` directory tree from repo-relative paths."""
    targets = symlink_targets or {}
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
        is_symlink = rel_path in targets
        parent.children.append(
            FileSystemNode(
                name=parts[-1],
                type=FileSystemNodeType.SYMLINK if is_symlink else FileSystemNodeType.FILE,
                path_str=rel_path,
                path=query.local_path / rel_path,
                file_count=1,
                depth=len(parts),
                link_target=targets.get(rel_path, ""),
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
        if node.type == FileSystemNodeType.SYMLINK:
            target_name = _symlink_display_name(node)
            if target_name:
                display_name += f" -> {target_name}"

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
) -> str:
    """Gather target-side contents for unchanged files and diffs for changed ones."""
    if node.type == FileSystemNodeType.DIRECTORY:
        return "\n".join(
            _gather_compare_contents(
                repo,
                query,
                node=child,
                changed_by_path=changed_by_path,
                binary_paths=binary_paths,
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
        )
    if node.type == FileSystemNodeType.SYMLINK:
        return _format_unchanged_symlink(node, rel)
    return _format_unchanged_target(repo, query, rel)


def _symlink_display_name(node: FileSystemNode) -> str:
    """Return the symlink target basename used in tree and content headers."""
    if node.link_target:
        return Path(node.link_target).name
    try:
        return readlink(node.path).name
    except OSError:
        return ""


def _format_unchanged_symlink(node: FileSystemNode, rel_path: str) -> str:
    """Format an unchanged symlink the same way a normal ingest does."""
    target_name = _symlink_display_name(node)
    header = f"SYMLINK: {rel_path}" + (f" -> {target_name}" if target_name else "")
    return f"{SEPARATOR}\n{header}\n{SEPARATOR}\n\n"


def _format_unchanged_target(repo: git.Repo, query: IngestionQuery, rel_path: str) -> str:
    """Format an unchanged file by reading it from the compare target."""
    body = _read_target_text(repo, query, rel_path)
    return "\n".join(
        [
            SEPARATOR,
            f"FILE: {rel_path}",
            SEPARATOR,
            body,
            "",
        ],
    )


def _read_symlink_target(repo: git.Repo, query: IngestionQuery, rel_path: str) -> str:
    """Return the symlink target path stored in the compare-target blob."""
    data = _read_target_bytes(repo, query, rel_path)
    if not data:
        return ""
    return data.decode("utf-8", errors="surrogateescape")


def _read_target_text(repo: git.Repo, query: IngestionQuery, rel_path: str) -> str:
    """Return decoded text from the compare target for ``rel_path``."""
    data = _read_target_bytes(repo, query, rel_path)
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
        text = data.decode(encoding)
    except UnicodeDecodeError as exc:
        return f"Error reading file with {encoding!r}: {exc}"
    if rel_path.endswith(".ipynb"):
        return _convert_notebook_text(text, rel_path)
    return text


def _read_target_bytes(repo: git.Repo, query: IngestionQuery, rel_path: str) -> bytes | None:
    """Return raw bytes from the compare target for ``rel_path``."""
    target = query.diff_target
    if target == DiffTarget.COMMIT:
        if not query.diff_b:
            return None
        return _read_blob_bytes(repo, query.diff_b, rel_path)
    if target == DiffTarget.INDEX:
        return _read_blob_bytes(repo, "", rel_path, index=True)
    # Working tree: read from disk.
    path = query.local_path / rel_path
    try:
        return path.read_bytes()
    except OSError:
        return None


def _read_blob_bytes(repo: git.Repo, ref: str, rel_path: str, *, index: bool = False) -> bytes | None:
    """Return raw blob bytes at ``ref:rel_path`` (or index ``:rel_path``)."""
    spec = f":{rel_path}" if index else f"{ref}:{rel_path}"
    try:
        result = repo.git.cat_file("-p", spec, stdout_as_string=False)
    except git.GitCommandError:
        return None
    if isinstance(result, bytes):
        return result
    if isinstance(result, str):
        return result.encode("utf-8", errors="surrogateescape")
    return None


def _target_file_size(repo: git.Repo, query: IngestionQuery, rel_path: str) -> int | None:
    """Return file size in bytes for the compare target, or ``None`` if missing."""
    target = query.diff_target
    if target == DiffTarget.COMMIT:
        if not query.diff_b:
            return None
        return _blob_size(repo, query.diff_b, rel_path)
    if target == DiffTarget.INDEX:
        return _blob_size(repo, "", rel_path, index=True)
    path = query.local_path / rel_path
    try:
        return path.stat().st_size if path.is_file() else None
    except OSError:
        return None


def _blob_size(repo: git.Repo, ref: str, rel_path: str, *, index: bool = False) -> int | None:
    """Return blob size in bytes, or ``None`` if the path cannot be resolved."""
    spec = f":{rel_path}" if index else f"{ref}:{rel_path}"
    try:
        return int(repo.git.cat_file("-s", spec).strip())
    except (git.GitCommandError, ValueError):
        return None


def _require_commit_range_for_include_commits(query: IngestionQuery) -> None:
    """Raise when ``include_commits`` is set without a two-commit compare."""
    if not query.include_commits:
        return
    if query.diff_target == DiffTarget.COMMIT and query.diff_a and query.diff_b:
        return
    msg = (
        "--include-commits applies only to a two-commit compare. "
        "Working-tree and index compares have no commit range."
    )
    raise ValueError(msg)


def _append_commit_log(repo: git.Repo, query: IngestionQuery, content: str) -> str:
    """Append ``git log --oneline`` for ``diff_a..diff_b`` when requested.

    The base commit is excluded and the target is included, matching ``git log A..B``.
    Newest commits come first. ``--no-decorate`` keeps branch names out of the digest.
    """
    if not query.include_commits:
        return content
    log = repo.git.log("--oneline", "--no-decorate", f"{query.diff_a}..{query.diff_b}")
    body = log.strip() or "(no commits)"
    section = f"Commit log:\n{body}\n"
    if not content:
        return section
    if not content.endswith("\n"):
        content += "\n"
    return f"{content}\n{section}"


def _git_diff_args(query: IngestionQuery, *extra: str) -> list[str]:
    """Build ``git diff`` arguments for the query's compare target."""
    args: list[str] = list(extra)
    if query.diff_target == DiffTarget.INDEX:
        args.append("--cached")
    if not query.diff_a:
        msg = "Compare mode requires a base ref (diff_a)"
        raise ValueError(msg)
    args.append(query.diff_a)
    if query.diff_target == DiffTarget.COMMIT:
        if not query.diff_b:
            msg = "Commit compare requires both diff_a and diff_b refs"
            raise ValueError(msg)
        args.append(query.diff_b)
    return args


def _list_changed_files(repo: git.Repo, query: IngestionQuery) -> tuple[list[ChangedFile], set[str]]:
    """Return changed paths and a set of binary paths via name-status + one numstat."""
    name_status = repo.git.diff(*_git_diff_args(query, "--name-status"))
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

    binary_paths = _binary_paths_from_numstat(repo, query)
    return results, binary_paths


def _binary_paths_from_numstat(repo: git.Repo, query: IngestionQuery) -> set[str]:
    """Return paths git reports as binary via a single ``--numstat`` invocation."""
    binary_paths: set[str] = set()
    try:
        numstat = repo.git.diff(*_git_diff_args(query, "--numstat"))
    except git.GitCommandError:
        return binary_paths

    for line in numstat.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < _NUMSTAT_MIN_COLS or parts[0] != "-" or parts[1] != "-":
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
        query,
        item,
        binary_paths=binary_paths,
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

    if _is_notebook_change(item):
        return _format_notebook_change(repo, query, item)

    try:
        path_args = [item.path]
        if item.old_path:
            path_args = [item.old_path, item.path]
        diff_text = repo.git.diff(
            *_git_diff_args(query, f"-U{_FULL_CONTEXT_UNIFIED}"),
            "--",
            *path_args,
        )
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

    # Identical renames/copies produce no content hunks; still show the file at its new
    # path with an explicit rename/copy note so the digest is usable without the tree alone.
    if (
        item.old_path
        and item.status in {DiffStatus.RENAMED, DiffStatus.COPIED}
        and not _diff_has_content_hunks(
            diff_text,
        )
    ):
        return _format_rename_unchanged_body(repo, query, item)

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


def _is_notebook_change(item: ChangedFile) -> bool:
    """Return ``True`` if either side of the change is a Jupyter notebook."""
    return item.path.endswith(".ipynb") or bool(item.old_path and item.old_path.endswith(".ipynb"))


def _convert_notebook_text(text: str, rel_path: str) -> str:
    """Convert notebook JSON to the same Python script a normal ingest would emit."""
    try:
        return process_notebook_text(text, source=rel_path)
    except (InvalidNotebookError, ValueError, KeyError, TypeError) as exc:
        return f"Error processing notebook: {exc}"


def _format_notebook_change(repo: git.Repo, query: IngestionQuery, item: ChangedFile) -> str:
    """Diff a notebook after converting each side to the cleaned Python script."""
    label = _status_label(item.status)
    header_path = item.path if not item.old_path else f"{item.old_path} → {item.path}"
    old_path = item.old_path or item.path

    old_script = ""
    if item.status != DiffStatus.ADDED:
        old_script = _read_base_notebook(repo, query, old_path)
    new_script = ""
    if item.status != DiffStatus.DELETED:
        new_script = _read_target_text(repo, query, item.path)

    if old_script.startswith("Error processing notebook:") or new_script.startswith("Error processing notebook:"):
        body = new_script or old_script
        return "\n".join([SEPARATOR, f"{label} FILE: {header_path}", SEPARATOR, body, ""])

    diff_text = "".join(
        difflib.unified_diff(
            old_script.splitlines(keepends=True),
            new_script.splitlines(keepends=True),
            fromfile=f"a/{old_path}",
            tofile=f"b/{item.path}",
            n=int(_FULL_CONTEXT_UNIFIED),
        ),
    )
    if (
        item.old_path
        and item.status in {DiffStatus.RENAMED, DiffStatus.COPIED}
        and not _diff_has_content_hunks(diff_text)
    ):
        return _format_rename_unchanged_body(repo, query, item)
    if not diff_text.strip():
        return "\n".join(
            [
                SEPARATOR,
                f"{label} FILE: {header_path}",
                SEPARATOR,
                "Notebook JSON changed; converted script is unchanged.",
                "",
                new_script or old_script,
                "",
            ],
        )
    return "\n".join(
        [
            SEPARATOR,
            f"{label} FILE: {header_path}",
            SEPARATOR,
            diff_text.rstrip(),
            "",
        ],
    )


def _read_base_notebook(repo: git.Repo, query: IngestionQuery, rel_path: str) -> str:
    """Return the converted notebook script from the compare base commit."""
    if not query.diff_a:
        return "Error reading file"
    data = _read_blob_bytes(repo, query.diff_a, rel_path)
    if data is None:
        return "Error reading file"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return f"Error reading file with 'utf-8': {exc}"
    if rel_path.endswith(".ipynb"):
        return _convert_notebook_text(text, rel_path)
    return text


def _diff_has_content_hunks(diff_text: str) -> bool:
    """Return ``True`` if a unified diff contains at least one added/removed content line."""
    return any(line.startswith(("+", "-")) and not line.startswith(("+++", "---")) for line in diff_text.splitlines())


def _format_rename_unchanged_body(repo: git.Repo, query: IngestionQuery, item: ChangedFile) -> str:
    """Show a renamed/copied file's new-path body when contents did not change."""
    label = _status_label(item.status)
    old_path = item.old_path or item.path
    if item.status == DiffStatus.COPIED:
        note = f"Copied from {old_path} (contents unchanged)."
    else:
        note = f"Renamed from {old_path} (contents unchanged)."
    body = _read_target_text(repo, query, item.path)
    return "\n".join(
        [
            SEPARATOR,
            f"{label} FILE: {item.path}",
            SEPARATOR,
            note,
            "",
            body,
            "",
        ],
    )


def _is_oversized_or_binary(
    repo: git.Repo,
    query: IngestionQuery,
    item: ChangedFile,
    *,
    binary_paths: set[str],
) -> bool:
    """Return ``True`` if either side of the change is binary or too large."""
    if item.path in binary_paths or (item.old_path and item.old_path in binary_paths):
        return True

    if (
        query.diff_a
        and item.status != DiffStatus.ADDED
        and _blob_exceeds_size(
            repo,
            query.diff_a,
            item.old_path or item.path,
            query.max_file_size,
        )
    ):
        return True

    if item.status != DiffStatus.DELETED:
        size = _target_file_size(repo, query, item.path)
        if size is not None and size > query.max_file_size:
            return True

    return False


def _blob_exceeds_size(repo: git.Repo, ref: str, path: str, max_file_size: int) -> bool:
    """Return ``True`` if the blob at ``ref:path`` exceeds ``max_file_size``."""
    try:
        size = int(repo.git.cat_file("-s", f"{ref}:{path}").strip())
    except (git.GitCommandError, ValueError):
        return False
    return size > max_file_size
