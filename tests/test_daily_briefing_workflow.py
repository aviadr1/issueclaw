"""What the reusable daily briefing workflow guarantees, whatever a job does.

`needs.<job>.result` is success, failure, cancelled or skipped; a job that exceeds
`timeout-minutes` may be reported as either of the middle two. Outputs are evaluated when a job completes,
even a failed one, so they hold whatever its steps wrote first; a skipped job or a lost
runner leaves them empty. These tests therefore vary results and outputs separately.
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from importlib.resources import files
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from issueclaw import briefing_preflight, briefing_schedule
from issueclaw.briefing_trace import write_json
from tests.actions_expressions import condition, evaluate

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load(
    (ROOT / ".github/workflows/daily-learning-briefing.yml").read_text()
)
INPUTS = {
    name: spec.get("default")
    for name, spec in WORKFLOW[True]["workflow_call"]["inputs"].items()
}
JOBS = WORKFLOW["jobs"]
SHA = "a" * 40
ZONE = "Asia/Jerusalem"
needs_bash = pytest.mark.skipif(sys.platform == "win32", reason="runs Linux job steps")

PLANNED = {
    "enabled": "true",
    "date": "2026-10-07",
    "tooling-ref": SHA,
}


def step(job, name):
    return next(
        s for s in JOBS[job]["steps"] if name in (s.get("id"), s.get("name", ""))
    )


def finish(outcomes, *, publishing=True, cancelled=False):
    """Run the job graph: `outcomes` says how each job ends if it gets to start."""
    needs = {}
    for name, job in JOBS.items():
        wanted = job.get("needs", [])
        wanted = [wanted] if isinstance(wanted, str) else wanted
        seen = {key: needs[key] for key in wanted}
        context = {
            "inputs": {**INPUTS, "post-to-slack": publishing},
            "needs": seen,
            "github": {"ref": "refs/heads/main"},
        }
        runs = condition(
            job,
            context,
            succeeded=all(entry["result"] == "success" for entry in seen.values()),
            cancelled=cancelled,
        )
        result, outputs = outcomes.get(name, ("success", {}))
        needs[name] = (
            {"result": result, "outputs": outputs, "context": context}
            if runs
            else {"result": "skipped", "outputs": {}}
        )
    return needs


def apology(outcomes, **options):
    """The category the apology names, or None when readers are told nothing."""
    job = finish(outcomes, **options)["apologize"]
    if job["result"] == "skipped":
        return None
    env = step("apologize", "Say sorry in the report's channel")["env"]
    return evaluate(env["FAILURE_CATEGORY"], job["context"])


DELIVERED = {"delivered": "true", "degraded": ""}


@pytest.mark.parametrize(
    ("outcomes", "category"),
    [
        (
            {
                "plan": ("success", PLANNED),
                "generate": ("failure", {"failure_category": "ai_usage_limit"}),
            },
            "ai_usage_limit",
        ),
        (
            {"plan": ("failure", {**PLANNED, "failure_category": "ai_usage_limit"})},
            "ai_usage_limit",
        ),
        ({"plan": ("failure", {})}, "unknown"),
        ({"plan": ("cancelled", {})}, "unknown"),
        ({"plan": ("success", PLANNED), "generate": ("failure", {})}, "unknown"),
        ({"plan": ("success", PLANNED), "generate": ("cancelled", {})}, "unknown"),
        (
            {
                "plan": ("success", PLANNED),
                "publish": (
                    "failure",
                    {"delivered": "false", "failure_category": "slack"},
                ),
            },
            "slack",
        ),
        ({"plan": ("success", PLANNED), "publish": ("cancelled", {})}, "unknown"),
        # A publisher that never reported delivery cannot be assumed to have delivered.
        ({"plan": ("success", PLANNED), "publish": ("success", {})}, "unknown"),
    ],
    ids=[
        "generation hits the usage limit",
        "preflight hits the usage limit",
        "plan breaks before any output",
        "plan times out",
        "generation breaks",
        "generation times out",
        "Slack refuses",
        "publishing times out before delivery",
        "delivery unreported",
    ],
)
def test_every_undelivered_publishing_run_apologizes_once_with_its_cause(
    outcomes, category
):
    assert apology(outcomes) == category


@pytest.mark.parametrize(
    "outcomes",
    [
        {"plan": ("success", PLANNED), "publish": ("success", DELIVERED)},
        {
            "plan": ("success", PLANNED),
            "publish": ("success", {**DELIVERED, "degraded": "canvas_card"}),
        },
        {
            "plan": ("success", PLANNED),
            "host-media": ("failure", {}),
            "publish": ("success", DELIVERED),
        },
        # Killed during the optional steps: readers already have the briefing.
        {"plan": ("success", PLANNED), "publish": ("cancelled", DELIVERED)},
        {"plan": ("success", {**PLANNED, "enabled": "false"})},
        # A second run for a date whose briefing readers already have.
        {
            "plan": ("success", {**PLANNED, "already_arrived": "true"}),
            "generate": ("cancelled", {}),
        },
        {
            "plan": (
                "failure",
                {
                    **PLANNED,
                    "already_arrived": "true",
                    "failure_category": "ai_usage_limit",
                },
            )
        },
    ],
    ids=[
        "delivered",
        "degraded",
        "no hosted media",
        "killed after",
        "holiday",
        "repeat run cancelled",
        "repeat run refused",
    ],
)
def test_no_apology_when_the_briefing_arrived_or_none_was_due(outcomes):
    assert apology(outcomes) is None


@pytest.mark.parametrize("job", ["plan", "generate"])
@pytest.mark.parametrize("result", ["success", "failure", "cancelled"])
def test_previews_never_apologize(job, result):
    outcomes = {"plan": ("success", PLANNED)} | {job: (result, PLANNED)}
    assert apology(outcomes, publishing=False) is None


def test_a_cancelled_publishing_run_still_apologizes():
    outcomes = {"plan": ("success", PLANNED), "generate": ("cancelled", {})}
    assert apology(outcomes, cancelled=True) == "unknown"


def test_a_holiday_starts_no_other_job():
    needs = finish({"plan": ("success", {**PLANNED, "enabled": "false"})})
    assert {k for k, v in needs.items() if v["result"] != "skipped"} == {"plan"}


def test_a_refused_ai_key_stops_the_run_before_evidence_is_collected():
    needs = finish(
        {"plan": ("failure", {**PLANNED, "failure_category": "ai_usage_limit"})}
    )
    assert needs["generate"]["result"] == needs["publish"]["result"] == "skipped"


def test_job_outputs_come_from_the_steps_that_can_fail_the_job():
    for name, ids in {
        "plan": ["preflight"],
        "generate": ["prepare", "draft", "validate"],
        "publish": ["publish"],
    }.items():
        expression = JOBS[name]["outputs"]["failure_category"]
        for step_id in ids:
            assert "continue-on-error" not in step(name, step_id)
            outputs = {step_id: {"outputs": {"failure_category": "slack"}}}
            assert evaluate(expression, {"steps": outputs}) == "slack"
        # An optional step's failure must not be blamed for something else.
        assert not evaluate(expression, {"steps": {}})


@pytest.fixture
def run_apology(tmp_path):
    """Execute the real apology step with a notifier that records its arguments."""
    tools = tmp_path / ".briefing-tools/src/issueclaw"
    tools.mkdir(parents=True)
    for name in ("briefing_schedule.py", "briefing_config.py"):
        (tools / name).write_text((ROOT / "src/issueclaw" / name).read_text())
    (tools / "report_health.py").write_text(
        "import json, sys\nprint('SENT ' + json.dumps(sys.argv[1:]))\n"
    )
    today = datetime.now(timezone.utc).astimezone(ZoneInfo(ZONE)).date().isoformat()

    def run(event="schedule", skip=(), **env):
        write_json(
            tmp_path / "team.json",
            {
                "timezone": ZONE,
                "channel": "C123",
                "title": "Platform  learning\nbriefing",
                "skip_scheduled_dates": [today if s == "today" else s for s in skip],
            },
        )
        script = step("apologize", "Say sorry in the report's channel")["run"]
        result = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", script],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PYTHONTZPATH": str(files("tzdata") / "zoneinfo"),
                "GITHUB_EVENT_NAME": event,
                "BRIEFING_CONFIG": "team.json",
                "BRIEFING_CUTOFF": "",
                "PLANNED": "",
                "PLANNED_DATE": "",
                "FAILURE_CATEGORY": "unknown",
                "RUN_URL": "https://github.com/org/repo/actions/runs/1",
                **env,
            },
        )
        sent = [x for x in result.stdout.splitlines() if x.startswith("SENT ")]
        if not sent:
            return None
        assert len(sent) == 1
        command, *flags = json.loads(sent[0][5:])
        assert command == "apologize"
        return dict(zip(flags[::2], flags[1::2]))

    return run, today


@needs_bash
def test_the_apology_names_the_report_as_planned(run_apology):
    run, _ = run_apology
    assert run(
        PLANNED="true", PLANNED_DATE="2026-10-07", FAILURE_CATEGORY="ai_usage_limit"
    ) == {
        "--channel": "C123",
        "--report": "Platform learning briefing",
        "--date": "2026-10-07",
        "--run-url": "https://github.com/org/repo/actions/runs/1",
        "--category": "ai_usage_limit",
    }


@needs_bash
@pytest.mark.parametrize(
    ("cutoff", "date"),
    [("", "today"), ("2026-10-05T22:30:00+00:00", "2026-10-06"), ("nonsense", "today")],
)
def test_a_broken_plan_still_yields_the_reports_local_date(run_apology, cutoff, date):
    run, today = run_apology
    sent = run(event="workflow_dispatch", BRIEFING_CUTOFF=cutoff)
    assert sent["--date"] == (today if date == "today" else date)


@needs_bash
def test_a_broken_plan_on_an_excluded_date_stays_silent(run_apology):
    run, _ = run_apology
    assert run(skip=["today"]) is None
    # A plan that ran decides; a run ending after midnight is not re-judged.
    assert run(skip=["today"], PLANNED="true", PLANNED_DATE="2026-10-07")


def test_a_cutoff_without_a_timezone_is_rejected_by_the_plan():
    now = datetime(2026, 10, 7, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="timezone-aware"):
        briefing_schedule.report_identity({"timezone": ZONE}, now, "2026-10-07T08:00")


def test_the_apology_installs_no_dependencies():
    steps = JOBS["apologize"]["steps"]
    for used in (s for s in steps if "uses" in s):
        name = used["uses"].split("@")[0]
        assert name == "actions/checkout" or (
            name == "actions/setup-python" and used["continue-on-error"] is True
        )
    script = next(s["run"] for s in steps if "run" in s)
    assert "venv" not in script and "install" not in script


def tooling_refs():
    for name, job in JOBS.items():
        for entry in job["steps"]:
            if entry.get("with", {}).get("repository") == "aviadr1/issueclaw":
                yield name, entry["with"]["ref"]


@pytest.mark.parametrize(
    ("given", "expected"), [("", SHA), (None, SHA), ("b" * 40, "b" * 40)]
)
def test_the_workflow_runs_its_own_commit_unless_told_otherwise(given, expected):
    assert not WORKFLOW[True]["workflow_call"]["inputs"]["tooling-ref"].get("required")
    first = {
        "inputs": {**INPUTS, "tooling-ref": given},
        "job": {"workflow_sha": SHA},
        "needs": {},
    }
    refs = dict(tooling_refs())
    assert set(refs) == set(JOBS)
    # Plan resolves it; the apology must not depend on plan having succeeded.
    for name in ("plan", "apologize"):
        assert evaluate(refs[name], first) == expected
    planned = {"needs": {"plan": {"outputs": {"tooling-ref": "c" * 40}}}}
    for name in set(JOBS) - {"plan"}:
        assert evaluate(refs[name], planned) == "c" * 40


@needs_bash
def test_an_unknown_tooling_commit_never_falls_back_to_the_default_branch():
    guard, checkout = JOBS["plan"]["steps"][0], JOBS["plan"]["steps"][2]
    assert guard["env"]["TOOLING_REF"] == checkout["with"]["ref"]
    for ref, code in (("", 1), (SHA, 0)):
        done = subprocess.run(
            ["bash", "-e", "-c", guard["run"]],
            env={**os.environ, "TOOLING_REF": ref},
            capture_output=True,
        )
        assert done.returncode == code


@pytest.mark.parametrize("heavy", ["", "big-runner"])
def test_every_job_runs_on_a_label_the_caller_can_choose(heavy):
    context = {"inputs": {**INPUTS, "runner": "small", "generation-runner": heavy}}
    for name, job in JOBS.items():
        expected = heavy or "small" if name == "generate" else "small"
        assert evaluate(job["runs-on"], context) == expected
    assert "latest" not in INPUTS["runner"]


def generate_steps(model):
    context = {
        "inputs": {
            **INPUTS,
            "learning-videos-repository": "org/kit",
            "learning-videos-ref": SHA,
        },
        "steps": {
            "work": {"outputs": {"model": model}},
            "renderer": {"outcome": "success" if model == "true" else "skipped"},
        },
    }
    return [
        s.get("name") or s["uses"].split("@")[0]
        for s in JOBS["generate"]["steps"]
        if condition(s, context, succeeded=True)
    ]


RETRY_UPLOAD = "Try again to preserve evidence, coverage and messages"


def test_a_resumed_briefing_runs_only_what_republishing_needs():
    assert generate_steps("false") == [
        "actions/checkout",
        "actions/checkout",
        "./.briefing-tools/.github/actions/briefing-tools",
        "Collect daily, review-history, ticket and CI evidence",
        "Decide whether a new draft is needed",
        "Record reproducible runner and source versions",
        "Validate message and inventory coverage",
        "Preserve evidence, coverage and messages",
    ]
    # A full run does every step but the second upload, which needs a failed first one.
    assert len(generate_steps("true")) == len(JOBS["generate"]["steps"]) - 1
    assert RETRY_UPLOAD not in generate_steps("true")


@needs_bash
@pytest.mark.parametrize(
    ("window", "model"),
    [
        ({"already_posted": False}, "true"),
        ({"already_posted": True}, "false"),
        ({"already_posted": False, "resume": True}, "false"),
    ],
)
def test_prepared_evidence_decides_whether_a_draft_is_needed(tmp_path, window, model):
    write_json(tmp_path / "window.json", window)
    output = tmp_path / "output"
    script = step("generate", "work")["run"].replace(
        "/tmp/daily-briefing", tmp_path.as_posix()
    )
    subprocess.run(
        ["bash", "-e", "-c", script],
        env={**os.environ, "GITHUB_OUTPUT": str(output)},
        check=True,
    )
    assert output.read_text() == f"model={model}\n"


def test_after_delivery_nothing_can_fail_the_publish_job():
    steps = JOBS["publish"]["steps"]
    delivered = steps.index(step("publish", "publish"))
    after = steps[delivered + 1 :]
    assert after
    for entry in after:
        is_warning = entry.get("run", "").startswith("echo '::warning::")
        assert entry.get("continue-on-error") is True or is_warning
    # Optional steps are bounded too: the job's own timeout would turn the run red.
    optional = sum(s.get("timeout-minutes", 0) for s in after)
    assert optional < JOBS["publish"]["timeout-minutes"]


def test_incomplete_pr_comments_are_reported_as_a_warning():
    warn = step("publish", "Say when the PR comments are incomplete")
    for outcome in ("success", "failure"):
        context = {"steps": {"attach": {"outcome": outcome}}}
        assert condition(warn, context, succeeded=True) == (outcome == "failure")


VANISHING = [
    "text-traces/langsmith_queue/s1/0001.queue.json",
    "text-traces/langsmith_queue/s1.flush.lock",
    "text-traces/langsmith_turns/s1/0001.turn.jsonl",
    "learnings/1/langsmith_turns/s1/0001.turn.jsonl",
    "text-traces/generation.tracing-state.json.0f.state.tmp",
    "text-traces/generation.tracing-state.json.lock",
    "learnings/1/agent.tracing-state.json.lock.0f.lock.staging",
]
KEPT = [
    "text-traces/generation.trace.json",
    "text-traces/generation.tracing.log",
    "text-traces/generation.tracing-state.json",
    "text-traces/langsmith-traces.json",
    "learnings/1/video.mp4",
]


@pytest.mark.parametrize(
    "name",
    [
        s["name"]
        for s in JOBS["generate"]["steps"]
        if s.get("uses", "").startswith("actions/upload-artifact")
    ],
)
def test_uploads_during_tracing_skip_every_file_that_can_vanish(name):
    """The tracing plugin keeps running after a session, so its temporary files race."""
    excluded = [
        line[1:].strip()
        for line in step("generate", name)["with"]["path"].splitlines()
        if line.startswith("!")
    ]

    def skipped(relative):
        path = f"/tmp/daily-briefing/{relative}"
        return any(fnmatchcase(path, pattern) for pattern in excluded)

    assert all(skipped(path) for path in VANISHING)
    assert not any(skipped(path) for path in KEPT)


def test_the_evidence_upload_gets_a_second_try_and_only_that_one_can_fail_the_job():
    """Publication needs this artifact, so a single failed upload must not lose it."""
    first = step("generate", "Preserve evidence, coverage and messages")
    retry = step("generate", RETRY_UPLOAD)
    assert first["continue-on-error"] is True
    assert "continue-on-error" not in retry
    for outcome in ("success", "failure"):
        context = {"steps": {"preserve": {"outcome": outcome}}}
        for succeeded in (True, False):
            assert condition(retry, context, succeeded=succeeded) == (
                outcome == "failure"
            )
    assert retry["with"] == {**first["with"], "overwrite": True}


def test_only_generation_uploads_while_tracing_can_be_running():
    for name in set(JOBS) - {"generate"}:
        assert "text-traces" not in json.dumps(JOBS[name])


def test_tool_versions_are_exact():
    env = JOBS["generate"]["env"]
    assert all(part.isdigit() for part in env["CLAUDE_CODE_VERSION"].split("."))
    action = yaml.safe_load(
        (ROOT / ".github/actions/briefing-tools/action.yml").read_text()
    )
    steps = action["runs"]["steps"]
    uv = next(s for s in steps if "setup-uv" in s.get("uses", ""))
    assert uv["with"]["version"].count(".") == 2
    assert any("--locked" in s.get("run", "") for s in steps)
    assert "pip install" not in json.dumps([JOBS, action])


def test_the_writer_can_search_github_for_uses_but_never_with_a_writing_token():
    """The writer is told to search every repository, so its step needs read access."""
    env = JOBS["generate"]["steps"][
        [s.get("id") for s in JOBS["generate"]["steps"]].index("draft")
    ]["env"]
    assert env["GH_TOKEN"] == "${{ secrets.REPOS_READ_TOKEN }}"
    assert "PR_COMMENT_TOKEN" not in json.dumps(env)
    prompt = (ROOT / "src/issueclaw/prompts/daily-learning-briefing.md").read_text(
        encoding="utf-8"
    )
    assert "gh search prs --owner" in prompt
    assert "call Slack/GitHub" not in prompt


def test_no_job_uses_the_removed_advisor():
    assert "advisor" not in json.dumps(JOBS).lower()


def test_the_preflight_asks_the_cheapest_model():
    assert "haiku" in briefing_preflight.MODEL


@pytest.mark.parametrize("key", ["GEMINI_API_KEY", "LINEAR_API_KEY"])
def test_the_video_keys_are_optional_and_reach_only_the_video_step(key):
    """
    INVARIANT: a caller without the key still gets briefings, and it is never
    exposed to the steps that write, publish or comment.
    """
    secret = WORKFLOW[True]["workflow_call"]["secrets"][key]
    assert secret["required"] is False
    users = [
        step.get("name")
        for job in JOBS.values()
        for step in job.get("steps", [])
        if key in str(step)
    ]
    assert users == ["Research and render the lesson plus PR review walkthrough"]
    assert all(key not in str(job.get("env")) for job in JOBS.values())
