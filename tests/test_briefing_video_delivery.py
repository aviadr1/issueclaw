import base64
import copy
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from issueclaw import daily_briefing as daily
from issueclaw import report_evidence as report
from issueclaw import slack_canvas


class Slack(daily.Slack):
    channel = "C1"

    def __init__(self):
        self.message = {
            "ts": "1.1",
            "text": "Original TLDR and Canvas link",
            "files": [],
        }
        self.calls = []
        self.messages = {"1.1": self.message}

    def api(self, method, payload):
        self.calls.append((method, payload))
        if method == "conversations.history":
            return {"messages": [self.messages[payload["latest"]]]}
        if method == "chat.postMessage":
            ts = str(len(self.messages) + 1) + ".0"
            message = {
                "ts": ts,
                "text": daily.mrkdwn(payload["markdown_text"]),
                "files": [],
                "metadata": payload["metadata"],
            }
            if "thread_ts" in payload:
                message["thread_ts"] = payload["thread_ts"]
            self.messages[ts] = message
            return {"ok": True, "ts": ts, "message": message}
        assert method == "chat.update"
        message = self.messages[payload["ts"]]
        if "text" in payload:
            assert payload["text"] == message["text"]
            message["blocks"] = payload.get("blocks", [])
        if "markdown_text" in payload:
            message["blocks"] = [
                {
                    "type": "rich_text",
                    "elements": [
                        {"type": "rich_text_list", "style": "bullet", "indent": 0},
                        {"type": "rich_text_list", "style": "bullet", "indent": 1},
                    ],
                }
            ]
        if "file_ids" in payload:
            message["files"] = [{"id": file} for file in payload["file_ids"]]
        return {"ok": True, "message": message}

    def find(self, key):
        return next(
            (
                m
                for m in self.messages.values()
                if m.get("metadata", {}).get("event_payload", {}).get("key") == key
            ),
            None,
        )


def test_publisher_submits_markdown_for_native_nested_lists():
    markdown = (
        "**Briefing**\n\n- CI\n  - Tests passed\n\n[Canvas](https://slack.com/docs/F1)"
    )
    payloads = []

    def receive(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "ts": "1.1"})

    slack = daily.Slack("C1", "test-token")
    slack.client.close()
    with httpx.Client(
        base_url="https://slack.com/api/", transport=httpx.MockTransport(receive)
    ) as client:
        slack.client = client
        assert slack.post(markdown, "cutoff/01.md", None) == "1.1"
    payload = payloads[0]
    assert payload["markdown_text"] == markdown
    assert "text" not in payload and "blocks" not in payload
    assert payload["metadata"]["event_payload"]["key"] == "cutoff/01.md"


def test_action_message_and_followup_keep_lessons_separate_through_repair(tmp_path):
    source = daily.canvas_action_summary(
        {
            "needs_attention": ["**Rae:** review the access filter."],
            "for_awareness": ["Discounts now reach mobile checkout."],
        },
        "Frontend briefing — 2026-10-22",
        [],
    )
    found = [
        {"rule": "Deduplicate events."},
        {"kind": "review", "rule": "Check the access boundary."},
    ]
    info = {"delivery_format": "canvas", "slack_summary_format": "actions"}
    url = "https://slack.com/docs/F2"
    text = daily.canvas_slack_message(source, url, info, found)
    assert text.endswith(f"[Open the daily briefing]({url})")
    assert "\n\n\n**🟢 For awareness**" in text
    assert "Learning" not in text and "Review walkthrough" not in text
    slack = Slack()
    ts = slack.post(text, "cutoff/01.md", None)
    assert slack.calls[-1][1]["markdown_text"] == text
    state = {
        "last_cutoff": "cutoff",
        "messages": {"cutoff/01.md": {"ts": ts}},
        "canvas": {"receipt": {"url": url, "canvas_id": "F2"}},
    }
    (tmp_path / "messages").mkdir()
    (tmp_path / "messages/01.md").write_text(source, encoding="utf-8")
    daily.write_json(tmp_path / "window.json", info)
    daily.write_json(
        tmp_path / "delivery.json", {"cutoff": "cutoff", "files": ["01.md"]}
    )
    daily.write_json(tmp_path / "learnings.json", found)
    daily.repair_video_attachment(
        tmp_path, state, slack, lambda _: None, ["F1"], format_message=True
    )
    assert [payload for _, payload in slack.calls if "markdown_text" in payload][-1][
        "markdown_text"
    ] == text
    for _ in range(2):
        daily.attach_canvas_card(state, "cutoff", "01.md", slack)
        daily.post_learning_videos(
            state,
            "cutoff",
            daily.learning_video_summary(found, ["F1"]),
            slack,
            lambda _: None,
        )
    assert slack.messages[ts]["files"] == [{"id": "F2"}]
    posts = [payload for method, payload in slack.calls if method == "chat.postMessage"]
    assert len(posts) == 2
    assert "**Learning:** Deduplicate events." in posts[1]["markdown_text"]
    assert (
        "**Review walkthrough:** Check the access boundary."
        in posts[1]["markdown_text"]
    )


def test_replacing_video_with_canvas_restores_only_the_canvas_card():
    slack = Slack()
    slack.message["files"] = [{"id": "F1"}, {"id": "F2"}]
    daily.attach_message_files(slack, "1.1", ["F2"], replace=True)
    assert slack.message["files"] == [{"id": "F2"}]


def test_attaching_video_keeps_native_list_blocks():
    slack = Slack()
    blocks = [
        {
            "type": "rich_text",
            "elements": [{"type": "rich_text_list", "style": "bullet", "indent": 1}],
        }
    ]
    slack.message["blocks"] = blocks
    daily.attach_message_files(slack, "1.1", ["F1"])
    assert slack.message["blocks"] == blocks


def test_formatting_existing_message_keeps_video_and_rejects_changed_text():
    slack = Slack()
    markdown = (
        "**Briefing**\n\n- CI\n  - Tests passed\n\n[Canvas](https://slack.com/docs/F2)"
    )
    slack.message["text"] = daily.mrkdwn(markdown)
    slack.message["files"] = [{"id": "F1"}]
    daily.attach_message_files(slack, "1.1", ["F1"], markdown=markdown)
    update = [payload for method, payload in slack.calls if method == "chat.update"][0]
    assert update["markdown_text"] == markdown
    assert "text" not in update and "blocks" not in update
    assert slack.message["files"] == [{"id": "F1"}]
    assert slack.message["blocks"][0]["elements"][0]["type"] == "rich_text_list"
    with pytest.raises(RuntimeError, match="text differs"):
        daily.attach_message_files(slack, "1.1", ["F1"], markdown="Different words")


def test_attach_existing_file_keeps_tldr_text_and_is_idempotent():
    slack = Slack()
    daily.attach_message_files(slack, "1.1", ["F1"])
    daily.attach_message_files(slack, "1.1", ["F1"])
    updates = [payload for method, payload in slack.calls if method == "chat.update"]
    assert len(updates) == 1
    assert updates[0]["file_ids"] == ["F1"]
    assert slack.message["files"] == [{"id": "F1"}]


def test_repair_only_attaches_to_the_latest_completed_briefing(tmp_path):
    cutoff = "2026-10-06T00:34:00+00:00"
    (tmp_path / "delivery.json").write_text(
        json.dumps({"cutoff": cutoff, "files": ["01-toplevel.md"]})
    )
    state = {
        "last_cutoff": cutoff,
        "messages": {cutoff + "/01-toplevel.md": {"ts": "1.1"}},
    }
    slack, saved = Slack(), []
    daily.repair_video_attachment(tmp_path, state, slack, saved.append, ["F1"])
    assert state["last_cutoff"] == cutoff
    assert state["video_repair"]["files"] == ["F1"]
    assert len(saved) == 1
    # The same completed receipt can repair presentation without changing words.
    source = "**Briefing**\n\n- CI\n  - Tests passed\n\nRead more"
    url = "https://slack.com/docs/F2"
    (tmp_path / "messages").mkdir()
    (tmp_path / "messages/01-toplevel.md").write_text(source)
    (tmp_path / "window.json").write_text(
        json.dumps({"delivery_format": "canvas", "slack_summary_format": "titles"})
    )
    state["canvas"] = {"receipt": {"url": url, "canvas_id": "F2"}}
    slack.message["text"] = daily.mrkdwn(
        source.rsplit("\n", 1)[0] + f"\n[Read more]({url})"
    )
    daily.repair_video_attachment(
        tmp_path, state, slack, saved.append, ["F1"], format_message=True
    )
    assert state["last_cutoff"] == cutoff
    assert state["video_repair"]["formatted"] is True
    assert slack.message["files"] == [{"id": "F1"}]
    formatted = [
        payload for method, payload in slack.calls if "markdown_text" in payload
    ][-1]
    assert formatted["markdown_text"].startswith(
        f"[Your daily briefing canvas]({url})\n\n"
    )
    (tmp_path / "learnings.json").write_text(
        json.dumps([{"rule": "Index eligible work."}])
    )
    daily.repair_video_attachment(
        tmp_path, state, slack, saved.append, ["F1"], split_delivery=True
    )
    daily.repair_video_attachment(
        tmp_path, state, slack, saved.append, ["F1"], split_delivery=True
    )
    assert state["last_cutoff"] == cutoff
    assert state["video_repair"]["split"] is True
    assert slack.message["files"] == [{"id": "F2"}]
    assert len(slack.messages) == 2
    assert (
        slack.messages[state["video_repair"]["ts"]]["text"]
        == "*Learning:* Index eligible work."
    )
    state["last_cutoff"] = "2026-10-07T05:00:00+00:00"
    with pytest.raises(RuntimeError, match="latest completed"):
        daily.repair_video_attachment(tmp_path, state, slack, saved.append, ["F1"])


def test_video_post_distinguishes_the_review_from_the_merged_lesson():
    result = daily.learning_video_summary(
        [
            {"rule": "Index eligible work."},
            {"kind": "review", "rule": "Check retry ownership at the handoff."},
        ],
        ["F1", "F2"],
    )
    assert result is not None
    text, files = result
    assert (
        text
        == "**Learning:** Index eligible work.\n**Review walkthrough:** Check retry ownership at the handoff."
    )
    assert files == ["F1", "F2"]


def test_same_report_retries_deduplicate_within_each_channel_only():
    accepted = {}

    def receive(request):
        payload = json.loads(request.content)
        message = accepted.setdefault(
            payload["client_msg_id"],
            {"ok": True, "ts": f"{len(accepted) + 1}.0", "channel": payload["channel"]},
        )
        return httpx.Response(200, json=message)

    receipts = {}
    for channel in ("C1", "C2"):
        slack = daily.Slack(channel, "test-token")
        slack.client.close()
        with httpx.Client(
            base_url="https://slack.com/api/", transport=httpx.MockTransport(receive)
        ) as client:
            slack.client = client
            receipts[channel] = slack.post("Daily briefing", "cutoff/01.md", None)
            assert (
                slack.post("Daily briefing", "cutoff/01.md", None) == receipts[channel]
            )
            assert (
                slack.post("Learning videos", "cutoff/02.md", None) != receipts[channel]
            )

    assert receipts["C1"] != receipts["C2"]
    assert len(accepted) == 4


OLD = "2026-11-13T06:00:00+00:00"
TODAY = "2026-12-22T06:00:00+00:00"
TOP = "/01-toplevel.md"
CONFIG = {
    "repos": ["org/repo"],
    "teams": ["ENG"],
    "channel": "C1",
    "state_branch": "briefing-state",
    "timezone": "Asia/Jerusalem",
    "hour": 8,
    "weekdays": [0, 1, 2, 3, 4],
    "title": "Example briefing",
    "delivery_format": "canvas",
    "canvas_inventory": "none",
    "slack_summary_format": "actions",
}
EMPTY_REVIEWS = {"review_events": 0, "inline_review_comments": 0}


def stuck_state(posted):
    """The shape a run left behind when its Canvas card never appeared."""
    return {
        "messages": {OLD + TOP: {"ts": "1.1"} if posted else {"intent": True}},
        "last_cutoff": "2026-11-11T06:00:00+00:00",
        "canvas": {
            "cutoff": OLD,
            "receipt": {"fingerprint": "old", "canvas_id": "F9", "url": "https://x"},
        },
        "lesson_videos": {
            "cutoff": OLD,
            "files": {"1": {"file": "F8", "permalink": "https://y"}},
        },
        "taught_lessons": [],
        "reviewed_prs": [],
        "pending": {"run_id": "111", "digest": "old", "cutoff": OLD},
    }


class World:
    """GitHub state branch, artifacts, the model CLI and Slack, behind real entry points.

    `files_appear` is false by default: Slack answers ok to chat.update and the
    message still has no file. `fail` maps a Slack or GitHub method to a function
    called before the request is applied; `lose` raises after applying it.
    """

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.monkeypatch = tmp_path, monkeypatch
        self.now = datetime(2026, 12, 22, 6, 30, tzinfo=timezone.utc)
        self.state: dict | None = None
        # what other briefings' state branches hold
        self.others: dict[str, dict] = {}
        self.sha = 0
        self.artifacts: dict[str, Path] = {}
        self.messages: list[dict] = []
        self.uploads = 0
        self.canvases: list[dict] = []
        self.fail: dict = {}
        self.lose: dict = {}
        self.files_appear = False
        self.lesson: dict = {}
        self.prepared = 0
        self.config = tmp_path / "config.json"
        self.config.write_text(json.dumps(CONFIG))
        self.prompt = tmp_path / "prompt.md"
        self.prompt.write_text("Write a briefing")
        self.mirror = tmp_path / "mirror"
        self.mirror.mkdir()
        self.run_process = subprocess.run
        git = ["git", "-c", "user.name=T", "-c", "user.email=t@example.com"]
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
            self.run_process(git + args, cwd=self.mirror, check=True)

    def trouble(self, table, method):
        if method in table:
            table[method]()

    def github(self, _store, endpoint, method="GET", data=None):
        if "/git/ref/" in endpoint:
            return {"object": {"sha": "abc"}}
        if method == "PUT":
            assert data is not None
            self.trouble(self.fail, "PUT")
            if data.get("sha") != (str(self.sha) if self.state is not None else None):
                raise RuntimeError("Checkpoint API failed: conflict")
            self.state = json.loads(base64.b64decode(data["content"]))
            self.sha += 1
            self.trouble(self.lose, "PUT")
            return {"content": {"sha": str(self.sha)}}
        branch = endpoint.rpartition("?ref=")[2]
        if branch in self.others:
            self.trouble(self.fail, branch)
            other = base64.b64encode(json.dumps(self.others[branch]).encode())
            return {"sha": "9", "content": other.decode()}
        if self.state is None:
            return None
        content = base64.b64encode((json.dumps(self.state, indent=2) + "\n").encode())
        return {"sha": str(self.sha), "content": content.decode()}

    def process(self, args, **kwargs):
        if args[:3] == ["gh", "run", "download"]:
            source = self.artifacts.get(args[3])
            if source is None:
                raise subprocess.CalledProcessError(1, args)
            target = Path(args[args.index("-D") + 1])
            daily.shutil.copytree(source, target, dirs_exist_ok=True)
            return None
        if args[0] == "claude":
            self.write_draft()
            return None
        return self.run_process(args, **kwargs)

    def write_draft(self):
        (self.out / "report.md").write_text(
            "## What changed\nWork.\n## Learning\n### Replay safely\nDraft."
        )
        (self.out / "coverage.md").write_text("Quiet.")
        audit = {**EMPTY_REVIEWS, "inspected_prs": [], "patterns": []}
        for name, value in {
            "coverage.json": [],
            "review-learning.json": {**audit, "no_pattern_reason": "Quiet"},
            "slack-summary.json": {
                "needs_attention": [f"**Rae:** review draft {self.prepared}."],
                "for_awareness": [],
            },
        }.items():
            daily.write_json(self.out / name, value)

    def slack(self, request):
        method = request.url.path.split("/")[-1]
        if request.url.path.startswith("/upload"):
            return httpx.Response(200, request=request)
        content = request.content.decode()
        body = json.loads(content) if content.startswith("{") else {}
        self.trouble(self.fail, method)
        result: dict = {}
        if method == "files.getUploadURLExternal":
            self.uploads += 1
            result = {
                "upload_url": "https://files.slack.com/upload",
                "file_id": f"FV{self.uploads}",
            }
        elif method == "files.info":
            file = request.url.params["file"]
            link = f"https://team.slack.com/docs/{file}"
            result = {"file": {"permalink": link}}
        elif method == "canvases.create":
            self.canvases.append(body)
            result = {"canvas_id": "FCANVAS"}
        elif method == "chat.postMessage":
            message = {
                "ts": f"{len(self.messages) + 2}.0",
                "text": body["markdown_text"],
                "metadata": body["metadata"],
            }
            self.messages.append(message)
            result = {"ts": message["ts"]}
        elif method == "conversations.history":
            found = [m for m in self.messages if body.get("latest") in (None, m["ts"])]
            result = {"messages": found}
        elif method == "chat.update" and self.files_appear:
            message = next(m for m in self.messages if m["ts"] == body["ts"])
            message["files"] = [{"id": file} for file in body["file_ids"]]
        self.trouble(self.lose, method)
        return httpx.Response(200, json={"ok": True, **result})

    def collect(self, config, start, end, out, **kwargs):
        self.prepared += 1
        out.mkdir(parents=True)
        (out / "repo.json").write_text("[]")
        return {"complete": True, "repositories": [{"file": "repo.json"}]}

    def command(self, name, *extra):
        """Run one real CLI command; return its exit code and step outputs."""
        output = self.tmp / "github-output"
        output.write_text("")
        args = ["daily_briefing", name, "--config", str(self.config)]
        args += ["--out", str(self.out), "--mirror", str(self.mirror)]
        args += ["--prompt", str(self.prompt)]
        self.monkeypatch.setattr(sys, "argv", args + list(extra))
        for key, value in {
            "GITHUB_OUTPUT": str(output),
            "GITHUB_TOKEN": "t",
            "GITHUB_REPOSITORY": "org/mirror",
            "GITHUB_RUN_ID": self.run_id,
            "SLACK_BOT_TOKEN": "test-token",
        }.items():
            self.monkeypatch.setenv(key, value)
        world = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return world.now.astimezone(tz)

        transport = httpx.MockTransport(self.slack)
        real_client, base = httpx.Client, "https://slack.com/api/"

        class CI:
            def __init__(self, repo):
                self.repo = repo

            def model_dump(self):
                return {"repo": self.repo}

        with (
            patch.object(daily, "datetime", Clock),
            patch.object(daily, "collect_default_branch_ci", CI),
            patch.object(daily.time, "sleep"),
            patch.object(daily.StateStore, "api", lambda *a, **k: self.github(*a, **k)),
            patch.object(daily.subprocess, "run", self.process),
            patch.object(report, "collect", self.collect),
            patch.object(
                httpx,
                "Client",
                lambda **kw: real_client(base_url=base, transport=transport),
            ),
            patch.object(
                httpx,
                "post",
                lambda url, **kw: self.slack(httpx.Request("POST", url)),
            ),
            patch.object(
                slack_canvas,
                "make_client",
                lambda token: httpx.AsyncClient(base_url=base, transport=transport),
            ),
        ):
            code = 0
            try:
                daily.main()
            except SystemExit as error:
                code = error.code
            except Exception:
                code = 1
        lines = output.read_text().splitlines()
        return code, dict(line.split("=", 1) for line in lines)

    def run(self, run_id, *, video=True):
        """One scheduled workflow run up to publication, then the publish job."""
        self.run_id, self.out = run_id, self.tmp / f"out-{run_id}"
        assert self.command("prepare")[0] == 0
        assert self.command("generate")[0] == 0
        if video and not (self.out / "learnings.json").exists():
            folder = self.out / "learnings/1"
            folder.mkdir(parents=True)
            (folder / "learning.md").write_text("# Replay safely\n\nLesson.")
            (folder / "video.mp4").write_bytes(b"video")
            lesson = {
                "n": 1,
                "dir": "learnings/1",
                "replaces": "Replay safely",
                "title": "Replay safely",
                "rule": "Deduplicate events.",
                "video": True,
                **self.lesson,
            }
            daily.write_json(self.out / "learnings.json", [lesson])
        assert self.command("validate")[0] == 0
        self.artifacts[run_id] = self.tmp / f"artifact-{run_id}"
        daily.shutil.copytree(self.out, self.artifacts[run_id])
        return self.command("publish")

    def briefings(self):
        return [
            m
            for m in self.messages
            if m["metadata"]["event_payload"]["key"].endswith(TOP)
        ]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def crash():
    raise KeyboardInterrupt


def reset():
    raise httpx.ReadTimeout("lost")


def test_old_posted_draft_gives_way_to_a_capped_new_briefing(world, capsys):
    world.state = stuck_state(posted=True)
    code, outputs = world.run("222")
    assert (code, outputs["delivered"]) == (0, "true")
    assert world.prepared == 1
    window = json.loads((world.out / "window.json").read_text())
    assert window["start"] == "2026-12-21T06:00:00+00:00"
    assert window["end_exclusive"] == TODAY
    text = world.briefings()[0]["text"]
    assert (
        "Changes merged between 13 November 2026 at 08:00 and 21 December 2026 at "
        "08:00 are not covered by any briefing." in text
    )
    assert text.index("not covered") < text.index("Open the daily briefing")
    assert world.state is not None
    assert world.state["last_cutoff"] == TODAY and "pending" not in world.state
    (abandoned,) = world.state["abandoned"]
    assert (abandoned["cutoff"], abandoned["delivered"]) == (OLD, True)
    # Slack said ok and showed no file: reported, never a reason to fail.
    assert outputs["degraded"] == "canvas_card,learning_video"
    printed = capsys.readouterr().out
    assert "does not show the Canvas card (FCANVAS)" in printed
    assert "does not show the learning video (FV1)" in printed


def test_old_uncertain_post_stops_blocking_and_leaves_its_window_uncovered(world):
    world.state = stuck_state(posted=False)
    code, outputs = world.run("222")
    assert (code, outputs["delivered"]) == (0, "true")
    assert "between 11 November 2026 at 08:00" in world.briefings()[0]["text"]
    assert world.state is not None
    assert world.state["abandoned"][0]["delivered"] is False
    assert set(world.state["messages"]) == {
        TODAY + TOP,
        TODAY + "/02-learning-video.md",
    }


def test_everything_working_is_not_degraded_and_links_the_canvas(world):
    world.files_appear = True
    code, outputs = world.run("222")
    assert (code, outputs) == (0, {"delivered": "true", "degraded": ""})
    briefing, video = world.messages
    assert (
        "[Open the daily briefing](https://team.slack.com/docs/FCANVAS)"
        in (briefing["text"])
    )
    assert "not covered" not in briefing["text"]
    assert briefing["files"] == [{"id": "FCANVAS"}]
    assert video["files"] == [{"id": "FV1"}]
    assert "[Watch the video](https://team.slack.com/docs/FV1)" in video["text"]
    assert world.state is not None
    assert world.state["taught_lessons"][0]["title"] == "Replay safely"
    # A later run the same day has nothing left to do.
    assert world.command("publish") == (0, {"delivered": "true", "degraded": ""})
    world.run_id, world.out = "333", world.tmp / "later"
    assert world.command("prepare")[0] == 0
    assert world.command("publish") == (0, {"delivered": "true", "degraded": ""})
    assert len(world.messages) == 2


def shared_memory(world):
    """Two teams that list each other, and three things worth a video."""
    config = {
        **CONFIG,
        "learning_videos": {
            "capabilities": [
                {"name": name, "kind": "library", "look": "its README"}
                for name in ("Due", "Runner", "Fan out")
            ],
            "share_memory_with": [
                {"state_branch": "own", "channel": CONFIG["channel"]},
                {"state_branch": "other-team", "channel": "C0OTHER"},
            ],
        },
    }
    world.config.write_text(json.dumps(config))
    row = {"date": "2026-12-01", "name": "fan-out", "video": "https://y"}
    world.others["other-team"] = {"capability_videos": [row]}
    return row


def test_a_capability_gets_one_video_across_days_and_teams(world):
    theirs = shared_memory(world)
    world.files_appear, world.lesson = True, {"capability": "due"}
    assert world.run("222") == (0, {"delivered": "true", "degraded": ""})
    window = json.loads((world.out / "window.json").read_text())
    assert window["capability_videos"] == [theirs]
    listed = [row["name"] for row in window["capabilities_without_video"]]
    assert listed == ["Due", "Runner"]
    assert world.state is not None
    (ours,) = world.state["capability_videos"]
    assert (ours["name"], ours["date"]) == ("due", TODAY[:10])
    assert ours["video"] == "https://team.slack.com/docs/FV1"

    world.now += timedelta(days=1)
    world.lesson = {}
    assert world.run("333")[0] == 0
    window = json.loads((world.out / "window.json").read_text())
    assert [row["name"] for row in window["capability_videos"]] == ["fan-out", "due"]
    assert [r["name"] for r in window["capabilities_without_video"]] == ["Runner"]
    assert world.state["capability_videos"] == [ours]


def test_a_preview_offers_what_the_real_briefing_would(world):
    theirs = shared_memory(world)
    ours = {"date": "2026-12-02", "name": "Due", "video": "https://z"}
    world.others["own"] = {"capability_videos": [ours]}
    world.run_id, world.out = "444", world.tmp / "preview"
    assert world.command("prepare", "--isolated")[0] == 0
    window = json.loads((world.out / "window.json").read_text())
    assert window["capability_videos"] == [theirs, ours]
    assert [r["name"] for r in window["capabilities_without_video"]] == ["Runner"]
    assert world.state is None


def test_an_unreadable_neighbour_memory_never_stops_the_briefing(world, capsys):
    shared_memory(world)

    def unavailable():
        raise RuntimeError("Checkpoint API failed")

    world.fail["other-team"] = unavailable
    assert world.run("222")[1]["delivered"] == "true"
    window = json.loads((world.out / "window.json").read_text())
    assert window["capability_videos"] == []
    assert "video memory is unavailable" in capsys.readouterr().out


@pytest.mark.parametrize(
    "step, applied",
    [
        ("files.getUploadURLExternal", False),
        ("files.getUploadURLExternal", True),
        ("canvases.create", False),
        ("canvases.create", True),
        # Dying before Slack applies the post looks like a lost post: see below.
        ("chat.postMessage", True),
        ("chat.update", False),
        ("chat.update", True),
    ],
)
def test_a_crash_anywhere_leaves_a_same_day_rerun_that_posts_exactly_once(
    world, step, applied
):
    """The runner dies before or after Slack applies any step of the publication."""
    (world.lose if applied else world.fail)[step] = crash
    with pytest.raises(KeyboardInterrupt):
        world.run("222")
    world.fail.clear()
    world.lose.clear()
    code, outputs = world.run("333")
    assert (code, outputs["delivered"]) == (0, "true")
    assert world.prepared == 1
    assert len(world.briefings()) == 1
    assert world.state is not None and world.state["last_cutoff"] == TODAY


def test_a_post_of_unknown_outcome_blocks_only_its_own_day(world):
    world.fail["chat.postMessage"] = reset
    code, outputs = world.run("222")
    assert code == 1
    assert outputs == {"delivered": "false", "failure_category": "slack"}
    world.fail.clear()
    assert world.run("333") == (
        1,
        {"delivered": "false", "failure_category": "slack"},
    )
    assert world.messages == []
    world.now = datetime(2026, 12, 23, 6, 30, tzinfo=timezone.utc)
    code, outputs = world.run("444")
    assert (code, outputs["delivered"]) == (0, "true")
    assert world.prepared == 2 and len(world.briefings()) == 1


def test_a_lost_reply_to_an_accepted_post_is_still_a_delivery(world):
    world.lose["chat.postMessage"] = reset
    code, outputs = world.run("222")
    assert (code, outputs["delivered"]) == (0, "true")
    assert len(world.briefings()) == 1


def test_without_a_canvas_the_message_still_goes_out_and_says_so(world):
    world.fail["canvases.create"] = reset
    code, outputs = world.run("222")
    assert (code, outputs["delivered"]) == (0, "true")
    assert outputs["degraded"].split(",")[0] == "canvas"
    text = world.briefings()[0]["text"]
    assert "review draft 1" in text
    assert "The full report could not be added to Slack this time." in text
    assert world.state is not None and world.state["taught_lessons"] == []


def test_failed_video_upload_never_blocks_the_canvas_or_message(world, capsys):
    world.fail["files.getUploadURLExternal"] = reset
    code, outputs = world.run("222")
    assert (code, outputs["delivered"]) == (0, "true")
    assert outputs["degraded"] == "canvas_card,learning_video"
    assert "Open the daily briefing" in world.briefings()[0]["text"]
    assert "learning-video-1" not in json.dumps(world.canvases)
    assert "not uploaded: ReadTimeout" in capsys.readouterr().out


@pytest.mark.parametrize("posted", [False, True])
def test_missing_artifact_starts_over_only_when_nothing_was_posted(world, posted):
    state = stuck_state(posted)
    renamed = json.loads(json.dumps(state).replace(OLD, TODAY))
    if not posted:
        renamed["messages"] = {}
    world.state = renamed
    world.run_id, world.out = "222", world.tmp / "out"
    if posted:
        assert world.command("prepare")[0] == 0
        assert world.prepared == 0
        assert world.command("publish") == (0, {"delivered": "true", "degraded": ""})
        assert world.messages == []
    else:
        code, outputs = world.run("222")
        assert (code, outputs["delivered"]) == (0, "true")
        assert world.prepared == 1 and len(world.briefings()) == 1
        # The old draft's Canvas receipt must not poison the new Canvas.
        assert len(world.canvases) == 1


def test_a_rewritten_window_reuses_the_message_its_lost_draft_did_post(world):
    world.lose["chat.postMessage"] = crash
    with pytest.raises(KeyboardInterrupt):
        world.run("222")
    world.lose.clear()
    world.artifacts.clear()
    code, outputs = world.run("333")
    assert (code, outputs["delivered"]) == (0, "true")
    assert world.prepared == 2 and len(world.briefings()) == 1


def test_a_changed_draft_replaces_an_unposted_one(world):
    world.fail["conversations.history"] = world.fail["chat.postMessage"] = reset
    assert world.run("222")[0] == 1
    world.fail.clear()
    daily.write_json(
        world.out / "slack-summary.json",
        {"needs_attention": ["Reworded."], "for_awareness": []},
    )
    code, outputs = world.command("publish")
    assert (code, outputs["delivered"]) == (0, "true")
    assert "Reworded." in world.briefings()[0]["text"]


def test_a_changed_draft_never_follows_a_posted_one(world):
    world.lose["chat.postMessage"] = crash
    with pytest.raises(KeyboardInterrupt):
        world.run("222")
    assert world.state is not None
    world.state["messages"] = {TODAY + TOP: {"ts": "2.0"}}
    daily.write_json(
        world.out / "slack-summary.json",
        {"needs_attention": ["Reworded."], "for_awareness": []},
    )
    assert world.command("publish") == (0, {"delivered": "true", "degraded": ""})
    assert len(world.briefings()) == 1


def test_an_unsaved_receipt_does_not_deny_a_delivery(world):
    def refuse():
        raise RuntimeError("Checkpoint API failed")

    def after_post():
        world.fail["PUT"] = refuse

    world.lose["chat.postMessage"] = after_post
    code, outputs = world.run("222", video=False)
    assert (code, outputs["delivered"]) == (0, "true")
    assert "checkpoint" in outputs["degraded"]
    world.fail.clear()
    world.lose.clear()
    code, outputs = world.run("333", video=False)
    assert (code, outputs["delivered"]) == (0, "true")
    assert len(world.briefings()) == 1


def test_a_posted_briefing_is_recorded_once_storage_recovers(world):
    """INVARIANT: the saved state says delivered whenever storage works by the end."""
    refusals = []

    def refuse_while_finishing_the_day():
        refusals.append(1)
        if len(refusals) > 6:
            del world.fail["PUT"]
            return
        raise RuntimeError("Checkpoint API failed")

    def after_post():
        world.fail["PUT"] = refuse_while_finishing_the_day

    world.lose["chat.postMessage"] = after_post
    code, outputs = world.run("222", video=False)
    assert (code, outputs["delivered"]) == (0, "true")
    assert "checkpoint" not in outputs["degraded"]
    assert world.state["last_cutoff"] == TODAY
    assert "pending" not in world.state


@pytest.mark.parametrize("applied", [False, True])
def test_one_lost_checkpoint_response_does_not_fail_the_briefing(world, applied):
    seen = []

    def once():
        seen.append(1)
        if len(seen) == 2:
            raise RuntimeError("Checkpoint API failed")

    (world.lose if applied else world.fail)["PUT"] = once
    code, outputs = world.run("222")
    assert (code, outputs["delivered"]) == (0, "true")
    assert "checkpoint" not in outputs["degraded"]


def test_checkpoint_retry_never_overwrites_another_writer(world):
    world.state = {"messages": {}, "last_cutoff": None}
    store = daily.StateStore("org/mirror", "briefing-state", "C1")
    with (
        patch.object(daily.StateStore, "api", lambda *a, **k: world.github(*a, **k)),
        patch.object(daily.time, "sleep"),
    ):
        state = store.read()
        world.state = {"last_cutoff": TODAY}
        world.sha += 1
        with pytest.raises(RuntimeError, match="conflict"):
            store.save(state)
    assert world.state == {"last_cutoff": TODAY}


@pytest.mark.parametrize(
    "break_it, command, category",
    [
        ("evidence", "prepare", "github_evidence"),
        ("draft", "validate", "draft_rejected"),
        ("draft", "publish", "draft_rejected"),
        ("isolated", "publish", "unknown"),
        ("checkpoint", "publish", "unknown"),
    ],
)
def test_every_failure_names_its_category(world, break_it, command, category):
    world.run_id, world.out = "222", world.tmp / "out"
    extra = []
    if break_it == "evidence":
        world.collect = lambda *a, **k: {"complete": False}
    else:
        assert world.command("prepare")[0] == 0
        assert world.command("generate")[0] == 0
    if break_it == "draft":
        (world.out / "coverage.md").write_text("")
    if break_it == "isolated":
        extra = ["--isolated"]
    if break_it == "checkpoint":
        world.fail["PUT"] = refuse_checkpoint
    code, outputs = world.command(command, *extra)
    assert code and outputs["failure_category"] == category
    assert outputs.get("delivered", "false") == "false"


def test_evidence_failure_keeps_its_cause_in_the_log(world, capsys):
    world.run_id, world.out = "222", world.tmp / "out"
    world.collect = lambda *a, **k: {}["headRefOid"]
    code, outputs = world.command("prepare")
    assert (code, outputs) == (1, {"failure_category": "github_evidence"})
    printed = capsys.readouterr()
    assert "KeyError: 'headRefOid'" in printed.err and "world.collect" in printed.err
    assert printed.out.splitlines()[-1].startswith("::error::")


def test_remembered_invitation_is_the_one_readers_saw(world):
    world.config.write_text(json.dumps({**CONFIG, "slack_summary_format": "titles"}))
    code, outputs = world.run("222")
    assert (code, outputs["delivered"]) == (0, "true")
    assert world.briefings()[0]["text"].endswith(daily.DEFAULT_INVITATION)
    assert world.state is not None
    assert world.state["last_canvas_invitation"] == daily.DEFAULT_INVITATION


def refuse_checkpoint():
    raise RuntimeError("Checkpoint API failed")


@pytest.mark.parametrize(
    "error, category",
    [
        (daily.SlackRejected("no"), "slack"),
        (httpx.ReadTimeout("no"), "slack"),
        (report.EvidenceRequestError("no"), "github_evidence"),
        (KeyError("no"), "unknown"),
    ],
)
def test_failure_category_follows_the_kind_of_error(error, category):
    assert daily.failure_category(error) == category


def slack_answering(responses):
    slack = daily.Slack("C1", "test-token")
    slack.client.close()

    def answer(_request):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return httpx.Response(200, json=response)

    slack.client = httpx.Client(
        base_url="https://slack.com/api/", transport=httpx.MockTransport(answer)
    )
    return slack


def test_unsent_requests_are_retried_but_half_done_ones_are_uncertain():
    with patch.object(daily.time, "sleep"):
        slack = slack_answering([httpx.ConnectError("down"), {"ok": True, "ts": "1"}])
        assert slack.post("text", "cutoff/01.md", None) == "1"
        slack = slack_answering([httpx.ConnectError("down")] * 4)
        with pytest.raises(daily.SlackRejected, match="could not be reached"):
            slack.post("text", "cutoff/01.md", None)
        slack = slack_answering([{"ok": False, "error": "internal_error"}])
        with pytest.raises(daily.BriefingFailure) as failed:
            slack.post("text", "cutoff/01.md", None)
        assert failed.value.category == "slack"


def test_attachment_error_names_files_that_should_be_gone():
    slack = Slack()
    slack.message["files"] = [{"id": "F1"}, {"id": "F2"}]
    api = slack.api

    def ignored(method, payload):
        return {} if method == "chat.update" else copy.deepcopy(api(method, payload))

    slack.api = ignored
    with (
        patch.object(daily.time, "sleep"),
        pytest.raises(RuntimeError, match=r"still shows other files \(F1\)"),
    ):
        daily.attach_message_files(slack, "1.1", ["F2"], replace=True)


@pytest.mark.parametrize(
    "last, start, noted",
    [
        ("2026-12-18T06:00:00+00:00", "2026-12-18T06:00:00+00:00", False),
        ("2026-12-17T06:00:00+00:00", "2026-12-21T06:00:00+00:00", True),
        (None, "2026-12-21T06:00:00+00:00", False),
    ],
)
def test_every_window_is_either_covered_or_named(last, start, noted):
    now = datetime(2026, 12, 22, 6, 30, tzinfo=timezone.utc)
    begin, _ = daily.coverage_window(CONFIG, now, last)
    assert begin.isoformat() == start
    assert bool(daily.coverage_note(CONFIG, begin, last)) is noted


def test_weekly_window_at_the_normal_distance_has_no_gap():
    config = {**CONFIG, "weekdays": [1]}
    last = "2026-12-15T06:00:00+00:00"
    now = datetime(2026, 12, 22, 6, 30, tzinfo=timezone.utc)
    begin, _ = daily.coverage_window(config, now, last)
    assert begin.isoformat() == last
    assert daily.coverage_note(config, begin, last) == ""


def test_coverage_note_stays_above_a_titles_invitation():
    info = {"slack_summary_format": "titles", "coverage_note": "Gap."}
    text = daily.slack_text("**T**\n\n- Topic\n\nRead on", info)
    assert text == "**T**\n\n- Topic\n\nGap.\n\nRead on"
