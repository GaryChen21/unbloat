#!/usr/bin/env python3
"""Standalone zero-dependency runner for the Context Origami skill & MCP server.

Works both inside the full repository (`src/context_origami`) and when `skills/context-origami`
is installed standalone via `npx skills add GaryChen21/context-origami`.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_SRC = HERE.parents[2] / "src"

if (HERE / "context_origami").is_dir():
    sys.path.insert(0, str(HERE))
elif (REPO_SRC / "context_origami").is_dir():
    sys.path.insert(0, str(REPO_SRC))

from context_origami.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
