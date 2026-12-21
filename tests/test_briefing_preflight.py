"""The AI check stops doomed runs early and never stops one that could succeed."""

import json
import sys
from datetime import datetime
from unittest.mock import patch

import httpx
import pytest

from issueclaw import briefing_preflight as preflight

CONFIG = {
    "timezone": "Asia/Jerusalem",
    "hour": 8,
    "weekdays": [0, 1, 2, 3, 4],
    "channel": "C123",
    "state_branch": "state",
}
NOW = datetime.fromisoformat("2026-10-07T05:05:00+00:00")
TODAY = "2026-10-07T05:00:00+00:00"
YESTERDAY = "2026-10-06T05:00:00+00:00"


@pytest.mark.parametrize(
    ("state", "cutoff", "needed"),
    [
        ({}, "", True),
        ({"last_cutoff": YESTERDAY}, "", True),
        ({"last_cutoff": TODAY}, "", False),
        ({"last_cutoff": TODAY}, "2026-10-07T05:04:00+00:00", True),
        ({"last_cutoff": YESTERDAY, "pending": {"cutoff": TODAY}}, "", False),
        # An older unfinished draft is abandoned, so today needs a new one.
        ({"last_cutoff": None, "pending": {"cutoff": YESTERDAY}}, "", True),
        # 22:30 UTC on the 6th is already the 7th for the readers.
        ({"pending": {"cutoff": "2026-10-06T22:30:00+00:00"}}, "", False),
        # A run that started just before midnight can still resume.
        ({"pending": {"cutoff": "2026-10-07T21:30:00+00:00"}}, "", False),
    ],
)
def test_only_a_run_that_writes_a_new_draft_needs_the_model(state, cutoff, needed):
    assert preflight.needs_model(CONFIG, state, NOW, cutoff) is needed


@pytest.mark.parametrize(
    ("last", "cutoff", "arrived"),
    [
        (None, "", False),
        (YESTERDAY, "", False),
        (TODAY, "", True),
        (YESTERDAY, YESTERDAY, True),
        # 22:30 UTC on the 6th is already the 7th for the readers.
        ("2026-10-06T22:30:00+00:00", "", True),
    ],
)
def test_a_date_has_arrived_once_a_briefing_covers_it(last, cutoff, arrived):
    state = {"last_cutoff": last}
    assert preflight.already_arrived(CONFIG, state, NOW, cutoff) is arrived


def answer(status, message=None):
    body = {"type": "error", "error": {"message": message}} if message else {}
    return httpx.Response(status, json=body)


@pytest.mark.parametrize(
    ("status", "message", "category"),
    [
        (200, None, None),
        (
            400,
            "You have reached your specified API usage limits. You will regain access on 2026-11-01.",
            "ai_usage_limit",
        ),
        (
            400,
            "You have reached your specified workspace API usage limits.",
            "ai_usage_limit",
        ),
        (
            429,
            "You have reached your API usage limits: your organization has crossed its monthly API usage threshold.",
            "ai_usage_limit",
        ),
        (400, "Your credit balance is too low to access the API.", "ai_usage_limit"),
        (402, "There is an issue with your billing.", "ai_usage_limit"),
        (401, "invalid x-api-key", "ai_error"),
        (403, "forbidden", "ai_error"),
        (429, "This request would exceed your rate limit", None),
        (400, "max_tokens: unsupported", None),
        (529, "Overloaded", None),
        (500, None, None),
    ],
)
def test_only_a_definite_refusal_of_the_key_blocks(status, message, category):
    result, reason = preflight.probe(
        "key", post=lambda *a, **k: answer(status, message)
    )
    assert result == category
    assert bool(reason) == (status != 200)


def test_an_unreachable_service_does_not_block():
    def post(*args, **kwargs):
        raise httpx.ConnectTimeout("no route")

    category, reason = preflight.probe("key", post=post)
    assert category is None and "ConnectTimeout" in reason


def test_the_check_is_one_tiny_request():
    calls = []

    def post(url, **kwargs):
        calls.append(kwargs)
        return answer(200)

    preflight.probe("secret", post=post)
    assert len(calls) == 1 and calls[0]["json"]["max_tokens"] <= 16
    assert calls[0]["headers"]["x-api-key"] == "secret"


@pytest.fixture
def run_main(tmp_path, monkeypatch):
    config, output = tmp_path / "team.json", tmp_path / "output"
    config.write_text(json.dumps(CONFIG))
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    def run(state, probed, *args):
        monkeypatch.setattr(sys, "argv", ["preflight", "--config", str(config), *args])
        with (
            patch.object(preflight.StateStore, "read", return_value=state) as read,
            patch.object(preflight, "probe", return_value=probed) as probe,
        ):
            code = 0
            try:
                preflight.main()
            except SystemExit as stop:
                code = stop.code
        text = output.read_text() if output.exists() else ""
        return code, text, read.called, probe.called

    return run


REFUSED = ("ai_usage_limit", "HTTP 400: limit")
RESUMABLE = {"pending": {"cutoff": datetime.now().astimezone().isoformat()}}


def test_a_refused_key_fails_the_run_and_names_the_cause(run_main, capsys):
    code, text, _, _ = run_main({}, REFUSED)
    assert (code, text) == (1, "failure_category=ai_usage_limit\n")
    assert "::error::" in capsys.readouterr().out


def test_a_same_day_resume_is_never_blocked_by_the_key(run_main):
    assert run_main(RESUMABLE, REFUSED) == (0, "", True, False)


def test_a_repeat_run_records_that_readers_already_have_the_briefing(run_main):
    now = datetime.now().astimezone().isoformat()
    code, text, _, probed = run_main({"last_cutoff": now}, REFUSED)
    assert (code, text, probed) == (0, "already_arrived=true\n", False)


def test_a_preview_ignores_the_delivery_checkpoint(run_main):
    code, _, read, probed = run_main(RESUMABLE, REFUSED, "--isolated")
    assert (code, read, probed) == (1, False, True)


@pytest.mark.parametrize(
    ("reason", "expected"), [("", "has budget"), ("inconclusive", "::warning::")]
)
def test_a_usable_or_unclear_key_lets_the_run_continue(
    run_main, capsys, reason, expected
):
    assert run_main({}, (None, reason))[:2] == (0, "")
    assert expected in capsys.readouterr().out
