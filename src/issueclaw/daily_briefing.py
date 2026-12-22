"""Daily learning briefings: collect evidence, then publish a resumable Slack thread.

Company scope and schedule belong in the calling knowledge repository. State lives
on a separate Git branch; collection and generation never edit the Linear mirror.
"""

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import yaml

from issueclaw import briefing_media, briefing_pr_videos
from issueclaw.briefing_generation_trace import claude_tracing, cost_metrics
from issueclaw.briefing_config import load_config, prepared_config
from issueclaw.ci_evidence import collect_default_branch_ci
from issueclaw.ci_repair import briefing_snapshot
from issueclaw import briefing_trace as trace
from issueclaw import learning_videos as lessons
from issueclaw import report_evidence as report
from issueclaw import slack_canvas
from issueclaw.slack_files import SlackFiles, SlackRejected, mrkdwn

# chat.postMessage refuses markdown_text over 12,000 characters. The rest is room
# for the Canvas link, lesson rules and coverage note added around the draft.
SLACK_TEXT_LIMIT = 10_000
ABANDONED_KEPT = 20
DEFAULT_INVITATION = "Open the full report for the details."
# What a malformed or rejected draft raises while it is being checked.
DRAFT_ERRORS = (
    RuntimeError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    slack_canvas.click.ClickException,
)


class BriefingFailure(RuntimeError):
    """A failure whose reason the failure notice can explain to readers."""

    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


@contextmanager
def failing_as(category):
    """Name the reason for any failure in this block, keeping a more specific one."""
    try:
        yield
    except BriefingFailure:
        raise
    except Exception as error:
        raise BriefingFailure(category, describe(error)) from error


def failure_category(error):
    if isinstance(error, BriefingFailure):
        return error.category
    if isinstance(error, (SlackRejected, httpx.HTTPError)):
        return "slack"
    if isinstance(error, report.EvidenceRequestError):
        return "github_evidence"
    return "unknown"


def describe(error):
    """One short line; HTTP errors are named only, since they quote signed URLs."""
    if isinstance(error, (httpx.HTTPError, subprocess.SubprocessError)):
        return type(error).__name__
    return " ".join(str(error).split())[:500] or type(error).__name__


def warn(message):
    print("::warning::" + " ".join(message.split()), flush=True)


def write_output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as output:
            output.writelines(f"{key}={value}\n" for key, value in values.items())


def best_effort(name, degraded, action):
    """Run an optional step; a failure is recorded and never stops delivery."""
    try:
        return action()
    except Exception as error:
        degraded.append(name)
        warn(f"Briefing continued without {name}: {describe(error)}")
        return None


def previous_cutoff(end, weekdays):
    start = end - timedelta(days=1)
    while start.weekday() not in weekdays:
        start -= timedelta(days=1)
    return start


def window(now, zone, hour, weekdays=None):
    weekdays = set(range(7) if weekdays is None else weekdays)
    if not weekdays or not weekdays <= set(range(7)):
        raise ValueError("weekdays must contain weekday numbers from 0 to 6")
    local = now.astimezone(ZoneInfo(zone))
    end = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if local < end:
        end -= timedelta(days=1)
    while end.weekday() not in weekdays:
        end -= timedelta(days=1)
    return previous_cutoff(end, weekdays).astimezone(timezone.utc), end.astimezone(
        timezone.utc
    )


def coverage_window(config, now, last_cutoff=None, cutoff=None):
    start, end = window(now, config["timezone"], config["hour"], config.get("weekdays"))
    if cutoff:
        end = report.instant(cutoff)
        # A recovery must not skip unseen work by advancing the durable cursor.
        if end.tzinfo is None or end > now:
            raise ValueError("cutoff must be timezone-aware and no later than now")
        end = end.astimezone(timezone.utc)
        start = previous_cutoff(
            end.astimezone(ZoneInfo(config["timezone"])),
            config.get("weekdays", range(7)),
        ).astimezone(timezone.utc)
    if last_cutoff:
        zone, last = ZoneInfo(config["timezone"]), report.instant(last_cutoff)
        behind = end.astimezone(zone).date() - last.astimezone(zone).date()
        # Past the cap, summarize a normal window; coverage_note() names the gap.
        if behind.days <= config.get("max_catchup_days", 4) or last >= start:
            start = last
    return start, end


def coverage_note(config, start, last_cutoff):
    """One sentence naming the period no briefing covers; empty when there is none."""
    if not last_cutoff or start <= report.instant(last_cutoff):
        return ""
    since, until = (
        f"{moment.day} {moment:%B %Y at %H:%M}"
        for moment in (
            instant.astimezone(ZoneInfo(config["timezone"]))
            for instant in (report.instant(last_cutoff), start)
        )
    )
    return (
        f"Changes merged between {since} and {until} are not covered by any briefing."
    )


def abandon_draft(state, now, reason):
    """Stop an unfinished draft from blocking a new one; the caller saves the state.

    A posted top-level message means its readers got it, so its window is done.
    Otherwise its receipts go too: they belong to content that no longer exists.
    """
    pending = state.pop("pending")
    cutoff = pending["cutoff"]
    receipt = state.get("messages", {}).get(cutoff + "/01-toplevel.md", {})
    posted = "ts" in receipt
    if posted:
        last = state.get("last_cutoff")
        if not last or report.instant(last) < report.instant(cutoff):
            state["last_cutoff"] = cutoff
    else:
        for key in ("messages", "canvas", "lesson_videos"):
            state.pop(key, None)
    state["abandoned"] = (
        state.get("abandoned", [])
        + [
            {
                "cutoff": cutoff,
                "run_id": pending.get("run_id"),
                "delivered": posted,
                "reason": reason,
                "at": now.isoformat(),
            }
        ]
    )[-ABANDONED_KEPT:]
    outcome = "already posted" if posted else "never confirmed as posted"
    warn(f"Abandoned the {cutoff} draft ({outcome}): {reason}")


class StateStore:
    def __init__(self, repo, branch, channel):
        self.repo, self.branch = repo, branch
        self.path = f"briefings/{channel}.json"
        self.sha = None

    def api(self, endpoint, method="GET", data=None):
        env = dict(os.environ)
        env["GH_TOKEN"] = os.environ["GITHUB_TOKEN"]
        args = ["gh", "api", endpoint, "--method", method]
        if data is not None:
            args += ["--input", "-"]
        result = subprocess.run(
            args,
            input=json.dumps(data) if data else None,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        if result.returncode:
            # Only a verified missing resource is an empty initial checkpoint.
            if method == "GET" and "(HTTP 404)" in result.stderr:
                return None
            raise RuntimeError(f"Checkpoint API failed: {method} {endpoint}")
        return json.loads(result.stdout)

    def read(self):
        data = self.api(f"repos/{self.repo}/contents/{self.path}?ref={self.branch}")
        if data is None:
            return {"messages": {}, "last_cutoff": None}
        self.sha = data["sha"]
        return json.loads(base64.b64decode(data["content"]))

    def save(self, state):
        if self.api(f"repos/{self.repo}/git/ref/heads/{self.branch}") is None:
            repo = self.api(f"repos/{self.repo}")
            if repo is None:
                raise RuntimeError("Caller repository is unavailable")
            ref = self.api(f"repos/{self.repo}/git/ref/heads/{repo['default_branch']}")
            if ref is None:
                raise RuntimeError("Default branch is unavailable")
            self.api(
                f"repos/{self.repo}/git/refs",
                "POST",
                {"ref": f"refs/heads/{self.branch}", "sha": ref["object"]["sha"]},
            )
        payload = {
            "message": "Record daily briefing delivery",
            "branch": self.branch,
            "content": base64.b64encode(
                (json.dumps(state, indent=2) + "\n").encode()
            ).decode(),
        }
        if self.sha:
            payload["sha"] = self.sha
        endpoint = f"repos/{self.repo}/contents/{self.path}"
        for attempt in range(3):
            try:
                result = self.api(endpoint, "PUT", payload)
            except (RuntimeError, subprocess.TimeoutExpired):
                # One lost response must not lose a briefing, but another writer's
                # newer state must not be overwritten either.
                if attempt == 2:
                    raise
                time.sleep(2)
                current = self.api(f"{endpoint}?ref={self.branch}") or {}
                if base64.b64decode(current.get("content", "")) == base64.b64decode(
                    payload["content"]
                ):
                    self.sha = current["sha"]
                    return
                if current.get("sha") != self.sha:
                    raise
                continue
            if result is None:
                raise RuntimeError("Checkpoint write returned no content")
            self.sha = result["content"]["sha"]
            return


class Slack(SlackFiles):
    def api(self, method, payload):
        response = None
        for attempt in range(4):
            try:
                response = self.client.post(method, json=payload)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # Never sent, so sending it again cannot post twice.
                if attempt == 3:
                    raise SlackRejected("Slack could not be reached") from None
                time.sleep(2)
                continue
            if response.status_code != 429:
                break
            if attempt == 3:
                raise SlackRejected("Slack rate limit: retry the prepared thread later")
            time.sleep(min(float(response.headers.get("Retry-After", "2")), 30))
        if response is None:
            raise RuntimeError("Slack request was not attempted")
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            error = data.get("error", "unknown error")
            # Slack says part of these requests may have been carried out.
            if error in {"fatal_error", "internal_error", "request_timeout"}:
                raise BriefingFailure("slack", f"Slack {method}: {error}")
            raise SlackRejected(f"Slack {method}: {error}")
        return data

    def find(self, key):
        if self.history is None:
            self.history = []
            cursor = None
            while True:
                payload = {
                    "channel": self.channel,
                    "limit": 100,
                    "oldest": str(
                        (datetime.now(timezone.utc) - timedelta(days=60)).timestamp()
                    ),
                    "include_all_metadata": True,
                }
                if cursor:
                    payload["cursor"] = cursor
                data = self.api("conversations.history", payload)
                self.history.extend(data["messages"])
                cursor = data.get("response_metadata", {}).get("next_cursor")
                if not cursor:
                    break
        for message in self.history:
            if message.get("metadata", {}).get("event_payload", {}).get("key") == key:
                return message
        # Replies are absent from conversations.history: search the tagged parent.
        cutoff = key.split("/", 1)[0]
        parent = next(
            (
                m
                for m in self.history
                if m.get("metadata", {}).get("event_payload", {}).get("key")
                == cutoff + "/01-toplevel.md"
            ),
            None,
        )
        if parent:
            cursor = None
            while True:
                payload = {
                    "channel": self.channel,
                    "ts": parent["ts"],
                    "limit": 100,
                    "include_all_metadata": True,
                }
                if cursor:
                    payload["cursor"] = cursor
                data = self.api("conversations.replies", payload)
                for message in data["messages"]:
                    if (
                        message.get("metadata", {}).get("event_payload", {}).get("key")
                        == key
                    ):
                        return message
                cursor = data.get("response_metadata", {}).get("next_cursor")
                if not cursor:
                    break
        return None

    def post(self, text, key, thread):
        payload = slack_canvas.markdown_message_payload(
            text, self.channel, thread or ""
        )
        payload.update(
            metadata={
                "event_type": "daily_learning_briefing",
                "event_payload": {"key": key},
            },
            client_msg_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{self.channel}/{key}")),
        )
        message = self.api("chat.postMessage", payload)
        self.history = None
        return message["ts"]


def post_once(text, key, state, slack, save, thread=None):
    """Checkpoint a post and recover uncertain acceptance before any retry."""
    ledger = state.setdefault("messages", {})
    if key in ledger and "ts" not in ledger[key]:
        recovered = slack.find(key)
        if not recovered:
            raise BriefingFailure(
                "slack",
                "Uncertain Slack delivery: inspect thread before clearing checkpoint intent",
            )
        ledger[key] = {"ts": recovered["ts"]}
        save(state)
    if key not in ledger:
        ledger[key] = {"intent": True}
        save(state)
        try:
            ts = slack.post(text, key, thread)
        except SlackRejected:
            del ledger[key]
            save(state)
            raise
        except Exception:
            # The response was lost, not necessarily the message: look before failing.
            time.sleep(2)
            slack.history = None
            recovered = slack.find(key)
            if not recovered:
                raise
            ts = recovered["ts"]
        ledger[key] = {"ts": ts}
        save(state)
    return ledger[key]["ts"]


def already_delivered(state, cutoff):
    last = state.get("last_cutoff")
    return bool(last) and report.instant(last) >= report.instant(cutoff)


def publish(
    messages,
    state,
    cutoff,
    slack,
    save,
    *,
    canvas_invitation=None,
    taught=None,
    reviewed=None,
    capability_videos=None,
):
    """Post the briefing and finish its day; return what failed after delivery.

    The day is done once the first message is posted. Replies are inventories that
    the run's artifact keeps too, so a failed one is reported but not retried.
    """
    if already_delivered(state, cutoff):
        return []
    # Completed cutoffs are guarded by last_cutoff; only the pending thread needs
    # receipts. Bound the state file instead of accumulating daily inventories.
    ledger = {
        key: receipt
        for key, receipt in state.setdefault("messages", {}).items()
        if key.startswith(cutoff + "/")
    }
    state["messages"] = ledger
    (name, text), *replies = messages
    key = cutoff + "/" + name
    # An abandoned draft for this same window may have been posted unseen.
    if key not in ledger and any(
        row["cutoff"] == cutoff for row in state.get("abandoned", [])
    ):
        if found := slack.find(key):
            ledger[key] = {"ts": found["ts"]}
    try:
        thread = post_once(text, key, state, slack, save)
    except Exception:
        if "ts" not in ledger.get(key, {}):
            raise
        # Posted; only saving its receipt failed, and the checkpoint below repeats it.
        thread = ledger[key]["ts"]
    state.pop("pending", None)
    state["last_cutoff"] = cutoff
    if canvas_invitation is not None:
        state["last_canvas_invitation"] = canvas_invitation
    if taught is not None:
        # recorded with the completed cutoff, so a retried publication can't double it
        state["taught_lessons"] = taught
    if reviewed is not None:
        state["reviewed_prs"] = reviewed
    if capability_videos is not None:
        state["capability_videos"] = capability_videos
    degraded = []
    best_effort("checkpoint", degraded, lambda: save(state))
    for name, text in replies:
        best_effort(
            "inventory_replies",
            degraded,
            lambda: post_once(text, cutoff + "/" + name, state, slack, save, thread),
        )
    return degraded


def attach_message_files(
    slack,
    ts,
    file_ids,
    *,
    what="video",
    markdown=None,
    expected_text=None,
    replace=False,
):
    """Share existing uploads on the bot's TLDR, preserving its current text."""
    if not file_ids and markdown is None:
        return
    if any(not re.fullmatch(r"F[A-Z0-9]+", file) for file in file_ids):
        raise ValueError("Invalid Slack file ID")

    def read_message():
        data = slack.api(
            "conversations.history",
            {
                "channel": slack.channel,
                "oldest": ts,
                "latest": ts,
                "inclusive": True,
                "limit": 1,
            },
        )
        message = next((m for m in data["messages"] if m["ts"] == ts), None)
        if message is None:
            raise RuntimeError(f"Message {ts} is not visible; cannot attach {what}")
        return message

    message = read_message()
    existing = {file["id"] for file in message.get("files", [])}
    missing = list(dict.fromkeys(file for file in file_ids if file not in existing))
    if replace and existing != set(file_ids):
        missing = list(dict.fromkeys(file_ids))
    if markdown is not None and message["text"] not in {
        mrkdwn(markdown),
        expected_text,
    }:
        raise RuntimeError(
            "Existing briefing text differs from the artifact; cannot reformat"
        )
    if not missing and markdown is None:
        return
    payload = {"channel": slack.channel, "ts": ts, "as_user": True}
    if missing:
        payload["file_ids"] = missing
    if markdown is not None:
        payload["markdown_text"] = markdown
    else:
        payload["text"] = message["text"]
        # Supplying text without blocks makes chat.update discard native lists.
        if "blocks" in message:
            payload["blocks"] = message["blocks"]
    slack.api("chat.update", payload)
    attached = set()
    for attempt in range(3):
        updated = read_message()
        attached = {file["id"] for file in updated.get("files", [])}
        if set(file_ids) == attached if replace else set(file_ids) <= attached:
            if markdown is not None and re.search(r"(?m)^ *- ", markdown):
                lists = [
                    element
                    for block in updated.get("blocks", [])
                    for element in block.get("elements", [])
                    if element.get("type") == "rich_text_list"
                ]
                if not lists:
                    raise RuntimeError(
                        "Slack did not return native lists after formatting"
                    )
                if re.search(r"(?m)^ {2,}- ", markdown) and not any(
                    element.get("indent", 0) > 0 for element in lists
                ):
                    raise RuntimeError("Slack did not retain nested bullet items")
            return
        if attempt < 2:
            time.sleep(2)
    absent = sorted(set(file_ids) - attached)
    problem = (
        f"does not show the {what} ({', '.join(absent)})"
        if absent
        else f"still shows other files ({', '.join(sorted(attached - set(file_ids)))})"
    )
    raise RuntimeError(f"Slack accepted the update, but message {ts} {problem}")


def attach_canvas_card(state, cutoff, parent_name, slack):
    """Show the Canvas as a card on the message, which already links to it."""
    parent = state["messages"][cutoff + "/" + parent_name]["ts"]
    canvas_id = state["canvas"]["receipt"]["canvas_id"]
    attach_message_files(slack, parent, [canvas_id], what="Canvas card", replace=True)


def post_learning_videos(state, cutoff, summary, slack, save):
    """Share the lesson videos on one separate channel post."""
    text, files = summary
    ts = post_once(text, cutoff + "/02-learning-video.md", state, slack, save)
    attach_message_files(slack, ts, files, what="learning video", replace=True)
    return ts


def learning_video_summary(found, file_ids, permalinks=None):
    """The video post: one line a lesson, linked so it works without the attachment."""
    if not found:
        raise ValueError("Video delivery needs a learning summary")
    lines = []
    for lesson in found:
        link = (permalinks or {}).get(str(lesson.get("n")))
        lines.append(
            lessons.tldr_line([lesson]).strip()
            + (f" [Watch the video]({link})" if link else "")
        )
    return "\n".join(lines), file_ids


def repair_video_attachment(
    out, state, slack, save, file_ids, *, format_message=False, split_delivery=False
):
    """Attach a recovered clip without reposting or advancing the coverage window."""
    delivery = json.loads((out / "delivery.json").read_text())
    cutoff = delivery["cutoff"]
    if state.get("last_cutoff") != cutoff or state.get("pending"):
        raise RuntimeError("Video repair requires the latest completed briefing")
    receipt = state.get("messages", {}).get(cutoff + "/" + delivery["files"][0], {})
    if not receipt.get("ts"):
        raise RuntimeError("Missing completed briefing message receipt")
    if split_delivery:
        if format_message:
            raise ValueError(
                "Split delivery and formatting repairs are separate operations"
            )
        attach_canvas_card(state, cutoff, delivery["files"][0], slack)
        ts = post_learning_videos(
            state,
            cutoff,
            learning_video_summary(
                lessons.lessons_of(out),
                file_ids,
                {
                    n: row["permalink"]
                    for n, row in state.get("lesson_videos", {})
                    .get("files", {})
                    .items()
                    if row.get("permalink")
                },
            ),
            slack,
            save,
        )
        state["video_repair"] = {
            "cutoff": cutoff,
            "ts": ts,
            "files": file_ids,
            "split": True,
        }
        save(state)
        return
    markdown = None
    expected_text = None
    if format_message:
        info = json.loads((out / "window.json").read_text())
        if info.get("delivery_format") != "canvas":
            raise RuntimeError("Formatting repair requires Canvas delivery")
        markdown = (
            (out / "messages" / delivery["files"][0])
            .read_text(encoding="utf-8")
            .strip()
        )
        titles = info.get("slack_summary_format") == "titles"
        actions = info.get("slack_summary_format") == "actions"
        markdown = slack_text(markdown, info)
        if not actions:
            markdown = lessons.with_rules(
                markdown,
                lessons.lessons_of(out),
                before_last_line=titles,
            )
        url = state["canvas"]["receipt"]["url"]
        # Accept only the exact original wording when moving its old footer link.
        if actions:
            expected_text = mrkdwn(canvas_message_link(markdown, url, bottom=True))
        elif titles:
            body, _, invitation = markdown.rpartition("\n")
            expected_text = mrkdwn(body + f"\n[{invitation}]({url})")
        else:
            expected_text = mrkdwn(markdown + f"\n[Full report in Slack Canvas]({url})")
        markdown = canvas_message_link(markdown, url, titles=titles, bottom=actions)
    attach_message_files(
        slack, receipt["ts"], file_ids, markdown=markdown, expected_text=expected_text
    )
    state["video_repair"] = {"cutoff": cutoff, "ts": receipt["ts"], "files": file_ids}
    if format_message:
        state["video_repair"]["formatted"] = True
    save(state)


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, default=str) + "\n")


def read_ticket(path):
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        return None
    pieces = text.split("---", 2)
    data = yaml.safe_load(pieces[1]) or {}
    return {"path": str(path), "metadata": data, "body": pieces[2]}


def resume_draft(config, out, pending):
    """Restore the unfinished draft's artifact into `out`, all of it or none."""
    with tempfile.TemporaryDirectory(dir=out.parent) as folder:
        draft = Path(folder)
        subprocess.run(
            [
                "gh",
                "run",
                "download",
                pending["run_id"],
                "-R",
                os.environ["GITHUB_REPOSITORY"],
                "-n",
                "daily-learning-briefing",
                "-D",
                folder,
            ],
            env=dict(os.environ, GH_TOKEN=os.environ["GITHUB_TOKEN"]),
            check=True,
            timeout=180,
            capture_output=True,
        )
        prepared_config(config, draft)
        info = json.loads((draft / "window.json").read_text())
        info["resume"] = True
        write_json(draft / "window.json", info)
        shutil.copytree(draft, out, dirs_exist_ok=True)


def shared_capability_videos(config, state, store, *, preview=False):
    """Capabilities with a video, from this briefing and those it shares memory with.

    Another team's memory is read, never written. If it can't be read, the briefing
    goes on: a repeated video is better than no briefing. A preview has no state of its
    own, so it reads this briefing's memory the same way."""
    known = [state.get("capability_videos", [])]
    for other in config.get("learning_videos", {}).get("share_memory_with", []):
        if other["channel"] == config["channel"] and not preview:
            continue
        reader = StateStore(store.repo, other["state_branch"], other["channel"])
        try:
            known.append(reader.read().get("capability_videos", []))
        except (RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            warn(f"Another briefing's video memory is unavailable: {describe(error)}")
    return lessons.merge_capability_videos(*known)


def prepare(
    config, mirror, out, state, now, cutoff=None, *, save, capability_videos=()
):
    out.mkdir(parents=True, exist_ok=True)
    if pending := state.get("pending"):
        zone = ZoneInfo(config["timezone"])
        day = report.instant(pending["cutoff"]).astimezone(zone).date()
        if day >= now.astimezone(zone).date():
            try:
                resume_draft(config, out, pending)
                return
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                reason = f"its artifact cannot be reused ({describe(error)})"
        else:
            reason = "it belongs to an earlier day"
        abandon_draft(state, now, reason)
        save(state)
    write_json(out / "briefing-config.json", config)
    start, end = coverage_window(config, now, state.get("last_cutoff"), cutoff)
    if state.get("last_cutoff"):
        previous = report.instant(state["last_cutoff"])
        if previous >= end:
            write_json(
                out / "window.json",
                {"already_posted": True, "end_exclusive": end.isoformat()},
            )
            return
    history_start = min(start, end - timedelta(days=30))
    with failing_as("github_evidence"):
        manifest = report.collect(
            config,
            history_start,
            end,
            out / "evidence",
            include_open=True,
            compact=True,
        )
        if not manifest["complete"]:
            raise RuntimeError("Incomplete GitHub evidence; publication is blocked")
    tickets = set()
    inventory = []
    reading_index = []
    review_records = []
    records = out / "pr-records"
    records.mkdir(exist_ok=True)
    for source in manifest["repositories"]:
        rows = json.loads((out / "evidence" / source["file"]).read_text())
        for row in rows:
            review_records.append(row)
            merged = row.get("mergedAt")
            in_window = bool(merged and start <= report.instant(merged) < end)
            active = row["state"] == "OPEN"
            record_file = f"{row['repo'].replace('/', '--')}--{row['number']}.json"
            write_json(records / record_file, row)
            reading_index.append(
                {
                    "pr": f"{row['repo']}#{row['number']}",
                    "file": "pr-records/" + record_file,
                    "daily_merged": in_window,
                    "current_open": active,
                    "review_events": len(row.get("reviews", [])),
                    "inline_review_comments": len(row.get("review_comments", [])),
                }
            )
            if in_window or active:
                tickets.update(row["ticket_mentions"])
                entry = {
                    k: row.get(k)
                    for k in (
                        "repo",
                        "number",
                        "title",
                        "url",
                        "person",
                        "requested_reviewers",
                        "reviewDecision",
                        "headRefOid",
                        "baseRefName",
                        "mergedAt",
                        "waiting",
                    )
                }
                entry["state"] = (
                    "merged" if in_window else ("draft" if row["isDraft"] else "open")
                )
                inventory.append(entry)
    ticket_rows = []
    active_states = {
        "In Progress",
        "Code Review",
        "To QA",
        "Product Verification",
        "To Fix",
        "Blocked",
    }
    changed_paths = set(
        subprocess.check_output(
            [
                "git",
                "log",
                "--since=" + start.isoformat(),
                "--until=" + end.isoformat(),
                "--name-only",
                "--format=",
                "--",
                "linear/",
            ],
            cwd=mirror,
            text=True,
        ).splitlines()
    )
    scope_terms = re.compile(
        "|".join(re.escape(r.split("/")[-1]) for r in config["repos"]), re.I
    )
    for path in sorted((mirror / "linear" / "teams").glob("*/issues/*.md")):
        ticket = read_ticket(path)
        if ticket is None:
            continue
        meta = ticket["metadata"]
        changed = path.relative_to(mirror).as_posix() in changed_paths
        relevant = path.parent.parent.name in config.get("teams", []) or bool(
            scope_terms.search(ticket["body"])
        )
        if (
            meta.get("identifier") in tickets
            or (changed and relevant)
            or (
                path.parent.parent.name in config.get("teams", [])
                and meta.get("status") in active_states
            )
        ):
            ticket_rows.append(ticket)
    related_files = []
    terms = re.compile(
        "|".join(
            re.escape(term)
            for term in [r.split("/")[-1] for r in config["repos"]]
            + config.get("context_terms", [])
        ),
        re.I,
    )
    for folder in (mirror / "linear" / "projects", mirror / "linear" / "documents"):
        for path in sorted(folder.rglob("*.md")):
            ticket = read_ticket(path)
            if (
                ticket
                and "report" not in path.name
                and terms.search(path.read_text(encoding="utf-8"))
            ):
                changed = subprocess.run(
                    [
                        "git",
                        "log",
                        "-1",
                        "--since=" + history_start.isoformat(),
                        "--until=" + end.isoformat(),
                        "--format=%cI",
                        "--",
                        str(path),
                    ],
                    cwd=mirror,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                if changed:
                    related_files.append(ticket)
    with failing_as("github_evidence"):
        ci = [collect_default_branch_ci(repo).model_dump() for repo in config["repos"]]
    freshness = subprocess.check_output(
        ["git", "log", "-1", "--format=%H %cI"], cwd=mirror, text=True
    ).strip()
    write_json(
        out / "window.json",
        {
            "start": start.isoformat(),
            "end_exclusive": end.isoformat(),
            "history_start": history_start.isoformat(),
            "timezone": config["timezone"],
            "snapshot_as_of": now.isoformat(),
            "mirror_commit": freshness,
            "already_posted": False,
            "coverage_note": coverage_note(config, start, state.get("last_cutoff")),
            "previous_canvas_invitation": state.get("last_canvas_invitation"),
            # lessons already taught, so the briefing picks something new
            "previous_lessons": state.get("taught_lessons", []),
            "previous_reviews": state.get("reviewed_prs", []),
            # kept for good: each capability gets one video, whatever its age
            "capability_videos": list(capability_videos),
            "capability_examples": lessons.without_video(
                config.get("learning_videos", {}).get("capability_examples", []),
                capability_videos,
            ),
        },
    )
    write_json(out / "inventory.json", inventory)
    write_json(out / "reading-index.json", reading_index)
    write_json(
        out / "review-learning-evidence.json", review_learning_evidence(review_records)
    )
    write_json(out / "tickets.json", ticket_rows)
    write_json(out / "context.json", related_files)
    write_json(out / "ci.json", ci)
    if config.get("ci_repair_repository"):
        write_json(out / "ci-repairs.json", briefing_snapshot(config["ci_repair_repository"], config["repos"]))
    messages = out / "messages"
    messages.mkdir(exist_ok=True)
    lines = [f"Full inventory · {start.isoformat()} → {end.isoformat()} (exclusive)"]
    for section in ("merged", "open", "draft"):
        lines.append("\n" + section.upper())
        for row in inventory:
            if row["state"] == section:
                reviewers = (
                    ", ".join(row.get("requested_reviewers") or []) or "none requested"
                )
                lines.append(
                    f"• [{row['repo']}#{row['number']}]({row['url']}) {row['title']} — author: {row['person']}; requested reviewers: {reviewers}; review: {row.get('reviewDecision') or 'no decision'}"
                )
    lines.append("\nRELEVANT TICKETS (current mirror)")
    for ticket in ticket_rows:
        m = ticket["metadata"]
        lines.append(
            f"• [{m.get('identifier')}]({m.get('url')}) {m.get('title')} — {m.get('status')}; owner: {m.get('assignee') or 'unassigned'}"
        )
    lines.append(
        f"\nCoverage: {len(inventory)} PR inventory rows; {len(ticket_rows)} active/linked tickets. Mirror: {freshness}. PR/reviewer/CI states are current snapshots, not historical cutoff states. Review history starts {history_start.isoformat()}. Missing default-branch runs mean unavailable, not healthy. Generated reports excluded from synthesis."
    )
    chunks, chunk = [], ""
    for line in lines:
        if len(chunk) + len(line) > 2800:
            chunks.append(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk:
        chunks.append(chunk)
    for i, text in enumerate(chunks, 2):
        (messages / f"{i:03d}-inventory.md").write_text(text, encoding="utf-8")
    # Stable names and manifest make retries independent of directory enumeration.
    write_json(
        out / "delivery.json",
        {
            "cutoff": end.isoformat(),
            "files": ["01-toplevel.md"]
            + [f"{i:03d}-inventory.md" for i in range(2, len(chunks) + 2)],
        },
    )
    configure_delivery(out, config)


def configure_delivery(out, config):
    """Opt into a full Canvas plus one TLDR; preserve the collected snapshot."""
    info = json.loads((out / "window.json").read_text())
    if info.get("already_posted"):
        return
    info.update(
        title=config.get("title", "Daily learning briefing"),
        audience=config.get(
            "audience", "Engineers working on the configured repositories"
        ),
        instructions=config.get("instructions", ""),
        people=config.get("people", {}),
        what_changed_order_last=config.get("what_changed_order_last", []),
    )
    write_json(out / "window.json", info)
    if config.get("delivery_format", "thread") != "canvas":
        return
    info["delivery_format"] = "canvas"
    info["review_video"] = config.get("learning_videos", {}).get("review", False)
    info["video_title_prefix"] = config.get("learning_videos", {}).get(
        "title_prefix", ""
    )
    if config.get("slack_summary_format") in {"titles", "actions"}:
        info["slack_summary_format"] = config["slack_summary_format"]
    if config.get("canvas_inventory") in {"merged", "none"}:
        info["canvas_inventory"] = config["canvas_inventory"]
    write_json(out / "window.json", info)
    delivery = json.loads((out / "delivery.json").read_text())
    delivery["inventory_files"] = delivery.get("inventory_files", delivery["files"][1:])
    delivery["files"] = ["01-toplevel.md"]
    date = (
        report.instant(delivery["cutoff"]).astimezone(ZoneInfo(info["timezone"])).date()
    )
    delivery["canvas_title"] = (
        f"{config.get('title', 'Daily learning briefing')} — {date}"
    )
    write_json(out / "delivery.json", delivery)
    top = out / "messages/01-toplevel.md"
    if top.exists() and not (out / "report.md").exists():
        (out / "report.md").write_text(
            top.read_text(encoding="utf-8"), encoding="utf-8"
        )


def delivery_digest(out, messages):
    info = json.loads((out / "window.json").read_text())
    content = messages
    if info.get("delivery_format") == "canvas":
        delivery = json.loads((out / "delivery.json").read_text())
        content = [
            messages,
            delivery["canvas_title"],
            (out / "canvas.md").read_text(encoding="utf-8"),
        ]
    # A resumed publication must share the same lessons and videos it was built with.
    for lesson in lessons.lessons_of(out):
        video = out / lesson["dir"] / "video.mp4"
        content.append(
            [
                lesson,
                hashlib.sha256(video.read_bytes()).hexdigest()
                if lesson["video"]
                else None,
            ]
        )
    return hashlib.sha256(json.dumps(content).encode()).hexdigest()


def upload_lesson_videos(out, state, save, slack):
    """Upload each lesson's video privately for the Canvas; {n: permalink}.

    A failed upload (e.g. a missing files:write scope) is recorded as skipped, so a
    retried publication builds the identical Canvas without it.
    """
    cutoff = json.loads((out / "delivery.json").read_text())["cutoff"]
    if state.get("lesson_videos", {}).get("cutoff") != cutoff:
        state["lesson_videos"] = {"cutoff": cutoff, "files": {}}
    receipts = state["lesson_videos"]["files"]
    for lesson in lessons.lessons_of(out):
        n = str(lesson["n"])
        if (
            not lesson["video"]
            or receipts.get(n, {}).get("permalink")
            or receipts.get(n, {}).get("skipped")
        ):
            continue
        receipt = receipts.get(n, {})
        try:
            if receipt.get("file"):
                # completed earlier; only the permalink lookup may be missing
                receipt["permalink"] = slack.file_info(receipt["file"])["permalink"]
            else:
                file = slack.start_upload(out / lesson["dir"] / "video.mp4")
                slack.complete_upload(file, lesson["title"], share=False)
                receipt = {"file": file}
                receipts[n] = receipt
                save(state)
                receipt["permalink"] = slack.file_info(file)["permalink"]
        except Exception as error:
            receipt = {**receipt, "skipped": describe(error)}
        receipts[n] = receipt
        save(state)
    return {n: r["permalink"] for n, r in receipts.items() if r.get("permalink")}


def publish_canvas(out, config, state, save, token, permalinks=None):
    """Reuse the report Canvas publisher with receipts on the durable state branch."""
    delivery = json.loads((out / "delivery.json").read_text())
    cutoff = delivery["cutoff"]
    if state.get("canvas", {}).get("cutoff") != cutoff:
        state["canvas"] = {"cutoff": cutoff, "receipt": {}}
    path = out / "canvas-state.json"
    content = lessons.fill_placeholders(
        (out / "canvas.md").read_text(encoding="utf-8"),
        lessons.lessons_of(out),
        permalinks or {},
    )

    def checkpoint(receipt):
        state["canvas"]["receipt"] = receipt
        save(state)

    def attempt():
        write_json(path, state["canvas"]["receipt"])
        return asyncio.run(
            slack_canvas.publish(
                content,
                delivery["canvas_title"],
                config["channel"],
                path,
                token,
                on_save=checkpoint,
            )
        )

    try:
        return attempt()
    except Exception:
        # A Canvas that exists but whose link could not be read deserves another look.
        if not state["canvas"]["receipt"].get("canvas_id"):
            raise
        time.sleep(2)
        return attempt()


def review_learning_evidence(records):
    """Keep review totals and usable dated comments separate from current snapshots."""
    evidence = {"review_events": 0, "inline_review_comments": 0, "comments": []}
    for row in records:
        for field, count in (
            ("reviews", "review_events"),
            ("review_comments", "inline_review_comments"),
        ):
            evidence[count] += len(row.get(field, []))
            for event in row.get(field, []):
                body = event.get("body")
                date = event.get("submitted_at") or event.get("created_at")
                if not (body and body.strip() and date and event.get("html_url")):
                    continue
                if event.get("body_available_at_cutoff") is False:
                    continue
                evidence["comments"].append(
                    {
                        "pr": f"{row['repo']}#{row['number']}",
                        "url": event["html_url"],
                        "reviewer": (event.get("user") or {}).get("login", "unknown"),
                        "date": date,
                        "body": body,
                    }
                )
    return evidence


def validate_review_learning(evidence, audit, top):
    """A claimed review pattern needs genuine comments from independent PRs."""

    def reject(detail):
        raise RuntimeError("Review learning audit: " + detail)

    for key in ("review_events", "inline_review_comments"):
        if audit.get(key) != evidence[key]:
            reject("review totals disagree with collected evidence")
    available = {(r["pr"], r["url"]) for r in evidence["comments"]}
    prs = {pr for pr, _ in available}
    inspected = set(audit.get("inspected_prs", []))
    if not inspected <= prs or len(inspected) < min(2, len(prs)):
        reject("inspect dated comments from independent PRs")
    patterns = audit.get("patterns")
    if not isinstance(patterns, list):
        reject("patterns must be an array")
    for pattern in patterns:
        citations = pattern.get("evidence", [])
        keys = {(r.get("pr"), r.get("url")) for r in citations}
        if not keys <= available or len({pr for pr, _ in keys}) < 2:
            reject("patterns need real comment URLs from at least two PRs")
        if not {pr for pr, _ in keys} <= inspected:
            reject("pattern sources must have been inspected")
        if (
            not pattern.get("summary", "").strip()
            or not pattern.get("shared_solution", "").strip()
        ):
            reject("explain the repeated problem and shared solution")
        if any(url not in top for _, url in keys):
            reject("the briefing must cite its review pattern evidence")
    if not patterns and not audit.get("no_pattern_reason", "").strip():
        reject("explain why no recurring problem is supported")
    if evidence["comments"] and re.search(
        r"no review (?:comments|evidence|reviews) (?:were |was |is )?(?:present|available|found)",
        top,
        re.I,
    ):
        reject("collected review evidence cannot be described as absent")
    if re.search(r"\ball[- ]green\b", top, re.I):
        raise RuntimeError("CI claims must name the observed checks and statuses")


def validate_coverage(inventory, audit):
    expected = {f"{row['repo']}#{row['number']}" for row in inventory}
    seen = [row.get("pr") for row in audit]
    if (
        len(seen) != len(set(seen))
        or set(seen) != expected
        or any(
            row.get("placement") not in {"story", "queue", "inventory"}
            or not str(row.get("reason", "")).strip()
            for row in audit
        )
    ):
        raise RuntimeError("PR coverage audit must explain each inventory entry once")


def canvas_title_summary(content, title, invitation, previous, problems):
    """Use the narrative's own headings; appendix inventories are added later.

    Editorial problems are appended to `problems`; the returned text is usable anyway.
    """
    invitation = invitation.strip()

    def normalized(text):
        return " ".join((text or "").split()).casefold()

    problem = None
    if not invitation or "\n" in invitation or len(invitation.split()) > 25:
        problem = "Canvas invitation must be one short line, at most 25 words"
    elif re.search(r"[\[\]<>]|https?://", invitation):
        problem = "Canvas invitation must be plain text without an invented link"
    elif normalized(invitation) == normalized(previous):
        problem = "Canvas invitation must differ from the previous briefing"
    if problem:
        problems.append(problem)
        invitation = DEFAULT_INVITATION
    headings, fence = [], None
    for line in content.splitlines():
        marker = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if marker:
            token = marker[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
            continue
        if fence is not None:
            continue
        heading = re.match(r"^\s{0,3}(#{2,6})\s+(.+?)(?:\s+#+\s*)?$", line)
        if heading:
            headings.append((len(heading[1]), heading[2].strip()))
    topics, section_level = [], None
    grouped_sections = {"waiting on people", "active work", "ci"}
    for index, (level, text) in enumerate(headings):
        # These two labels group effort/lesson titles; include them on quiet days
        # only when there are no child topics. Other headings remain visible.
        has_children = index + 1 < len(headings) and headings[index + 1][0] > level
        if text.casefold() in grouped_sections:
            if not has_children:
                problems.append(
                    f"Canvas section {text} needs concrete subheadings for Slack sub-items"
                )
            section_level = level
            topics.append("- " + text)
            continue
        if section_level is not None and level <= section_level:
            section_level = None
        if text.casefold() in {"what changed", "learning"} and has_children:
            continue
        topics.append(("  - " if section_level is not None else "- ") + text)
    if not topics:
        raise RuntimeError("Canvas title summary needs narrative topic headings")
    return f"**{title}**\n\n" + "\n".join(topics) + "\n\n" + invitation


def canvas_action_summary(summary, title, problems):
    """Render editorial action/awareness bullets without duplicating lesson posts.

    Counts and lengths go to `problems`. Extra awareness items are cut, since the
    Canvas has them; an extra action never is, because someone may be waiting on it.
    """
    keys = {"needs_attention", "for_awareness"}
    if not isinstance(summary, dict) or set(summary) != keys:
        raise RuntimeError("slack-summary.json needs needs_attention and for_awareness")
    for key, limit in (("needs_attention", 8), ("for_awareness", 3)):
        items = summary[key]
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            raise RuntimeError(f"{key} must be an array of bullet texts")
        if len(items) > limit:
            problems.append(f"{key} must be an array of at most {limit} bullets")
        if any(not item.strip() or len(item.splitlines()) > 1 for item in items):
            problems.append(f"{key} needs nonempty single-line bullet text")
    attention, awareness = (
        [" ".join(item.split()) for item in summary[key] if item.strip()]
        for key in ("needs_attention", "for_awareness")
    )
    attention = attention or ["No verified actions needed."]
    awareness = awareness[:3] or ["No material changes in this window."]
    text = (
        f"**{title}**\n\n**🔴 Needs attention**\n\n"
        + "\n".join("- " + item for item in attention)
        + "\n\n\n**🟢 For awareness**\n\n"
        + "\n".join("- " + item for item in awareness)
    )
    if len(text.split()) > 300:
        problems.append("Action summary exceeds 300 words; group related requests")
    return text


def slack_text(text, info):
    """The draft as Slack gets it: within its size limit, with any coverage gap named."""
    if len(text) > SLACK_TEXT_LIMIT:
        kept, newline, _ = text[:SLACK_TEXT_LIMIT].rpartition("\n")
        text = (kept if newline else text[:SLACK_TEXT_LIMIT]).rstrip()
        text += "\n\nShortened to fit in Slack."
    note = info.get("coverage_note")
    if not note:
        return text
    if info.get("slack_summary_format") == "titles":
        body, _, invitation = text.rpartition("\n")
        return f"{body}\n{note}\n\n{invitation}"
    return f"{text}\n\n{note}"


def canvas_message_link(text, url, *, titles=False, bottom=False):
    if bottom:
        return f"{text}\n\n[Open the daily briefing]({url})"
    return f"[Your daily briefing canvas]({url})\n\n{text}"


def canvas_slack_message(text, url, info, found):
    """Keep lesson takeaways in the follow-up post for action-first briefings.

    Without a Canvas the message still carries the people, actions and PR links, so
    it is worth posting; it says that the full report is missing.
    """
    if url is None:
        return text + "\n\nThe full report could not be added to Slack this time."
    if info.get("slack_summary_format") == "actions":
        return canvas_message_link(text, url, bottom=True)
    titles = info.get("slack_summary_format") == "titles"
    return canvas_message_link(
        lessons.with_rules(text, found, before_last_line=titles), url, titles=titles
    )


def validate_output(out, *, strict=False):
    """Check the draft, build the Canvas text and return the Slack messages.

    Evidence, citation, coverage and provenance problems always raise. Counts and
    lengths raise only when `strict`, while the model can still fix them; after that
    a slightly long briefing beats none, so they are warnings.
    """
    problems = []
    info = json.loads((out / "window.json").read_text())
    if info.get("already_posted"):
        return []
    if info.get("review_video"):
        lessons.select_topics(out, 1, review=True)
        selection = json.loads((out / "selection-audit.json").read_text())
        # Drafts from before the rename are still resumed and previewed.
        summary = selection.get("decision_summary") or selection.get("advisor_summary")
        if not isinstance(selection.get("candidates"), list) or not summary:
            raise ValueError("selection audit needs candidates and a decision summary")
        for candidate in selection["candidates"]:
            if any(
                not candidate.get(key)
                for key in (
                    "prs",
                    "idea",
                    "reuse",
                    "evidence",
                    "tradeoff",
                    "decision",
                    "reason",
                )
            ):
                raise ValueError(
                    "selection audit candidate lacks evidence or a reuse comparison"
                )
    delivery = json.loads((out / "delivery.json").read_text())
    title_summary = (
        info.get("delivery_format") == "canvas"
        and info.get("slack_summary_format") == "titles"
    )
    action_summary = (
        info.get("delivery_format") == "canvas"
        and info.get("slack_summary_format") == "actions"
    )
    # Each researched lesson replaces the learning the briefing wrote, where it wrote it.
    report_path = out / "report.md"
    narrative = (
        lessons.replace_learning(
            out, report_path.read_text(encoding="utf-8"), lessons.lessons_of(out)
        )
        if report_path.exists()
        else ""
    )
    if title_summary:
        text = canvas_title_summary(
            narrative,
            delivery["canvas_title"],
            invitation_of(out),
            info.get("previous_canvas_invitation"),
            problems,
        )
        (out / "messages/01-toplevel.md").write_text(text + "\n", encoding="utf-8")
    elif action_summary:
        text = canvas_action_summary(
            json.loads((out / "slack-summary.json").read_text(encoding="utf-8")),
            delivery["canvas_title"],
            problems,
        )
        (out / "messages/01-toplevel.md").write_text(text + "\n", encoding="utf-8")
    messages = [
        (name, (out / "messages" / name).read_text(encoding="utf-8").strip())
        for name in delivery["files"]
    ]
    if any(not text for _, text in messages):
        raise RuntimeError("Missing or empty briefing message")
    if any(len(text) > SLACK_TEXT_LIMIT for _, text in messages):
        problems.append(f"Slack message exceeds {SLACK_TEXT_LIMIT} characters")
    inventory = json.loads((out / "inventory.json").read_text())
    canvas_mode = info.get("delivery_format") == "canvas"
    if not (title_summary or action_summary) and len(messages[0][1].split()) > (
        180 if canvas_mode else 550
    ):
        problems.append(
            "TLDR exceeds 180 words"
            if canvas_mode
            else "Top-level briefing exceeds 550 words"
        )
    inventory_text = "\n".join(
        (out / "messages" / name).read_text(encoding="utf-8")
        for name in delivery.get("inventory_files", delivery["files"][1:])
    )
    if any(f"{row['repo']}#{row['number']}" not in inventory_text for row in inventory):
        raise RuntimeError("Inventory coverage is incomplete")
    validate_coverage(inventory, json.loads((out / "coverage.json").read_text()))
    if not (out / "coverage.md").read_text().strip():
        raise RuntimeError("Missing coverage explanation")
    validate_review_learning(
        json.loads((out / "review-learning-evidence.json").read_text()),
        json.loads((out / "review-learning.json").read_text()),
        (out / "report.md").read_text(encoding="utf-8")
        if canvas_mode
        else messages[0][1],
    )
    if canvas_mode:
        content = narrative.strip()
        if not content:
            raise RuntimeError("Missing full Canvas report")
        if info.get("canvas_inventory") in {"merged", "none"}:
            # Curate the reader's queue while retaining every source in artifacts.
            cited_urls = set(
                re.findall(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+", content)
            )
            linked_open = [
                row
                for row in inventory
                if row.get("state") in {"open", "draft"} and row["url"] in cited_urls
            ]
            if len(linked_open) > 8:
                problems.append("Curated report must cite at most 8 open/draft PRs")
        if info.get("canvas_inventory") == "merged":
            merged = [row for row in inventory if row.get("state") == "merged"]
            content += "\n\n## Merged PRs in this window\n\n"
            content += (
                "\n".join(
                    f"- [{row['repo']}#{row['number']}]({row['url']}) {row['title']} — author: {row['person']}"
                    for row in merged
                )
                or "No PRs merged in this window."
            )
            content += (
                "\n\nFull open/draft PR and ticket inventories are retained in the "
                "run's evidence artifact. The report highlights the work and review "
                "decisions worth acting on."
            )
        elif info.get("canvas_inventory") != "none":
            canvas_inventory = re.sub(r"(?m)^• ", "- ", inventory_text)
            for section, label in (
                ("MERGED", "Merged PRs"),
                ("OPEN", "Open PRs"),
                ("DRAFT", "Draft PRs"),
                (
                    "RELEVANT TICKETS (current mirror)",
                    "Relevant tickets (current mirror)",
                ),
            ):
                canvas_inventory = re.sub(
                    r"(?m)^" + re.escape(section) + r"$",
                    "### " + label + "\n",
                    canvas_inventory,
                )
            content += "\n\n## Complete PR and ticket inventory\n\n" + canvas_inventory
        slack_canvas.validate_content(content)
        (out / "canvas.md").write_text(content, encoding="utf-8")
    if problems and strict:
        raise RuntimeError("; ".join(problems))
    for problem in problems:
        warn(f"Published despite an editorial rule: {problem}")
    (name, text), *replies = messages
    return [(name, slack_text(text, info)), *replies]


def invitation_of(out):
    path = out / "canvas-invitation.md"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def model_failure(log):
    """Why the CLI failed, from its own events; never from evidence the log quotes."""
    reason = ""
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            reason = line
            continue
        if not isinstance(event, dict):
            continue
        message = event.get("message")
        if event.get("type") == "result":
            reason = event.get("result") or event.get("subtype") or reason
        elif isinstance(message, dict) and message.get("model") == "<synthetic>":
            reason = " ".join(
                part.get("text", "") for part in message.get("content", [])
            )
    return " ".join(str(reason).split())[:300]


def generate(out, prompt, revision_notes=""):
    """Generate once, then allow at most two revisions using the same evidence."""
    info = json.loads((out / "window.json").read_text())
    if info.get("already_posted") or info.get("resume"):
        return
    instructions = prompt.read_text()
    if info.get("slack_summary_format") == "actions":
        example = (
            Path(__file__).with_name("prompts") / "daily-learning-briefing-example.md"
        )
        instructions += "\n\n" + example.read_text(encoding="utf-8")
    if revision_notes:
        instructions += (
            "\n\nRequired operator revision instructions:\n"
            + revision_notes
            + "\nRevise report.md and the Slack summary (slack-summary.json in actions mode) using these instructions. "
            "Keep prepared evidence and inventories unchanged; reconcile audits."
        )
    protected = {
        p: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in list(out.rglob("*.json"))
        + list((out / "messages").glob("*-inventory.md"))
        if not (p.parent == out and p.name.endswith(".request.json"))
        and not p.is_relative_to(out / "text-traces")
        and p
        not in {
            out / "coverage.json",
            out / "review-learning.json",
            out / "selection-audit.json",
            out / "review-selection.json",
            out / "slack-summary.json",
            out / "generation-metrics.json",
        }
    }

    def run_model(text, log_name):
        trace.model_trace(
            out,
            log_name.removesuffix(".log"),
            text,
            lessons.MODEL,
            lessons.SUBAGENT,
        )
        log_path = out / log_name
        for attempt in range(2):
            try:
                with log_path.open("w", encoding="utf-8") as log:
                    tracing_args, agent_env = claude_tracing(
                        out / "text-traces", log_name.removesuffix(".log")
                    )
                    subprocess.run(
                        [
                            "claude",
                            "-p",
                            text,
                            "--dangerously-skip-permissions",
                            "--model",
                            lessons.MODEL,
                            # Sonnet's default today; named so a new default can't drift.
                            "--effort",
                            "medium",
                            "--output-format",
                            "stream-json",
                            "--verbose",
                        ]
                        + tracing_args,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        env=dict(
                            agent_env, CLAUDE_CODE_SUBAGENT_MODEL=lessons.SUBAGENT
                        ),
                        check=True,
                    )
                break
            except (OSError, subprocess.CalledProcessError) as error:
                # Its text holds the whole prompt, so report the CLI's reason instead.
                reason = model_failure(log_path) or describe(error)
            finally:
                write_json(out / "generation-metrics.json", cost_metrics(out))
            if re.search(r"API usage limits?|usage limit reached", reason, re.I):
                raise BriefingFailure(
                    "ai_usage_limit", f"The AI usage limit was reached: {reason}"
                )
            if attempt or re.search(r"API Error: 40[0134]\b", reason):
                raise BriefingFailure("ai_error", f"The model run failed: {reason}")
            warn(f"Retrying the model once after: {reason}")
            log_path.replace(out / log_name.replace(".log", "-failed.log"))
        if any(
            not p.exists() or hashlib.sha256(p.read_bytes()).hexdigest() != digest
            for p, digest in protected.items()
        ):
            raise BriefingFailure(
                "draft_rejected", "Prepared evidence changed during generation"
            )

    if revision_notes or not (out / "messages/01-toplevel.md").exists():
        run_model(instructions, "generation.log")
    for attempt in range(3):
        try:
            # The last draft is judged leniently: no revision is left to fix style.
            validate_output(out, strict=attempt < 2)
            return
        except DRAFT_ERRORS as error:
            if attempt == 2:
                raise BriefingFailure(
                    "draft_rejected", f"Draft rejected: {describe(error)}"
                ) from error
            repair = (
                instructions + "\n\nRevise the EXISTING generated draft and audits. "
                "Keep the prepared evidence and inventory messages unchanged. "
                "Do not recollect sources or regenerate the per-PR ledger from scratch. "
                + (
                    "Write a fresh canvas-invitation.md line, at most 25 words; title bullets are assembled automatically. "
                    if info.get("slack_summary_format") == "titles"
                    else "Revise slack-summary.json: needs_attention (at most 8 bullets), for_awareness (at most 3); keep the rendered message within 300 words. Do not include learning or review-video teasers. "
                    if info.get("slack_summary_format") == "actions"
                    else "Use Python to count TLDR words; target 100-160 and stay below 180. "
                    if info.get("delivery_format") == "canvas"
                    else "Use Python to count words; target 400-450 and stay below 550. "
                )
                + (
                    "Write the full report in report.md without a word limit. "
                    if info.get("delivery_format") == "canvas"
                    else ""
                )
                + "Remove author PR totals, jargon and unneeded measurements. "
                "Verify denominators and environments for every retained number. "
                "Resolve reviewer names through the caller's verified people mapping. "
                "For query-plan lessons require bounded buffers/rows inspected, "
                "not merely an Index Scan label. "
                "Preserve real review-pattern citations and reconcile the audits. "
                f"Validation failure: {error}"
            )
            (out / f"revision-{attempt + 1}.txt").write_text(str(error))
            try:
                run_model(repair, f"revision-{attempt + 1}.log")
            except BriefingFailure as failure:
                if failure.category == "draft_rejected":
                    raise
                # Without the model, a draft with only editorial problems still counts.
                try:
                    validate_output(out)
                except DRAFT_ERRORS:
                    raise failure from None
                warn(f"Kept the draft without its last revision: {failure}")
                return


def main():
    """Run one command, naming the reason of any failure for the workflow."""
    try:
        run()
    except (Exception, SystemExit) as error:
        if isinstance(error, SystemExit) and not error.code:
            raise
        write_output(failure_category=failure_category(error))
        if not isinstance(error, BriefingFailure):
            raise
        if error.__cause__:
            traceback.print_exception(error.__cause__)
        print("::error::" + describe(error), flush=True)
        sys.exit(1)


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "prepare",
            "generate",
            "learn",
            "validate",
            "publish",
            "attach-video",
            "attach-pr-videos",
            "host-media",
        ],
    )
    parser.add_argument(
        "--config", type=Path, help="Briefing config; every command but host-media"
    )
    parser.add_argument("--mirror", type=Path, default=Path("."))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cutoff")
    parser.add_argument("--prompt", type=Path)
    parser.add_argument(
        "--videos-dir", type=Path, help="Video kit checkout for the learn command"
    )
    parser.add_argument("--evidence-run-id")
    parser.add_argument("--revision-notes", default="")
    parser.add_argument("--file-id", action="append", default=[])
    parser.add_argument("--format-message", action="store_true")
    parser.add_argument("--split-delivery", action="store_true")
    parser.add_argument("--bucket", help="host-media: public-by-URL CI artifact bucket")
    parser.add_argument("--prefix", help="host-media: this repository's upload prefix")
    parser.add_argument(
        "--public-base", help="host-media: HTTPS base URL of the bucket"
    )
    parser.add_argument(
        "--isolated",
        action="store_true",
        help="Preview only; ignore delivery checkpoint",
    )
    args = parser.parse_args()
    # host-media runs in a job that checks out only this tooling, not the caller's config
    if args.command == "host-media":
        if not (args.bucket and args.prefix and args.public_base):
            parser.error("host-media requires --bucket, --prefix and --public-base")
        hosted = briefing_media.host(
            args.out,
            args.bucket,
            args.prefix,
            args.public_base,
            os.environ["GITHUB_RUN_ID"],
            os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
        )
        print(hosted["index"] or "No published video to host")
        return
    if args.config is None:
        parser.error(f"{args.command} requires --config")
    config = load_config(args.config)
    if args.command != "prepare":
        config = prepared_config(config, args.out)
    if args.command == "learn":
        if args.prompt is None or args.videos_dir is None:
            parser.error("learn requires --prompt and --videos-dir")
        options = config.get("learning_videos", {})
        lessons.learn(
            args.out,
            args.prompt,
            args.videos_dir,
            options.get("max", 1),
            dict(os.environ),
            options.get("instructions", "")
            + f"\nFinal playback speed: {options.get('playback_speed', 1)}.",
            review=options.get("review", False),
            title_prefix=options.get("title_prefix", ""),
            playback_speed=options.get("playback_speed", 1),
            quality_checks=options.get("quality_checks", False),
            workers=options.get("workers", 2),
        )
        return
    if args.command == "generate":
        if args.prompt is None:
            parser.error("generate requires --prompt")
        generate(args.out, args.prompt, args.revision_notes)
        return
    if args.evidence_run_id:
        if args.command != "prepare" or not args.isolated:
            parser.error("evidence reuse is available only to isolated previews")
        args.out.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "gh",
                "run",
                "download",
                args.evidence_run_id,
                "-R",
                os.environ["GITHUB_REPOSITORY"],
                "-n",
                "daily-learning-briefing",
                "-D",
                str(args.out),
            ],
            env=dict(os.environ, GH_TOKEN=os.environ["GITHUB_TOKEN"]),
            check=True,
            timeout=180,
            capture_output=True,
        )
        config = prepared_config(config, args.out)
        lessons.archive_preview_videos(args.out, args.evidence_run_id)
        info = json.loads((args.out / "window.json").read_text())
        info.pop("resume", None)
        info.pop("already_posted", None)
        write_json(args.out / "window.json", info)
        write_json(args.out / "briefing-config.json", config)
        configure_delivery(args.out, config)
        return
    store = StateStore(
        os.environ.get("GITHUB_REPOSITORY", config.get("mirror_repository", "")),
        config.get("state_branch", "briefing-state"),
        config["channel"],
    )
    state = {"messages": {}} if args.isolated else store.read()
    if args.command == "attach-pr-videos":
        if json.loads((args.out / "window.json").read_text()).get("already_posted"):
            return
        if args.isolated:
            parser.error("isolated previews cannot attach videos to PRs")
        if config.get("learning_videos", {}).get("attach_to_prs", False):
            briefing_pr_videos.attach(
                args.out,
                config["repos"],
                state,
                f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}",
            )
        return
    if args.command == "attach-video":
        if args.isolated or not args.file_id:
            parser.error("attach-video requires --file-id and cannot be isolated")
        repair_video_attachment(
            args.out,
            state,
            Slack(config["channel"], os.environ["SLACK_BOT_TOKEN"]),
            store.save,
            args.file_id,
            format_message=args.format_message,
            split_delivery=args.split_delivery,
        )
        return
    if args.command == "prepare":
        prepare(
            config,
            args.mirror.resolve(),
            args.out,
            state,
            datetime.now(timezone.utc),
            args.cutoff,
            save=store.save,
            capability_videos=(
                shared_capability_videos(config, state, store, preview=args.isolated)
            ),
        )
        return
    if args.command == "publish":
        write_output(delivered="false")
        publish_command(args, parser, config, state, store)
        return
    with failing_as("draft_rejected"):
        validate_output(args.out)


def publish_command(args, parser, config, state, store):
    info = json.loads((args.out / "window.json").read_text())
    if info.get("already_posted"):
        write_output(delivered="true", degraded="")
        return
    delivery = json.loads((args.out / "delivery.json").read_text())
    cutoff = delivery["cutoff"]
    if already_delivered(state, cutoff):
        write_output(delivered="true", degraded="")
        return
    if args.isolated:
        parser.error("isolated previews cannot publish")
    with failing_as("draft_rejected"):
        messages = validate_output(args.out)
        digest = delivery_digest(args.out, messages)
    if state.get("pending") and state["pending"]["digest"] != digest:
        abandon_draft(
            state, datetime.now(timezone.utc), "another draft is being published"
        )
        store.save(state)
        if already_delivered(state, cutoff):
            write_output(delivered="true", degraded="")
            return
    if not state.get("pending"):
        state["pending"] = {
            "run_id": os.environ["GITHUB_RUN_ID"],
            "digest": digest,
            "cutoff": cutoff,
        }
        store.save(state)
    # The published closing line, which may be the standard one.
    invitation = messages[0][1].rpartition("\n")[2]
    token = os.environ["SLACK_BOT_TOKEN"]
    slack = Slack(config["channel"], token)
    canvas = info.get("delivery_format") == "canvas"
    found = lessons.lessons_of(args.out) if canvas else []
    videos = [lesson for lesson in found if lesson["video"]]
    degraded, permalinks, url = [], {}, None
    if canvas:
        permalinks = (
            best_effort(
                "learning_video",
                degraded,
                lambda: upload_lesson_videos(args.out, state, store.save, slack),
            )
            or {}
        )
        url = best_effort(
            "canvas",
            degraded,
            lambda: publish_canvas(
                args.out, config, state, store.save, token, permalinks
            ),
        )
        messages = [
            (name, canvas_slack_message(text, url, info, found))
            for name, text in messages
        ]
    # A lesson nobody could open in the Canvas was not taught.
    taught = found if url else []
    degraded += publish(
        messages,
        state,
        cutoff,
        slack,
        store.save,
        canvas_invitation=(
            invitation if info.get("slack_summary_format") == "titles" else None
        ),
        reviewed=(
            list(state.get("reviewed_prs", []))
            + [
                {
                    "pr": lesson["pr"],
                    "head_sha": lesson["head_sha"],
                    "date": cutoff[:10],
                }
                for lesson in taught
                if lesson.get("kind") == "review"
            ]
        )[-60:],
        taught=lessons.remember(state.get("taught_lessons"), taught, cutoff[:10]),
        capability_videos=lessons.remember_capabilities(
            state.get("capability_videos"), taught, permalinks, cutoff[:10]
        ),
    )
    # Written now, so a cancelled or crashed optional step cannot deny the delivery.
    write_output(delivered="true")
    if url:
        best_effort(
            "canvas_card",
            degraded,
            lambda: attach_canvas_card(state, cutoff, messages[0][0], slack),
        )
    if len(permalinks) < len(videos):
        degraded.append("learning_video")
        receipts = state.get("lesson_videos", {}).get("files", {}).values()
        reasons = {row["skipped"] for row in receipts if row.get("skipped")}
        warn("Some learning videos were not uploaded: " + "; ".join(sorted(reasons)))
    uploaded = [lesson for lesson in videos if str(lesson["n"]) in permalinks]
    if uploaded:
        files = [
            state["lesson_videos"]["files"][str(lesson["n"])]["file"]
            for lesson in uploaded
        ]
        best_effort(
            "learning_video",
            degraded,
            lambda: post_learning_videos(
                state,
                cutoff,
                learning_video_summary(uploaded, files, permalinks),
                slack,
                store.save,
            ),
        )
    if "checkpoint" in degraded:
        # Unsaved, the watchdog would report this briefing missing and the next
        # one would cover its changes again.
        degraded = [part for part in degraded if part != "checkpoint"]
        best_effort("checkpoint", degraded, lambda: store.save(state))
    write_output(degraded=",".join(dict.fromkeys(degraded)))
    write_json(args.out / "publication-state.json", state)


if __name__ == "__main__":
    main()
