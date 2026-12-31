"""Authorize a PVM run on one reviewed AKernel commit before allocating an L1."""

import base64
import json
import os
import re
import subprocess
from pathlib import Path


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", path], timeout=30))


def check_review(event, get=api):
    repo = "inclusionAI/AKernel"
    review = event["review"]
    sha = review["commit_id"]
    if (
        event["repository"]["full_name"] != repo
        or event["action"] != "submitted"
        or review["body"] != "/pvm"
        or not re.fullmatch("[0-9a-f]{40}", sha)
        or event["pull_request"]["head"]["sha"] != sha
    ):
        raise ValueError("expected a /pvm review on the current PR head")

    reviewer = review["user"]["login"]
    permission = get(f"repos/{repo}/collaborators/{reviewer}/permission")
    if permission["permission"] not in ("admin", "write"):
        raise ValueError("PVM qualification requires repository write access")

    number = event["pull_request"]["number"]
    pr = get(f"repos/{repo}/pulls/{number}")
    if (
        pr["state"] != "open"
        or pr["base"]["repo"]["full_name"] != repo
        or pr["base"]["ref"] != "develop"
        or pr["head"]["sha"] != sha
    ):
        raise ValueError("expected an open PR to develop at the reviewed SHA")

    profile = get(f"repos/{repo}/contents/deploy/pvm/host-profile.json?ref={sha}")
    if (
        profile["encoding"] != "base64"
        or json.loads(base64.b64decode(profile["content"]))["schema"] != 1
    ):
        raise ValueError("unsupported PVM host profile")
    print(f"{reviewer} requested PVM qualification for PR #{number} at {sha}")


if __name__ == "__main__":
    check_review(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()))
