"""Pattern utilities for the Gitingest package."""

from __future__ import annotations

import re
from typing import Iterable

from gitingest.utils.ignore_patterns import DEFAULT_IGNORE_PATTERNS

_PATTERN_SPLIT_RE = re.compile(r"[,\s]+")


def process_patterns(
    exclude_patterns: str | set[str] | None = None,
    include_patterns: str | set[str] | None = None,
    *,
    repository_ignore_patterns: Iterable[str] = (),
) -> tuple[list[str], set[str] | None]:
    """Process include and exclude patterns.

    Parameters
    ----------
    exclude_patterns : str | set[str] | None
        Exclude patterns to process.
    include_patterns : str | set[str] | None
        Include patterns to process.
    repository_ignore_patterns : Iterable[str]
        Ordered repository rules between defaults and explicit exclusions.

    Returns
    -------
    tuple[list[str], set[str] | None]
        A tuple containing the processed ignore patterns and include patterns.

    """
    includes = set(_parse_patterns(include_patterns)) if include_patterns else set()
    defaults = sorted(DEFAULT_IGNORE_PATTERNS - includes)
    explicit_excludes = _parse_patterns(exclude_patterns) if exclude_patterns else []
    explicit_excludes = [pattern for pattern in explicit_excludes if pattern not in includes]

    return [*defaults, *repository_ignore_patterns, *explicit_excludes], includes if include_patterns else None


def _parse_patterns(patterns: str | Iterable[str]) -> list[str]:
    """Normalize a collection of file or directory patterns.

    Parameters
    ----------
    patterns : str | Iterable[str]
        One pattern string or an iterable of pattern strings. Each pattern may contain multiple comma- or
        whitespace-separated sub-patterns, e.g. "src/*, tests *.md".

    Returns
    -------
    list[str]
        Normalized patterns with Windows back-slashes converted to forward-slashes.

    """
    # Treat a lone string as the iterable [string]
    if isinstance(patterns, str):
        patterns = [patterns]

    # Flatten, split on commas/whitespace, strip empties, normalise slashes
    return [
        part.replace("\\", "/")
        for pat in patterns
        for part in _PATTERN_SPLIT_RE.split(pat.strip())
        if part  # discard empty tokens
    ]
