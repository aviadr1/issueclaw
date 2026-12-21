"""Execute the shipped readiness gate before any checkout or installation."""

import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
import yaml


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Runs a GitHub Actions `run:` step, which only executes on Linux "
    "runners; on Windows `bash` is often WSL, which drops the test's environment.",
)
@pytest.mark.parametrize(
    "override,accepted",
    [
        ({}, True),
        ({"LINEAR_API_KEY": ""}, False),
        ({"INBOX_TOKEN": ""}, False),
        ({"INBOX_TOKEN": "   "}, False),
        ({"INBOX_URL": ""}, False),
        ({"INBOX_URL": "http://inbox.example"}, False),
        ({"INBOX_URL": "https://"}, False),
        ({"INBOX_URL": "https://inbox.example?token=secret"}, False),
        ({"INBOX_URL": "https://user:pass@inbox.example"}, False),
        ({"ISSUECLAW_REF": "main"}, False),
    ],
)
def test_readiness_gate_runs_before_expensive_steps(tmp_path, override, accepted):
    workflow = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/inbox.yml").read_text()
    )
    first = workflow["jobs"]["replay"]["steps"][0]
    assert "run" in first, "Configuration must be validated before checkout"
    env = {
        **os.environ,
        "LINEAR_API_KEY": "test-linear-secret",
        "INBOX_TOKEN": "test-inbox-secret",
        "INBOX_URL": "https://inbox.example",
        "ISSUECLAW_REF": "a" * 40,
        "GITHUB_ENV": str(tmp_path / "job-env"),
        **override,
    }
    assert set(first["env"]) == {
        "LINEAR_API_KEY",
        "INBOX_TOKEN",
        "INBOX_URL",
        "ISSUECLAW_REF",
    }
    started = time.time()
    result = subprocess.run(
        ["bash", "-e", "-c", first["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) == accepted
    assert "test-linear-secret" not in result.stdout + result.stderr
    assert "test-inbox-secret" not in result.stdout + result.stderr
    if accepted:
        key, value = (tmp_path / "job-env").read_text().strip().split("=")
        assert key == "ISSUECLAW_JOB_DEADLINE"
        assert started + 270 <= float(value) <= time.time() + 270
        assert list(tmp_path.iterdir()) == [tmp_path / "job-env"]
    else:
        assert list(tmp_path.iterdir()) == []


def test_daily_fast_path_does_not_materialize_mirror_without_pending_work():
    workflow = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/inbox.yml").read_text()
    )
    steps = workflow["jobs"]["replay"]["steps"]
    checkout = next(
        s for s in steps if s.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["sparse-checkout"] == ".sync"
    assert "filter" not in checkout["with"]  # filter overrides sparse mode in checkout
    discovery = next(s for s in steps if s.get("id") == "discovery")
    assert discovery["if"] == "inputs.reconcile"
    for step in steps[steps.index(discovery) + 1 :]:
        assert (
            step["if"]
            == "${{ !inputs.reconcile || steps.discovery.outputs.pending == 'true' }}"
        )


def test_runner_is_pinned_by_default_and_chosen_by_the_caller():
    workflow = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/inbox.yml").read_text()
    )
    # YAML 1.1 reads the bare `on` key as True.
    runner = workflow[True]["workflow_call"]["inputs"]["runner"]
    assert runner["default"] == "ubuntu-24.04"
    assert not runner.get("required")
    assert workflow["jobs"]["replay"]["runs-on"] == "${{ inputs.runner }}"


@pytest.mark.skipif(sys.platform == "win32", reason="Runs a Linux `run:` step")
def test_runtime_uses_locked_dependencies_outside_the_mirror(tmp_path):
    """Run the shipped step with recording git and uv: no network, real shell."""
    workflow = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows/inbox.yml").read_text()
    )
    step = next(
        s
        for s in workflow["jobs"]["replay"]["steps"]
        if s.get("name") == "Install pinned replay runtime"
    )
    tools, mirror, temp = (tmp_path / n for n in ("tools", "mirror", "temp"))
    for directory in (tools, mirror, temp):
        directory.mkdir()
    for name in ("git", "uv"):
        tool = tools / name
        tool.write_text(f'#!/bin/sh\necho "{name} $*" >> "$CALLS"\n')
        tool.chmod(0o755)
    ref = "a" * 40
    subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=mirror,
        env={
            "PATH": f"{tools}:{os.environ['PATH']}",
            "CALLS": str(tmp_path / "calls"),
            "RUNNER_TEMP": str(temp),
            "GITHUB_PATH": str(tmp_path / "path"),
            "ISSUECLAW_REF": ref,
        },
        check=True,
        timeout=10,
    )
    calls = (tmp_path / "calls").read_text()
    assert ref in calls
    assert "--frozen" in calls
    assert (tmp_path / "path").read_text().strip() == f"{temp}/issueclaw/.venv/bin"
    assert list(mirror.iterdir()) == []
