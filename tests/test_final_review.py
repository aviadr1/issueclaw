import json
import subprocess
import sys
from datetime import datetime
from pathlib import PurePosixPath

import pytest

from issueclaw import final_review
from issueclaw.final_review import inspect_final_review


def tool(name, tool_id, **inputs):
    return {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "id": tool_id, "name": name, "input": inputs}
            ]
        },
    }


def result(tool_id, content=None, **extra):
    return {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "content": content
                    or [{"type": "image", "source": {"data": "PRIVATE_IMAGE"}}],
                    **extra,
                }
            ]
        },
    }


def write_log(directory, events, name="agent.log"):
    (directory / name).write_text(
        "\n".join(json.dumps(event) for event in events) + "\n"
    )


@pytest.fixture
def rendered(tmp_path):
    directory = tmp_path / "learnings" / "1"
    directory.mkdir(parents=True)
    (directory / "render.json").write_text(
        json.dumps(
            {
                "chapters": [
                    {"chapter": "setup", "key": "a"},
                    {"chapter": "end", "key": "b"},
                ],
                "qaToReview": [],
            }
        )
    )
    paths = [
        "chapters/setup/filmstrip/sheet-01.png",
        "chapters/end/filmstrip/sheet-01.png",
    ]
    for path in paths:
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"image")
    events = [
        tool(
            "Bash",
            "render",
            command=f"sh scripts/render-learning.sh lesson --qa-dir {directory}",
        ),
        result("render", "render complete"),
    ]
    return directory, paths, events


def reads(directory, paths):
    return [
        event
        for index, path in enumerate(paths)
        for event in [
            tool("Read", f"read-{index}", file_path=str(directory / path)),
            result(f"read-{index}"),
        ]
    ]


def test_missing_final_reads_are_reported_despite_claimed_qa(rendered):
    directory, paths, events = rendered
    (directory / "qa.md").write_text("All final filmstrips reviewed and passed.")
    write_log(directory, events)
    report = inspect_final_review(directory)
    assert report["status"] == "incomplete"
    assert set(report["missing_files"]) == set(paths)
    assert "PRIVATE" not in json.dumps(report)


def test_lead_reads_of_every_final_filmstrip_complete_the_review(rendered):
    directory, paths, events = rendered
    write_log(directory, events + reads(directory, paths))
    assert inspect_final_review(directory)["status"] == "complete"


@pytest.mark.parametrize("message", ["This command was refused.", None, []])
def test_events_without_a_model_message_do_not_affect_the_review(rendered, message):
    """
    INVARIANT: only model turns count as review evidence. Any other event in the log,
    such as a refused command, leaves a complete review complete.
    """
    directory, paths, events = rendered
    refused = {"type": "system", "subtype": "permission_denied", "message": message}
    write_log(directory, [refused, *events, refused, *reads(directory, paths)])
    assert inspect_final_review(directory)["status"] == "complete"


@pytest.mark.parametrize(
    "broken", ["failed_read", "text_read", "worker_reads", "unread_sheet", "too_early"]
)
def test_failed_missing_or_out_of_order_reads_cannot_approve_video(rendered, broken):
    directory, paths, events = rendered
    image_reads = reads(directory, paths)
    if broken == "failed_read":
        image_reads[1]["message"]["content"][0]["is_error"] = True
    elif broken == "text_read":
        image_reads[1]["message"]["content"][0]["content"] = "Error: image unavailable"
    elif broken == "worker_reads":
        for event in image_reads:
            event["parent_tool_use_id"] = "worker"
    elif broken == "unread_sheet":
        image_reads = reads(directory, paths[:1])
    if broken == "too_early":
        events = events[:1] + image_reads + events[1:]
    else:
        events += image_reads
    write_log(directory, events)
    report = inspect_final_review(directory)
    assert report["status"] == "incomplete"
    assert report["missing_files"]


def test_older_receipts_and_logs_still_load_and_keep_their_approvals(rendered):
    """Runs from when a second model reviewed the video left these shapes behind."""
    directory, paths, events = rendered
    receipt = {
        "passed": False,
        "missing_advisor": True,
        "chapter_order": ["setup", "end"],
        "reviewed_chapters": {"setup": "a"},
    }
    (directory / "final-review.json").write_text(json.dumps(receipt))
    advice = [
        {
            "type": "assistant",
            "message": {"content": [{"id": "x", "tool_use_id": "x", **block}]},
        }
        for block in (
            {"type": "server_tool_use", "name": "advisor", "input": {}},
            {"type": "advisor_tool_result", "content": {"type": "redacted"}},
        )
    ]
    write_log(directory, events + advice)
    report = inspect_final_review(directory)
    assert report["reviewed_chapters"] == {"setup": "a"}
    assert report["passed"] is False and "missing_advisor" not in report
    write_log(directory, events + reads(directory, paths) + advice)
    assert inspect_final_review(directory)["passed"] is True


def test_new_render_invalidates_older_review_and_recovery_logs_can_finish(rendered):
    directory, paths, events = rendered
    write_log(directory, reads(directory, paths) + events)
    assert set(inspect_final_review(directory)["missing_files"]) == set(paths)
    write_log(
        directory,
        reads(directory, paths),
        "final-review-1.log",
    )
    assert inspect_final_review(directory)["status"] == "complete"


def test_full_final_filmstrip_is_an_alternative_to_chapter_sheets(rendered):
    directory, _, events = rendered
    path = "filmstrip/sheet-01.png"
    (directory / path).parent.mkdir()
    (directory / path).write_bytes(b"image")
    write_log(directory, events + reads(directory, [path]))
    assert inspect_final_review(directory)["status"] == "complete"


@pytest.mark.parametrize("grouped", [False, True])
def test_reads_from_recorded_ci_path_match_downloaded_artifact_location(
    rendered, grouped
):
    directory, paths, _ = rendered
    ci = PurePosixPath("/tmp/daily-briefing/learnings/1")
    command = f"sh scripts/render-learning.sh lesson --qa-dir {ci}"
    if grouped:
        command = f"(time {command}) > /tmp/render.log 2>&1; tail -40 /tmp/render.log"
    events = [
        tool(
            "Bash",
            "render",
            command=command,
        ),
        result("render", "render complete"),
    ]
    write_log(directory, events + reads(ci, paths))
    assert inspect_final_review(directory)["status"] == "complete"


def test_background_render_requires_completion_before_review(rendered):
    directory, paths, events = rendered
    events[1] = result("render", "Command running in background")
    started = {
        "type": "system",
        "subtype": "task_started",
        "task_type": "local_bash",
        "task_id": "render-job",
        "tool_use_id": "render",
    }
    write_log(directory, events + [started] + reads(directory, paths))
    assert inspect_final_review(directory)["status"] == "incomplete"
    completed = {
        "type": "system",
        "subtype": "task_notification",
        "task_id": "render-job",
        "status": "completed",
    }
    write_log(
        directory,
        [completed] + reads(directory, paths),
        "final-review-1.log",
    )
    assert inspect_final_review(directory)["status"] == "complete"


def test_absent_evidence_remains_recoverable_without_fabricating_approval(tmp_path):
    report = inspect_final_review(tmp_path)
    assert report["status"] == "incomplete"
    assert "render.json" in report["reason"]


def test_review_receipts_reuse_unchanged_keys_but_invalidate_changes_and_joins(
    rendered,
):
    directory, paths, events = rendered
    write_log(directory, events + reads(directory, paths))
    receipt = inspect_final_review(directory)
    assert receipt["reviewed_chapters"] == {"setup": "a", "end": "b"}
    (directory / "final-review.json").write_text(json.dumps(receipt))
    write_log(directory, events)
    assert inspect_final_review(directory)["passed"] is True
    manifest = json.loads((directory / "render.json").read_text())
    manifest["chapters"][0]["key"] = "changed"
    (directory / "render.json").write_text(json.dumps(manifest))
    report = inspect_final_review(directory)
    assert report["passed"] is False
    assert report["reviewed_chapters"] == {"end": "b"}
    assert set(report["missing_files"]) == set(paths)
    write_log(
        directory,
        reads(directory, [paths[0]]),
        "final-review-1.log",
    )
    report = inspect_final_review(directory)
    assert report["passed"] is False
    assert report["reviewed_chapters"] == {"end": "b"}


def test_partial_review_retains_only_chapters_with_reviewed_boundaries(rendered):
    directory, paths, events = rendered
    extra = directory / "chapters/end/filmstrip/sheet-02.png"
    extra.write_bytes(b"image")
    write_log(directory, events + reads(directory, paths))
    report = inspect_final_review(directory)
    assert report["passed"] is False
    assert report["reviewed_chapters"] == {"setup": "a"}
    assert report["missing_files"] == ["chapters/end/filmstrip/sheet-02.png"]


def test_failed_render_does_not_reuse_prior_filmstrip_reads(rendered):
    directory, paths, events = rendered
    events[1]["message"]["content"][0]["is_error"] = True
    write_log(directory, events + reads(directory, paths))
    assert inspect_final_review(directory)["passed"] is False


@pytest.mark.parametrize(
    "manifest", [None, [], {"chapters": None}, {"chapters": [None]}]
)
def test_malformed_render_metadata_requests_recovery_instead_of_losing_work(
    tmp_path, manifest
):
    (tmp_path / "render.json").write_text(json.dumps(manifest))
    (tmp_path / "video.mp4").write_bytes(b"useful render")
    report = inspect_final_review(tmp_path)
    assert report["passed"] is False
    assert "render.json" in report["reason"]
    assert (tmp_path / "video.mp4").read_bytes() == b"useful render"


@pytest.fixture
def render_history(tmp_path):
    directory = tmp_path / "review"
    directory.mkdir()
    chapters = ["setup", "mechanism", "limits", "end"]
    chapter_files = {
        c: [f"chapters/{c}/filmstrip/sheet-{n:02}.png" for n in (1, 2)]
        for c in chapters
    }
    root_files = ["filmstrip/sheet-01.png", "filmstrip/sheet-02.png"]
    for name in root_files + [
        name for files in chapter_files.values() for name in files
    ]:
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"image")
    events, history = [], []

    def epoch(keys, files, *, order=None, failed=False, record=True, background=False):
        number = len(history) + 1
        manifest = {
            "render_started_at": f"2026-10-21T12:{number:02}:00.500+00:00",
            "render_completed_at": f"2026-10-21T12:{number:02}:01+00:00",
            "chapters": [{"chapter": c, "key": keys[c]} for c in (order or chapters)],
            "qa": {"filmstrip": root_files, "chapters": chapter_files},
        }
        history.append(manifest)
        if record:
            with (directory / "render-history.jsonl").open("a") as stream:
                stream.write(json.dumps(manifest) + "\n")
        (directory / "render.json").write_text(json.dumps(manifest))
        call_id = f"render-{number}"
        called = tool(
            "Bash",
            call_id,
            command=f"sh scripts/render-learning.sh lesson --qa-dir {directory}",
        )
        called["timestamp"] = f"2026-10-21T12:{number:02}:00+00:00"
        returned = result(call_id, "render complete", is_error=failed)
        returned["timestamp"] = f"2026-10-21T12:{number:02}:02+00:00"
        new_events = [called, returned] + reads(directory, files)
        for event in new_events[2:]:
            for block in event["message"]["content"]:
                for field in ("id", "tool_use_id"):
                    if field in block:
                        block[field] = f"epoch-{number}-" + block[field]
        if background:
            new_events[1:2] = [
                {
                    "type": "system",
                    "subtype": "task_started",
                    "task_type": "local_bash",
                    "task_id": call_id,
                    "tool_use_id": call_id,
                    "is_backgrounded": background is True,
                },
                result(call_id, "Command running in background"),
                {
                    "type": "system",
                    "subtype": "task_updated",
                    "task_id": call_id,
                    "patch": {
                        "status": "completed",
                        "end_time": int(
                            datetime.fromisoformat(returned["timestamp"]).timestamp()
                            * 1000
                        ),
                    },
                },
            ]
            if background == "foreground_task":
                new_events[2:4] = [
                    {
                        "type": "system",
                        "subtype": "task_notification",
                        "task_id": call_id,
                        "status": "completed",
                    },
                    returned,
                ]
        events.extend(new_events)
        write_log(directory, events)
        return inspect_final_review(directory)

    return directory, chapter_files, root_files, epoch


@pytest.mark.parametrize("background", [False, True, "foreground_task"])
def test_same_phase_reviews_reuse_unchanged_chapters_after_targeted_rerender(
    render_history,
    background,
):
    directory, files, root, epoch = render_history
    keys = {chapter: chapter for chapter in files}
    epoch(keys, root, background=background)
    (directory / root[-1]).unlink()
    changed = {**keys, "setup": "setup-v2", "end": "end-v2"}
    targeted = (
        files["setup"] + [files["mechanism"][0]] + files["end"] + [files["limits"][-1]]
    )
    report = epoch(changed, targeted)
    assert report["passed"] is True
    assert report["reviewed_chapters"] == changed


@pytest.mark.parametrize(
    "failure",
    ["changed_unread", "reordered", "failed_render", "missing_history", "reverted"],
)
def test_history_does_not_credit_stale_or_unproven_reviews(render_history, failure):
    directory, files, root, epoch = render_history
    keys = {chapter: chapter for chapter in files}
    epoch(keys, root)
    changed = {**keys, "setup": "setup-v2"}
    if failure == "changed_unread":
        report = epoch(changed, [])
        assert "setup" not in report["reviewed_chapters"]
    elif failure == "reordered":
        report = epoch(keys, [], order=list(reversed(files)))
    elif failure == "failed_render":
        report = epoch(keys, root, failed=True)
    elif failure == "missing_history":
        (directory / "render-history.jsonl").unlink()
        report = epoch(changed, files["setup"] + [files["mechanism"][0]], record=False)
    else:
        epoch(changed, [])
        report = epoch(keys, [])
        assert "setup" not in report["reviewed_chapters"]
    assert report["passed"] is False


def test_source_inspection_is_not_a_new_render(rendered):
    directory, paths, events = rendered
    events += reads(directory, paths)
    events += [
        tool("Bash", "source", command="cat scripts/render-learning.mjs"),
        result("source", "source text"),
    ]
    write_log(directory, events)
    assert inspect_final_review(directory)["passed"] is True


def test_malformed_history_falls_back_to_current_render_review(rendered):
    directory, paths, events = rendered
    (directory / "render-history.jsonl").write_text('null\n{"qa": {}}\n{"partial"')
    write_log(directory, events + reads(directory, paths))
    assert inspect_final_review(directory)["passed"] is True


@pytest.mark.parametrize("complete", [False, True])
def test_review_cli_reports_actionable_evidence_and_preserves_generated_work(
    rendered, complete
):
    directory, paths, events = rendered
    if complete:
        events += reads(directory, paths)
    write_log(directory, events)
    (directory / "video.mp4").write_bytes(b"useful video")
    (directory / "learning.md").write_text("Useful explanation.")
    process = subprocess.run(
        [sys.executable, final_review.__file__, str(directory)],
        capture_output=True,
        text=True,
    )
    assert process.returncode == (0 if complete else 1), process.stderr
    report = json.loads(process.stdout)
    assert report["passed"] is complete
    assert report["missing_files"] == ([] if complete else sorted(paths))
    assert report == json.loads((directory / "final-review.json").read_text())
    assert (directory / "video.mp4").read_bytes() == b"useful video"
    assert (directory / "learning.md").read_text() == "Useful explanation."
