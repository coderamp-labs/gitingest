"""Command-line interface (CLI) for Gitingest."""

# pylint: disable=no-value-for-parameter
from __future__ import annotations

import asyncio
import shlex
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlparse

import click
from typing_extensions import Unpack

from gitingest.config import MAX_FILE_SIZE, OUTPUT_FILE_NAME
from gitingest.entrypoint import ingest_async

# Import logging configuration first to intercept all logging
from gitingest.utils.logging_config import get_logger
from gitingest.utils.query_parser_utils import KNOWN_GIT_HOSTS

# Initialize logger for this module
logger = get_logger(__name__)


class _CLIArgs(TypedDict):
    source: str
    max_size: int
    exclude_pattern: tuple[str, ...]
    include_pattern: tuple[str, ...]
    branch: str | None
    include_gitignored: bool
    include_submodules: bool
    token: str | None
    output: str | None
    diff: tuple[str, ...]
    staged: bool
    exclude_deleted: bool
    include_deleted: bool
    changed_only: bool
    include_commits: bool


_DIFF_OPTION_FLAGS = frozenset({"-d", "--diff"})


def _looks_like_source(token: str) -> bool:
    """Return ``True`` if ``token`` looks like a CLI source path or repository URL."""
    if token in {".", ".."}:
        return True
    if urlparse(token).scheme in {"http", "https", "git", "ssh"}:
        return True
    if token.startswith("git@") or any(host in token for host in KNOWN_GIT_HOSTS):
        return True
    return Path(token).is_dir()


def _coalesce_diff_args(args: list[str]) -> list[str]:
    """Rewrite ``--diff A B`` / ``-d A B`` into repeated flags for Click ``multiple=True``.

    A single value that already contains ``..`` / ``...`` is left as one flag
    so ``--diff a..b .`` keeps ``.`` as the source argument. A trailing path or
    URL after a single ref is also left as ``SOURCE``, so ``--diff HEAD /repo``
    does not treat ``/repo`` as a second commit.
    """
    out: list[str] = []
    index = 0
    while index < len(args):
        flag = args[index]
        if flag in _DIFF_OPTION_FLAGS and index + 1 < len(args):
            first = args[index + 1]
            out.append(flag)
            out.append(first)
            index += 2
            if index < len(args) and not args[index].startswith("-") and ".." not in first:
                second = args[index]
                trailing_source = index + 1 == len(args) and _looks_like_source(second)
                if not trailing_source:
                    out.append(flag)
                    out.append(second)
                    index += 1
            continue
        out.append(args[index])
        index += 1
    return out


class _DiffAwareCommand(click.Command):
    """Click command that accepts ``--diff`` / ``-d`` with one or two adjacent arguments."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Coalesce space-separated ``--diff`` / ``-d`` refs before normal parsing."""
        ctx.meta["gitingest_args"] = list(args)
        return super().parse_args(ctx, _coalesce_diff_args(args))


def _typed_gitingest_command() -> str:
    """Return the gitingest command line as it was invoked.

    Arguments are taken before ``--diff A B`` is rewritten for Click, then quoted
    so the line can be copied. The program name is always ``gitingest``.
    """
    ctx = click.get_current_context()
    args = ctx.meta.get("gitingest_args", [])
    rendered = " ".join(shlex.quote(str(arg)) for arg in args)
    if rendered:
        return f"gitingest {rendered}"
    return "gitingest"


@click.command(cls=_DiffAwareCommand)
@click.argument("source", type=str, default=".")
@click.option(
    "--max-size",
    "-s",
    default=MAX_FILE_SIZE,
    show_default=True,
    help="Maximum file size to process in bytes",
)
@click.option("--exclude-pattern", "-e", multiple=True, help="Shell-style patterns to exclude.")
@click.option(
    "--include-pattern",
    "-i",
    multiple=True,
    help="Shell-style patterns to include.",
)
@click.option("--branch", "-b", default=None, help="Branch to clone and ingest")
@click.option(
    "--include-gitignored",
    is_flag=True,
    default=False,
    help="Include files matched by .gitignore and .gitingestignore",
)
@click.option(
    "--include-submodules",
    is_flag=True,
    help="Include repository's submodules in the analysis",
    default=False,
)
@click.option(
    "--token",
    "-t",
    envvar="GITHUB_TOKEN",
    default=None,
    help=(
        "GitHub personal access token (PAT) for accessing private repositories. "
        "If omitted, the CLI will look for the GITHUB_TOKEN environment variable."
    ),
)
@click.option(
    "--output",
    "-o",
    default=None,
    help="Output file path (default: digest.txt in current directory). Use '-' for stdout.",
)
@click.option(
    "--diff",
    "-d",
    multiple=True,
    type=str,
    help=(
        "Compare refs. One REF diffs against the working tree; two REFs compare commits "
        "(full snapshot at the second with full-context unified diffs). "
        "Also accepts A..B as a single value. Examples: --diff origin/main   "
        "--diff HEAD~1 HEAD   -d abc123..def456"
    ),
)
@click.option(
    "--staged",
    "--cached",
    is_flag=True,
    default=False,
    help=(
        "Compare against the index (staging area) instead of the working tree "
        "(git diff --cached). Local repositories only. Optional base via --diff REF "
        "(default HEAD)."
    ),
)
@click.option(
    "--exclude-deleted",
    is_flag=True,
    default=False,
    help="Omit deleted file contents from --diff / compare output (included by default in full-snapshot mode).",
)
@click.option(
    "--include-deleted",
    is_flag=True,
    default=False,
    help="Include deleted file contents with --changed-only (omitted by default in that mode).",
)
@click.option(
    "--changed-only",
    is_flag=True,
    default=False,
    help=(
        "With --diff, emit only changed files (no unchanged snapshot context). "
        "Deleted file bodies are omitted by default in this mode."
    ),
)
@click.option(
    "--include-commits",
    is_flag=True,
    default=False,
    help=(
        "With a two-commit --diff, append `git log --oneline` for A..B at the end of the digest. "
        "Off by default. Not valid for working-tree or index compares."
    ),
)
def main(**cli_kwargs: Unpack[_CLIArgs]) -> None:
    """Run the CLI entry point to analyze a repo / directory and dump its contents.

    Parameters
    ----------
    **cli_kwargs : Unpack[_CLIArgs]
        A dictionary of keyword arguments forwarded to ``ingest_async``.

    Notes
    -----
    See ``ingest_async`` for a detailed description of each argument.

    Examples
    --------
    Basic usage:
        $ gitingest
        $ gitingest /path/to/repo
        $ gitingest https://github.com/user/repo

    Output to stdout:
        $ gitingest -o -
        $ gitingest https://github.com/user/repo --output -

    With filtering:
        $ gitingest -i "*.py" -e "*.log"
        $ gitingest --include-pattern "*.js" --exclude-pattern "node_modules/*"

    Private repositories:
        $ gitingest https://github.com/user/private-repo -t ghp_token
        $ GITHUB_TOKEN=ghp_token gitingest https://github.com/user/private-repo

    Include submodules:
        $ gitingest https://github.com/user/repo --include-submodules

    Compare two commits (full snapshot + embedded full-context diffs):
        $ gitingest https://github.com/user/repo --diff abc123 def456
        $ gitingest . --diff HEAD~1 HEAD
        $ gitingest . --diff HEAD~1 HEAD --changed-only
        $ gitingest . --diff HEAD~1 HEAD --exclude-deleted
        $ gitingest . --diff HEAD~1 HEAD --changed-only --include-deleted
        $ gitingest . --diff HEAD~1 HEAD --include-commits

    Compare against the working tree or index (local repos only):
        $ gitingest . --diff HEAD
        $ gitingest . --diff origin/main
        $ gitingest . --staged
        $ gitingest . --diff HEAD --staged

    """
    asyncio.run(_async_main(**cli_kwargs, invocation=_typed_gitingest_command()))


async def _async_main(
    source: str,
    *,
    max_size: int = MAX_FILE_SIZE,
    exclude_pattern: tuple[str, ...] | None = None,
    include_pattern: tuple[str, ...] | None = None,
    branch: str | None = None,
    include_gitignored: bool = False,
    include_submodules: bool = False,
    token: str | None = None,
    output: str | None = None,
    diff: tuple[str, ...] | None = None,
    staged: bool = False,
    exclude_deleted: bool = False,
    include_deleted: bool = False,
    changed_only: bool = False,
    include_commits: bool = False,
    invocation: str | None = None,
) -> None:
    """Analyze a directory or repository and create a text dump of its contents.

    This command scans the specified ``source`` (a local directory or Git repo),
    applies custom include and exclude patterns, and generates a text summary of
    the analysis.  The summary is written to an output file or printed to ``stdout``.

    Parameters
    ----------
    source : str
        A directory path or a Git repository URL.
    max_size : int
        Maximum file size in bytes to ingest (default: 10 MB).
    exclude_pattern : tuple[str, ...] | None
        Glob patterns for pruning the file set.
    include_pattern : tuple[str, ...] | None
        Glob patterns for including files in the output.
    branch : str | None
        Git branch to ingest. If ``None``, the repository's default branch is used.
    include_gitignored : bool
        If ``True``, also ingest files matched by ``.gitignore`` or ``.gitingestignore`` (default: ``False``).
    include_submodules : bool
        If ``True``, recursively include all Git submodules within the repository (default: ``False``).
    token : str | None
        GitHub personal access token (PAT) for accessing private repositories.
        Can also be set via the ``GITHUB_TOKEN`` environment variable.
    output : str | None
        The path where the output file will be written (default: ``digest.txt`` in current directory).
        Use ``"-"`` to write to ``stdout``.
    diff : tuple[str, ...] | None
        One ref (vs working tree) or two refs (commit compare).
    staged : bool
        If ``True``, compare against the index instead of the working tree.
    exclude_deleted : bool
        If ``True``, omit deleted file contents from full-snapshot compare output (default: ``False``).
    include_deleted : bool
        If ``True``, include deleted file contents with ``--changed-only`` (default: ``False``).
    changed_only : bool
        If ``True``, compare mode emits only changed files (default: ``False``).
    include_commits : bool
        If ``True``, append ``git log --oneline`` for the two-commit range at the end of the digest
        (default: ``False``).
    invocation : str | None
        The gitingest command line to record at the top of the digest. The CLI sets this from
        the arguments it was invoked with.

    Raises
    ------
    click.Abort
        Raised if an error occurs during execution and the command must be aborted.

    """
    try:
        # Normalise pattern containers (the ingest layer expects sets)
        exclude_patterns = set(exclude_pattern) if exclude_pattern else set()
        include_patterns = set(include_pattern) if include_pattern else set()

        output_target = output if output is not None else OUTPUT_FILE_NAME

        if exclude_deleted and include_deleted:
            msg = "--exclude-deleted and --include-deleted cannot be used together"
            raise ValueError(msg)

        if output_target == "-":
            click.echo("Analyzing source, preparing output for stdout...", err=True)
        else:
            click.echo(f"Analyzing source, output will be written to '{output_target}'...", err=True)

        # Full snapshot: include deleted unless --exclude-deleted.
        # --changed-only: omit deleted unless --include-deleted.
        if exclude_deleted:
            omit_deleted = True
        elif include_deleted:
            omit_deleted = False
        else:
            omit_deleted = changed_only

        diff_arg: tuple[str, ...] | None = diff or None

        summary, _, _ = await ingest_async(
            source,
            max_file_size=max_size,
            include_patterns=include_patterns,
            exclude_patterns=exclude_patterns,
            branch=branch,
            include_gitignored=include_gitignored,
            include_submodules=include_submodules,
            token=token,
            output=output_target,
            diff=diff_arg,
            staged=staged,
            omit_deleted=omit_deleted,
            changed_only=changed_only,
            include_commits=include_commits,
            invocation=invocation,
        )
    except Exception as exc:
        # Convert any exception into Click.Abort so that exit status is non-zero
        click.echo(f"Error: {exc}", err=True)
        raise click.Abort from exc

    if output_target == "-":  # stdout
        click.echo("\n--- Summary ---", err=True)
        click.echo(summary, err=True)
        click.echo("--- End Summary ---", err=True)
        click.echo("Analysis complete! Output sent to stdout.", err=True)
    else:  # file
        click.echo(f"Analysis complete! Output written to: {output_target}")
        click.echo("\nSummary:")
        click.echo(summary)


if __name__ == "__main__":
    main()
