"""Check the bundled ADX skill against its recorded upstream provenance."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys


def check_bundle(bundle: Path) -> dict[str, object]:
    manifest = json.loads((bundle / "upstream.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or set(manifest) != {
        "repository", "revision", "path", "files"
    }:
        raise ValueError("unexpected provenance fields")
    if manifest["repository"] != "https://github.com/openJiuwen-ai/agent-dx":
        raise ValueError("unexpected upstream repository")
    if manifest["path"] != ".agent/skill/adx-troubleshooting":
        raise ValueError("unexpected upstream path")
    if not re.fullmatch(r"[0-9a-f]{40}", manifest["revision"]):
        raise ValueError("full upstream revision required")
    if not isinstance(manifest["files"], dict) or set(manifest["files"]) != {
        "SKILL.md", "agents/openai.yaml"
    }:
        raise ValueError("unexpected bundle file set")
    for name, expected in manifest["files"].items():
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise ValueError("invalid recorded digest")
        path = bundle / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("regular bundle file required")
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("bundle bytes differ from recorded provenance")
    return {"consistent": True, "source_revision": manifest["revision"], "checked_files": 2}


def main() -> int:
    bundle = Path(__file__).resolve().parents[2] / "adx-troubleshooting"
    try:
        result = check_bundle(bundle)
    except (OSError, ValueError, KeyError, TypeError):
        print(json.dumps({"consistent": False, "error": "adx_skill_bundle_check_failed"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
