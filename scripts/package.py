"""Compile-check, validate schema, and build uploadable AstrBot plugin ZIP."""

from __future__ import annotations

import json
import pathlib
import py_compile
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
DIST_DIR = ROOT / "dist"
ZIP_PATH = DIST_DIR / "astrbot_plugin_sleep_inbox.zip"

PLUGIN_FILES = [
    "metadata.yaml",
    "_conf_schema.json",
    "README.md",
    "LICENSE",
    "main.py",
    "core/__init__.py",
    "core/config.py",
    "core/store.py",
    "core/wakeup.py",
]

OPTIONAL_FILES = [
    "logo.png",
]


def main() -> None:
    # 1. Validate _conf_schema.json
    schema_path = ROOT / "_conf_schema.json"
    with open(schema_path, encoding="utf-8") as f:
        json.load(f)

    # 2. Verify all required files exist and compile-check Python sources
    for rel in PLUGIN_FILES:
        file_path = ROOT / rel
        if not file_path.exists():
            raise FileNotFoundError(f"Missing required plugin file: {file_path}")
        if file_path.suffix == ".py":
            py_compile.compile(str(file_path), doraise=True)

    # 3. Package with standard top-level directory for AstrBot WebUI ZIP upload
    files_to_pack = list(PLUGIN_FILES)
    for rel in OPTIONAL_FILES:
        if (ROOT / rel).exists():
            files_to_pack.append(rel)

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in files_to_pack:
            zf.write(ROOT / rel, arcname=f"astrbot_plugin_sleep_inbox/{rel}")

    print(f"[OK] Built {ZIP_PATH} ({ZIP_PATH.stat().st_size} bytes, {len(files_to_pack)} files)")


if __name__ == "__main__":
    main()
