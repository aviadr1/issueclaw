"""Installed writer policies must compose safely across all workflow roles."""

from pathlib import Path

import pytest
import yaml

from issueclaw.workflow_templates import bundled_template_text, workflow_template_files


@pytest.mark.parametrize("name", workflow_template_files())
def test_all_writers_share_non_canceling_lock(name):
    workflow = yaml.safe_load(bundled_template_text(name))
    assert workflow["concurrency"] == {
        "group": "linear-git-sync",
        "cancel-in-progress": False,
        "queue": "max",
    }


def test_documents_are_not_discarded_by_caller():
    workflow = yaml.safe_load(bundled_template_text("issueclaw-webhook.yaml"))
    assert workflow["jobs"]["apply-webhook"]["if"] == (
        "${{ !(github.event.client_payload.type == 'Comment' && "
        "github.event.client_payload.data.issueId == null) }}"
    )


def test_reusable_webhook_does_not_sleep_per_event():
    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/webhook.yml"
        ).read_text()
    )
    steps = workflow["jobs"]["apply-webhook"]["steps"]
    assert not any("sleep " in step.get("run", "") for step in steps)


def test_reusable_queue_sweep_pushes_only_when_queue_files_exist():
    text = (
        Path(__file__).resolve().parents[1] / ".github/workflows/queue-sweep.yml"
    ).read_text()
    assert "files=(linear/new/**/*.md)" in text
    assert 'echo "has_queue=false"' in text
    assert 'echo "has_queue=true"' in text
    assert "if: steps.queue.outputs.has_queue == 'true'" in text
    assert "run: issueclaw push" in text


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
RUNNER_WORKFLOWS = [
    "attach-briefing-video.yml",
    "briefing-replay.yml",
    "push.yml",
    "queue-sweep.yml",
    "sync.yml",
    "webhook.yml",
]


@pytest.mark.parametrize("name", RUNNER_WORKFLOWS)
def test_callers_choose_the_runner_for_every_reusable_job(name):
    """A caller pays for these jobs, so none may ignore its runner choice."""
    workflow = yaml.safe_load((WORKFLOWS / name).read_text())
    # YAML 1.1 reads the unquoted `on` key as True.
    runner = workflow[True]["workflow_call"]["inputs"]["runner"]
    assert runner["type"] == "string"
    assert runner["default"] == "ubuntu-24.04"
    assert not runner.get("required", False)
    assert {job["runs-on"] for job in workflow["jobs"].values()} == {
        "${{ inputs.runner }}"
    }


def test_replay_keeps_the_advisor_available():
    workflow = yaml.safe_load((WORKFLOWS / "briefing-replay.yml").read_text())
    assert (
        workflow["jobs"]["replay"]["env"]["CLAUDE_CODE_ENABLE_DEPRECATED_ADVISOR"]
        == "1"
    )
