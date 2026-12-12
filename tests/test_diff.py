"""Tests for two-commit comparison (full-context unified diffs)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import git
import pytest

from gitingest.diff import ingest_diff
from gitingest.entrypoint import ingest_async
from gitingest.query_parser import parse_remote_repo
from gitingest.schemas import IngestionQuery
from gitingest.utils.query_parser_utils import parse_compare_range

if TYPE_CHECKING:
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
    assert query.commit == "def456"
    stub_resolve_sha["head"].assert_not_awaited()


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
