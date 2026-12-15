"""Check the bundled ADX skill against its recorded upstream provenance."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def check_upstream(bundle: Path, manifest: dict) -> None:
    with tempfile.TemporaryDirectory(prefix="adx-skill-source-") as checkout:
        git = ["git", "-C", checkout]
        options = {"check": True, "capture_output": True, "timeout": 60,
                   "env": dict(os.environ, GIT_TERMINAL_PROMPT="0")}
        subprocess.run(git + ["init", "--quiet"], **options)
        subprocess.run(git + ["fetch", "--quiet", "--depth=1", "--no-tags",
                              manifest["repository"] + ".git", manifest["revision"]],
                       **options)
        for name in manifest["files"]:
            source = subprocess.run(
                git + ["show", f"{manifest['revision']}:{manifest['path']}/{name}"],
                **options,
            ).stdout
            if source != (bundle / name).read_bytes():
                raise ValueError("bundle differs from pinned upstream source")


def check_bundle(bundle: Path, *, upstream: bool = False) -> dict[str, object]:
    manifest = json.loads((bundle / "upstream.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or set(manifest) != {
        "repository", "revision", "path", "files"
    }:
        raise ValueError("unexpected provenance fields")
    if manifest["repository"] != "https://gitcode.com/openJiuwen/agent-dx":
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
    if upstream:
        check_upstream(bundle, manifest)
    return {"consistent": True, "source_revision": manifest["revision"],
            "checked_files": 2, "upstream_checked": upstream}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", action="store_true",
                        help="also compare files with the pinned GitCode commit (network/git)")
    args = parser.parse_args()
    bundle = Path(__file__).resolve().parents[2] / "adx-troubleshooting"
    try:
        result = check_bundle(bundle, upstream=args.upstream)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print(json.dumps({"consistent": False, "error": "adx_skill_bundle_check_failed"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
