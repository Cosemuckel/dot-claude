"""Locate the repository ROADMAP.md for the legacy importer, the CLI default, and the live-file tests.

ROADMAP_MD_PATH, when set and non-empty, names the file and must exist. Otherwise the nearest ROADMAP.md in the given
directory or one of its parents is used. Neither path falls back silently: when nothing resolves, RoadmapNotFoundError
is raised and callers report it (the tests fail; they never skip).

Standard library only.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

ROADMAP_MD_ENV: Final = "ROADMAP_MD_PATH"
ROADMAP_MD_NAME: Final = "ROADMAP.md"


class RoadmapNotFoundError(FileNotFoundError):
    """No ROADMAP.md could be resolved. The message names the search start and the override variable."""


def find_roadmap_md(start: Path) -> Path:
    override = os.environ.get(ROADMAP_MD_ENV)
    if override:
        path = Path(override)
        if not path.is_file():
            raise RoadmapNotFoundError(f"{ROADMAP_MD_ENV} names {path}, which is not a file")
        return path.resolve()
    origin = start.resolve()
    for directory in (origin, *origin.parents):
        candidate = directory / ROADMAP_MD_NAME
        if candidate.is_file():
            return candidate
    raise RoadmapNotFoundError(
        f"{ROADMAP_MD_NAME} not found in {origin} or any parent directory; set {ROADMAP_MD_ENV} to its path"
    )


def repo_roadmap_md() -> Path:
    """The live repository ROADMAP.md, resolved on each call so importing this module never fails.

    Only tests that need the live file call this, inside a test body or setUp. A missing file raises
    RoadmapNotFoundError there, so those tests error with the override hint; nothing is skipped.
    """
    return find_roadmap_md(Path(__file__).resolve().parent)
