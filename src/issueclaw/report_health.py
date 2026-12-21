"""Apologize in Slack when a scheduled report does not arrive.

`apologize` is for a pipeline that knows it failed. `check` is the watchdog for
runs that never started, hung or died before they could say anything.

This file uses only the standard library and runs straight from a checkout, so it
still works when installing dependencies is what broke. See docs/report-health.md.
"""

import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock_time
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

TIMEOUT = 20
ATTEMPTS = 4
LONGEST_WAIT = 90
QUEUE_PATIENCE = timedelta(minutes=30)
EVENT_TYPE = "report_failure"

WHY = {
    "ai_usage_limit": "We've hit our AI usage limit, so it couldn't be written.",
    "ai_error": "The AI service that writes it had a problem and didn't finish.",
    "draft_rejected": "The draft didn't pass our quality checks, so we held it back.",
    "github_evidence": "We couldn't load the GitHub activity it's based on.",
    "slack": "It was ready, but posting it to Slack didn't work.",
    "unknown": "Something went wrong on our side, and we don't know exactly what yet.",
    # Only the watchdog can tell these; they are not pipeline failure categories.
    "not_started": "It looks like it never started, and we don't know why yet.",
    "no_runner": "It's been stuck waiting for a machine to run on.",
}

# Slack documents that part of the operation may have succeeded after these.
UNCERTAIN = {"fatal_error", "internal_error", "request_timeout", "service_unavailable"}


class ServiceError(RuntimeError):
    """Slack or GitHub did not do what we asked."""


class Refused(ServiceError):
    """The service gave a definite no: nothing happened, and asking again won't help."""


class RateLimited(ServiceError):
    """Nothing happened; the service said when to come back."""

    def __init__(self, message, wait):
        super().__init__(message)
        self.wait = wait


class NoAnswer(ServiceError):
    """No usable reply. The request may or may not have been carried out."""


def request(label, url, token, payload=None, accept="application/json") -> str:
    headers = {"Accept": accept, "User-Agent": "issueclaw-report-health"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json; charset=utf-8"
    message = urllib.request.Request(url, data=data, headers=headers)
    # Unredirected: a redirect must never carry the token to another host.
    message.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(message, timeout=TIMEOUT) as response:
            return response.read().decode()
    except urllib.error.HTTPError as error:
        wait = error.headers.get("Retry-After")
        if error.code == 429 or (error.code == 403 and wait):
            seconds = float(wait) if wait and wait.isdigit() else 30
            raise RateLimited(f"{label}: rate limited", seconds) from None
        if error.code >= 500:
            raise NoAnswer(f"{label}: HTTP {error.code}") from None
        raise Refused(f"{label}: HTTP {error.code}") from None
    except (OSError, http.client.HTTPException) as error:
        raise NoAnswer(f"{label}: {type(error).__name__}") from None


def moment(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse(label, text) -> dict[str, Any]:
    try:
        return json.loads(text)
    except ValueError:
        raise NoAnswer(f"{label}: unreadable reply") from None


def pause(error, attempt):
    """Wait before another attempt, or give up by raising `error`."""
    seconds = error.wait if isinstance(error, RateLimited) else 2 * 2**attempt
    if attempt == ATTEMPTS - 1 or seconds > LONGEST_WAIT:
        raise error
    time.sleep(seconds)


def patiently(read):
    """Repeat a read, which is always safe to ask again."""
    for attempt in range(ATTEMPTS):
        try:
            return read()
        except (RateLimited, NoAnswer) as error:
            pause(error, attempt)
    raise AssertionError("unreachable")  # pragma: no cover


class Slack:
    def __init__(self, token):
        self.token = token
        self.url = os.environ.get("SLACK_API_URL", "https://slack.com/api").rstrip("/")

    def call(self, method, payload):
        label = f"Slack {method}"
        result = parse(
            label, request(label, f"{self.url}/{method}", self.token, payload)
        )
        if not result.get("ok"):
            code = result.get("error", "unknown_error")
            kind = NoAnswer if code in UNCERTAIN else Refused
            raise kind(f"{label}: {code}")
        return result

    def already_posted(self, channel, key, since):
        cursor = None
        while True:
            payload = {
                "channel": channel,
                "oldest": str(since.timestamp()),
                "limit": 200,
                "include_all_metadata": True,
            }
            if cursor:
                payload["cursor"] = cursor
            page = patiently(lambda: self.call("conversations.history", payload))
            for message in page["messages"]:
                metadata = message.get("metadata") or {}
                if (
                    metadata.get("event_type") == EVENT_TYPE
                    and (metadata.get("event_payload") or {}).get("key") == key
                ):
                    return True
            cursor = (page.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return False

    def post_once(self, channel, text, key, since):
        """INVARIANT: callers that run one after another post one message per key.

        Two callers in the same second can't see each other's message. Then only
        `client_msg_id` prevents a second one, and Slack does not document it.

        Before the first attempt an unreadable history is no reason to stay
        silent. After an attempt whose outcome we never learned it is: post again
        only once history shows that the earlier attempt did not land.
        """
        try:
            if self.already_posted(channel, key, since):
                return False
        except ServiceError as error:
            print(f"::warning::Could not look for an earlier apology ({error})")
        payload = {
            "channel": channel,
            "text": text,
            "unfurl_links": False,
            "unfurl_media": False,
            "metadata": {"event_type": EVENT_TYPE, "event_payload": {"key": key}},
            "client_msg_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{channel}/{key}")),
        }
        for attempt in range(ATTEMPTS):
            try:
                self.call("chat.postMessage", payload)
                return True
            except RateLimited as error:
                pause(error, attempt)
            except NoAnswer:
                time.sleep(2 * 2**attempt)
                if self.already_posted(channel, key, since):
                    return True
                if attempt == ATTEMPTS - 1:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover


class GitHub:
    def __init__(self, token, repository):
        self.token = token
        api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
        self.url = f"{api}/repos/{repository}"

    def get(self, path, query, accept="application/vnd.github+json"):
        url = f"{self.url}/{path}?{urllib.parse.urlencode(query)}"
        return patiently(
            lambda: request(f"GitHub {path}", url, self.token, None, accept)
        )

    def file(self, branch, path):
        return self.get(
            f"contents/{urllib.parse.quote(path)}",
            {"ref": branch},
            "application/vnd.github.raw+json",
        )

    def pages(self, path, field, query):
        """Every item, or an error: a partial list could hide the delivery."""
        items, page = [], 1
        while True:
            label = f"GitHub {path}"
            data = parse(
                label, self.get(path, {**query, "per_page": 100, "page": page})
            )
            items += data[field]
            if len(items) >= data["total_count"]:
                return items
            if not data[field]:
                raise NoAnswer(f"{label}: incomplete list")
            page += 1

    def runs(self, workflow, start, end):
        window = "..".join(
            moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            for moment in (start, end - timedelta(seconds=1))
        )
        return self.pages(
            f"actions/workflows/{urllib.parse.quote(workflow, safe='')}/runs",
            "workflow_runs",
            {"created": window},
        )

    def jobs(self, run):
        # All attempts: a report posted by the first attempt stays posted.
        return self.pages(f"actions/runs/{run['id']}/jobs", "jobs", {"filter": "all"})


class Status(NamedTuple):
    state: str  # delivered, late, or a key of WHY
    run_url: str = ""


def matching_jobs(jobs, wanted):
    """Jobs called `wanted`, also when a reusable workflow nests them.

    GitHub names those `caller / job`. An exact name wins; otherwise the trailing
    parts must match whole, so `post` never matches `repost` or `post / verify`.
    """
    exact = [job for job in jobs if job["name"] == wanted]
    found = exact or [job for job in jobs if job["name"].endswith(f" / {wanted}")]
    if len({job["name"] for job in found}) > 1:
        names = ", ".join(sorted({job["name"] for job in found}))
        raise ValueError(f"Job {wanted!r} is ambiguous; use the full name of: {names}")
    return found


def explain(run, jobs, now):
    """Why `run` has not delivered yet. Whether it delivered is decided elsewhere.

    A run without a runner can't report its own failure: it stays queued, or its
    jobs fail before their first step. Neither is a report that is running late.
    """
    if run["status"] == "completed":
        started = any(job.get("steps") for job in jobs)
        return Status("unknown" if started else "not_started", run["html_url"])
    if any(job["status"] == "in_progress" for job in jobs):
        return Status("late", run["html_url"])
    times = [run["created_at"], run.get("run_started_at")]
    times += [job.get(key) for job in jobs for key in ("created_at", "completed_at")]
    waiting = now - max(moment(value) for value in times if value)
    return Status("late" if waiting < QUEUE_PATIENCE else "no_runner", run["html_url"])


def most_hopeful(statuses):
    """A run that may still deliver outranks the others; then the newest one."""
    late = [status for status in statuses if status.state == "late"]
    return (late or statuses or [Status("not_started")])[0]


def job_status(github, evidence, start, end, now):
    missed, unmatched = [], None
    for run in github.runs(evidence["workflow"], start, end):
        jobs = github.jobs(run)
        found = matching_jobs(jobs, evidence["job"])
        if any(job["conclusion"] == "success" for job in found):
            return Status("delivered", run["html_url"])
        current = [job for job in found if job["run_attempt"] == run["run_attempt"]]
        if not found and run["conclusion"] == "success":
            unmatched = run["html_url"]
        elif current and all(job["status"] == "completed" for job in current):
            # Whatever else is still running, the report itself is over.
            missed.append(explain({**run, "status": "completed"}, jobs, now))
        else:
            missed.append(explain(run, jobs, now))
    if unmatched and not missed:
        # A misspelled job must not become a false apology every week.
        raise ValueError(f"No job named {evidence['job']!r} in {unmatched}")
    return most_hopeful(missed)


def state_status(github, evidence, start, end, now):
    """Only the state file decides delivery; `workflow` explains why it is missing."""
    status = Status("unknown")
    if "workflow" in evidence:
        # Read the runs first, so a run that finishes meanwhile counts as delivered.
        try:
            runs = github.runs(evidence["workflow"], start, end)
            status = most_hopeful([explain(run, github.jobs(run), now) for run in runs])
        except ServiceError as error:
            print(f"::warning::Could not look up today's run ({error})")
    state = json.loads(github.file(evidence["branch"], evidence["path"]))
    if state.get("last_cutoff"):
        cutoff = moment(state["last_cutoff"])
        if cutoff.tzinfo is None:
            raise ValueError("last_cutoff has no UTC offset")
        if cutoff >= start:
            return Status("delivered")
    return status


def next_due(report, skipped, today):
    """The next local date this report is due, or None within two months."""
    for days in range(1, 61):
        day = today + timedelta(days=days)
        if day.weekday() in report["weekdays"] and day.isoformat() not in skipped:
            return day
    return None


def day_in_words(day, today):
    days = (day - today).days
    if days == 1:
        return "tomorrow"
    if days < 7:
        return f"on {day:%A}"
    if days == 7:
        return f"next {day:%A}"
    return f"on {day.day} {day:%B}"


def escaped(text):
    """Slack control characters off, so a name can neither ping nor break the link."""
    text = " ".join(text.split())
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def link(run_url):
    # An apology without a link beats no apology.
    if not re.fullmatch(r"https://[^\s|<>]+", run_url):
        return ""
    return f"<{escaped(run_url)}|Details>"


def apology(report, reason, run_url, *, day=None, due=""):
    """One short message. `day` names the date when it is not today's report."""
    name = escaped(report)
    subject = f"the {name} for {day.day} {day:%B}" if day else f"today's {name}"
    if reason == "late":
        parts = [
            f"Sorry, {subject} is running late.",
            "It's still being put together and will show up here if it finishes.",
        ]
    else:
        parts = [f"Sorry, {subject} didn't go out.", WHY.get(reason, WHY["unknown"])]
        if reason == "ai_usage_limit":
            parts.append(
                f"The next one is due {due}, if the limit has reset by then."
                if due
                else "We'll try again at the next scheduled time, if the limit has"
                " reset by then."
            )
        elif due:
            parts.append(f"The next one is due {due}.")
        else:
            parts.append("We'll try again at the next scheduled time.")
    return " ".join([*parts, link(run_url)]).strip()


def failure_key(report, day):
    """Keep in step with every caller: the same report name and local date."""
    slug = re.sub(r"[\W_]+", "-", report.lower()).strip("-")
    return f"report-failure/{slug}/{day.isoformat()}"


def deliver(report, channel, day, text, dry_run):
    if dry_run:
        print(f"{report}: would post to {channel}: {text}")
        return
    token = os.environ.get("SLACK_BOT_TOKEN")
    if not token:
        raise Refused("SLACK_BOT_TOKEN is not set")
    midnight = datetime.combine(day, clock_time(), timezone.utc)
    # A day of slack covers every time zone, and a --date that is still ahead.
    since = min(midnight, datetime.now(timezone.utc)) - timedelta(days=1)
    posted = Slack(token).post_once(channel, text, failure_key(report, day), since)
    print(f"{report}: {'apologized' if posted else 'an apology is already there'}")


def is_today_somewhere(day, now):
    return (
        (now - timedelta(hours=12)).date() <= day <= (now + timedelta(hours=14)).date()
    )


def apologize(args):
    today = is_today_somewhere(args.date, datetime.now(timezone.utc))
    text = apology(
        args.report, args.category, args.run_url, day=None if today else args.date
    )
    deliver(args.report, args.channel, args.date, text, args.dry_run)


def check_report(report, config, now, github, run_url, dry_run):
    today = now.date()
    skipped = {*config.get("skip_dates", []), *report.get("skip_dates", [])}
    due = clock_time.fromisoformat(report["due"])
    if (
        today.weekday() not in report["weekdays"]
        or today.isoformat() in skipped
        or now.time() < due
    ):
        print(f"{report['name']}: nothing due yet")
        return
    # Local midnights, so a day is 23 or 25 hours long when the clocks change.
    start = datetime.combine(today, clock_time(), now.tzinfo)
    end = datetime.combine(today + timedelta(days=1), clock_time(), now.tzinfo)
    evidence = report["evidence"]
    look = {"state": state_status, "job": job_status}[evidence["kind"]]
    status = look(github, evidence, start, end, now)
    if status.state == "delivered":
        print(f"{report['name']}: delivered")
        return
    following = next_due(report, skipped, today)
    text = apology(
        report["name"],
        status.state,
        status.run_url or run_url,
        due=day_in_words(following, today) if following else "",
    )
    deliver(report["name"], report["channel"], today, text, dry_run)


def check(args):
    config = json.loads(args.config.read_text(encoding="utf-8"))
    zone = ZoneInfo(config["timezone"])
    now = args.now or datetime.now(timezone.utc)
    now = now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
    github = GitHub(os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPOSITORY"])
    broken = []
    for index, report in enumerate(config["reports"]):
        name = f"report {index + 1}"
        try:
            name = report["name"]
            check_report(report, config, now, github, args.run_url, args.dry_run)
        # Whatever is wrong with one report, the others still get their check.
        except Exception as error:
            broken.append(name)
            print(f"::error::{name}: {type(error).__name__}: {error}")
    if broken:
        raise Refused(f"Could not finish checking: {', '.join(broken)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    one = commands.add_parser("apologize", help="say that one report did not go out")
    one.add_argument("--channel", required=True)
    one.add_argument("--report", required=True)
    one.add_argument("--date", type=date.fromisoformat, required=True)
    # Free text: an empty or newer category must still produce an apology.
    one.add_argument("--category", default="unknown")
    one.set_defaults(run=apologize)
    every = commands.add_parser("check", help="find reports that did not arrive today")
    every.add_argument("--config", type=Path, required=True)
    every.add_argument("--now", type=moment)
    every.set_defaults(run=check)
    for command in (one, every):
        command.add_argument("--run-url", required=True)
        command.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        args.run(args)
    except (RuntimeError, OSError, KeyError, ValueError) as error:
        print(f"::error::{type(error).__name__}: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
