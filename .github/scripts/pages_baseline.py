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


def api_pages(path, key=None):
    separator = "&" if "?" in path else "?"
    page = 1
    while True:
        items = api(f"{path}{separator}per_page=100&page={page}")
        if key:
            items = items[key]
        yield from items
        if len(items) < 100:
            return
        page += 1


def production_deployments(sha=None):
    path = "deployments?environment=github-pages"
    if sha:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise SystemExit("Unexpected Pages commit SHA.")
        path += f"&sha={sha}"
    for deployment in api_pages(path):
        app = deployment.get("performed_via_github_app") or {}
        if deployment["ref"] == "main" and app.get("slug") == "github-pages":
            yield deployment


def current_deployment(deployments):
    # A newer deployment may still be building. Its predecessor can remain live.
    for deployment in deployments:
        statuses = api(f"deployments/{deployment['id']}/statuses?per_page=1")
        if statuses and statuses[0]["state"] == "success":
            return deployment, statuses[0]
    raise SystemExit("No active, successful production Pages deployment found.")


def previous_successful_sha(deployments):
    # Superseded Pages deployments can have an inactive status after their success.
    for deployment in deployments:
        statuses = api_pages(f"deployments/{deployment['id']}/statuses")
        if any(status["state"] == "success" for status in statuses):
            return deployment["sha"]
    return ""


def pages_jobs(run):
    # A Pages rerun can deploy the same SHA again under a new job and deployment ID.
    jobs = api_pages(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs", "jobs")
    prefix = f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run['id']}/job/"
    return {f"{prefix}{job['id']}" for job in jobs}


def verification_runs():
    runs = api_pages("actions/workflows/verify-pages.yml/runs?branch=main", "workflow_runs")
    for run in runs:
        # A successful run under the former deployment_status trigger also counts.
        if run["event"] not in {"workflow_run", "deployment_status", "workflow_dispatch"}:
            continue
        if (run.get("head_repository") or {}).get("full_name") != os.environ["GITHUB_REPOSITORY"]:
            continue
        if run["conclusion"] == "skipped":
            continue
        if str(run["id"]) == os.environ["GITHUB_RUN_ID"] and run["run_attempt"] == 1:
            continue
        yield run


def successful_steps(run):
    for job in api_pages(f"actions/runs/{run['id']}/jobs?filter=all", "jobs"):
        for step in job.get("steps", []):
            if step["conclusion"] == "success":
                yield step["name"]


def previous_check(deployment_id, created_at):
    # Earlier markers remain valid file diff bases and purge receipts. Only the
    # latest one also confirms the two permanent 404 checks for this deployment.
    purged = False
    base = ""
    for run in verification_runs():
        if base and run["updated_at"] < created_at:
            continue
        for name in successful_steps(run):
            if name == f"Purge deployment {deployment_id}":
                purged = True
            match = re.fullmatch(r"Verify (?:(files and links|files, links and deleted URLs) for )?"
                                 r"deployment (\d+) at ([0-9a-f]{40})", name)
            if match:
                if match[2] == str(deployment_id):
                    purged = True
                    if match[1] == "files, links and deleted URLs":
                        return True, True, match[3]
                if not base:
                    base = match[3]
    return purged, False, base


def plan_superseded(sha, job_urls):
    # The latest deployment's check covers changes since the last successful check.
    # Identify the older deployment independently so it still receives its own purge.
    for deployment in production_deployments(sha):
        statuses = api_pages(f"deployments/{deployment['id']}/statuses")
        if not any(s["state"] == "success" and s["log_url"] in job_urls for s in statuses):
            continue
        deployment_id = int(deployment["id"])
        purged = any(run["updated_at"] >= deployment["created_at"]
                     and f"Purge deployment {deployment_id}" in successful_steps(run)
                     for run in verification_runs())
        if purged:
            print(f"Superseded deployment {deployment_id} already received its purge.")
        else:
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                print(f"deployment={deployment_id}", "purge=true", sep="\n", file=output)
            print(f"Purging superseded deployment {deployment_id}. The latest deployment handles verification.")
        return
    raise SystemExit("Could not identify the successful Pages deployment for the triggering run.")


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    deployments = production_deployments()
    deployment, status = current_deployment(deployments)
    if "workflow_run" in event:
        run = event["workflow_run"]
        job_urls = pages_jobs(run)
        if run["head_sha"] != deployment["sha"] or status["log_url"] not in job_urls:
            plan_superseded(run["head_sha"], job_urls)
            return
    sha = deployment["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise SystemExit("Unexpected Pages commit SHA.")
    deployment_id = int(deployment["id"])
    purged, verified, base = previous_check(deployment_id, deployment["created_at"])
    if verified:
        print(f"Deployment {deployment_id} at {sha} already passed verification.")
        return
    full_scan = not base
    if full_scan:
        base = previous_successful_sha(deployments)
        if base and not re.fullmatch(r"[0-9a-f]{40}", base):
            raise SystemExit("Unexpected previous Pages commit SHA.")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"deployment={deployment_id}", f"sha={sha}", f"base={base}", sep="\n", file=output)
        print(f"full={str(full_scan).lower()}", "verify=true", f"purge={str(not purged).lower()}",
              sep="\n", file=output)
    print(f"Checking production deployment {deployment_id} at {sha}.")


if __name__ == "__main__":
    main()
