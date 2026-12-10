"""Coverage changes affect only the current lecture's draft evidence."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract
ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_coverage_completion_is_scoped_to_selected_session(method: str) -> None:
    node = shutil.which("node")
    harness = ROOT / "tests" / "ui" / "study_mutation_race.cjs"
    if node is None or not (harness.parent / "node_modules" / "jsdom").is_dir():
        if os.environ.get("CI"):
            pytest.fail("study race check requires Node and tests/ui/npm ci")
        pytest.skip("node + jsdom not installed")
    subprocess.run([node, str(harness), str(ROOT / "src/syllva/ui/static"), method], check=True, timeout=10)
