#!/usr/bin/env python3
"""Standalone zero-dependency runner for the Unbloat skill & MCP server.

Works both inside the full repository (`src/unbloat`) and when `skills/unbloat`
is installed standalone via `npx skills add GaryChen21/unbloat`.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_SRC = HERE.parents[2] / "src"

if (HERE / "unbloat").is_dir():
    sys.path.insert(0, str(HERE))
elif (REPO_SRC / "unbloat").is_dir():
    sys.path.insert(0, str(REPO_SRC))

from unbloat.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
