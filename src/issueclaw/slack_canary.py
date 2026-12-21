"""Try, against real Slack and in a test channel, everything the reports rely on.

Slack can answer ok and still not do what was asked, so every check reads the
result back. Each capability is reported on its own, including several ways to put
a Canvas card on a message. See docs/report-health.md.
"""

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import click
import httpx

from issueclaw import slack_canvas
from issueclaw.slack_files import SlackFiles, SlackRejected

EVENT_TYPE = "slack_canary"
READ_ATTEMPTS = 6
READ_DELAY = 3
ALREADY_GONE = ("message_not_found", "canvas_not_found", "file_not_found")
EXPECTED = (
    httpx.HTTPError,
    click.ClickException,
    RuntimeError,
    KeyError,
    ValueError,
    OSError,
)


class Result(NamedTuple):
    name: str
    works: bool | None  # None: could not be tried
    detail: str
    required: bool = False


def explain(error: BaseException) -> str:
    """The reason in one line. Never a URL: upload URLs are themselves secrets."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    if isinstance(error, (click.ClickException, RuntimeError)):
        text = error.message if isinstance(error, click.ClickException) else str(error)
        return " ".join(text.split()).replace("|", "/")
    return type(error).__name__


class Canary:
    def __init__(self, slack: SlackFiles, token: str):
        self.slack, self.token = slack, token
        self.run = uuid.uuid4().hex
        self.started = time.time()
        self.results: list[Result] = []
        self.messages: list[str] = []
        self.canvas = self.canvas_url = self.file = ""
        self.canvas_uncertain = False

    def api(self, method: str, payload: dict) -> dict[str, Any]:
        """JSON calls, as the briefing makes them, waiting out a rate limit."""
        response = self.slack.client.post(method, json=payload)
        if response.status_code == 429:
            time.sleep(min(float(response.headers.get("Retry-After", "2")), 60))
            response = self.slack.client.post(method, json=payload)
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise SlackRejected(f"Slack {method}: {data.get('error', 'unknown error')}")
        return data

    def attempt(self, name: str, check: Callable[[], str], *, required=False) -> bool:
        try:
            result = Result(name, True, check(), required)
        except EXPECTED as error:
            result = Result(name, False, explain(error), required)
        self.results.append(result)
        return bool(result.works)

    def post(self, label: str, **fields) -> str:
        """Post and remember a message, tagged so that cleanup can always find it."""
        key = f"{self.run}/{label}"
        payload = {
            "channel": self.slack.channel,
            "text": f"Automated Slack check: {label}. This message will be deleted.",
            "unfurl_links": False,
            "unfurl_media": False,
            "metadata": {"event_type": EVENT_TYPE, "event_payload": {"key": key}},
            "client_msg_id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
            **fields,
        }
        ts = self.api(
            "chat.postMessage", {k: v for k, v in payload.items() if v is not None}
        )["ts"]
        self.messages.append(ts)
        return ts

    def mine(self) -> list[dict]:
        """This run's messages, found the way an earlier apology is found."""
        found, cursor = [], None
        while True:
            payload = {
                "channel": self.slack.channel,
                # Slack answers ok with no messages at all to a seventh decimal.
                "oldest": f"{self.started - 60:.6f}",
                "limit": 200,
                "include_all_metadata": True,
            }
            if cursor:
                payload["cursor"] = cursor
            page = self.api("conversations.history", payload)
            for message in page["messages"]:
                event = (message.get("metadata") or {}).get("event_payload") or {}
                if str(event.get("key", "")).startswith(self.run + "/"):
                    found.append(message)
            cursor = (page.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return found

    def shown(self, ts: str, file: str) -> str:
        """Where `file` appears on the message; Slack may need a few seconds."""
        message = None
        for attempt in range(READ_ATTEMPTS):
            page = self.api(
                "conversations.history",
                {
                    "channel": self.slack.channel,
                    "oldest": ts,
                    "latest": ts,
                    "inclusive": True,
                    "limit": 1,
                },
            )
            message = next((m for m in page["messages"] if m["ts"] == ts), None)
            if message and any(
                item.get("id") == file for item in message.get("files", [])
            ):
                return "shown as a file on the message"
            if message and file in json.dumps(message.get("attachments", [])):
                return "shown as a link preview on the message"
            if attempt < READ_ATTEMPTS - 1:
                time.sleep(READ_DELAY)
        if message is None:
            raise RuntimeError("the message cannot be read back")
        raise RuntimeError("Slack answered ok, but nothing appears on the message")

    def check_post(self) -> str:
        self.post("post a message")
        return "posted"

    def check_metadata(self) -> str:
        """Allow for a history that lags behind the post, and say by how much."""
        for attempt in range(READ_ATTEMPTS):
            if self.mine():
                return f"found by its key {attempt * READ_DELAY} s after posting"
            if attempt < READ_ATTEMPTS - 1:
                time.sleep(READ_DELAY)
        raise RuntimeError("the message or its metadata is missing from history")

    def check_repeat(self) -> str:
        if self.post("repeat") != self.post("repeat"):
            raise RuntimeError("the same client_msg_id made a second message")
        return "the same client_msg_id returns the first message"

    def create_canvas(self) -> str:
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "canvas.json"
            try:
                self.canvas_url = asyncio.run(
                    slack_canvas.publish(
                        "# Automated Slack check\n\nThis Canvas will be deleted.\n",
                        "Automated Slack check",
                        self.slack.channel,
                        state,
                        self.token,
                    )
                )
            finally:
                # Kept even when reading the link fails, so it is still deleted.
                if state.exists():
                    saved = json.loads(state.read_text(encoding="utf-8"))
                    self.canvas = saved.get("canvas_id", "")
                    self.canvas_uncertain = bool(saved.get("pending"))
        return "created, and its link can be read"

    def upload_file(self) -> str:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "slack-check.txt"
            path.write_text("Automated Slack check\n", encoding="utf-8")
            self.file = self.slack.start_upload(path)
        self.slack.complete_upload(self.file, "Automated Slack check", share=False)
        return "uploaded"

    def attach(self, label: str, file: str) -> str:
        """The briefing's way: post first, then add the file with chat.update."""
        ts = self.post(label)
        self.api(
            "chat.update",
            {
                "channel": self.slack.channel,
                "ts": ts,
                "as_user": True,
                "text": f"Automated Slack check: {label}, updated.",
                "file_ids": [file],
            },
        )
        return self.shown(ts, file)

    def unfurl(self, label: str, **fields) -> str:
        ts = self.post(label, unfurl_links=True, unfurl_media=True, **fields)
        return self.shown(ts, self.canvas)

    def share(self) -> str:
        """Documented for fresh uploads only; one try tells whether a Canvas counts."""
        self.slack.complete_upload(
            self.canvas, "Automated Slack check", comment="Automated Slack check"
        )
        for attempt in range(READ_ATTEMPTS):
            if self.shares(self.canvas):
                return "shared as its own message"
            if attempt < READ_ATTEMPTS - 1:
                time.sleep(READ_DELAY)
        raise RuntimeError("Slack answered ok, but no message carries the Canvas")

    def shares(self, file: str) -> list[str]:
        """Messages in the test channel that this run made and that carry `file`."""
        shares = self.slack.file_info(file).get("shares", {})
        return [
            share["ts"]
            for kind in ("public", "private")
            for share in shares.get(kind, {}).get(self.slack.channel, [])
        ]

    def check_all(self) -> None:
        self.attempt("post a message", self.check_post, required=True)
        self.attempt("find a message by its metadata", self.check_metadata)
        self.attempt("ignore a repeated post", self.check_repeat)
        self.attempt("create a Canvas", self.create_canvas, required=True)
        attaching = "attach a file with chat.update"
        if self.attempt("upload a file", self.upload_file):
            self.attempt(attaching, lambda: self.attach("file attachment", self.file))
        else:
            self.results.append(Result(attaching, None, "there is no file to try"))
        url = self.canvas_url
        cards = {
            "chat.update": lambda: self.attach("Canvas attachment", self.canvas),
            "a link in text": lambda: self.unfurl("text link", text=f"<{url}|Canvas>"),
            "a link in markdown_text": lambda: self.unfurl(
                "Markdown link", text=None, markdown_text=f"[Canvas]({url})"
            ),
            "a bare link": lambda: self.unfurl("bare link", text=url),
            "files.completeUploadExternal": self.share,
        }
        for route, check in cards.items():
            name = f"Canvas card from {route}"
            if url:
                self.attempt(name, check)
            else:
                self.results.append(
                    Result(name, None, "there is no Canvas link to try")
                )

    def clean_up(self) -> None:
        """Delete everything this run made, including posts whose reply was lost."""
        left = []
        if self.canvas_uncertain:
            left.append("possibly a Canvas called 'Automated Slack check'")

        def attempt(what: str, action: Callable[[], Any]) -> Any:
            try:
                return action()
            except EXPECTED as error:
                reason = explain(error)
                if not reason.endswith(ALREADY_GONE):
                    left.append(f"{what} ({reason})")

        messages = dict.fromkeys(self.messages)
        found = attempt("untracked messages", self.mine) or []
        messages.update(dict.fromkeys(message["ts"] for message in found))
        # A share creates its own untagged message; only the file knows about it.
        for file in filter(None, (self.canvas, self.file)):
            shared = attempt(f"messages sharing {file}", lambda: self.shares(file))
            messages.update(dict.fromkeys(shared or []))
        for ts in messages:
            attempt(
                f"message {ts}",
                lambda: self.api(
                    "chat.delete", {"channel": self.slack.channel, "ts": ts}
                ),
            )
        if self.canvas:
            attempt(
                f"Canvas {self.canvas}",
                lambda: self.api("canvases.delete", {"canvas_id": self.canvas}),
            )
        if self.file:
            attempt(
                f"file {self.file}",
                lambda: self.api("files.delete", {"file": self.file}),
            )
        self.results.append(
            Result(
                "clean up",
                not left,
                f"left behind: {'; '.join(left)}" if left else "nothing left behind",
            )
        )


def summary(results: list[Result]) -> str:
    words = {True: "works", False: "does not work", None: "not tried"}
    rows = [
        f"| {result.name} | {words[result.works]} | {result.detail} |"
        for result in results
    ]
    return "\n".join(
        ["| Slack capability | Result | Detail |", "| --- | --- | --- |", *rows]
    )


def refuse_report_channel(channel: str, config: Path) -> None:
    """INVARIANT: the canary never writes where people read reports.

    An unreadable configuration refuses too: without it we cannot know.
    """
    if not re.fullmatch(r"[CDG][A-Z0-9]{8,}", channel):
        raise ValueError("The test channel must be a channel ID, not a name")
    reports = json.loads(config.read_text(encoding="utf-8"))["reports"]
    if channel in {report["channel"] for report in reports}:
        raise ValueError("The test channel is a report channel; use a separate one")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", required=True, help="ID of a test channel")
    parser.add_argument(
        "--report-config",
        type=Path,
        required=True,
        help="report-health.json; its channels are refused",
    )
    args = parser.parse_args(argv)
    try:
        refuse_report_channel(args.channel, args.report_config)
        token = os.environ["SLACK_BOT_TOKEN"]
    except (OSError, KeyError, ValueError) as error:
        print(f"::error::Slack check not started: {type(error).__name__}: {error}")
        return 1
    canary = Canary(SlackFiles(args.channel, token), token)
    try:
        canary.check_all()
    finally:
        canary.clean_up()
    report = summary(canary.results)
    print(report)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(report + "\n")
    failed = False
    for result in canary.results:
        if not result.works:
            level = "error" if result.required else "warning"
            failed = failed or result.required
            print(f"::{level}::Slack: {result.name}: {result.detail}")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
