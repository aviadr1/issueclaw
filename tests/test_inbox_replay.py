"""Replay integration: real git repositories, real apply_webhook, fake Linear/HTTP."""

import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
import sys

import httpx
import pytest

from issueclaw.commands import apply_webhook as webhook
from issueclaw import inbox_replay
from issueclaw.inbox_contract import Batch, WorkItem
from tests.test_apply_webhook import _make_issue_api_response


def test_worker_wire_fixture_is_accepted_without_translation():
    batch = Batch.model_validate_json(
        (Path(__file__).parent / "fixtures/inbox-batch.json").read_text()
    )
    assert batch.items[0].key == "test-org/Issue/1"
    assert batch.items[0].generation == 1


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(params=["full", "shallow"])
def repo(tmp_path, request):
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "--initial-branch=main")
    path = tmp_path / "checkout"
    git(tmp_path, "clone", str(remote), str(path))
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("Mirror\n")
    git(path, "add", ".")
    git(path, "commit", "-m", "initial")
    git(path, "push", "origin", "main")
    if request.param == "shallow":
        # file:// is necessary: local path clones silently ignore --depth.
        (path / "README.md").write_text("Mirror with history\n")
        git(path, "commit", "-am", "second seed commit")
        git(path, "push", "origin", "main")
        path = tmp_path / "shallow"
        git(tmp_path, "clone", "--depth=1", remote.as_uri(), str(path))
        git(path, "config", "user.email", "test@example.com")
        git(path, "config", "user.name", "Test")
        assert git(path, "rev-parse", "--is-shallow-repository") == "true"
    return path, remote


class Inbox:
    def __init__(self, fail_ack=False):
        self.batch = {
            "stream": "test-stream",
            "token": "lease",
            "through": 1,
            "events": [
                {
                    "seq": 1,
                    "payload": {
                        "action": "create",
                        "type": "Issue",
                        "data": {"id": "issue-uuid-1"},
                        "createdAt": "2026-09-13T00:00:00Z",
                    },
                }
            ],
        }
        self.acked = False
        self.fail_ack = fail_ack

    def claim(self):
        return Batch(
            stream="test-stream",
            token="lease",
            items=[
                WorkItem(
                    key="test-org/Issue/issue-uuid-1",
                    generation=1,
                    payload=self.batch["events"][0]["payload"],
                )
            ],
        )

    def ack(self, token, results):
        if self.fail_ack:
            raise OSError("Response lost")
        self.acked = True
        self.results = results

    def post(self, path):
        assert path == "status"
        return {"pending": 0 if self.acked else 1}


def test_bad_entity_does_not_block_good_entity(repo):
    path, remote = repo
    inbox = Inbox()
    good = inbox.claim().items[0]
    bad = good.model_copy(
        update={
            "key": "test-org/Issue/bad",
            "payload": good.payload.model_copy(update={"data": {"id": "bad"}}),
        }
    )
    inbox.claim = lambda: Batch(stream="test-stream", token="lease", items=[bad, good])
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.fetch_issue.side_effect = [
        ValueError("bad entity"),
        _make_issue_api_response(),
    ]
    with patch.object(webhook, "LinearClient", return_value=client):
        inbox_replay.drain(inbox, path, "key")
    assert [(r.key, r.success) for r in inbox.results] == [
        (bad.key, False),
        (good.key, True),
    ]
    assert "AI-1-fix-bug.md" in git(remote, "ls-tree", "-r", "main")


def linear():
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.fetch_issue.return_value = _make_issue_api_response()
    return patch.object(webhook, "LinearClient", return_value=client)


def test_ack_follows_remote_checkpoint_and_replay_skips_committed_work(repo):
    path, remote = repo
    inbox = Inbox(fail_ack=True)
    with linear(), pytest.raises(OSError):
        inbox_replay.drain(inbox, path, "key")
    checkpoint = json.loads(git(remote, "show", "main:.sync/inbox-checkpoint.json"))
    assert checkpoint["stream"] == "test-stream"
    assert checkpoint["receipts"] == {"test-org/Issue/issue-uuid-1": 1}
    first_commit = git(remote, "rev-parse", "main")
    inbox.fail_ack = False
    # Any attempted re-fetch fails: checkpoint must prevent reapplication.
    with patch.object(webhook, "LinearClient", side_effect=AssertionError("replayed")):
        inbox_replay.drain(inbox, path, "key")
    assert inbox.acked
    assert git(remote, "rev-parse", "main") == first_commit


def test_failed_push_never_acknowledges(repo):
    path, remote = repo
    # Real receiving git rejects the push, not a mock of publish.
    git(remote, "config", "receive.denyNonFastForwards", "true")
    git(path, "remote", "set-url", "--push", "origin", str(path / "absent.git"))
    inbox = Inbox()
    with linear(), pytest.raises(subprocess.CalledProcessError):
        inbox_replay.drain(inbox, path, "key")
    assert not inbox.acked
    assert "inbox-checkpoint" not in git(remote, "ls-tree", "-r", "main")


@pytest.mark.parametrize("failure", ["stream", "unsupported"])
def test_unprocessed_or_wrong_stream_batches_are_not_acknowledged(repo, failure):
    path, remote = repo
    inbox = Inbox()
    if failure == "stream":
        (path / ".sync").mkdir()
        (path / ".sync/inbox-checkpoint.json").write_text('{"stream":"other","seq":1}')
        git(path, "add", ".")
        git(path, "commit", "-m", "other stream")
        git(path, "push", "origin", "main")
    if failure == "unsupported":
        inbox.batch["events"][0]["payload"]["type"] = "Cycle"
    before = git(remote, "rev-parse", "main")
    with (
        patch.object(webhook, "LinearClient", side_effect=RuntimeError("API down")),
        pytest.raises((RuntimeError, ValueError)),
    ):
        inbox_replay.drain(inbox, path, "key")
    assert not inbox.acked
    assert git(remote, "rev-parse", "main") == before


def test_claimed_generation_fetches_parent_once(repo):
    path, _ = repo
    inbox = Inbox()
    client = AsyncMock()
    client.__aenter__.return_value = client
    # A second fetch exhausts the external response stream.
    client.fetch_issue.side_effect = [_make_issue_api_response()]
    with patch.object(webhook, "LinearClient", return_value=client):
        inbox_replay.drain(inbox, path, "key")
    assert inbox.acked
    assert "Fix bug" in (path / "linear/teams/AI/issues/AI-1-fix-bug.md").read_text()


def test_source_outage_publishes_nothing(repo):
    path, remote = repo
    inbox = Inbox()
    before = git(remote, "rev-parse", "main")
    with patch.object(
        webhook, "LinearClient", side_effect=httpx.ConnectError("API down")
    ):
        inbox_replay.drain(inbox, path, "key")
    assert inbox.acked
    assert not inbox.results[0].success
    assert git(remote, "rev-parse", "main") == before
    assert not git(path, "status", "--porcelain")


@pytest.mark.parametrize("race", [False, True])
def test_remote_advancement_preserved_or_push_rejected(repo, tmp_path, race):
    path, remote = repo
    peer = tmp_path / "peer"
    git(tmp_path, "clone", remote.as_uri(), str(peer))
    git(peer, "config", "user.email", "peer@example.com")
    git(peer, "config", "user.name", "Peer")

    def advance_remote():
        (peer / "peer.md").write_text("independent update")
        git(peer, "add", ".")
        git(peer, "commit", "-m", "independent update")
        git(peer, "push", "origin", "main")

    inbox = Inbox()
    if race:
        claim = inbox.claim

        def racing_claim():
            advance_remote()
            return claim()

        inbox.claim = racing_claim
        with linear(), pytest.raises(subprocess.CalledProcessError):
            inbox_replay.drain(inbox, path, "key")
        assert not inbox.acked
        assert "inbox-checkpoint" not in git(remote, "ls-tree", "-r", "main")
    else:
        advance_remote()
        with linear():
            inbox_replay.drain(inbox, path, "key")
        assert inbox.acked
    assert git(remote, "show", "main:peer.md") == "independent update"


def test_lost_ack_recovered_from_fresh_shallow_checkout(repo, tmp_path):
    path, remote = repo
    inbox = Inbox(fail_ack=True)
    with linear(), pytest.raises(OSError):
        inbox_replay.drain(inbox, path, "key")
    published = git(remote, "rev-parse", "main")
    fresh = tmp_path / "fresh"
    git(tmp_path, "clone", "--depth=1", remote.as_uri(), str(fresh))
    inbox.fail_ack = False
    with patch.object(webhook, "LinearClient", side_effect=AssertionError("replayed")):
        inbox_replay.drain(inbox, fresh, "key")
    assert inbox.acked
    assert git(remote, "rev-parse", "main") == published


@pytest.mark.parametrize("remaining", [0, 45, 300])
def test_job_budget_does_not_start_work_without_publication_time(
    repo, monkeypatch, remaining
):
    path, remote = repo
    inbox = Inbox()
    batch = inbox.claim()
    inbox.claim = Mock(side_effect=[batch, None])
    before = git(remote, "rev-parse", "main")
    monkeypatch.setenv("INBOX_URL", "https://inbox.example")
    monkeypatch.setenv("INBOX_TOKEN", "unused")
    monkeypatch.setenv("LINEAR_API_KEY", "unused")
    monkeypatch.setenv("ISSUECLAW_JOB_DEADLINE", str(1000 + remaining))
    monkeypatch.setattr(sys, "argv", ["replay", "--repo-dir", str(path)])
    with (
        patch.object(inbox_replay.time, "time", return_value=1000),
        patch.object(inbox_replay, "InboxClient", return_value=inbox),
        linear(),
    ):
        inbox_replay.main()
    assert (git(remote, "rev-parse", "main") != before) == (remaining > 60)
    assert inbox.acked == (remaining > 60)


def test_shared_deadline_stops_preparation_inside_a_batch(repo, monkeypatch):
    path, remote = repo
    inbox = Inbox()
    first = inbox.claim().items[0]
    second = first.model_copy(
        update={
            "key": "test-org/Issue/second",
            "payload": first.payload.model_copy(update={"data": {"id": "second"}}),
        }
    )
    inbox.claim = Mock(
        side_effect=[
            Batch(stream="test-stream", token="lease", items=[first, second]),
            None,
        ]
    )
    clock = [0.0]
    client = AsyncMock()
    client.__aenter__.return_value = client

    async def fetch(entity_id):
        clock[0] += 11
        result = _make_issue_api_response()
        if entity_id == "second":
            result.update(id="second", identifier="AI-2", number=2)
        return result

    client.fetch_issue.side_effect = fetch
    for key, value in {
        "INBOX_URL": "https://inbox.example",
        "INBOX_TOKEN": "unused",
        "LINEAR_API_KEY": "unused",
        "ISSUECLAW_JOB_DEADLINE": "1070",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["replay", "--repo-dir", str(path)])
    with (
        patch.object(inbox_replay.time, "time", return_value=1000),
        patch.object(inbox_replay.time, "monotonic", side_effect=lambda: clock[0]),
        patch.object(inbox_replay, "InboxClient", return_value=inbox),
        patch.object(webhook, "LinearClient", return_value=client),
    ):
        inbox_replay.main()  # Budget deferral is not an entity failure.
    checkpoint = json.loads(git(remote, "show", "main:.sync/inbox-checkpoint.json"))
    assert checkpoint["receipts"] == {first.key: 1}
    assert [(r.key, r.success) for r in inbox.results] == [
        (first.key, True),
        (second.key, False),
    ]
    assert inbox.results[1].deferred


@pytest.mark.parametrize(
    "error,elapsed,deferred",
    [(TimeoutError, 11, True), (TimeoutError, 1, False), (ValueError, 11, False)],
)
def test_source_error_is_deferred_only_when_budget_timeout(
    repo, error, elapsed, deferred
):
    path, remote = repo
    before = git(remote, "rev-parse", "main")
    inbox = Inbox()
    clock = [0.0]
    client = AsyncMock()
    client.__aenter__.return_value = client

    async def fetch(entity_id):
        clock[0] += elapsed
        raise error("external source failure")

    client.fetch_issue.side_effect = fetch
    with (
        patch.object(inbox_replay.time, "monotonic", side_effect=lambda: clock[0]),
        patch.object(webhook, "LinearClient", return_value=client),
    ):
        outcomes = inbox_replay.drain(inbox, path, "unused", deadline=10)
    assert outcomes and not outcomes[0].success
    assert outcomes[0].deferred == deferred
    assert git(remote, "ls-tree", "-r", "main", "linear") == ""
    # Only a record-specific failure is worth remembering.
    assert (git(remote, "rev-parse", "main") == before) == (error is TimeoutError)


@pytest.mark.parametrize("deferred", [True, "true", None])
def test_invalid_deferred_outcome(deferred):
    from pydantic import ValidationError
    from issueclaw.inbox_contract import Outcome

    with pytest.raises(ValidationError):
        Outcome(key="test-org/Issue/1", success=True, deferred=deferred)
