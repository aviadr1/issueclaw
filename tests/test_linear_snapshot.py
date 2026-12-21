"""Exercise the real Linear HTTP client, not mocked pagination internals."""

import json

import httpx
import pytest

from issueclaw.linear_client import LinearClient
from issueclaw.record_errors import RecordError


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "graphql", "cursor"])
async def test_issue_snapshot_never_silently_truncates_comments(failure):
    def respond(request):
        body = json.loads(request.content)
        after = body["variables"].get("after")
        if "IssueComments" not in body["query"]:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "issue": {
                            "id": "issue",
                            "comments": {
                                "nodes": [{"id": "first"}],
                                "pageInfo": {"hasNextPage": True, "endCursor": "next"},
                            },
                        }
                    }
                },
            )
        if failure == "graphql":
            return httpx.Response(
                200, json={"data": {"issue": None}, "errors": [{"message": "denied"}]}
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "issue": {
                        "comments": {
                            "nodes": [{"id": "last" if after else "first"}],
                            "pageInfo": {
                                "hasNextPage": failure == "cursor",
                                "endCursor": after,
                            },
                        }
                    }
                }
            },
        )

    client = LinearClient("fake")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    async with client:
        if failure:
            with pytest.raises(ValueError):
                await client.fetch_issue("issue")
        else:
            issue = await client.fetch_issue("issue")
            assert [c["id"] for c in issue["comments"]["nodes"]] == ["first", "last"]


@pytest.mark.parametrize("kind", ["issue", "project", "initiative", "document"])
@pytest.mark.parametrize(
    "body,reason",
    [
        ({"data": {}}, "linear_unreadable"),
        (
            {"data": None, "errors": [{"message": "Entity not found: private"}]},
            "linear_unreadable",
        ),
        ({"errors": [{"message": "private"}, "odd"]}, "linear_incomplete_result"),
    ],
)
@pytest.mark.asyncio
async def test_unreadable_entity_is_a_reason_never_a_deletion(kind, body, reason):
    client = LinearClient("fake")
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    )
    async with client:
        with pytest.raises(RecordError) as failure:
            await getattr(client, f"fetch_{kind}")("id")
    assert failure.value.reason == reason
    assert "private" not in str(failure.value)
