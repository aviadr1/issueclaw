"""Repeat failures: loud first, then parked and visible, never lost or marked synced.

Real git, real apply_webhook and the real CLI; only Linear and the inbox are fake.
"""

from datetime import datetime, timedelta, timezone
import json
import subprocess
import sys
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import ValidationError
import pytest

from issueclaw import inbox_replay
from issueclaw.commands import apply_webhook as webhook
from issueclaw.inbox_contract import Batch, Outcome, Payload, WorkItem
from issueclaw.inbox_failures import MAX_PARKED, Failure, is_source_outage, reason_code
from issueclaw.record_errors import RecordError
from tests.test_apply_webhook import _make_issue_api_response

HOUR = timedelta(hours=1)
START = datetime(2026, 9, 14, tzinfo=timezone.utc)
CHECKPOINT = "main:.sync/inbox-checkpoint.json"


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class World:
    """A durable inbox, a Linear workspace and an hourly clock."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.remote = tmp_path / "remote.git"
        self.path = tmp_path / "checkout"
        self.remote.mkdir()
        git(self.remote, "init", "--bare", "--initial-branch=main")
        git(tmp_path, "clone", str(self.remote), str(self.path))
        git(self.path, "config", "user.email", "test@example.com")
        git(self.path, "config", "user.name", "Test")
        (self.path / "README.md").write_text("Mirror\n")
        git(self.path, "add", ".")
        git(self.path, "commit", "-m", "initial")
        git(self.path, "push", "origin", "main")
        self.summary = tmp_path / "summary.md"
        self.capsys = capsys
        self.monkeypatch = monkeypatch
        self.now = START
        self.pending: dict[str, WorkItem] = {}
        self.claimable: set[str] = set()
        self.broken: dict[str, Exception] = {}
        self.fetched: list[str] = []
        self.acks: list[dict] = []
        self.status_error: Exception | None = None
        self.generation = 0
        self.edits_during_run = 0
        for key in ("INBOX_TOKEN", "LINEAR_API_KEY"):
            monkeypatch.setenv(key, "unused")
        monkeypatch.setenv("INBOX_URL", "https://inbox.example")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(self.summary))
        monkeypatch.delenv("ISSUECLAW_JOB_DEADLINE", raising=False)
        monkeypatch.setattr(sys, "argv", ["replay", "--repo-dir", str(self.path)])

    # Linear
    async def fetch_issue(self, entity_id):
        self.fetched.append(entity_id)
        if entity_id in self.broken:
            raise self.broken[entity_id]
        raw = _make_issue_api_response(identifier=f"AI-{entity_id}", title="Title")
        raw["id"] = entity_id
        return raw

    # Inbox: failed work backs off until the next run; a new edit is claimable at
    # once. It ignores retry_hours, as a Worker deployed before that field does.
    def change(self, *ids):
        for entity_id in ids:
            self.generation += 1
            key = f"org/Issue/{entity_id}"
            self.pending[key] = WorkItem(
                key=key,
                generation=self.generation,
                payload=Payload(
                    type="Issue",
                    action="update",
                    data={"id": entity_id},
                    createdAt="2026-09-13T00:00:00Z",
                ),
            )
            self.claimable.add(key)

    def claim(self):
        items = [v for k, v in sorted(self.pending.items()) if k in self.claimable]
        self.claimable -= {item.key for item in items}
        return Batch(stream="s", token="t", items=items) if items else None

    def ack(self, token, results):
        if self.edits_during_run:
            self.edits_during_run -= 1
            self.change(*[result.key.split("/")[-1] for result in results])
        self.acks += [r.model_dump(exclude_none=True) for r in results]
        for result in results:
            if result.success:
                del self.pending[result.key]

    def post(self, path):
        assert path == "status"
        if self.status_error:
            raise self.status_error
        return {"pending": len(self.pending)}

    def run(self, *, after=HOUR, due=True):
        """One scheduled run. Returns whether the job is green, and its output."""
        self.now += after
        self.claimable = set(self.pending) if due else set()
        self.fetched.clear()
        self.acks.clear()
        self.summary.write_text("")
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.fetch_issue.side_effect = self.fetch_issue
        with (
            patch.object(inbox_replay, "InboxClient", return_value=self),
            patch.object(inbox_replay, "utc_now", side_effect=lambda: self.now),
            patch.object(webhook, "LinearClient", return_value=client),
        ):
            try:
                inbox_replay.main()
                green = True
            except SystemExit:
                green = False
        out = self.capsys.readouterr()
        return green, out.out + out.err

    @property
    def checkpoint(self):
        return json.loads(git(self.remote, "show", CHECKPOINT))

    def published(self, entity_id):
        return f"AI-{entity_id}-" in git(self.remote, "ls-tree", "-r", "main")


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    return World(tmp_path, monkeypatch, capsys)


def unreadable():
    return RecordError("linear_unreadable", "private upstream text")


def park(world, entity_id="bad", error=None):
    world.broken[entity_id] = error or unreadable()
    world.change(entity_id)
    return [world.run()[0] for _ in range(3)]


def test_repeat_failure_is_loud_then_parked_and_a_new_one_is_loud_again(world):
    """INVARIANT: healthy work always publishes; only an already reported failure is quiet."""
    world.broken["bad"] = unreadable()
    world.change("bad")
    colours, output = [], ""
    for run in range(3):
        healthy = [f"{run}a", f"{run}b"]
        world.change(*healthy)
        green, output = world.run()
        colours.append(green)
        assert all(world.published(h) for h in healthy)
        assert "Issue bad" in output and "linear_unreadable" in output
        assert "private upstream text" not in output + world.summary.read_text()
    assert colours == [False, False, True]
    assert "::warning" in output
    assert "linear_unreadable" in world.summary.read_text()

    world.broken["second"] = unreadable()
    world.change("second")
    green, output = world.run()
    assert not green
    assert "Issue second" in output

    # Parked is never synced: still pending, never ACKed, no receipt.
    assert "org/Issue/bad" in world.pending
    assert "org/Issue/bad" not in world.checkpoint["receipts"]


def test_rapid_edits_cannot_park_a_failure_nobody_has_seen(world):
    """INVARIANT: a failure is loud in separate runs before it goes quiet."""
    world.broken["bad"] = unreadable()
    world.change("bad")
    world.edits_during_run = 5
    assert not world.run()[0]
    assert len(world.fetched) == 6
    assert [world.run()[0] for _ in range(2)] == [False, True]


def test_newer_change_unparks_a_record_that_now_works(world):
    park(world)
    world.run()
    assert world.fetched == [], "Parked work must not spend Linear requests hourly"
    del world.broken["bad"]
    world.change("bad")
    green, _ = world.run()
    assert green
    assert world.published("bad")
    assert world.checkpoint["failures"] == {}
    assert world.pending == {}


def test_parked_record_is_retried_daily_and_recovers_without_a_new_change(world):
    park(world)
    green, _ = world.run(after=23 * HOUR)
    assert green
    assert world.fetched == ["bad"]
    del world.broken["bad"]
    world.run(after=23 * HOUR)
    assert world.published("bad")


def test_parked_record_that_fails_differently_is_a_new_failure(world):
    park(world)
    world.broken["bad"] = RecordError("path_taken", "different")
    world.change("bad")
    green, output = world.run()
    assert not green
    assert "path_taken" in output


def test_parked_work_is_reported_to_the_inbox_as_unfinished(world):
    park(world)
    world.run()
    assert world.acks == [
        {
            "key": "org/Issue/bad",
            "success": False,
            "deferred": False,
            "retry_hours": 24,
        }
    ]


@pytest.mark.parametrize(
    "error", [httpx.ConnectError("down"), TimeoutError("slow")], ids=["down", "slow"]
)
def test_source_outage_never_parks_and_stays_loud(world, error):
    """An outage is not the record's fault; parking it would delay recovery a day."""
    assert park(world, error=error) == [False] * 3
    assert not world.run()[0]
    assert world.fetched == ["bad"]


def test_many_parked_records_are_a_systemic_failure(world):
    ids = [f"{n:03}" for n in range(MAX_PARKED + 1)]
    for entity_id in ids:
        world.broken[entity_id] = unreadable()
    world.change(*ids)
    assert [world.run()[0] for _ in range(4)] == [False] * 4


@pytest.mark.parametrize("known", [True, False], ids=["recorded", "never-seen"])
def test_pending_work_that_was_not_attempted_is_visible(world, known):
    """INVARIANT: green never implies an empty queue without saying what is left."""
    if known:
        park(world)
    else:
        world.change("unseen")
    green, output = world.run(due=False)
    assert green
    assert '"not_attempted": 1' in output
    assert '"still_pending": 1' in output
    assert "::warning" in output
    assert "1 pending record" in world.summary.read_text()
    if known:
        assert "Issue bad" in output


def test_unavailable_status_does_not_undo_a_published_run(world):
    world.change("good")
    world.status_error = httpx.ConnectError("private")
    green, output = world.run()
    assert green and world.published("good")
    assert '"still_pending": null' in output
    assert "::warning" in output and "private" not in output


def test_run_without_github_or_work_is_quiet(world):
    world.monkeypatch.delenv("GITHUB_STEP_SUMMARY")
    green, output = world.run()
    assert green
    assert "::" not in output


def test_receipt_supersedes_a_leftover_failure(world):
    """A rollback to a runtime that ignores failures can publish the record itself."""
    park(world)
    checkpoint = json.loads((world.path / ".sync/inbox-checkpoint.json").read_text())
    checkpoint["receipts"]["org/Issue/bad"] = 99
    (world.path / ".sync/inbox-checkpoint.json").write_text(json.dumps(checkpoint))
    git(world.path, "commit", "-am", "older runtime published it")
    git(world.path, "push", "origin", "main")
    green, output = world.run()
    assert green
    assert "::" not in output
    assert world.fetched == []


def response(status):
    request = httpx.Request("POST", "https://api.example")
    return httpx.HTTPStatusError(
        "private body", request=request, response=httpx.Response(status)
    )


def invalid_model():
    try:
        Outcome.model_validate({})
    except ValidationError as error:
        return error


@pytest.mark.parametrize(
    "error,code,outage",
    [
        (RecordError("path_taken", "private"), "path_taken", False),
        (TimeoutError("private"), "timeout", True),
        (httpx.ConnectError("private"), "linear_unreachable", True),
        (response(503), "linear_http_503", True),
        (response(401), "linear_http_401", True),
        (response(403), "linear_http_403", True),
        (response(429), "linear_http_429", True),
        (response(400), "linear_http_400", False),
        (invalid_model(), "unexpected_ValidationError", False),
        (KeyError("private"), "unexpected_KeyError", False),
    ],
)
def test_reason_codes_are_fixed_and_never_carry_private_text(error, code, outage):
    assert reason_code(error) == code
    assert is_source_outage(error) == outage


def test_failure_history_survives_serialization():
    failure = Failure.after(None, 4, "path_taken", START)
    assert Failure.model_validate_json(failure.model_dump_json()) == failure


def test_client_sends_the_rest_request_but_not_local_reasons():
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200)

    with patch.object(
        httpx.Client,
        "_transport_for_url",
        return_value=httpx.MockTransport(respond),
    ):
        inbox_replay.InboxClient("https://inbox.example", "unused").ack(
            "lease",
            [
                inbox_replay.unfinished("org/Issue/1", "path_taken", parked=True),
                Outcome(key="org/Issue/2", success=True),
            ],
        )
    assert sent == [
        {
            "token": "lease",
            "results": [
                {
                    "key": "org/Issue/1",
                    "success": False,
                    "deferred": False,
                    "retry_hours": 24,
                },
                {"key": "org/Issue/2", "success": True, "deferred": False},
            ],
        }
    ]
