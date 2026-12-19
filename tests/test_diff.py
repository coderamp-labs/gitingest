"""Tests for two-commit comparison (full-context unified diffs)."""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING

import git
import pytest

from gitingest.__main__ import _coalesce_diff_args
from gitingest.diff import ChangedFile, DiffStatus, _should_include_changed_file, ingest_diff
from gitingest.entrypoint import _configure_compare, ingest_async
from gitingest.query_parser import parse_remote_repo
from gitingest.schemas import DiffTarget, IngestionQuery
from gitingest.utils.query_parser_utils import normalize_host_path_parts, parse_compare_range

if TYPE_CHECKING:
    from pathlib import Path
    from unittest.mock import AsyncMock


def _make_repo_with_history(tmp_path: Path) -> tuple[git.Repo, str, str]:
    """Create a tiny repo with an added, modified, and deleted file across two commits."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    repo = git.Repo.init(repo_dir)
    repo.git.config("user.email", "test@example.com")
    repo.git.config("user.name", "Test User")

    (repo_dir / "keep.txt").write_text("unchanged\n", encoding="utf-8")
    (repo_dir / "modified.txt").write_text("version one\n", encoding="utf-8")
    (repo_dir / "deleted.txt").write_text("soon gone\n", encoding="utf-8")
    (repo_dir / "ignored.log").write_text("noise\n", encoding="utf-8")
    repo.index.add(["keep.txt", "modified.txt", "deleted.txt", "ignored.log"])
    commit_a = repo.index.commit("initial").hexsha

    (repo_dir / "modified.txt").write_text("version two\nline two\n", encoding="utf-8")
    (repo_dir / "added.txt").write_text("brand new\n", encoding="utf-8")
    (repo_dir / "deleted.txt").unlink()
    (repo_dir / "ignored.log").write_text("more noise\n", encoding="utf-8")
    repo.index.remove(["deleted.txt"])
    repo.index.add(["modified.txt", "added.txt", "ignored.log"])
    commit_b = repo.index.commit("second").hexsha

    return repo, commit_a, commit_b


def test_parse_compare_range_two_and_three_dots() -> None:
    """Accept both ``..`` and ``...`` compare separators."""
    assert parse_compare_range("abc..def") == ("abc", "def")
    assert parse_compare_range("main...feature/x") == ("main", "feature/x")


def test_parse_compare_range_invalid() -> None:
    """Reject malformed compare ranges."""
    with pytest.raises(ValueError, match="Invalid compare range"):
        parse_compare_range("only-one-side")


@pytest.mark.asyncio
async def test_parse_remote_compare_url(stub_resolve_sha: dict[str, AsyncMock]) -> None:
    """Parse ``/compare/<a>..<b>`` into diff fields without resolving HEAD."""
    url = "https://github.com/user/repo/compare/abc123..def456"
    query = await parse_remote_repo(url)

    assert query.type == "compare"
    assert query.diff_a == "abc123"
    assert query.diff_b == "def456"
    assert query.diff_target == DiffTarget.COMMIT
    assert query.commit == "def456"
    stub_resolve_sha["head"].assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "diff_a", "diff_b"),
    [
        ("https://gitlab.com/user/repo/-/compare/abc...def", "abc", "def"),
        ("https://bitbucket.org/user/repo/branches/compare/abc..def", "abc", "def"),
    ],
)
async def test_parse_remote_compare_urls_other_hosts(
    url: str,
    diff_a: str,
    diff_b: str,
    stub_resolve_sha: dict[str, AsyncMock],
) -> None:
    """Parse GitLab ``/-/compare`` and Bitbucket ``/branches/compare`` URLs."""
    query = await parse_remote_repo(url)

    assert query.type == "compare"
    assert query.diff_a == diff_a
    assert query.diff_b == diff_b
    stub_resolve_sha["head"].assert_not_awaited()


def test_normalize_host_path_parts() -> None:
    """Strip GitLab ``-`` and Bitbucket ``branches`` prefixes."""
    assert normalize_host_path_parts(["-", "compare", "a...b"]) == ["compare", "a...b"]
    assert normalize_host_path_parts(["branches", "compare", "a..b"]) == ["compare", "a..b"]
    assert normalize_host_path_parts(["compare", "a..b"]) == ["compare", "a..b"]


def test_ingest_diff_includes_unchanged_context(tmp_path: Path) -> None:
    """Default compare mode is a full snapshot with embedded diffs; deleted bodies included."""
    _, commit_a, commit_b = _make_repo_with_history(tmp_path)
    query = IngestionQuery(
        local_path=tmp_path / "repo",
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        ignore_patterns={"*.log"},
        omit_deleted=False,
    )

    summary, tree, content = ingest_diff(query)

    assert "Files analyzed:" in summary
    assert "Files changed: 3" in summary
    assert "Directory structure:" in tree
    assert "keep.txt" in tree
    assert "[ADDED] added.txt" in tree
    assert "[DELETED] deleted.txt" in tree
    assert "[MODIFIED] modified.txt" in tree
    assert "ignored.log" not in tree

    # Unchanged file: plain contents, no unified-diff markers
    assert "FILE: keep.txt" in content
    assert "unchanged" in content
    assert "+unchanged" not in content

    # Changed files: labeled unified diffs
    assert "[ADDED] FILE: added.txt" in content
    assert "+brand new" in content
    assert "[MODIFIED] FILE: modified.txt" in content
    assert "-version one" in content
    assert "+version two" in content
    assert "[DELETED] FILE: deleted.txt" in content
    assert "soon gone" in content
    assert "Commit log:" not in content
    assert tree.startswith(f"Commits: {commit_a} {commit_b}\n")
    assert "git diff" not in tree.split("Directory structure:", maxsplit=1)[0]


def test_ingest_diff_header_records_typed_command_and_shas(tmp_path: Path) -> None:
    """The digest header keeps the typed gitingest command and the resolved SHAs."""
    repo, commit_a, commit_b = _make_repo_with_history(tmp_path)
    repo.git.checkout(commit_b)
    query = IngestionQuery(
        local_path=tmp_path / "repo",
        slug="repo",
        id=uuid.uuid4(),
        diff_a="HEAD~1",
        diff_b="HEAD",
        diff_target=DiffTarget.COMMIT,
        changed_only=True,
        invocation="gitingest . --diff HEAD~1 HEAD",
    )

    _, tree, _ = ingest_diff(query)

    header = tree.split("Changed files:", maxsplit=1)[0]
    assert header.startswith("Digest generated with: gitingest . --diff HEAD~1 HEAD\n")
    commits_line = next(line for line in header.splitlines() if line.startswith("Commits:"))
    assert commits_line == f"Commits: {commit_a} {commit_b}"
    assert "HEAD" not in commits_line
    assert "git diff" not in header


def test_ingest_diff_nests_deleted_files(tmp_path: Path) -> None:
    """Deleted files stay under their parent directory in the snapshot tree."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    repo = git.Repo.init(repo_dir)
    repo.git.config("user.email", "test@example.com")
    repo.git.config("user.name", "Test User")

    src = repo_dir / "src" / "gitingest"
    src.mkdir(parents=True)
    (src / "old_module.py").write_text("legacy\n", encoding="utf-8")
    (repo_dir / "keep.txt").write_text("ok\n", encoding="utf-8")
    repo.index.add(["src/gitingest/old_module.py", "keep.txt"])
    commit_a = repo.index.commit("initial").hexsha

    repo.index.remove(["src/gitingest/old_module.py"])
    (src / "old_module.py").unlink()
    commit_b = repo.index.commit("delete nested").hexsha

    query = IngestionQuery(
        local_path=repo_dir,
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        omit_deleted=False,
    )

    _, tree, content = ingest_diff(query)

    src_at = tree.index("src/")
    package_at = tree.index("gitingest/", src_at)
    deleted_at = tree.index("[DELETED] old_module.py", package_at)
    assert src_at < package_at < deleted_at
    assert "[DELETED] FILE: src/gitingest/old_module.py" in content
    assert "legacy" in content


def test_ingest_diff_exclude_deleted(tmp_path: Path) -> None:
    """``omit_deleted`` replaces deleted bodies with a placeholder."""
    _, commit_a, commit_b = _make_repo_with_history(tmp_path)
    query = IngestionQuery(
        local_path=tmp_path / "repo",
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        ignore_patterns={"*.log"},
        omit_deleted=True,
    )

    _, _, content = ingest_diff(query)

    assert "[DELETED] FILE: deleted.txt" in content
    assert "[Deleted file contents omitted]" in content
    assert "soon gone" not in content


def test_ingest_diff_changed_only(tmp_path: Path) -> None:
    """``changed_only`` skips unchanged snapshot files and omits deleted bodies by default."""
    _, commit_a, commit_b = _make_repo_with_history(tmp_path)
    query = IngestionQuery(
        local_path=tmp_path / "repo",
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        ignore_patterns={"*.log"},
        changed_only=True,
        omit_deleted=True,
    )

    summary, tree, content = ingest_diff(query)

    assert "Files changed: 3" in summary
    assert "Changed files:" in tree
    assert "keep.txt" not in tree
    assert "FILE: keep.txt" not in content
    assert "[MODIFIED] FILE: modified.txt" in content
    assert "[Deleted file contents omitted]" in content
    assert "soon gone" not in content


def test_ingest_diff_changed_only_include_deleted(tmp_path: Path) -> None:
    """``changed_only`` can include deleted bodies when ``omit_deleted`` is False."""
    _, commit_a, commit_b = _make_repo_with_history(tmp_path)
    query = IngestionQuery(
        local_path=tmp_path / "repo",
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        ignore_patterns={"*.log"},
        changed_only=True,
        omit_deleted=False,
    )

    _, tree, content = ingest_diff(query)

    assert "keep.txt" not in tree
    assert "[DELETED] FILE: deleted.txt" in content
    assert "soon gone" in content


@pytest.mark.asyncio
async def test_ingest_async_diff_defaults(tmp_path: Path) -> None:
    """``ingest_async(..., diff=(a, b))`` includes unchanged context and deleted bodies."""
    _, commit_a, commit_b = _make_repo_with_history(tmp_path)

    summary, tree, content = await ingest_async(
        str(tmp_path / "repo"),
        diff=(commit_a, commit_b),
        exclude_patterns={"*.log"},
        output=None,
    )

    assert "Compare:" in summary
    assert "keep.txt" in tree
    assert "[MODIFIED] modified.txt" in tree
    assert "FILE: keep.txt" in content
    assert "-version one" in content
    assert "soon gone" in content


@pytest.mark.asyncio
async def test_ingest_async_changed_only_omits_deleted(tmp_path: Path) -> None:
    """``changed_only=True`` defaults to omitting deleted file bodies."""
    _, commit_a, commit_b = _make_repo_with_history(tmp_path)

    _, tree, content = await ingest_async(
        str(tmp_path / "repo"),
        diff=(commit_a, commit_b),
        exclude_patterns={"*.log"},
        changed_only=True,
        output=None,
    )

    assert "keep.txt" not in tree
    assert "[Deleted file contents omitted]" in content
    assert "soon gone" not in content


@pytest.mark.asyncio
async def test_ingest_async_changed_only_include_deleted(tmp_path: Path) -> None:
    """``changed_only=True`` with ``omit_deleted=False`` includes deleted bodies."""
    _, commit_a, commit_b = _make_repo_with_history(tmp_path)

    _, _, content = await ingest_async(
        str(tmp_path / "repo"),
        diff=(commit_a, commit_b),
        exclude_patterns={"*.log"},
        changed_only=True,
        omit_deleted=False,
        output=None,
    )

    assert "soon gone" in content


def test_ingest_diff_changed_only_empty(tmp_path: Path) -> None:
    """Changed-only mode reports ``(no changed files)`` when everything is filtered out."""
    _, commit_a, commit_b = _make_repo_with_history(tmp_path)
    query = IngestionQuery(
        local_path=tmp_path / "repo",
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        ignore_patterns={"*"},
        changed_only=True,
    )

    summary, tree, content = ingest_diff(query)

    assert "Files changed: 0" in summary
    assert "(no changed files)" in tree
    assert content == ""


def test_ingest_diff_subpath_includes_renames_out(tmp_path: Path) -> None:
    """A file moved out of ``subpath`` is still included via its old path."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    repo = git.Repo.init(repo_dir)
    repo.git.config("user.email", "test@example.com")
    repo.git.config("user.name", "Test User")

    src = repo_dir / "src"
    src.mkdir()
    (src / "foo.py").write_text("print(1)\n", encoding="utf-8")
    (repo_dir / "keep.txt").write_text("ok\n", encoding="utf-8")
    repo.index.add(["src/foo.py", "keep.txt"])
    commit_a = repo.index.commit("initial").hexsha

    archive = repo_dir / "archive"
    archive.mkdir()
    (src / "foo.py").rename(archive / "foo.py")
    repo.index.remove(["src/foo.py"])
    repo.index.add(["archive/foo.py"])
    commit_b = repo.index.commit("move").hexsha

    query = IngestionQuery(
        local_path=repo_dir,
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        subpath="/src",
        changed_only=True,
        omit_deleted=False,
    )

    _, tree, content = ingest_diff(query)

    assert "[RENAMED]" in tree
    assert "src/foo.py" in tree
    assert "[RENAMED] FILE: archive/foo.py" in content
    assert "Renamed from src/foo.py (contents unchanged)." in content
    assert "print(1)" in content


def test_ingest_diff_rename_with_edits_keeps_unified_diff(tmp_path: Path) -> None:
    """A rename that also changes contents still emits a full-context unified diff."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    repo = git.Repo.init(repo_dir)
    repo.git.config("user.email", "test@example.com")
    repo.git.config("user.name", "Test User")

    (repo_dir / "old_name.txt").write_text("line one\n", encoding="utf-8")
    repo.index.add(["old_name.txt"])
    commit_a = repo.index.commit("initial").hexsha

    (repo_dir / "old_name.txt").write_text("line one\nline two\n", encoding="utf-8")
    (repo_dir / "old_name.txt").rename(repo_dir / "new_name.txt")
    repo.index.remove(["old_name.txt"])
    repo.index.add(["new_name.txt"])
    commit_b = repo.index.commit("rename and edit").hexsha

    query = IngestionQuery(
        local_path=repo_dir,
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        changed_only=True,
        omit_deleted=False,
        diff_target=DiffTarget.COMMIT,
    )

    _, tree, content = ingest_diff(query)

    assert "[RENAMED]" in tree
    assert "old_name.txt → new_name.txt" in tree or "new_name.txt" in tree
    assert "[RENAMED] FILE: old_name.txt → new_name.txt" in content
    assert "+line two" in content
    assert "Renamed from" not in content


def test_should_include_changed_file_uses_old_path(tmp_path: Path) -> None:
    """Include-pattern / subpath matching considers rename source paths."""
    query = IngestionQuery(
        local_path=tmp_path,
        slug="repo",
        id=uuid.uuid4(),
        subpath="/src",
    )
    item = ChangedFile(status=DiffStatus.RENAMED, path="archive/foo.py", old_path="src/foo.py")
    assert _should_include_changed_file(item, query) is True

    outside = ChangedFile(status=DiffStatus.MODIFIED, path="docs/readme.md")
    assert _should_include_changed_file(outside, query) is False


def test_ingest_diff_reads_unchanged_from_diff_b_not_workdir(tmp_path: Path) -> None:
    """Full-snapshot mode must not leak dirty/untracked working-tree files."""
    repo, commit_a, commit_b = _make_repo_with_history(tmp_path)
    repo_dir = tmp_path / "repo"

    # Dirty and untracked files that must not appear in the digest.
    (repo_dir / "keep.txt").write_text("DIRTY WORKING TREE\n", encoding="utf-8")
    (repo_dir / "untracked-leak.md").write_text("should not appear\n", encoding="utf-8")

    # Check out an older commit so the worktree no longer matches diff_b.
    repo.git.checkout(commit_a)

    query = IngestionQuery(
        local_path=repo_dir,
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        ignore_patterns={"*.log"},
        omit_deleted=False,
    )

    _, tree, content = ingest_diff(query)

    assert "untracked-leak.md" not in tree
    assert "untracked-leak.md" not in content
    assert "DIRTY WORKING TREE" not in content
    assert "FILE: keep.txt" in content
    assert "unchanged" in content
    assert "+brand new" in content


def test_ingest_diff_worktree_includes_dirty_and_untracked(tmp_path: Path) -> None:
    """One-ref compare reads the working tree (including untracked, non-ignored files)."""
    _, commit_a, _commit_b = _make_repo_with_history(tmp_path)
    repo_dir = tmp_path / "repo"

    (repo_dir / "keep.txt").write_text("dirty keep\n", encoding="utf-8")
    (repo_dir / "untracked.md").write_text("new on disk\n", encoding="utf-8")
    (repo_dir / "modified.txt").write_text("worktree edit\n", encoding="utf-8")

    query = IngestionQuery(
        local_path=repo_dir,
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_target=DiffTarget.WORKTREE,
        ignore_patterns={"*.log"},
        omit_deleted=False,
    )

    summary, tree, content = ingest_diff(query)

    assert "WORKTREE" in summary or "Compare:" in summary
    assert tree.startswith(f"Commits: {commit_a}\n")
    assert "git diff" not in tree.split("Directory structure:", maxsplit=1)[0]
    assert "[MODIFIED] keep.txt" in tree or "[MODIFIED] modified.txt" in tree
    assert "untracked.md" in tree
    assert "FILE: untracked.md" in content
    assert "new on disk" in content
    assert "dirty keep" in content or "+dirty keep" in content
    assert "worktree edit" in content


def test_ingest_diff_staged_reads_index(tmp_path: Path) -> None:
    """``--staged`` compares against the index and snapshots index contents."""
    repo, commit_a, _commit_b = _make_repo_with_history(tmp_path)
    repo_dir = tmp_path / "repo"

    # Unstaged dirty worktree (must not leak into index snapshot for unchanged paths).
    (repo_dir / "keep.txt").write_text("unstaged dirty\n", encoding="utf-8")
    # Staged modification only.
    (repo_dir / "modified.txt").write_text("staged version\n", encoding="utf-8")
    repo.index.add(["modified.txt"])

    query = IngestionQuery(
        local_path=repo_dir,
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_target=DiffTarget.INDEX,
        ignore_patterns={"*.log"},
        omit_deleted=False,
    )

    summary, tree, content = ingest_diff(query)

    assert "INDEX" in summary or "Compare:" in summary
    assert tree.startswith(f"Commits: {commit_a}\n")
    assert "git diff" not in tree.split("Directory structure:", maxsplit=1)[0]
    assert "[MODIFIED] modified.txt" in tree
    assert "staged version" in content
    assert "unstaged dirty" not in content
    assert "FILE: keep.txt" in content
    assert "unchanged" in content


@pytest.mark.asyncio
async def test_ingest_async_worktree_diff(tmp_path: Path) -> None:
    """``diff='HEAD'`` (one ref) compares against the working tree."""
    _, _commit_a, commit_b = _make_repo_with_history(tmp_path)
    repo_dir = tmp_path / "repo"
    (repo_dir / "modified.txt").write_text("local change\n", encoding="utf-8")

    summary, tree, content = await ingest_async(
        str(repo_dir),
        diff=commit_b,
        exclude_patterns={"*.log"},
        output=None,
    )

    assert "WORKTREE" in summary
    assert "[MODIFIED] modified.txt" in tree
    assert "local change" in content


@pytest.mark.asyncio
async def test_ingest_async_staged_only(tmp_path: Path) -> None:
    """``staged=True`` without diff bases on HEAD against the index."""
    repo, _commit_a, _commit_b = _make_repo_with_history(tmp_path)
    repo_dir = tmp_path / "repo"
    (repo_dir / "modified.txt").write_text("index only\n", encoding="utf-8")
    repo.index.add(["modified.txt"])
    # Further unstaged edit should not appear in --staged snapshot for this path's diff side…
    (repo_dir / "modified.txt").write_text("unstaged after staging\n", encoding="utf-8")

    summary, _tree, content = await ingest_async(
        str(repo_dir),
        staged=True,
        exclude_patterns={"*.log"},
        output=None,
    )

    assert "INDEX" in summary
    assert "index only" in content
    assert "unstaged after staging" not in content


def test_include_commits_appends_oneline_log(tmp_path: Path) -> None:
    """``include_commits`` appends ``git log --oneline A..B``, newest first, after file bodies."""
    repo, commit_a, _commit_b = _make_repo_with_history(tmp_path)
    repo_dir = tmp_path / "repo"
    (repo_dir / "added.txt").write_text("brand new\nmore\n", encoding="utf-8")
    repo.index.add(["added.txt"])
    commit_c = repo.index.commit("third").hexsha

    query = IngestionQuery(
        local_path=repo_dir,
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_c,
        diff_target=DiffTarget.COMMIT,
        ignore_patterns={"*.log"},
        include_commits=True,
    )

    _, _, content = ingest_diff(query)

    expected = repo.git.log("--oneline", "--no-decorate", f"{commit_a}..{commit_c}").strip()
    assert content.rstrip().endswith(f"Commit log:\n{expected}")
    file_body, _, section = content.rpartition("\nCommit log:\n")
    assert "[MODIFIED] FILE: modified.txt" in file_body
    assert section.index("third") < section.index("second")
    assert "initial" not in section


def test_include_commits_empty_range(tmp_path: Path) -> None:
    """A range with no commits still gets an explicit section at the end."""
    _, commit_a, _commit_b = _make_repo_with_history(tmp_path)
    query = IngestionQuery(
        local_path=tmp_path / "repo",
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_a,
        diff_target=DiffTarget.COMMIT,
        include_commits=True,
        changed_only=True,
    )

    _, _, content = ingest_diff(query)

    assert content.rstrip().endswith("Commit log:\n(no commits)")


def test_include_commits_rejects_worktree_and_index(tmp_path: Path) -> None:
    """Working-tree and index compares cannot append a commit log."""
    _, commit_a, _commit_b = _make_repo_with_history(tmp_path)
    for target in (DiffTarget.WORKTREE, DiffTarget.INDEX):
        query = IngestionQuery(
            local_path=tmp_path / "repo",
            slug="repo",
            id=uuid.uuid4(),
            diff_a=commit_a,
            diff_target=target,
            include_commits=True,
        )
        with pytest.raises(ValueError, match="include-commits"):
            ingest_diff(query)


@pytest.mark.asyncio
async def test_ingest_async_include_commits_requires_two_commits(tmp_path: Path) -> None:
    """``include_commits`` without a two-commit compare is an error."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    with pytest.raises(ValueError, match="include-commits"):
        await ingest_async(str(repo_dir), include_commits=True, output=None)


def _notebook(source: str) -> str:
    """Return minimal notebook JSON with one code cell."""
    return json.dumps(
        {
            "cells": [{"cell_type": "code", "metadata": {}, "source": [source], "outputs": []}],
            "metadata": {},
            "nbformat": 4,
            "nbformat_minor": 5,
        },
    )


@pytest.mark.asyncio
async def test_commit_compare_uses_diff_b_ignore_files(tmp_path: Path) -> None:
    """Commit compares apply ignore files from ``diff_b``, not the working tree."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    repo = git.Repo.init(repo_dir)
    repo.git.config("user.email", "test@example.com")
    repo.git.config("user.name", "Test User")

    (repo_dir / "keep.txt").write_text("keep\n", encoding="utf-8")
    (repo_dir / "secret.txt").write_text("classified\n", encoding="utf-8")
    repo.index.add(["keep.txt", "secret.txt"])
    commit_a = repo.index.commit("initial").hexsha

    (repo_dir / ".gitignore").write_text("secret.txt\n", encoding="utf-8")
    (repo_dir / ".gitingestignore").write_text("notes.txt\n", encoding="utf-8")
    (repo_dir / "notes.txt").write_text("scratch\n", encoding="utf-8")
    repo.index.add([".gitignore", ".gitingestignore", "notes.txt"])
    commit_b = repo.index.commit("add ignore files").hexsha

    repo.git.checkout(commit_a)
    (repo_dir / ".gitignore").write_text("", encoding="utf-8")

    _, tree, content = await ingest_async(
        str(repo_dir),
        diff=(commit_a, commit_b),
        output=None,
    )

    assert "keep.txt" in tree
    assert "secret.txt" not in tree
    assert "notes.txt" not in tree
    assert "classified" not in content
    assert "scratch" not in content


def test_ingest_diff_formats_commit_and_index_symlinks(tmp_path: Path) -> None:
    """Commit and index snapshots mark git symlinks the same way a normal ingest does."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    repo = git.Repo.init(repo_dir)
    repo.git.config("user.email", "test@example.com")
    repo.git.config("user.name", "Test User")

    (repo_dir / "target.txt").write_text("hello\n", encoding="utf-8")
    (repo_dir / "link.txt").symlink_to("target.txt")
    repo.index.add(["target.txt", "link.txt"])
    commit_a = repo.index.commit("add symlink").hexsha

    (repo_dir / "other.txt").write_text("later\n", encoding="utf-8")
    repo.index.add(["other.txt"])
    commit_b = repo.index.commit("unrelated change").hexsha

    query = IngestionQuery(
        local_path=repo_dir,
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        diff_target=DiffTarget.COMMIT,
    )
    _, tree, content = ingest_diff(query)

    assert "link.txt -> target.txt" in tree
    assert "SYMLINK: link.txt -> target.txt" in content
    assert "FILE: link.txt" not in content

    index_query = IngestionQuery(
        local_path=repo_dir,
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_b,
        diff_target=DiffTarget.INDEX,
    )
    _, index_tree, index_content = ingest_diff(index_query)

    assert "link.txt -> target.txt" in index_tree
    assert "SYMLINK: link.txt -> target.txt" in index_content
    assert "FILE: link.txt" not in index_content


def test_ingest_diff_converts_notebooks(tmp_path: Path) -> None:
    """Compare mode emits converted notebook scripts, not raw notebook JSON."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    repo = git.Repo.init(repo_dir)
    repo.git.config("user.email", "test@example.com")
    repo.git.config("user.name", "Test User")

    (repo_dir / "analysis.ipynb").write_text(_notebook("value = 1\n"), encoding="utf-8")
    (repo_dir / "stable.ipynb").write_text(_notebook("kept = True\n"), encoding="utf-8")
    repo.index.add(["analysis.ipynb", "stable.ipynb"])
    commit_a = repo.index.commit("notebooks").hexsha

    (repo_dir / "analysis.ipynb").write_text(_notebook("value = 2\n"), encoding="utf-8")
    repo.index.add(["analysis.ipynb"])
    commit_b = repo.index.commit("edit notebook").hexsha

    query = IngestionQuery(
        local_path=repo_dir,
        slug="repo",
        id=uuid.uuid4(),
        diff_a=commit_a,
        diff_b=commit_b,
        diff_target=DiffTarget.COMMIT,
    )

    _, _, content = ingest_diff(query)

    assert "FILE: stable.ipynb" in content
    assert "# Jupyter notebook converted to Python script." in content
    assert "kept = True" in content
    assert "[MODIFIED] FILE: analysis.ipynb" in content
    assert "-value = 1" in content
    assert "+value = 2" in content
    assert '"cell_type"' not in content
    assert '"nbformat"' not in content


def test_configure_compare_rejects_worktree_for_remote_url(tmp_path: Path) -> None:
    """Working-tree compare is rejected when the query has a remote URL."""
    query = IngestionQuery(
        local_path=tmp_path,
        slug="repo",
        id=uuid.uuid4(),
        url="https://github.com/user/repo",
    )
    with pytest.raises(ValueError, match="local repository"):
        _configure_compare(query, diff="HEAD", staged=False)


def test_configure_compare_rejects_staged_for_remote_url(tmp_path: Path) -> None:
    """Staged compare is rejected when the query has a remote URL."""
    query = IngestionQuery(
        local_path=tmp_path,
        slug="repo",
        id=uuid.uuid4(),
        url="https://github.com/user/repo",
    )
    with pytest.raises(ValueError, match="local repository"):
        _configure_compare(query, diff=None, staged=True)


def test_coalesce_diff_args() -> None:
    """CLI coalesces ``--diff A B`` / ``-d A B`` into two flag values."""
    assert _coalesce_diff_args([".", "--diff", "a", "b"]) == [".", "--diff", "a", "--diff", "b"]
    assert _coalesce_diff_args([".", "-d", "a", "b"]) == [".", "-d", "a", "-d", "b"]
    assert _coalesce_diff_args([".", "--diff", "a", "--staged"]) == [".", "--diff", "a", "--staged"]
    assert _coalesce_diff_args(["--diff", "a..b", "."]) == ["--diff", "a..b", "."]
    assert _coalesce_diff_args(["-d", "a..b", "."]) == ["-d", "a..b", "."]


def test_coalesce_diff_args_keeps_trailing_source(tmp_path: Path) -> None:
    """A trailing path or URL after one ``--diff`` ref stays the source argument."""
    repo = tmp_path / "repo"
    repo.mkdir()
    source = str(repo)
    url = "https://github.com/user/repo"

    assert _coalesce_diff_args(["--diff", "HEAD", "."]) == ["--diff", "HEAD", "."]
    assert _coalesce_diff_args(["--diff", "HEAD", source]) == ["--diff", "HEAD", source]
    assert _coalesce_diff_args(["-d", "HEAD", url]) == ["-d", "HEAD", url]
    assert _coalesce_diff_args(["--diff", "HEAD~1", "HEAD"]) == ["--diff", "HEAD~1", "--diff", "HEAD"]
