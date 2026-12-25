"""Reproduce the duplicate-domain incident without loading any integration."""

import json
from pathlib import Path
import subprocess
import sys
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_installation.py"


def gate(root, expected="new"):
    result = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), str(root), expected],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0 or "STOP:" in result.stderr, result.stderr
    return result.returncode


def install(path, version, domain="pumpsteer"):
    path.mkdir()
    (path / "manifest.json").write_text(
        json.dumps(dict(domain=domain, version=version))
    )
    (path / "__init__.py").touch()


@pytest.mark.parametrize("sibling", [".ps-original-e24cb5c", "backup", "alias"])
def test_duplicate_blocks_start(tmp_path, sibling):
    target = tmp_path / "pumpsteer"
    install(target, "new")
    if sibling == "alias":
        (tmp_path / sibling).symlink_to(target)
    else:
        install(tmp_path / sibling, "old")
    assert gate(tmp_path) == 1


def test_upgrade_and_rollback(tmp_path):
    root = tmp_path / "custom_components"
    root.mkdir()
    target = root / "pumpsteer"
    install(root / "unrelated", "other", "example")
    install(target, "old")
    assert gate(root, "old") == 0 and gate(root) == 1
    target.rename(tmp_path / "rollback")
    assert gate(root) == 1
    install(target, "new")
    assert gate(root) == 0
    target.rename(tmp_path / "candidate")
    (tmp_path / "rollback").rename(target)
    assert gate(root, "old") == 0
    (target / "__init__.py").unlink()
    assert gate(root, "old") == 1


def test_wrong_domain_and_unreadable_manifest(tmp_path):
    target = tmp_path / "pumpsteer"
    install(target, "new", "other")
    assert gate(tmp_path) == 1
    (target / "manifest.json").write_text("{")
    assert gate(tmp_path) == 1
