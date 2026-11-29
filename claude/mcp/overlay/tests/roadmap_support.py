"""Test-only wrapper around roadmap_paths.repo_roadmap_md.

The repository ROADMAP.md is a generated view and may be absent (the roadmap MCP store is the source of truth). Tests
that need the live file call this wrapper inside their body or setUp, so they skip with a clear reason instead of
erroring when no ROADMAP.md is found. Synthetic-store tests in the same modules still run.

This file lives under .claude/mcp/overlay/ and is copied into mcp/tests/ by sync-roadmap-mcp.ps1 after each re-vendor.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from roadmap_paths import RoadmapNotFoundError, repo_roadmap_md as _resolve_repo_roadmap_md


def repo_roadmap_md() -> Path:
    try:
        return _resolve_repo_roadmap_md()
    except RoadmapNotFoundError as exc:
        raise unittest.SkipTest(f"no live ROADMAP.md to test against: {exc}") from exc
