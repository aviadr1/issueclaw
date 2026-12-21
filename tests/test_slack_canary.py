"""The canary tells the truth about Slack and leaves nothing behind."""

import json
import re

import httpx
import pytest

from issueclaw import slack_canary, slack_canvas
from tests.fake_services import (
    FakeSlack,
    error,
    rate_limited,
    refused,
    reply_lost,
    serving,
)

TEST_CHANNEL = "C0TESTING1"
REPORT_CHANNEL = "C0REPORTS1"
CARD = "Canvas card from "


@pytest.fixture
def slack(monkeypatch):
    with serving(FakeSlack()) as service:
        real_files, real_canvas = slack_canary.SlackFiles, slack_canvas.make_client

        def files(channel, token):
            transport = real_files(channel, token)
            transport.client.base_url = service.url
            return transport

        def canvas(token):
            client = real_canvas(token)
            client.base_url = service.url
            return client

        monkeypatch.setattr(slack_canary, "SlackFiles", files)
        monkeypatch.setattr(slack_canvas, "make_client", canvas)
        monkeypatch.setattr(slack_canary.time, "sleep", lambda seconds: None)
        monkeypatch.setenv("SLACK_BOT_TOKEN", service.TOKEN)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        yield service


@pytest.fixture
def run(slack, tmp_path, capsys):
    """Run the canary; return its exit code, results by name, and output."""
    config = tmp_path / "report-health.json"
    config.write_text(json.dumps({"reports": [{"channel": REPORT_CHANNEL}]}))

    def canary(channel=TEST_CHANNEL, path=config):
        code = slack_canary.main(["--channel", channel, "--report-config", str(path)])
        output = capsys.readouterr().out
        rows = re.findall(r"^\| (.+?) \| (.+?) \| (.*) \|$", output, re.M)
        return code, {name: (result, why) for name, result, why in rows}, output

    return canary


def test_a_slack_that_hides_every_card_is_a_warning_and_not_a_failure(slack, run):
    """This is production today: chat.update answers ok and no Canvas appears."""
    code, results, output = run()
    assert code == 0
    cards = {k: v[0] for k, v in results.items() if k.startswith(CARD)}
    assert len(cards) == 5
    assert set(cards.values()) == {"does not work"}
    assert "nothing appears" in results[CARD + "chat.update"][1]
    assert "file_not_found" in results[CARD + "files.completeUploadExternal"][1]
    assert output.count("::warning::") == 6  # five cards and client_msg_id
    assert "::error::" not in output
    for name in ("post a message", "create a Canvas", "attach a file with chat.update"):
        assert results[name][0] == "works"


@pytest.mark.parametrize(
    ("way", "working"),
    [
        ("chat_update", {"chat.update"}),
        ("unfurl_text", {"a link in text", "a bare link"}),
        ("unfurl_markdown", {"a link in markdown_text"}),
        ("attachment", {"a link in text", "a bare link", "a link in markdown_text"}),
        ("share", {"files.completeUploadExternal"}),
    ],
)
def test_exactly_the_routes_that_show_a_card_are_reported_as_working(
    slack, run, way, working
):
    slack.cards.add(way)
    code, results, _ = run()
    assert code == 0
    found = {
        name.removeprefix(CARD)
        for name, (result, _) in results.items()
        if name.startswith(CARD) and result == "works"
    }
    assert found == working


def test_everything_made_is_deleted_and_nothing_else(slack, run):
    slack.cards.update({"chat_update", "unfurl_text", "unfurl_markdown", "share"})
    slack.new_message(TEST_CHANNEL, text="somebody else's message")
    slack.new_message(REPORT_CHANNEL, text="a report")
    _, results, _ = run()
    assert results["clean up"] == ("works", "nothing left behind")
    assert [m["text"] for m in slack.messages[TEST_CHANNEL]] == [
        "somebody else's message"
    ]
    assert [m["text"] for m in slack.messages[REPORT_CHANNEL]] == ["a report"]
    assert slack.files == {}


def test_a_message_whose_reply_was_lost_is_still_deleted(slack, run):
    slack.faults["chat.postMessage"].append(reply_lost)
    code, results, _ = run()
    assert code == 1
    assert results["post a message"] == ("does not work", "HTTP 504")
    assert slack.everything == []


def test_not_being_able_to_post_is_a_failure(slack, run):
    slack.always["chat.postMessage"] = error("not_in_channel")
    code, results, output = run()
    assert code == 1
    assert "::error::Slack: post a message: Slack chat.postMessage: not_in_channel" in (
        output
    )
    assert results["create a Canvas"][0] == "works"
    assert slack.files == {}


def test_without_a_canvas_the_card_routes_are_not_tried(slack, run):
    slack.always["canvases.create"] = error("missing_scope")
    code, results, _ = run()
    assert code == 1
    assert {v[0] for k, v in results.items() if k.startswith(CARD)} == {"not tried"}
    assert results["clean up"][0] == "works"


def test_a_failed_upload_leaves_attaching_listed_as_not_tried(slack, run):
    slack.always["files.getUploadURLExternal"] = error("missing_scope")
    code, results, _ = run()
    assert code == 0
    assert results["upload a file"][0] == "does not work"
    assert results["attach a file with chat.update"][0] == "not tried"


def test_a_canvas_whose_link_cannot_be_read_is_still_deleted(slack, run):
    slack.faults["files.info"].append(refused)
    code, results, _ = run()
    assert code == 1
    assert results["create a Canvas"] == ("does not work", "HTTP 503")
    assert slack.files == {}


def test_a_canvas_that_may_exist_is_named_for_manual_cleanup(slack, run):
    slack.faults["canvases.create"].append(reply_lost)
    _, results, _ = run()
    assert results["clean up"][0] == "does not work"
    assert "possibly a Canvas" in results["clean up"][1]


def test_whatever_cannot_be_deleted_is_named(slack, run):
    slack.always["canvases.delete"] = error("canvas_deleting_disabled")
    code, results, _ = run()
    assert code == 0
    assert results["clean up"][0] == "does not work"
    assert "Canvas F0001" in results["clean up"][1]
    assert "canvas_deleting_disabled" in results["clean up"][1]


def test_a_repeated_post_counts_as_ignored_only_when_slack_ignores_it(slack, run):
    assert run()[1]["ignore a repeated post"][0] == "does not work"
    slack.honors_client_msg_id = True
    assert run()[1]["ignore a repeated post"][0] == "works"


def test_a_history_without_the_message_is_noticed(slack, run):
    def empty(request, act):
        request.reply({"ok": True, "messages": []})

    slack.always["conversations.history"] = empty
    code, results, _ = run()
    assert code == 0
    assert results["find a message by its metadata"][0] == "does not work"
    assert "cannot be read back" in results["attach a file with chat.update"][1]


def test_a_history_that_lags_behind_a_post_is_waited_for(slack, run):
    def lagging(request, act):
        request.reply({"ok": True, "messages": []})

    slack.faults["conversations.history"].append(lagging)
    _, results, _ = run()
    assert results["find a message by its metadata"] == (
        "works",
        f"found by its key {slack_canary.READ_DELAY} s after posting",
    )


@pytest.mark.parametrize("started", [1797895682.9880793, 1797895682.0])
def test_its_messages_are_found_whatever_the_clock_reads(
    slack, run, monkeypatch, started
):
    """INVARIANT: the time sent to Slack never has more than six decimals."""
    monkeypatch.setattr(slack_canary.time, "time", lambda: started)
    assert run()[1]["find a message by its metadata"][0] == "works"


def test_a_message_that_is_already_gone_is_not_left_behind(slack, run):
    slack.always["chat.delete"] = error("message_not_found")
    _, results, _ = run()
    assert results["clean up"] == ("works", "nothing left behind")


def test_a_private_message_with_the_bot_can_be_the_test_channel(slack, run):
    code, results, _ = run("D0PRIVATE1")
    assert code == 0
    assert results["clean up"][0] == "works"


def test_a_share_that_reaches_no_message_does_not_count(slack, run):
    def silent(request, act):
        request.reply({"ok": True, "files": []})

    slack.always["files.completeUploadExternal"] = silent
    _, results, _ = run()
    assert "no message carries" in results[CARD + "files.completeUploadExternal"][1]


def test_a_short_rate_limit_is_waited_out(slack, run):
    slack.faults["chat.postMessage"].append(rate_limited)
    assert run()[0] == 0


@pytest.mark.parametrize("channel", [REPORT_CHANNEL, "#general", ""])
def test_report_channels_and_channel_names_are_refused_before_any_call(
    slack, run, channel
):
    code, _, output = run(channel)
    assert code == 1
    assert "not started" in output
    assert slack.calls == []


@pytest.mark.parametrize("content", [None, "{}", "not json"])
def test_it_refuses_to_run_when_report_channels_are_unknown(
    slack, run, tmp_path, content
):
    path = tmp_path / "unreadable.json"
    if content is not None:
        path.write_text(content)
    assert run(path=path)[0] == 1
    assert slack.calls == []


def test_the_token_is_never_printed_and_the_result_reaches_the_run_page(
    slack, run, tmp_path, monkeypatch
):
    page = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(page))
    _, _, output = run()
    assert "| post a message | works |" in page.read_text(encoding="utf-8")
    assert slack.TOKEN not in output


def test_an_unexpected_kind_of_error_is_named_without_its_contents():
    assert slack_canary.explain(httpx.ConnectError("https://secret")) == "ConnectError"
