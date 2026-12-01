"""Find the active GitHub Pages deployment and its previous successful file check."""

import json
import os
import re
from pathlib import Path
from urllib.request import Request, urlopen


def api(path):
    repo = os.environ["GITHUB_REPOSITORY"]
    request = Request(
        f"https://api.github.com/repos/{repo}/{path}",
        headers={
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def current_deployment():
    # A newer deployment may still be building. Its predecessor can remain live.
    deployments = api("deployments?environment=github-pages&per_page=100")
    for deployment in deployments:
        app = deployment.get("performed_via_github_app") or {}
        if deployment["ref"] != "main" or app.get("slug") != "github-pages":
            continue
        statuses = api(f"deployments/{deployment['id']}/statuses?per_page=1")
        if statuses and statuses[0]["state"] == "success":
            return deployment, statuses[0]
    raise SystemExit("No active, successful production Pages deployment found.")


def is_current_event(event, deployment, status):
    if "workflow_run" in event:
        run = event["workflow_run"]
        log_prefix = f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run['id']}/"
        return run["head_sha"] == deployment["sha"] and status["log_url"].startswith(log_prefix)
    if "deployment" in event:
        return event["deployment"]["id"] == deployment["id"]
    return os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch"


def previous_check(deployment_id):
    # Only successful individual steps count. A stale event, a failed verification,
    # or a run's default-branch head SHA does not establish a baseline.
    purged = False
    runs = api("actions/workflows/verify-pages.yml/runs?branch=main&per_page=100")
    for run in runs["workflow_runs"]:
        if run["event"] not in {"workflow_run", "deployment_status", "workflow_dispatch"}:
            continue
        if run["head_repository"]["full_name"] != os.environ["GITHUB_REPOSITORY"]:
            continue
        if run["conclusion"] == "skipped":
            continue
        if str(run["id"]) == os.environ["GITHUB_RUN_ID"] and run["run_attempt"] == 1:
            continue
        jobs = api(f"actions/runs/{run['id']}/jobs?filter=all&per_page=100")
        for job in jobs["jobs"]:
            for step in job.get("steps", []):
                if step["conclusion"] != "success":
                    continue
                if step["name"] == f"Purge deployment {deployment_id}":
                    purged = True
                match = re.fullmatch(r"Verify deployment (\d+) at ([0-9a-f]{40})", step["name"])
                if match:
                    return purged, match[1] == str(deployment_id), match[2]
    return purged, False, ""


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    deployment, status = current_deployment()
    if not is_current_event(event, deployment, status):
        print("A different Pages deployment is live. Skipping this event.")
        return
    sha = deployment["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise SystemExit("Unexpected Pages commit SHA.")
    deployment_id = int(deployment["id"])
    purged, verified, base = previous_check(deployment_id)
    if verified:
        print(f"Deployment {deployment_id} at {sha} already passed verification.")
        return
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"deployment={deployment_id}", f"sha={sha}", f"base={base}", sep="\n", file=output)
        print("verify=true", f"purge={str(not purged).lower()}", sep="\n", file=output)
    print(f"Checking production deployment {deployment_id} at {sha}.")


if __name__ == "__main__":
    main()
