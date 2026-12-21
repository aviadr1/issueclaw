"""A missing report gets one short apology, however the pipeline or Slack fails."""

import json
import os
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from importlib.resources import files

import pytest

from issueclaw import report_health as health
from tests.fake_services import (
    FakeGitHub,
    FakeSlack,
    connection_dropped,
    error,
    rate_limited,
    refused,
    reply_lost,
    serving,
    truncated,
)

CHANNEL = "C0EXAMPLE1"
OTHER_CHANNEL = "C0EXAMPLE2"
REPORT = "Backend learning briefing"
RUN_URL = "https://github.example/runs/1"
TUESDAY = "2026-12-22"
AFTER_DUE = f"{TUESDAY}T12:30:00+02:00"
STATE = {"kind": "state", "branch": "briefing-state", "path": "briefings/one.json"}
JOB = {"kind": "job", "workflow": "weekly.yaml", "job": "post-to-slack"}
FAILURE_CATEGORIES = [
    "ai_usage_limit",
    "ai_error",
    "draft_rejected",
    "github_evidence",
    "slack",
    "unknown",
]


@pytest.fixture
def slack(monkeypatch):
    with serving(FakeSlack()) as service:
        monkeypatch.setenv("SLACK_API_URL", service.url)
        monkeypatch.setenv("SLACK_BOT_TOKEN", service.TOKEN)
        yield service


@pytest.fixture
def github(monkeypatch):
    with serving(FakeGitHub()) as service:
        monkeypatch.setenv("GITHUB_API_URL", service.url)
        monkeypatch.setenv("GITHUB_TOKEN", service.TOKEN)
        monkeypatch.setenv("GITHUB_REPOSITORY", service.REPOSITORY)
        yield service


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """Record waits instead of sleeping through them."""
    seconds = []
    monkeypatch.setattr(health.time, "sleep", seconds.append)
    return seconds


@pytest.fixture
def run_check(tmp_path):
    def run(*reports, now=AFTER_DUE, zone="Asia/Jerusalem", extra=(), **config):
        path = tmp_path / "report-health.json"
        path.write_text(json.dumps({"timezone": zone, "reports": reports, **config}))
        arguments = ["check", "--config", str(path), "--run-url", RUN_URL]
        return health.main([*arguments, "--now", now, *extra])

    return run


def report(evidence=STATE, **changes):
    return {
        "name": REPORT,
        "channel": CHANNEL,
        "weekdays": [0, 1, 2, 3, 4],
        "due": "12:00",
        "evidence": evidence,
        **changes,
    }


def apologize(*extra, day=TUESDAY, name=REPORT):
    arguments = ["apologize", "--channel", CHANNEL, "--report", name, "--date", day]
    return health.main([*arguments, "--run-url", RUN_URL, *extra])


def texts(slack, channel=CHANNEL):
    return [message["text"] for message in slack.messages[channel]]


def delivered_at(github, cutoff):
    github.files["briefing-state", "briefings/one.json"] = json.dumps(
        {"last_cutoff": cutoff, "messages": {}}
    )


# What people read


@pytest.mark.parametrize("category", FAILURE_CATEGORIES)
@pytest.mark.parametrize("due", ["", "tomorrow"])
def test_every_apology_is_short_polite_and_explains_itself(category, due):
    text = health.apology(REPORT, category, RUN_URL, due=due)
    assert text.startswith(f"Sorry, today's {REPORT} didn't go out. ")
    assert health.WHY[category] in text
    assert text.endswith(f"<{RUN_URL}|Details>")
    assert ("The next one is due tomorrow" in text) == bool(due)
    assert len(text) < 300
    assert category == "unknown" or category not in text
    assert "@" not in text and "<!" not in text and "\n" not in text


def test_each_failure_category_gives_a_different_reason():
    assert set(FAILURE_CATEGORIES) <= set(health.WHY)
    assert len(set(health.WHY.values())) == len(health.WHY)


def test_after_a_usage_limit_the_next_report_is_never_promised_unconditionally():
    for due in ("", "tomorrow"):
        text = health.apology(REPORT, "ai_usage_limit", RUN_URL, due=due)
        assert "if the limit has reset by then" in text


@pytest.mark.parametrize("category", ["", "brand_new_category"])
def test_an_unrecognized_category_still_apologizes(slack, category):
    assert apologize("--category", category) == 0
    assert health.WHY["unknown"] in texts(slack)[0]


def test_a_report_name_cannot_notify_the_channel_or_break_the_message():
    text = health.apology("Q&A <!channel>\n report", "unknown", RUN_URL)
    assert "Q&amp;A &lt;!channel&gt; report" in text


@pytest.mark.parametrize(
    "url", ["", "http://x.example", "https://x.example/|a> <!here"]
)
def test_an_unusable_link_is_left_out_rather_than_losing_the_apology(url):
    text = health.apology(REPORT, "unknown", url)
    assert "Details" not in text and "<" not in text


def test_an_apology_for_another_day_names_that_day(slack):
    assert apologize(day="2026-01-05") == 0
    assert f"Sorry, the {REPORT} for 5 January didn't go out." in texts(slack)[0]


@pytest.mark.parametrize(
    ("now", "day", "expected"),
    [
        # 23:30 UTC on the 21st is already the 22nd further east.
        ("2026-12-21T23:30:00+00:00", "2026-12-22", True),
        ("2026-12-22T05:00:00+00:00", "2026-12-22", True),
        ("2026-12-22T15:00:00+00:00", "2026-12-21", False),
        ("2026-12-22T05:00:00+00:00", "2026-12-23", False),
    ],
)
def test_today_means_today_somewhere_on_earth(now, day, expected):
    assert (
        health.is_today_somewhere(date.fromisoformat(day), datetime.fromisoformat(now))
        is expected
    )


@pytest.mark.parametrize(
    ("today", "weekdays", "skipped", "words"),
    [
        ("2026-12-22", [0, 1, 2, 3, 4], [], "tomorrow"),
        ("2026-12-25", [0, 1, 2, 3, 4], [], "on Monday"),
        ("2026-12-22", [0, 1, 2, 3, 4], ["2026-12-23"], "on Thursday"),
        ("2026-12-25", [4], [], "next Friday"),
        ("2026-12-25", [4], ["2027-01-01"], "on 8 January"),
    ],
)
def test_the_next_date_is_said_the_way_people_say_it(today, weekdays, skipped, words):
    today = date.fromisoformat(today)
    following = health.next_due(report(weekdays=weekdays), skipped, today)
    assert following and health.day_in_words(following, today) == words


def test_a_report_with_no_future_date_promises_nothing(slack, github, run_check):
    delivered_at(github, None)
    future = date.fromisoformat(TUESDAY)
    skipped = [(future + timedelta(days=n)).isoformat() for n in range(1, 90)]
    assert run_check(report(skip_dates=skipped)) == 0
    assert "is due" not in texts(slack)[0]


# Exactly one apology


def test_apologize_then_check_gives_exactly_one_apology(slack, github, run_check):
    delivered_at(github, "2026-12-21T08:00:00+02:00")
    assert apologize("--category", "ai_usage_limit") == 0
    assert run_check(report()) == 0
    assert run_check(report()) == 0
    assert len(texts(slack)) == 1
    assert "AI usage limit" in texts(slack)[0]


def test_check_then_apologize_gives_exactly_one_apology(slack, github, run_check):
    delivered_at(github, "2026-12-21T08:00:00+02:00")
    assert run_check(report()) == 0
    assert apologize("--category", "slack") == 0
    assert len(texts(slack)) == 1


def test_an_earlier_apology_is_found_behind_newer_messages(slack):
    assert apologize() == 0
    for number in range(5):
        slack.new_message(CHANNEL, text=f"chatter {number}")
    assert apologize() == 0
    assert len(texts(slack)) == 6


def test_other_reports_other_days_and_other_metadata_do_not_silence_an_apology(slack):
    key = health.failure_key(REPORT, date.fromisoformat(TUESDAY))
    slack.new_message(
        CHANNEL,
        text="someone else's",
        metadata={"event_type": "other", "event_payload": {"key": key}},
    )
    assert apologize() == 0
    assert apologize(name="Frontend learning briefing") == 0
    assert apologize(day="2026-12-21") == 0
    assert len(texts(slack)) == 4


def test_the_key_is_stable_across_spelling_and_works_in_any_alphabet():
    day = date.fromisoformat(TUESDAY)
    expected = "report-failure/backend-learning-briefing/2026-12-22"
    assert health.failure_key(REPORT, day) == expected
    assert health.failure_key(" backend  Learning-briefing ", day) == expected
    assert health.failure_key("דוח", day) != health.failure_key("レポート", day)


@pytest.mark.parametrize("fault", [reply_lost, connection_dropped, truncated])
@pytest.mark.parametrize("losses", [1, health.ATTEMPTS])
def test_a_lost_reply_never_leads_to_a_second_apology(slack, fault, losses):
    slack.faults["chat.postMessage"].extend([fault] * losses)
    assert apologize() == 0
    assert len(texts(slack)) == 1


@pytest.mark.parametrize("fault", [refused, error("internal_error")])
def test_a_post_that_never_landed_is_tried_again(slack, fault):
    slack.faults["chat.postMessage"].append(fault)
    assert apologize() == 0
    assert len(texts(slack)) == 1


def test_a_slow_reply_never_leads_to_a_second_apology(slack, monkeypatch):
    monkeypatch.setattr(health, "TIMEOUT", 0.2)

    released = threading.Event()

    def slow(request, act):
        act()
        released.wait(5)

    slack.faults["chat.postMessage"].append(slow)
    try:
        assert apologize() == 0
    finally:
        released.set()
    assert len(texts(slack)) == 1


def test_when_the_outcome_cannot_be_learned_it_fails_instead_of_repeating(slack):
    """One apology plus a red run is better than two apologies."""
    slack.faults["chat.postMessage"].append(reply_lost)
    slack.always["conversations.history"] = error("missing_scope")
    assert apologize() == 1
    assert len(texts(slack)) == 1


@pytest.mark.parametrize("fault", [error("missing_scope"), refused])
def test_an_unreadable_history_does_not_prevent_the_apology(slack, fault, capsys):
    slack.always["conversations.history"] = fault
    assert apologize() == 0
    assert len(texts(slack)) == 1
    assert "::warning::" in capsys.readouterr().out


# Slack saying no


def test_a_rate_limit_is_waited_out_for_as_long_as_slack_asks(slack, waits):
    slack.faults["conversations.history"].append(rate_limited)
    slack.faults["chat.postMessage"].append(rate_limited)
    assert apologize() == 0
    assert waits == [7, 7]
    assert len(texts(slack)) == 1


def test_an_endless_rate_limit_ends_in_a_failure(slack):
    slack.always["chat.postMessage"] = rate_limited
    assert apologize() == 1
    assert len(slack.called("chat.postMessage")) == health.ATTEMPTS


def test_a_wait_longer_than_the_job_can_afford_fails_right_away(waits):
    limited = health.RateLimited("Slack", health.LONGEST_WAIT + 1)
    with pytest.raises(health.RateLimited):
        health.pause(limited, 0)
    assert waits == []


@pytest.mark.parametrize("code", ["channel_not_found", "invalid_auth"])
def test_a_refused_post_is_reported_and_not_repeated(slack, code, capsys):
    slack.always["chat.postMessage"] = error(code)
    assert apologize() == 1
    assert len(slack.called("chat.postMessage")) == 1
    assert code in capsys.readouterr().out


def test_a_server_that_stays_down_ends_in_a_failure(slack):
    slack.always["chat.postMessage"] = refused
    assert apologize() == 1
    assert len(slack.called("chat.postMessage")) == health.ATTEMPTS
    assert texts(slack) == []


def test_the_token_never_appears_in_the_output(slack, capsys, monkeypatch):
    slack.always["chat.postMessage"] = error("invalid_auth")
    apologize()
    monkeypatch.setenv("SLACK_API_URL", "http://127.0.0.1:1")
    apologize()
    assert slack.TOKEN not in "".join(capsys.readouterr())


def test_a_missing_token_is_a_failure(slack, monkeypatch, capsys):
    monkeypatch.delenv("SLACK_BOT_TOKEN")
    assert apologize() == 1
    assert "SLACK_BOT_TOKEN is not set" in capsys.readouterr().out


def test_a_dry_run_prints_the_text_and_never_contacts_slack(slack, capsys):
    assert apologize("--dry-run") == 0
    assert f"today's {REPORT}" in capsys.readouterr().out
    assert slack.calls == []


# Which reports are looked at


@pytest.mark.parametrize(
    "cutoff",
    [
        "2026-12-22T06:00:00+00:00",
        "2026-12-22T06:00:00Z",
        "2026-12-21T22:00:00+00:00",  # local midnight
        "2026-12-23T06:00:00+00:00",
    ],
)
def test_a_report_delivered_today_or_later_gets_no_apology(
    slack, github, run_check, cutoff
):
    delivered_at(github, cutoff)
    assert run_check(report()) == 0
    assert slack.calls == []


@pytest.mark.parametrize("cutoff", [None, "2026-12-21T21:59:59+00:00"])
def test_a_report_last_delivered_before_local_midnight_is_missing(
    slack, github, run_check, cutoff
):
    delivered_at(github, cutoff)
    assert run_check(report()) == 0
    assert "The next one is due tomorrow." in texts(slack)[0]


@pytest.mark.parametrize(
    ("now", "changes"),
    [
        ("2026-12-22T11:59:59+02:00", {}),
        ("2026-12-26T12:30:00+02:00", {}),  # Saturday
        (AFTER_DUE, {"skip_dates": [TUESDAY]}),
    ],
)
def test_nothing_is_said_before_the_due_time_or_on_days_off(
    slack, github, run_check, now, changes
):
    delivered_at(github, None)
    assert run_check(report(**changes), now=now) == 0
    assert slack.calls == []


def test_a_shared_skip_date_covers_every_report(slack, github, run_check):
    delivered_at(github, None)
    assert run_check(report(), skip_dates=[TUESDAY]) == 0
    assert slack.calls == []


@pytest.mark.parametrize(
    ("utc", "is_due"),
    [
        ("2026-03-26T09:59:00+00:00", False),  # Thursday, still winter time
        ("2026-03-26T10:00:00+00:00", True),
        ("2026-03-27T08:59:00+00:00", False),  # Friday, the clocks went forward
        ("2026-03-27T09:00:00+00:00", True),
        ("2026-10-23T09:00:00+00:00", True),  # Friday, still summer time
        ("2026-10-26T09:59:00+00:00", False),  # Monday, back on winter time
        ("2026-10-26T10:00:00+00:00", True),
    ],
)
def test_the_due_time_follows_the_local_clock_across_dst(
    slack, github, run_check, utc, is_due
):
    delivered_at(github, None)
    assert run_check(report(), now=utc) == 0
    assert len(texts(slack)) == is_due


@pytest.mark.parametrize(
    ("day", "first", "last"),
    [
        ("2026-03-27", "2026-03-26T22:00:00Z", "2026-03-27T20:59:59Z"),  # 23 hours
        ("2026-10-25", "2026-10-24T21:00:00Z", "2026-10-25T21:59:59Z"),  # 25 hours
    ],
)
def test_a_day_is_the_whole_local_day_when_the_clocks_change(
    slack, github, run_check, day, first, last
):
    for created in (first, last):
        github.runs.clear()
        github.jobs.clear()
        github.add_run("weekly.yaml", created, [("post-to-slack", "success")])
        assert (
            run_check(report(JOB, weekdays=list(range(7))), now=f"{day}T23:00:00") == 0
        )
    assert slack.calls == []


# Evidence from workflow runs


def test_any_successful_run_today_counts_even_on_a_later_page(slack, github, run_check):
    for hour in range(6, 10):
        github.add_run(
            "weekly.yaml", f"{TUESDAY}T0{hour}:00:00Z", [("post-to-slack", "failure")]
        )
    many = [(f"build {n}", "success") for n in range(5)]
    github.add_run(
        "weekly.yaml", f"{TUESDAY}T05:00:00Z", [*many, ("post-to-slack", "success")]
    )
    assert run_check(report(JOB)) == 0
    assert slack.calls == []


def test_yesterdays_success_does_not_count(slack, github, run_check):
    github.add_run(
        "weekly.yaml", "2026-12-21T21:59:59Z", [("post-to-slack", "success")]
    )
    assert run_check(report(JOB, weekdays=[1])) == 0
    assert health.WHY["not_started"] in texts(slack)[0]
    assert "The next one is due next Tuesday." in texts(slack)[0]
    assert RUN_URL in texts(slack)[0]


def test_a_failed_run_links_to_that_run(slack, github, run_check):
    run = github.add_run(
        "weekly.yaml", f"{TUESDAY}T06:00:00Z", [("post-to-slack", "failure")]
    )
    assert run_check(report(JOB)) == 0
    assert health.WHY["unknown"] in texts(slack)[0]
    assert f"<{run['html_url']}|Details>" in texts(slack)[0]


def test_a_run_still_working_is_late_and_not_failed(slack, github, run_check):
    github.add_run(
        "weekly.yaml", f"{TUESDAY}T05:00:00Z", [("post-to-slack", "failure")]
    )
    github.add_run(
        "weekly.yaml",
        f"{TUESDAY}T06:00:00Z",
        [("generate", None)],
        status="in_progress",
    )
    assert run_check(report(JOB)) == 0
    assert f"today's {REPORT} is running late." in texts(slack)[0]
    assert "didn't go out" not in texts(slack)[0]


# When no runner is available, the run cannot speak for itself

WITH_WORKFLOW = {**STATE, "workflow": "weekly.yaml"}
EITHER_EVIDENCE = pytest.mark.parametrize("evidence", [JOB, WITH_WORKFLOW])


@EITHER_EVIDENCE
@pytest.mark.parametrize("status", ["queued", "in_progress", "pending"])
@pytest.mark.parametrize(
    "jobs",
    [[], [("plan", "queued")], [("plan", "success"), ("generate", "queued")]],
)
def test_a_run_that_waits_forever_for_a_runner_is_missed_and_not_late(
    slack, github, run_check, evidence, status, jobs
):
    delivered_at(github, None)
    github.add_run("weekly.yaml", f"{TUESDAY}T06:00:00Z", jobs, status=status)
    assert run_check(report(evidence)) == 0
    assert run_check(report(evidence)) == 0
    assert len(texts(slack)) == 1
    assert "didn't go out" in texts(slack)[0]
    assert health.WHY["no_runner"] in texts(slack)[0]


@EITHER_EVIDENCE
def test_a_short_wait_for_a_runner_is_only_late(slack, github, run_check, evidence):
    delivered_at(github, None)
    github.add_run(
        "weekly.yaml",
        f"{TUESDAY}T10:20:00Z",
        [("plan", "success"), ("generate", "queued")],
        status="in_progress",
    )
    assert run_check(report(evidence)) == 0
    assert "is running late" in texts(slack)[0]


def test_the_gap_after_a_long_job_is_not_taken_for_a_stuck_queue(
    slack, github, run_check
):
    delivered_at(github, None)
    run = github.add_run(
        "weekly.yaml",
        f"{TUESDAY}T06:00:00Z",
        [("generate", "success")],
        status="in_progress",
    )
    github.jobs[run["id"]][0]["completed_at"] = f"{TUESDAY}T10:29:00Z"
    assert run_check(report(WITH_WORKFLOW)) == 0
    assert "is running late" in texts(slack)[0]


@EITHER_EVIDENCE
@pytest.mark.parametrize("jobs", [[], [("plan", "no runner"), ("post", "skipped")]])
def test_a_run_that_failed_before_any_step_is_missed(
    slack, github, run_check, evidence, jobs
):
    delivered_at(github, None)
    github.add_run("weekly.yaml", f"{TUESDAY}T06:00:00Z", jobs)
    assert run_check(report(evidence)) == 0
    assert "didn't go out" in texts(slack)[0]
    assert health.WHY["not_started"] in texts(slack)[0]


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled"])
def test_only_the_delivery_record_decides_whatever_the_run_concluded(
    slack, github, run_check, conclusion
):
    github.add_run(
        "weekly.yaml",
        f"{TUESDAY}T06:00:00Z",
        [("publish", conclusion)],
        conclusion=conclusion,
    )
    delivered_at(github, f"{TUESDAY}T06:00:00Z")
    assert run_check(report(WITH_WORKFLOW)) == 0
    assert texts(slack) == []
    delivered_at(github, "2026-12-21T06:00:00Z")
    assert run_check(report(WITH_WORKFLOW)) == 0
    assert len(texts(slack)) == 1


@pytest.mark.parametrize("recovers", [True, False])
def test_a_stuck_run_that_wakes_up_later_adds_no_second_apology(
    slack, github, run_check, recovers
):
    delivered_at(github, None)
    run = github.add_run(
        "weekly.yaml", f"{TUESDAY}T06:00:00Z", [("plan", "queued")], status="queued"
    )
    assert run_check(report(WITH_WORKFLOW)) == 0
    run["status"] = "completed"
    if recovers:
        delivered_at(github, f"{TUESDAY}T06:00:00Z")
    else:
        assert apologize("--category", "ai_error") == 0
    assert run_check(report(WITH_WORKFLOW), now=f"{TUESDAY}T18:00:00+02:00") == 0
    assert len(texts(slack)) == 1


def test_a_run_whose_posting_job_already_failed_is_not_late(slack, github, run_check):
    github.add_run(
        "weekly.yaml",
        f"{TUESDAY}T06:00:00Z",
        [("post-to-slack", "failure"), ("cleanup", None)],
        status="in_progress",
    )
    assert run_check(report(JOB)) == 0
    assert "didn't go out" in texts(slack)[0]


def test_a_failed_first_attempt_being_rerun_is_late(slack, github, run_check):
    github.add_run(
        "weekly.yaml",
        f"{TUESDAY}T06:00:00Z",
        [("post-to-slack", "failure", 1), ("post-to-slack", None, 2)],
        status="in_progress",
        run_attempt=2,
    )
    assert run_check(report(JOB)) == 0
    assert "is running late" in texts(slack)[0]


def test_a_report_posted_by_an_earlier_attempt_stays_delivered(
    slack, github, run_check
):
    github.add_run(
        "weekly.yaml",
        f"{TUESDAY}T06:00:00Z",
        [("post-to-slack", "success", 1), ("post-to-slack", "failure", 2)],
        run_attempt=2,
    )
    assert run_check(report(JOB)) == 0
    assert slack.calls == []


@pytest.mark.parametrize(
    ("wanted", "names", "expected"),
    [
        ("post", ["post", "caller / post"], ["post"]),
        ("post", ["caller / post", "repost", "post / verify"], ["caller / post"]),
        ("caller / post", ["outer / caller / post"], ["outer / caller / post"]),
        ("caller / post", ["other / post"], []),
    ],
)
def test_a_job_matches_by_its_full_name_or_whole_trailing_parts(
    wanted, names, expected
):
    found = health.matching_jobs([{"name": name} for name in names], wanted)
    assert [job["name"] for job in found] == expected


@pytest.mark.parametrize(
    "jobs",
    [
        [("a / post-to-slack", "success"), ("b / post-to-slack", "failure")],
        [("post_to_slack", "success")],  # misspelled in the config
    ],
)
def test_an_unclear_job_name_fails_the_check_instead_of_apologizing(
    slack, github, run_check, jobs
):
    github.add_run("weekly.yaml", f"{TUESDAY}T06:00:00Z", jobs, conclusion="success")
    assert run_check(report(JOB)) == 1
    assert slack.calls == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("in_progress", "is running late"),
        ("completed", health.WHY["unknown"]),
        (None, health.WHY["not_started"]),
    ],
)
def test_naming_the_workflow_lets_a_state_report_explain_itself(
    slack, github, run_check, status, expected
):
    delivered_at(github, None)
    github.runs["daily.yaml"] = []
    if status:
        jobs = [("generate", "failure" if status == "completed" else None)]
        github.add_run("daily.yaml", f"{TUESDAY}T06:00:00Z", jobs, status=status)
    assert run_check(report({**STATE, "workflow": "daily.yaml"})) == 0
    assert expected in texts(slack)[0]


def test_an_unknown_run_does_not_hide_a_known_missing_report(slack, github, run_check):
    delivered_at(github, None)
    assert run_check(report({**STATE, "workflow": "renamed.yaml"})) == 0
    assert health.WHY["unknown"] in texts(slack)[0]


# When a status cannot be read


@pytest.mark.parametrize(
    "bad",
    [
        {},
        report({**STATE, "path": "briefings/missing.json"}),
        report({**STATE, "path": "briefings/damaged.json"}),
        report({**STATE, "path": "briefings/naive.json"}),
        report({"kind": "carrier-pigeon"}),
        report(JOB | {"workflow": "missing.yaml"}),
        report(due="noon"),
    ],
)
def test_one_unreadable_report_does_not_stop_the_others(slack, github, run_check, bad):
    delivered_at(github, None)
    github.files["briefing-state", "briefings/damaged.json"] = '{"last_cutoff": "20'
    github.files["briefing-state", "briefings/naive.json"] = (
        '{"last_cutoff": "2026-12-22T06:00:00"}'
    )
    good = report(name="Design weekly report", channel=OTHER_CHANNEL)
    assert run_check(bad, good) == 1
    assert texts(slack) == []
    assert len(texts(slack, OTHER_CHANNEL)) == 1


def test_a_failed_post_for_one_report_does_not_stop_the_others(
    slack, github, run_check
):
    delivered_at(github, None)
    slack.faults["chat.postMessage"].append(error("not_in_channel"))
    good = report(name="Design weekly report", channel=OTHER_CHANNEL)
    assert run_check(report(), good) == 1
    assert len(texts(slack, OTHER_CHANNEL)) == 1


@pytest.mark.parametrize("fault", [refused, rate_limited, connection_dropped])
def test_a_github_hiccup_is_retried_before_judging(slack, github, run_check, fault):
    delivered_at(github, AFTER_DUE)
    github.faults["contents"].append(fault)
    assert run_check(report()) == 0
    assert slack.calls == []


def test_an_incomplete_list_of_runs_is_not_taken_as_no_runs(slack, github, run_check):
    github.runs["weekly.yaml"] = []
    github.overstated_total = 1
    assert run_check(report(JOB)) == 1
    assert slack.calls == []


def test_a_dry_check_reads_evidence_but_never_contacts_slack(
    slack, github, run_check, capsys
):
    delivered_at(github, None)
    assert run_check(report(), extra=["--dry-run"]) == 0
    assert f"would post to {CHANNEL}" in capsys.readouterr().out
    assert slack.calls == []


# As the workflow runs it


def test_the_shared_example_works_as_a_plain_script_without_dependencies(
    slack, github, tmp_path
):
    """Backend briefing, 2026-12-22, usage limit: one apology; delivered: none."""
    delivered_at(github, "2026-12-21T06:00:00+00:00")
    config = tmp_path / "report-health.json"
    config.write_text(json.dumps({"timezone": "Asia/Jerusalem", "reports": [report()]}))
    common = ["--run-url", RUN_URL]
    tell = ["apologize", "--channel", CHANNEL, "--report", REPORT, "--date", TUESDAY]
    look = ["check", "--config", str(config), "--now", AFTER_DUE, *common]

    def script(*arguments):
        subprocess.run(
            [sys.executable, "-S", health.__file__, *arguments],
            cwd=tmp_path,
            check=True,
            timeout=60,
            env=dict(os.environ, PYTHONTZPATH=str(files("tzdata") / "zoneinfo")),
        )

    script(*tell, *common, "--category", "ai_usage_limit")
    script(*look)
    assert len(texts(slack)) == 1

    slack.messages.clear()
    delivered_at(github, "2026-12-22T06:00:00+00:00")
    script(*look)
    assert texts(slack) == []


def test_without_now_the_check_uses_the_current_time(slack, github, tmp_path):
    delivered_at(github, datetime.now(timezone.utc).isoformat())
    config = tmp_path / "report-health.json"
    every_day = report(weekdays=list(range(7)), due="00:00")
    config.write_text(json.dumps({"timezone": "UTC", "reports": [every_day]}))
    arguments = ["check", "--config", str(config), "--run-url", RUN_URL]
    assert health.main(arguments) == 0
    assert slack.calls == []
