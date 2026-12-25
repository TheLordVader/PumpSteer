"""Read-only pre-start gate for upgrades and rollback. Run outside /config."""

import argparse
import json
from pathlib import Path


def check(components: Path, version: str) -> None:
    target = components / "pumpsteer"
    if target.is_symlink() or not target.is_dir():
        raise ValueError("Expected a single physical pumpsteer directory")
    found = False
    # Core also discovers hidden siblings and directory aliases.
    for folder in components.iterdir():
        manifest = folder / "manifest.json"
        if folder.is_symlink():
            folder.resolve(strict=True)
        if not folder.is_dir():
            continue
        try:
            raw = manifest.read_text(encoding="utf-8")
        except FileNotFoundError:
            if manifest.is_symlink():
                raise ValueError(f"Broken manifest link in {folder.name}") from None
            continue
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError(f"Invalid manifest in {folder.name}")
        if data.get("domain") != "pumpsteer":
            continue
        if folder != target:
            raise ValueError(f"Unexpected PumpSteer manifest in {folder.name}")
        if manifest.is_symlink() or data.get("version") != version:
            raise ValueError("Unexpected PumpSteer version or manifest link")
        found = True
    if not found or not (target / "__init__.py").is_file():
        raise ValueError("Missing PumpSteer manifest or module")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("custom_components", type=Path)
    parser.add_argument("version")
    args = parser.parse_args()
    try:
        check(args.custom_components, args.version)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"STOP: {error}\n")
    print(f"OK: one PumpSteer manifest, {args.version}")
