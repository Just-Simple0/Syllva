"""Today shows confirmed local records, not an inference about the school account."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.contract
@pytest.mark.parametrize("scenario", ["today_navigation", "course_workspace", "evidence_navigation", "evidence_reader_order"])
def test_workspace_navigation_and_local_records(scenario: str) -> None:
    root = Path(__file__).resolve().parents[3]
    harness = root / "tests/ui" / (scenario + ".cjs")
    node = shutil.which("node")
    if not node or not (harness.parent / "node_modules/jsdom").is_dir():
        if os.environ.get("CI"):
            pytest.fail("The UI contract requires node and the locked tests/ui dependencies")
        pytest.skip("Node.js and the UI test dependencies are required")
    subprocess.run([node, str(harness), str(root / "src/syllva/ui/static")], check=True, timeout=15)
