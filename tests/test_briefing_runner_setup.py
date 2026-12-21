"""The setup scripts add only what a runner image lacks, on any Linux image."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Linux runner scripts")
BASICS = ("bash", "awk", "sort", "find", "grep", "dirname", "env", "cat", "tr")


@pytest.fixture
def image(tmp_path):
    """A minimal machine: basic tools plus fakes that log how they were called."""
    commands = tmp_path / "bin"
    commands.mkdir()
    for name in BASICS:
        (commands / name).symlink_to(shutil.which(name) or name)
    log = tmp_path / "calls"

    def fake(name, body=""):
        script = commands / name
        script.write_text(f'#!/bin/bash\necho "{name} $*" >> "{log}"\n{body}\n')
        script.chmod(0o755)

    def run(script, *args):
        github_path = tmp_path / "github-path"
        github_path.touch()
        log.touch()
        done = subprocess.run(
            [commands / "bash", ROOT / script, *args],
            env={
                "PATH": str(commands),
                "GITHUB_PATH": str(github_path),
                "RUNNER_TEMP": str(tmp_path),
                "HOME": os.environ["HOME"],
            },
            capture_output=True,
            text=True,
        )
        return done, log.read_text(), github_path.read_text()

    return fake, run


GH = ".github/actions/briefing-tools/ensure-gh.sh"


def test_a_recent_github_cli_is_used_as_is(image):
    fake, run = image
    fake("gh", "echo 'gh version 2.100.1 (2026-01-01)'")
    done, calls, path = run(GH)
    assert done.returncode == 0 and "curl" not in calls and path == ""


@pytest.mark.parametrize("old", [True, False])
def test_an_old_or_missing_github_cli_is_replaced_by_the_verified_release(image, old):
    fake, run = image
    if old:
        fake("gh", "echo 'gh version 2.9.0 (2022-01-01)'")
    for name in ("curl", "sha256sum", "tar"):
        fake(name)
    done, calls, path = run(GH)
    assert done.returncode == 0
    assert calls.index("sha256sum -c") < calls.index("tar -xzf")
    assert path.strip().endswith("/bin")


@pytest.mark.parametrize("failing", ["curl", "sha256sum"])
@pytest.mark.parametrize("old", [True, False])
def test_a_failed_download_is_fatal_only_without_any_github_cli(image, old, failing):
    fake, run = image
    if old:
        fake("gh", "echo 'gh version 2.9.0 (2022-01-01)'")
    for name in ("curl", "sha256sum", "tar"):
        fake(name, "exit 1" if name == failing else "")
    done, calls, path = run(GH)
    assert (done.returncode == 0) is old
    assert path == "" and "tar -xzf" not in calls
    assert ("::warning::" if old else "::error::") in done.stdout


RENDERER = "tools/briefing-renderer/install.sh"


@pytest.fixture
def kit(tmp_path):
    root = tmp_path / "kit"
    (root / "src/learnings").mkdir(parents=True)
    (root / "src/learnings/AGENT.md").touch()
    browser = root / "node_modules/.remotion/linux64/chrome-headless-shell"
    browser.parent.mkdir(parents=True)
    browser.touch()
    return root


def test_a_complete_image_installs_no_system_packages(image, kit):
    fake, run = image
    for name in ("ffmpeg", "npm", "npx", "ldd", "id", "sudo", "apt-get"):
        fake(name)
    done, calls, _ = run(RENDERER, kit)
    assert done.returncode == 0, done.stderr
    assert "apt-get" not in calls and "npm ci" in calls


@pytest.mark.parametrize("uid", [0, 1000])
def test_a_bare_image_gets_ffmpeg_and_browser_libraries(image, kit, uid):
    fake, run = image
    for name in ("npm", "npx", "apt-get"):
        fake(name)
    fake("id", f"echo {uid}")
    fake("ldd", "echo 'libnss3.so => not found'")
    if uid:  # Containers running as root often have no sudo at all.
        fake("sudo", '"$@"')
    done, calls, _ = run(RENDERER, kit)
    assert done.returncode == 0, done.stderr
    installs = [x for x in calls.splitlines() if x.startswith("apt-get install")]
    assert any(" ffmpeg" in x for x in installs)
    assert any(" libnss3" in x for x in installs)
    assert ("sudo apt-get" in calls) is bool(uid)


def test_a_missing_kit_stops_the_optional_video_step(image, tmp_path):
    _, run = image
    done, calls, _ = run(RENDERER, tmp_path / "absent")
    assert done.returncode != 0 and calls == ""
