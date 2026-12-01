"""Allow one automatic podcast per Eastern day, at or after 4 p.m.

With --backup it is instead the backup check that runs outside GitHub's
scheduler, which can drop every scheduled wake-up: after 4 p.m. Eastern on an
episode day it starts the episode by hand (--dispatch) if no run has made it.
"""

import argparse
from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time as clock
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


EASTERN = ZoneInfo("America/New_York")
# Generation step names in the V1 and V2 workflows.
GENERATION_STEPS = {"Run AI Podcast Pipeline", "Run AI Podcast V2"}
WARMUP_HOUR = 12
TARGET_HOUR = 16
V2_WORKFLOW = "ai_podcast_pipeline_v2.yml"
REPOSITORY = "AIConvoCast/AIConvoCast"
# How long the backup waits for a running automatic run, and for the episode it starts.
BACKUP_WAIT_MINUTES = 45
UNSUCCESSFUL = {"failure", "cancelled", "timed_out", "startup_failure"}


def generation_started(repository, run, api_get):
    """A skipped/preflight-only run must not consume the day's automatic episode."""
    path = f"/repos/{repository}/actions/runs/{run['id']}/jobs"
    for page in range(1, 11):
        jobs = api_get(path, {"filter": "all", "per_page": 100, "page": page})["jobs"]
        for job in jobs:
            for step in job.get("steps", []):
                if step["name"] in GENERATION_STEPS and (
                    step["status"] == "in_progress"
                    or (step["status"] == "completed" and step.get("conclusion") != "skipped")
                ):
                    # Even a failed/cancelled generation can have paid for or
                    # published an episode. Leave retries to a manual trigger.
                    return True
        if len(jobs) < 100:
            return False
    raise RuntimeError("GitHub job history exceeded the pagination limit")


def github_api_get(path, params=None):
    url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/") + path
    if params:
        url += "?" + urlencode(params)
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "AIConvoCast-schedule-check",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(url, headers=headers), timeout=30) as response:
        return json.load(response)


def parse_timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def evaluate_run(event_name, repository, run_id, api_get=github_api_get, now=None,
                 allow_early=False):
    """Return (should_run, explanation); API errors must prevent automatic runs."""
    if event_name == "workflow_dispatch":
        return True, "Manual trigger: run the podcast as requested."
    if event_name != "schedule":
        raise ValueError(f"Unsupported podcast trigger: {event_name}")

    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone(EASTERN)
    if local_now.weekday() in {4, 5}:
        return False, "Automatic podcast skipped: Friday/Saturday in Eastern time."
    if local_now.hour < (WARMUP_HOUR if allow_early else TARGET_HOUR):
        return False, "Automatic podcast skipped: it is not yet 4:00 p.m. Eastern."

    current = api_get(f"/repos/{repository}/actions/runs/{run_id}")
    day = parse_timestamp(current["created_at"]).astimezone(EASTERN).date()
    if day != local_now.date():
        return False, "Automatic podcast skipped: this trigger is from a different Eastern day."
    start = datetime.combine(day, time.min, tzinfo=EASTERN)
    end = start + timedelta(days=1)
    earliest = start.astimezone(timezone.utc)
    latest = min(now, end.astimezone(timezone.utc) - timedelta(seconds=1))
    created_range = f"{earliest.isoformat()}..{latest.isoformat()}"
    workflow_id = current["workflow_id"]
    path = f"/repos/{repository}/actions/workflows/{workflow_id}/runs"

    page = 1
    while True:
        response = api_get(path, {
            "created": created_range, "per_page": 100, "page": page,
        })
        runs = response["workflow_runs"]
        for run in runs:
            triggered = parse_timestamp(run["created_at"])
            if (str(run["id"]) == str(run_id) or run["workflow_id"] != workflow_id
                    or not earliest <= triggered <= latest):
                continue
            if run["event"] == "workflow_dispatch":
                # The user requested any manual trigger, regardless of outcome.
                return False, (
                    f"Scheduled podcast skipped: manual run {run['id']} was triggered "
                    f"on {day} Eastern time. {run['html_url']}"
                )
            if run["event"] == "schedule" and generation_started(repository, run, api_get):
                return False, (
                    f"Scheduled podcast skipped: automatic run {run['id']} already "
                    f"started generation on {day} Eastern time. {run['html_url']}"
                )
        if len(runs) < 100:
            break
        if page >= 10:
            raise RuntimeError("GitHub history exceeded the 1,000-run search limit")
        page += 1
    return True, f"No manual trigger or prior automatic generation on {day} Eastern time."


def gh_api(path, params=None):
    """GitHub REST through the gh CLI, for the backup check run outside GitHub Actions."""
    command = ["gh", "api", "-X", "GET", path]
    for key, value in (params or {}).items():
        command += ["-f", f"{key}={value}"]
    return json.loads(subprocess.run(command, capture_output=True, text=True, timeout=60, check=True).stdout)


def gh_dispatch(repository, workflow=V2_WORKFLOW):
    """Start the daily episode by hand, with its email, as the Run workflow button does."""
    subprocess.run(["gh", "api", "-X", "POST", f"/repos/{repository}/actions/workflows/{workflow}/dispatches",
                    "-f", "ref=main", "-f", "inputs[custom_topic]=", "-f", "inputs[send_email]=true"],
                   capture_output=True, text=True, timeout=60, check=True)


def utc_text(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def todays_runs(repository, api_get, now, workflow=V2_WORKFLOW):
    """The workflow's runs created so far on today's Eastern date."""
    start = datetime.combine(now.astimezone(EASTERN).date(), time.min, tzinfo=EASTERN)
    path = f"/repos/{repository}/actions/workflows/{workflow}/runs"
    runs = []
    for page in range(1, 11):
        batch = api_get(path, {"created": f"{utc_text(start)}..{utc_text(now)}",
                               "per_page": 100, "page": page})["workflow_runs"]
        runs += batch
        if len(batch) < 100:
            return runs
    raise RuntimeError("GitHub history exceeded the 1,000-run search limit")


def backup_decision(repository, api_get=github_api_get, now=None, workflow=V2_WORKFLOW):
    """("start" | "wait" | "done" | "failed", explanation) for the backup check.

    After 4 p.m. Eastern on an episode day the backup starts the episode unless a run today
    was triggered by hand, has started generation, or is still running and may be about to.
    Such a run that did not succeed is "failed": recovery stays manual, as it may already have
    paid for or sent an episode. Queued runs do not hold the backup back: a scheduled run that
    starts after the backup's trigger skips, as any same-day manual trigger suppresses automation.
    """
    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone(EASTERN)
    day = local_now.date()
    if local_now.weekday() in {4, 5}:
        return "done", "No episode is scheduled on Friday or Saturday."
    if local_now.hour < TARGET_HOUR:
        return "done", "It is not yet 4:00 p.m. Eastern, so the scheduled run can still start."
    running = None
    for run in todays_runs(repository, api_get, now, workflow):
        state = run.get("conclusion") or run["status"]
        outcome = "failed" if run.get("conclusion") in UNSUCCESSFUL else "done"
        if run["event"] == "workflow_dispatch":
            return outcome, f"Run {run['id']} was triggered by hand on {day} ({state}). {run['html_url']}"
        if run["event"] == "schedule" and generation_started(repository, run, api_get):
            return outcome, f"Automatic run {run['id']} started {day}'s episode ({state}). {run['html_url']}"
        if run["status"] == "in_progress":
            running = running or run
    if running:
        return "wait", f"Automatic run {running['id']} is still running. {running['html_url']}"
    return "start", f"No run has made {day}'s episode; GitHub did not start one."


def backup(dispatch=False, repository=REPOSITORY, api_get=gh_api, start=gh_dispatch,
           now_fn=None, sleep_fn=clock.sleep):
    """Run the backup check: 0 when today's episode was made, or the run it started succeeded."""
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    deadline = now_fn() + timedelta(minutes=BACKUP_WAIT_MINUTES)
    action, explanation = backup_decision(repository, api_get, now_fn())
    print(explanation, flush=True)
    while action == "wait" and now_fn() < deadline:
        sleep_fn(60)
        action, explanation = backup_decision(repository, api_get, now_fn())
        if action != "wait":
            print(explanation, flush=True)
    if action == "wait":
        print(f"Still running after {BACKUP_WAIT_MINUTES} minutes, so nothing was started.", flush=True)
        return 1
    if action == "failed":
        print("That run did not succeed. Recovery is manual, so nothing was started.", flush=True)
        return 1
    if action == "done":
        return 0
    if not dispatch:
        print("Would start the episode by hand (add --dispatch to start it).", flush=True)
        return 0
    triggered = now_fn() - timedelta(seconds=30)
    start(repository)
    print("Started the episode by hand.", flush=True)
    deadline = now_fn() + timedelta(minutes=BACKUP_WAIT_MINUTES)
    run = None
    while now_fn() < deadline:
        sleep_fn(30)
        started = [found for found in todays_runs(repository, api_get, now_fn())
                   if found["event"] == "workflow_dispatch" and parse_timestamp(found["created_at"]) >= triggered]
        if started:
            run = started[-1]  # newest first, so the earliest is the one started here
            if run["status"] == "completed":
                print(f"Episode run {run['id']} finished: {run['conclusion']}. {run['html_url']}", flush=True)
                return 0 if run["conclusion"] == "success" else 1
    where = f" Run {run['id']} is still {run['status']}. {run['html_url']}" if run else " Its run did not appear."
    print(f"The episode had not finished after {BACKUP_WAIT_MINUTES} minutes.{where}", flush=True)
    return 1


def backup_main(dispatch=False, **options):
    """The --backup command: the backup check, with a failure reported rather than raised."""
    try:
        return backup(dispatch=dispatch, **options)
    except Exception as error:
        detail = (getattr(error, "stderr", None) or "").strip()
        print(f"Backup check failed: {error} {detail}".strip(), file=sys.stderr)
        return 1


def wait_until_target(now_fn=None, sleep_fn=clock.sleep):
    """Use the runner's actual clock, not a predicted GitHub dispatch delay."""
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    local_now = now_fn().astimezone(EASTERN)
    target = datetime.combine(local_now.date(), time(TARGET_HOUR), tzinfo=EASTERN)
    if local_now < target:
        print(f"Runner ready; waiting until {target.isoformat()} to start the podcast.", flush=True)
    while local_now < target:
        sleep_fn(min(60, (target - local_now).total_seconds()))
        local_now = now_fn().astimezone(EASTERN)
    if local_now.date() != target.date():
        raise RuntimeError("The waiting runner resumed on a different Eastern day")
    print(f"4:00 p.m. target reached; actual Eastern time: {local_now.isoformat()}", flush=True)


def main(wait=False):
    try:
        event_name = os.environ["GITHUB_EVENT_NAME"]
        repository = os.environ["GITHUB_REPOSITORY"]
        run_id = os.environ["GITHUB_RUN_ID"]
        should_run, explanation = evaluate_run(
            event_name, repository, run_id, allow_early=wait,
        )
        if should_run and wait and event_name == "schedule":
            wait_until_target()
            # A manual trigger during the wait must still suppress this episode.
            should_run, explanation = evaluate_run(event_name, repository, run_id)
    except Exception as error:
        print(f"Could not verify run history; automatic generation stopped: {error}", file=sys.stderr)
        return 1

    print(explanation)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"should_run={str(should_run).lower()}\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
            summary.write(explanation + "\n")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wait-until-target", action="store_true",
                        help="Allow a runner from noon Eastern, then wait until 4 p.m.")
    parser.add_argument("--backup", action="store_true",
                        help="Backup check outside GitHub Actions: report whether today's episode needs starting.")
    parser.add_argument("--dispatch", action="store_true",
                        help="With --backup, start the episode by hand when needed and wait for it.")
    arguments = parser.parse_args()
    if arguments.backup:
        sys.exit(backup_main(dispatch=arguments.dispatch))
    sys.exit(main(wait=arguments.wait_until_target))
