"""The two reusable workflows ask for no more than they need."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def load(name):
    workflow = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    # YAML 1.1 reads the key `on` as true.
    return workflow, workflow[True]["workflow_call"]


@pytest.mark.parametrize(
    ("name", "inputs", "permissions"),
    [
        (
            "report-health.yml",
            {"config", "tooling-ref"},
            {"actions": "read", "contents": "read"},
        ),
        (
            "slack-canary.yml",
            {"channel", "config", "tooling-ref"},
            {"contents": "read"},
        ),
    ],
)
def test_callers_must_choose_everything_but_the_runner_and_grant_only_reads(
    name, inputs, permissions
):
    workflow, call = load(name)
    assert call["inputs"].pop("runner")["default"] == "ubuntu-24.04"
    assert set(call["inputs"]) == inputs
    for options in call["inputs"].values():
        assert options["required"] is True and "default" not in options
    assert call["secrets"] == {"SLACK_BOT_TOKEN": {"required": True}}
    assert workflow["permissions"] == permissions
    for job in workflow["jobs"].values():
        assert job["runs-on"] == "${{ inputs.runner }}"
        assert job["timeout-minutes"] <= 15


def test_the_watchdog_installs_nothing():
    workflow, _ = load("report-health.yml")
    steps = workflow["jobs"]["check"]["steps"]
    assert {step["uses"] for step in steps if "uses" in step} == {"actions/checkout@v6"}
    commands = " ".join(step.get("run", "") for step in steps)
    assert "install" not in commands and "uv " not in commands
