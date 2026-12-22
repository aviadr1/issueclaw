"""Reading pull requests together must find exactly what reading them one by one does."""

import re
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from issueclaw import report_evidence as report

START = datetime(2026, 12, 21, tzinfo=timezone.utc)
END = datetime(2026, 12, 22, tzinfo=timezone.utc)
AT = "2026-12-21T10:00:00Z"
HUMAN = {"login": "dev", "__typename": "User", "name": "Dev"}


def page(nodes, *, more=False, **extra):
    return {
        "nodes": nodes,
        "pageInfo": {"hasNextPage": more, "endCursor": "next" if more else None},
        **extra,
    }


def comment(number, text):
    return {
        "databaseId": number,
        "body": text,
        "createdAt": AT,
        "updatedAt": AT,
        "url": f"https://github.com/org/repo/pull/{number}#c",
        "author": HUMAN,
    }


class GitHub:
    """Answers both kinds of query about the same pull requests, and counts them."""

    def __init__(self, numbers, *, too_big_above=None, long_thread=None, missing=()):
        self.numbers = numbers
        self.too_big_above = too_big_above
        self.long_thread = long_thread
        self.missing = missing
        self.batches = []
        self.singles = []

    def node(self, number, after=None):
        long = number == self.long_thread
        nodes = [comment(number, "second page" if after else f"note {number}")]
        return {
            "state": "OPEN",
            "headRefOid": f"sha{number}",
            "comments": page(nodes, more=long and not after),
            "reviews": page([], totalCount=0),
            "commits": page(
                [
                    {
                        "commit": {
                            "oid": f"sha{number}",
                            "committedDate": AT,
                            "url": "https://github.com/org/repo/commit/1",
                            "author": {"user": {"login": "dev"}},
                            "committer": {"user": {"login": "dev"}},
                        }
                    }
                ]
            ),
            "timelineItems": page([]),
        }

    def row(self, number):
        return {
            "number": number,
            "title": f"ENG-{number} change",
            "body": "",
            "author": {"login": "dev"},
            "url": f"https://github.com/org/repo/pull/{number}",
            "headRefName": "branch",
            "baseRefName": "main",
            "state": "OPEN",
            "isDraft": False,
            "createdAt": AT,
            "updatedAt": AT,
            "mergedAt": None,
            "reviewRequests": [],
            "reviewDecision": "",
            "headRefOid": f"sha{number}",
        }

    def __call__(self, *args):
        if args[:2] == ("pr", "list"):
            return [self.row(number) for number in self.numbers]
        if args[:2] == ("pr", "view"):
            return {"headRefOid": f"sha{args[2]}", "statusCheckRollup": []}
        batch = [int(n) for n in re.findall(r"pr(\d+): pullRequest", " ".join(args))]
        if batch:
            self.batches.append(batch)
            if self.too_big_above and len(batch) > self.too_big_above:
                raise report.EvidenceRequestError("HTTP 502")
            return {
                "data": {
                    "repository": {
                        f"pr{n}": None if n in self.missing else self.node(n)
                        for n in batch
                    }
                }
            }
        number = int(next(a for a in args if a.startswith("number=")).split("=")[1])
        self.singles.append(number)
        after = any(a.startswith("commentsCursor=") for a in args)
        return {"data": {"repository": {"pullRequest": self.node(number, after=after)}}}


def collect(github, out_dir):
    with patch.object(report, "gh_json", side_effect=github):
        manifest = report.collect(
            {"repos": ["org/repo"]},
            START,
            END,
            out_dir,
            include_open=True,
            compact=True,
        )
    assert manifest["errors"] == []
    text = (out_dir / "org--repo.json").read_text()
    return re.sub(r'"as_of": "[^"]+"', '"as_of": ""', text)


@pytest.mark.parametrize(
    "problem",
    [
        {},
        {"too_big_above": 3},
        {"too_big_above": 0.5},
        {"long_thread": 7},
        {"missing": (4, 5)},
    ],
)
def test_batched_evidence_equals_evidence_read_one_by_one(tmp_path, problem):
    """INVARIANT: batching changes how many requests are made, never what is found."""
    numbers = list(range(1, 46))
    with patch.object(report, "first_pages", return_value={}):
        one_by_one = collect(GitHub(numbers, **problem), tmp_path / "single")
    assert collect(GitHub(numbers, **problem), tmp_path / "batched") == one_by_one
    if problem.get("long_thread"):
        assert "second page" in one_by_one


def test_a_large_report_needs_few_requests(tmp_path):
    """INVARIANT: requests grow with batches of pull requests, not with each one."""
    github = GitHub(list(range(1, 201)))
    collect(github, tmp_path)
    assert github.singles == []
    assert len(github.batches) == 2 * 200 / report.PR_BATCH
    assert all(len(batch) <= report.PR_BATCH for batch in github.batches)


def test_a_single_pull_request_is_read_directly(tmp_path):
    github = GitHub([1])
    collect(github, tmp_path)
    assert github.batches == []
    assert github.singles == [1, 1]
