"""Main entry point for ingesting a source and processing its contents."""

from __future__ import annotations

import asyncio
import errno
import shutil
import stat
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, AsyncGenerator, Callable
from urllib.parse import urlparse

import git

from gitingest.clone import clone_repo
from gitingest.config import MAX_FILE_SIZE
from gitingest.diff import _require_commit_range_for_include_commits, ingest_diff
from gitingest.ingestion import ingest_query
from gitingest.query_parser import parse_local_dir_path, parse_remote_repo
from gitingest.schemas import DiffTarget
from gitingest.utils.auth import resolve_token
from gitingest.utils.compat_func import removesuffix
from gitingest.utils.ignore_patterns import load_ignore_patterns, parse_ignore_patterns
from gitingest.utils.logging_config import get_logger
from gitingest.utils.pattern_utils import process_patterns
from gitingest.utils.query_parser_utils import KNOWN_GIT_HOSTS, parse_compare_range

if TYPE_CHECKING:
    from types import TracebackType

    from gitingest.schemas import IngestionQuery

# Initialize logger for this module
logger = get_logger(__name__)


async def ingest_async(
    source: str,
    *,
    max_file_size: int = MAX_FILE_SIZE,
    include_patterns: str | set[str] | None = None,
    exclude_patterns: str | set[str] | None = None,
    branch: str | None = None,
    tag: str | None = None,
    include_gitignored: bool = False,
    include_submodules: bool = False,
    token: str | None = None,
    output: str | None = None,
    diff: str | tuple[str, ...] | None = None,
    staged: bool = False,
    omit_deleted: bool | None = None,
    changed_only: bool = False,
    include_commits: bool = False,
    invocation: str | None = None,
) -> tuple[str, str, str]:
    """Ingest a source and process its contents.

    This function analyzes a source (URL or local path), clones the corresponding repository (if applicable),
    and processes its files according to the specified query parameters. It returns a summary, a tree-like
    structure of the files, and the content of the files. The results can optionally be written to an output file.

    Parameters
    ----------
    source : str
        The source to analyze, which can be a URL (for a Git repository) or a local directory path.
    max_file_size : int
        Maximum allowed file size for file ingestion. Files larger than this size are ignored (default: 10 MB).
    include_patterns : str | set[str] | None
        Pattern or set of patterns specifying which files to include. If ``None``, all files are included.
    exclude_patterns : str | set[str] | None
        Pattern or set of patterns specifying which files to exclude. If ``None``, no files are excluded.
    branch : str | None
        The branch to clone and ingest (default: the default branch).
    tag : str | None
        The tag to clone and ingest. If ``None``, no tag is used.
    include_gitignored : bool
        If ``True``, include files ignored by ``.gitignore`` and ``.gitingestignore`` (default: ``False``).
    include_submodules : bool
        If ``True``, recursively include all Git submodules within the repository (default: ``False``).
    token : str | None
        GitHub personal access token (PAT) for accessing private repositories.
        Can also be set via the ``GITHUB_TOKEN`` environment variable.
    output : str | None
        File path where the summary and content should be written.
        If ``"-"`` (dash), the results are written to ``stdout``.
        If ``None``, the results are not written to a file.
    diff : str | tuple[str, ...] | None
        Compare base/target. One ref diffs against the working tree; two refs (or
        ``A..B``) compare commits. Overrides a ``/compare/`` range in a remote URL.
    staged : bool
        If ``True``, compare against the index (``git diff --cached``) instead of the
        working tree. Requires a local repository. With no ``diff`` ref, bases on ``HEAD``.
    omit_deleted : bool | None
        If ``True``, omit deleted file contents from compare output. If ``None`` (default),
        deleted bodies are included for full-snapshot compare and omitted for ``changed_only``.
    changed_only : bool
        If ``True``, compare mode emits only changed files (default: ``False``).
    include_commits : bool
        If ``True``, append ``git log --oneline`` for ``A..B`` at the end of a two-commit
        compare digest (default: ``False``). Raises ``ValueError`` for any other ingest.
    invocation : str | None
        The gitingest command line to record at the top of the digest (default: ``None``).

    Returns
    -------
    tuple[str, str, str]
        A tuple containing:
        - A summary string of the analyzed repository or directory.
        - A tree-like string representation of the file structure.
        - The content of the files in the repository or directory.

    """
    logger.info("Starting ingestion process", extra={"source": source})

    token = resolve_token(token)

    source = removesuffix(source.strip(), ".git")

    # Determine the parsing method based on the source type
    if urlparse(source).scheme in ("https", "http") or any(h in source for h in KNOWN_GIT_HOSTS):
        # We either have a full URL or a domain-less slug
        logger.info("Parsing remote repository", extra={"source": source})
        query = await parse_remote_repo(source, token=token)
        query.include_submodules = include_submodules

    else:
        # Local path scenario
        logger.info("Processing local directory", extra={"source": source})
        query = parse_local_dir_path(source)

    query.max_file_size = max_file_size
    query.ignore_patterns, query.include_patterns = process_patterns(
        exclude_patterns=exclude_patterns,
        include_patterns=include_patterns,
    )
    query.changed_only = changed_only
    query.include_commits = include_commits
    query.invocation = invocation
    # Full snapshot includes deleted bodies; changed-only omits them unless overridden.
    query.omit_deleted = changed_only if omit_deleted is None else omit_deleted

    _configure_compare(query, diff=diff, staged=staged)
    _require_commit_range_for_include_commits(query)

    if query.url:
        _override_branch_and_tag(query, branch=branch, tag=tag)

    query.include_submodules = include_submodules

    logger.debug(
        "Configuration completed",
        extra={
            "max_file_size": query.max_file_size,
            "include_submodules": query.include_submodules,
            "include_gitignored": include_gitignored,
            "has_include_patterns": bool(query.include_patterns),
            "has_exclude_patterns": bool(query.ignore_patterns),
            "compare_mode": bool(query.diff_a and query.diff_target),
        },
    )

    async with _clone_repo_if_remote(query, token=token):
        if query.url:
            logger.info("Repository cloned, starting file processing")
        else:
            logger.info("Starting local directory processing")

        if not include_gitignored:
            logger.debug("Applying gitignore patterns")
            _apply_gitignores(query)

        logger.info("Processing files and generating output")
        if query.diff_a and query.diff_target:
            summary, tree, content = ingest_diff(query)
        else:
            summary, tree, content = ingest_query(query)

        if output:
            logger.debug("Writing output to file", extra={"output_path": output})
        await _write_output(tree, content=content, target=output)

        logger.info("Ingestion completed successfully")
        return summary, tree, content


def ingest(
    source: str,
    *,
    max_file_size: int = MAX_FILE_SIZE,
    include_patterns: str | set[str] | None = None,
    exclude_patterns: str | set[str] | None = None,
    branch: str | None = None,
    tag: str | None = None,
    include_gitignored: bool = False,
    include_submodules: bool = False,
    token: str | None = None,
    output: str | None = None,
    diff: str | tuple[str, ...] | None = None,
    staged: bool = False,
    omit_deleted: bool | None = None,
    changed_only: bool = False,
    include_commits: bool = False,
    invocation: str | None = None,
) -> tuple[str, str, str]:
    """Provide a synchronous wrapper around ``ingest_async``.

    This function analyzes a source (URL or local path), clones the corresponding repository (if applicable),
    and processes its files according to the specified query parameters. It returns a summary, a tree-like
    structure of the files, and the content of the files. The results can optionally be written to an output file.

    Parameters
    ----------
    source : str
        The source to analyze, which can be a URL (for a Git repository) or a local directory path.
    max_file_size : int
        Maximum allowed file size for file ingestion. Files larger than this size are ignored (default: 10 MB).
    include_patterns : str | set[str] | None
        Pattern or set of patterns specifying which files to include. If ``None``, all files are included.
    exclude_patterns : str | set[str] | None
        Pattern or set of patterns specifying which files to exclude. If ``None``, no files are excluded.
    branch : str | None
        The branch to clone and ingest (default: the default branch).
    tag : str | None
        The tag to clone and ingest. If ``None``, no tag is used.
    include_gitignored : bool
        If ``True``, include files ignored by ``.gitignore`` and ``.gitingestignore`` (default: ``False``).
    include_submodules : bool
        If ``True``, recursively include all Git submodules within the repository (default: ``False``).
    token : str | None
        GitHub personal access token (PAT) for accessing private repositories.
        Can also be set via the ``GITHUB_TOKEN`` environment variable.
    output : str | None
        File path where the summary and content should be written.
        If ``"-"`` (dash), the results are written to ``stdout``.
        If ``None``, the results are not written to a file.
    diff : str | tuple[str, ...] | None
        Compare base/target. One ref diffs against the working tree; two refs (or ``A..B``)
        compare commits.
    staged : bool
        If ``True``, compare against the index instead of the working tree.
    omit_deleted : bool | None
        If ``True``, omit deleted file contents from compare output. If ``None`` (default),
        deleted bodies are included for full-snapshot compare and omitted for ``changed_only``.
    changed_only : bool
        If ``True``, compare mode emits only changed files (default: ``False``).
    include_commits : bool
        If ``True``, append ``git log --oneline`` for ``A..B`` at the end of a two-commit
        compare digest (default: ``False``).
    invocation : str | None
        The gitingest command line to record at the top of the digest (default: ``None``).

    Returns
    -------
    tuple[str, str, str]
        A tuple containing:
        - A summary string of the analyzed repository or directory.
        - A tree-like string representation of the file structure.
        - The content of the files in the repository or directory.

    See Also
    --------
    ``ingest_async`` : The asynchronous version of this function.

    """
    return asyncio.run(
        ingest_async(
            source=source,
            max_file_size=max_file_size,
            include_patterns=include_patterns,
            exclude_patterns=exclude_patterns,
            branch=branch,
            tag=tag,
            include_gitignored=include_gitignored,
            include_submodules=include_submodules,
            token=token,
            output=output,
            diff=diff,
            staged=staged,
            omit_deleted=omit_deleted,
            changed_only=changed_only,
            include_commits=include_commits,
            invocation=invocation,
        ),
    )


_COMMIT_COMPARE_REF_COUNT = 2


def _configure_compare(
    query: IngestionQuery,
    *,
    diff: str | tuple[str, ...] | None,
    staged: bool,
) -> None:
    """Apply CLI/API ``diff`` / ``staged`` options onto ``query``.

    Parameters
    ----------
    query : IngestionQuery
        Parsed query to update in place.
    diff : str | tuple[str, ...] | None
        One ref (working tree), two refs (commit compare), or ``A..B``.
    staged : bool
        If ``True``, compare against the index instead of the working tree.

    Raises
    ------
    ValueError
        If the combination of refs / staged / remote URL is invalid.

    """
    refs = _normalize_diff_refs(diff)
    if not refs and not staged:
        # URL /compare/ may already have set commit compare fields.
        if query.diff_a and query.diff_b and query.diff_target is None:
            query.diff_target = DiffTarget.COMMIT
        return

    if staged:
        if len(refs) > 1:
            msg = "--staged / staged=True accepts at most one base ref"
            raise ValueError(msg)
        if query.url:
            msg = "Staged (--cached) compare requires a local repository; remote URLs have no index"
            raise ValueError(msg)
        query.diff_a = refs[0] if refs else "HEAD"
        query.diff_b = None
        query.diff_target = DiffTarget.INDEX
        query.type = "compare"
        query.commit = f"{query.diff_a}..INDEX"
        return

    if len(refs) == 1:
        single = refs[0]
        if ".." in single:
            diff_a, diff_b = parse_compare_range(single)
            query.diff_a = diff_a
            query.diff_b = diff_b
            query.diff_target = DiffTarget.COMMIT
            query.type = "compare"
            query.commit = diff_b
            return
        if query.url:
            msg = (
                "Working-tree compare requires a local repository; "
                "remote URLs have no working tree. Pass two refs to compare commits."
            )
            raise ValueError(msg)
        query.diff_a = single
        query.diff_b = None
        query.diff_target = DiffTarget.WORKTREE
        query.type = "compare"
        query.commit = f"{single}..WORKTREE"
        return

    if len(refs) == _COMMIT_COMPARE_REF_COUNT:
        query.diff_a, query.diff_b = refs[0], refs[1]
        query.diff_target = DiffTarget.COMMIT
        query.type = "compare"
        query.commit = refs[1]
        return

    msg = "--diff accepts at most two refs"
    raise ValueError(msg)


def _normalize_diff_refs(diff: str | tuple[str, ...] | None) -> list[str]:
    """Normalize ``diff`` API/CLI values into a list of ref strings."""
    if diff is None:
        return []
    if isinstance(diff, str):
        return [diff] if diff else []
    return [ref for ref in diff if ref]


def _override_branch_and_tag(query: IngestionQuery, branch: str | None, tag: str | None) -> None:
    """Compare the caller-supplied ``branch`` and ``tag`` with the ones already in ``query``.

    If they differ, update ``query`` to the chosen values and issue a warning.
    If both are specified, the tag wins over the branch.

    Parameters
    ----------
    query : IngestionQuery
        The query to update.
    branch : str | None
        The branch to use.
    tag : str | None
        The tag to use.

    """
    if tag and query.tag and tag != query.tag:
        msg = f"Warning: The specified tag '{tag}' overrides the tag found in the URL '{query.tag}'."
        logger.warning(msg)

    query.tag = tag or query.tag

    if branch and query.branch and branch != query.branch:
        msg = f"Warning: The specified branch '{branch}' overrides the branch found in the URL '{query.branch}'."
        logger.warning(msg)

    query.branch = branch or query.branch

    if tag and branch:
        msg = "Warning: Both tag and branch are specified. The tag will be used."
        logger.warning(msg)

    # Tag wins over branch if both supplied
    if query.tag:
        query.branch = None


def _apply_gitignores(query: IngestionQuery) -> None:
    """Update ``query.ignore_patterns`` in-place.

    Two-commit compares load ignore files from the target commit tree so the
    snapshot matches ``diff_b``, even when the working tree or a sparse clone
    has different ignore files on disk.

    Parameters
    ----------
    query : IngestionQuery
        The query to update.

    """
    if query.diff_target == DiffTarget.COMMIT and query.diff_b and _apply_gitignores_from_commit(query):
        return

    for fname in (".gitignore", ".gitingestignore"):
        query.ignore_patterns.update(load_ignore_patterns(query.local_path, filename=fname))


def _apply_gitignores_from_commit(query: IngestionQuery) -> bool:
    """Load ignore patterns from ``query.diff_b``. Return ``False`` if git listing fails."""
    if not query.diff_b:
        return False
    try:
        repo = git.Repo(str(query.local_path), search_parent_directories=True)
        listed = repo.git.ls_tree("-r", "--name-only", query.diff_b)
    except (git.InvalidGitRepositoryError, git.GitCommandError) as exc:
        logger.warning(
            "Failed to load ignore files from commit; falling back to the working tree",
            extra={"ref": query.diff_b, "error": str(exc)},
        )
        return False

    ignore_names = {".gitignore", ".gitingestignore"}
    for rel_path in listed.splitlines():
        path = rel_path.strip()
        if not path or Path(path).name not in ignore_names:
            continue
        try:
            text = repo.git.cat_file("-p", f"{query.diff_b}:{path}")
        except git.GitCommandError as exc:
            logger.warning(
                "Failed to read ignore file from commit",
                extra={"ref": query.diff_b, "path": path, "error": str(exc)},
            )
            continue
        parent = Path(path).parent
        base_dir = Path() if str(parent) in {".", ""} else parent
        query.ignore_patterns.update(parse_ignore_patterns(text, base_dir=base_dir))
    return True


@asynccontextmanager
async def _clone_repo_if_remote(query: IngestionQuery, *, token: str | None) -> AsyncGenerator[None]:
    """Async context-manager that clones ``query.url`` if present.

    If ``query.url`` is set, the repo is cloned, control is yielded, and the temp directory is removed on exit.
    If no URL is given, the function simply yields immediately.

    Parameters
    ----------
    query : IngestionQuery
        Parsed query describing the source to ingest.
    token : str | None
        GitHub personal access token (PAT) for accessing private repositories.

    """
    kwargs = {}
    if sys.version_info >= (3, 12):
        kwargs["onexc"] = _handle_remove_readonly
    else:
        kwargs["onerror"] = _handle_remove_readonly

    if query.url:
        clone_config = query.extract_clone_config()
        await clone_repo(clone_config, token=token)
        # Clone may resolve compare refs to full SHAs; keep the query in sync.
        if clone_config.diff_a and clone_config.diff_b:
            query.diff_a = clone_config.diff_a
            query.diff_b = clone_config.diff_b
            query.diff_target = DiffTarget.COMMIT
            query.commit = f"{clone_config.diff_a}..{clone_config.diff_b}"
        try:
            yield
        finally:
            shutil.rmtree(query.local_path.parent, **kwargs)
    else:
        yield


def _handle_remove_readonly(
    func: Callable,
    path: str,
    exc_info: BaseException | tuple[type[BaseException], BaseException, TracebackType],
) -> None:
    """Handle permission errors raised by ``shutil.rmtree()``.

    * Makes the target writable (removes the read-only attribute).
    * Retries the original operation (``func``) once.

    """
    # 'onerror' passes a (type, value, tb) tuple; 'onexc' passes the exception
    if isinstance(exc_info, tuple):  # 'onerror' (Python <3.12)
        exc: BaseException = exc_info[1]
    else:  # 'onexc' (Python 3.12+)
        exc = exc_info

    # Handle only'Permission denied' and 'Operation not permitted'
    if not isinstance(exc, OSError) or exc.errno not in {errno.EACCES, errno.EPERM}:
        raise exc

    # Make the target writable
    Path(path).chmod(stat.S_IWRITE)
    func(path)


async def _write_output(tree: str, content: str, target: str | None) -> None:
    """Write combined output to ``target`` (``"-"`` ⇒ stdout).

    Parameters
    ----------
    tree : str
        The tree-like string representation of the file structure.
    content : str
        The content of the files in the repository or directory.
    target : str | None
        The path to the output file. If ``None``, the results are not written to a file.

    """
    data = f"{tree}\n{content}"
    loop = asyncio.get_running_loop()
    if target == "-":
        await loop.run_in_executor(None, sys.stdout.write, data)
        await loop.run_in_executor(None, sys.stdout.flush)
    elif target is not None:
        await loop.run_in_executor(None, Path(target).write_text, data, "utf-8")
