"""A mirrored file names its own record, so a lost id-map entry is recoverable."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from issueclaw.commands import apply_webhook as webhook
from issueclaw.entity_changes import apply_changes, prepare_entity
from issueclaw.record_errors import RecordError
from issueclaw.sync_state import SyncState
from tests.test_apply_webhook import (
    _make_issue_api_response,
    _make_project_api_response,
)

ISSUE = "11111111-1111-4111-8111-111111111111"
PROJECT = "22222222-2222-4222-8222-222222222222"
UPDATE = "33333333-3333-4333-8333-333333333333"
OTHER = "44444444-4444-4444-8444-444444444444"


def raw_issue(title="Fix bug"):
    return {**_make_issue_api_response(title=title), "id": ISSUE}


def raw_project():
    update = {
        "id": UPDATE,
        "body": "News",
        "createdAt": "2026-09-14T00:00:00Z",
        "user": {"name": "Author"},
    }
    return {
        **_make_project_api_response(),
        "id": PROJECT,
        "projectUpdates": {"nodes": [update]},
    }


async def refresh(repo, kind, raw, action="update"):
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.fetch_issue.return_value = raw
    client.fetch_project.return_value = raw
    payload = {"type": kind, "action": action, "data": {"id": raw["id"]}}
    with patch.object(webhook, "LinearClient", return_value=client):
        apply_changes(repo, await prepare_entity(payload, "unused", repo))


def files(repo):
    return sorted(
        p.relative_to(repo).as_posix() for p in (repo / "linear").rglob("*.md")
    )


def id_map(repo):
    return json.loads((repo / ".sync/id-map.json").read_text())


def lose_mappings(repo, *owners):
    """Another writer publishes an older id-map over newer mirrored files."""
    kept = {p: owner for p, owner in id_map(repo).items() if owner not in owners}
    (repo / ".sync/id-map.json").write_text(json.dumps(kept))


@pytest.mark.parametrize("title", ["Fix bug", "Renamed since"])
@pytest.mark.asyncio
async def test_refresh_recovers_a_lost_mapping_without_leaving_a_copy(tmp_path, title):
    await refresh(tmp_path, "Issue", raw_issue())
    lose_mappings(tmp_path, ISSUE)
    await refresh(tmp_path, "Issue", raw_issue(title))
    assert len(files(tmp_path)) == 1
    assert id_map(tmp_path) == {files(tmp_path)[0]: ISSUE}
    assert title in (tmp_path / files(tmp_path)[0]).read_text()


@pytest.mark.parametrize("lost", [(UPDATE,), (PROJECT, UPDATE)])
@pytest.mark.asyncio
async def test_project_recovers_its_lost_updates(tmp_path, lost):
    await refresh(tmp_path, "Project", raw_project())
    before = id_map(tmp_path)
    lose_mappings(tmp_path, *lost)
    await refresh(tmp_path, "Project", raw_project())
    assert id_map(tmp_path) == before


@pytest.mark.asyncio
async def test_removal_deletes_the_file_even_when_its_mapping_was_lost(tmp_path):
    await refresh(tmp_path, "Issue", raw_issue())
    lose_mappings(tmp_path, ISSUE)
    await refresh(tmp_path, "Issue", raw_issue(), action="remove")
    assert files(tmp_path) == []


@pytest.mark.parametrize(
    "content",
    [
        "no front matter",
        "---\ntitle: no id\n---\n",
        "---\nid: not-a-uuid\n---\n",
        f"---\ntitle: body mention\n---\nid: {ISSUE}\n",
        "---\n- a list\n---\n",
        "---\n: [broken\n---\n",
        b"---\nid: \xff\n---\n",
    ],
)
@pytest.mark.asyncio
async def test_a_file_that_does_not_name_the_record_is_never_overwritten(
    tmp_path, content
):
    await refresh(tmp_path, "Issue", raw_issue())
    path = tmp_path / files(tmp_path)[0]
    lose_mappings(tmp_path, ISSUE)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    before = path.read_bytes()
    with pytest.raises(RecordError) as failure:
        await refresh(tmp_path, "Issue", raw_issue())
    assert failure.value.reason == "unmapped_file_in_the_way"
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_a_file_that_names_another_record_belongs_to_that_record(tmp_path):
    await refresh(tmp_path, "Issue", raw_issue())
    path = tmp_path / files(tmp_path)[0]
    lose_mappings(tmp_path, ISSUE)
    path.write_text(f"---\nid: {OTHER}\n---\n")
    with pytest.raises(RecordError) as failure:
        await refresh(tmp_path, "Issue", raw_issue())
    assert failure.value.reason == "path_taken"
    assert OTHER in path.read_text()


@pytest.mark.asyncio
async def test_ambiguous_claims_are_not_guessed(tmp_path):
    """Neither a copy of a mapped file nor two unmapped claimants become an owner."""
    await refresh(tmp_path, "Issue", raw_issue())
    original = tmp_path / files(tmp_path)[0]
    copy = original.with_name("copy.md")
    copy.write_bytes(original.read_bytes())
    state = SyncState(tmp_path)
    state.load()
    assert state.restore_lost_mappings() == {}
    lose_mappings(tmp_path, ISSUE)
    state.load()
    assert state.restore_lost_mappings() == {}
