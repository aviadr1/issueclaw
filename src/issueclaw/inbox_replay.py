"""Replay dirty entities; remotely committed per-key receipts authorize ACKs."""

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import time

import httpx

from issueclaw.entity_changes import apply_changes, checked_path, prepare_entity
from issueclaw.inbox_contract import Batch, Outcome
from issueclaw.inbox_failures import (
    MAX_PARKED,
    PARK_AFTER,
    Failure,
    is_source_outage,
    reason_code,
)

CHECKPOINT = ".sync/inbox-checkpoint.json"
PUBLICATION_RESERVE_SECONDS = 60


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class InboxClient:
    def __init__(self, url: str, token: str):
        if not url.startswith("https://"):
            raise ValueError("Inbox URL must use HTTPS")
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}

    def post(self, path: str, body: dict | None = None) -> dict:
        response = httpx.post(
            self.url + "/inbox/" + path,
            headers=self.headers,
            json=body or {},
            timeout=30,
        )
        response.raise_for_status()
        return (
            response.json()
            if response.headers.get("content-type", "").startswith("application/json")
            else {}
        )

    def claim(self) -> Batch | None:
        response = httpx.post(
            self.url + "/inbox/claim", headers=self.headers, timeout=30
        )
        if response.status_code == 204:
            return None
        response.raise_for_status()
        return Batch.model_validate(response.json())

    def ack(self, token: str, results: list[Outcome]) -> None:
        response = httpx.post(
            self.url + "/inbox/ack",
            headers=self.headers,
            json={
                "token": token,
                "results": [r.model_dump(exclude_none=True) for r in results],
            },
            timeout=30,
        )
        response.raise_for_status()


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.strip()


def label(key: str) -> str:
    """`Issue <id>`: enough to find the record, with none of its content."""
    return " ".join(key.split("/")[1:])


def read_failures(checkpoint: dict) -> dict[str, Failure]:
    """Known failures, minus any that a receipt shows were published since."""
    failures = {
        key: Failure.model_validate(value)
        for key, value in checkpoint.get("failures", {}).items()
    }
    return {
        key: failure
        for key, failure in failures.items()
        if checkpoint["receipts"].get(key, 0) < failure.generation
    }


def unfinished(key: str, reason: str, *, parked: bool) -> Outcome:
    return Outcome(
        key=key,
        success=False,
        reason=reason,
        parked=parked,
        retry_hours=24 if parked else None,
    )


def drain(
    inbox, repo: Path, api_key: str, *, deadline: float | None = None
) -> list[Outcome] | None:
    """Publish healthy keys together; retain failed keys independently.

    Only a clean checkout equal to remote main can supply receipts. Preparation
    is isolated per entity; publication and ACK failures abort the entire run.
    A later runner can safely ACK receipts even when the prior ACK was lost.
    """
    if git(repo, "status", "--porcelain"):
        raise ValueError("Replay requires a clean disposable checkout")
    git(repo, "fetch", "origin", "main")
    git(repo, "merge", "--ff-only", "origin/main")
    if git(repo, "rev-parse", "HEAD") != git(repo, "rev-parse", "origin/main"):
        raise ValueError("Checkout differs from remote main; use a fresh checkout")
    if deadline is not None and time.monotonic() >= deadline:
        return None
    batch = inbox.claim()
    if batch is None:
        return None
    checkpoint_path = checked_path(repo, CHECKPOINT)
    checkpoint = (
        json.loads(checkpoint_path.read_text())
        if checkpoint_path.exists()
        else {"stream": batch.stream, "receipts": {}}
    )
    if checkpoint["stream"] != batch.stream or "receipts" not in checkpoint:
        raise ValueError(
            "Inbox stream/format changed; explicit reconciliation required"
        )
    receipts = checkpoint["receipts"]
    failures = read_failures(checkpoint)
    published = remembered = False

    async def prepare_and_apply() -> list[Outcome]:
        nonlocal published, remembered
        outcomes = []
        preparation_deadline = time.monotonic() + 120
        if deadline is not None:
            # The caller's shared deadline also fences work *inside* a batch;
            # checking only between batches can overrun the hosted job timeout.
            preparation_deadline = min(preparation_deadline, deadline)
        for item in batch.items:
            if receipts.get(item.key, 0) >= item.generation:
                outcomes.append(Outcome(key=item.key, success=True))
                continue
            known = failures.get(item.key)
            if known and known.rests(item.generation, utc_now()):
                outcomes.append(unfinished(item.key, known.reason, parked=True))
                continue
            remaining = preparation_deadline - time.monotonic()
            if remaining <= 0:
                outcomes.append(Outcome(key=item.key, success=False, deferred=True))
                continue
            try:
                changes = await asyncio.wait_for(
                    prepare_entity(item.payload.model_dump(), api_key, repo),
                    timeout=min(20, remaining),
                )
            except Exception as error:
                # Scratch isolation prevents a failed key contaminating another.
                # Never print source payloads or API error bodies.
                deferred = (
                    isinstance(error, TimeoutError)
                    and time.monotonic() >= preparation_deadline
                )
                if deferred:
                    outcomes.append(Outcome(key=item.key, success=False, deferred=True))
                    continue
                reason, parked, attempt = reason_code(error), False, "source outage"
                if not is_source_outage(error):
                    failure = Failure.after(known, item.generation, reason, utc_now())
                    failures[item.key] = failure
                    remembered = True
                    parked = failure.parked
                    attempt = f"attempt {failure.attempts}, parks at {PARK_AFTER}"
                if not parked:
                    print(f"::error::{label(item.key)} failed: {reason} ({attempt})")
                outcomes.append(unfinished(item.key, reason, parked=parked))
                continue
            apply_changes(repo, changes)  # disk failure is publication-fatal
            receipts[item.key] = item.generation
            failures.pop(item.key, None)
            published = True
            outcomes.append(Outcome(key=item.key, success=True))
        return outcomes

    outcomes = asyncio.run(prepare_and_apply())
    if published or remembered:
        # Runtimes that predate this key keep it untouched, so rollback is safe.
        checkpoint["failures"] = {
            key: failure.model_dump(mode="json") for key, failure in failures.items()
        }
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        checkpoint_path.write_text(json.dumps(checkpoint, sort_keys=True) + "\n")
        git(repo, "add", "-A", "--", ".sync")
        if (repo / "linear").exists() or git(repo, "ls-files", "linear"):
            git(repo, "add", "-A", "--", "linear")
        message = (
            "sync: reconcile inbox entity generations"
            if published
            else "sync: record inbox replay failures"
        )
        git(repo, "commit", "-m", message)
        git(repo, "push", "origin", "HEAD:main")
    inbox.ack(batch.token, outcomes)
    return outcomes


def write_summary(
    totals: Counter[str],
    pending: int | None,
    not_attempted: int | None,
    outcomes: dict[str, Outcome],
    failures: dict[str, Failure],
) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary:
        return
    # Outages have an outcome but no history; known failures may have no outcome.
    rows = {
        key: (outcome.reason, "failed")
        for key, outcome in outcomes.items()
        if outcome.reason
    }
    for key, failure in failures.items():
        state = "parked" if failure.parked else "failing"
        rows[key] = (failure.reason, f"{state}, {failure.attempts} attempt(s)")
    lines = [
        "### Inbox replay",
        f"{totals['acknowledged']} synced, {totals['failed']} failed, "
        f"{totals['parked']} parked, {totals['deferred']} out of time. "
        f"{'Unknown' if pending is None else pending} pending record(s) left, "
        f"{'unknown' if not_attempted is None else not_attempted} not attempted.",
    ]
    if rows:
        lines += ["", "| Record | Reason | State |", "| --- | --- | --- |"]
        lines += [f"| {label(k)} | `{r}` | {s} |" for k, (r, s) in rows.items()]
    with open(summary, "a") as handle:
        handle.write("\n".join(lines) + "\n")


def report(inbox, repo: Path, outcomes: dict[str, Outcome]) -> bool:
    """Say what is still pending and why. Returns whether the run may be green."""
    totals = Counter(
        "acknowledged"
        if outcome.success
        else "deferred"
        if outcome.deferred
        else "parked"
        if outcome.parked
        else "failed"
        for outcome in outcomes.values()
    )
    pending = not_attempted = None
    try:
        pending = inbox.post("status")["pending"]
    except (httpx.HTTPError, KeyError, ValueError):
        # Work is already published and ACKed; only this report is incomplete.
        print("::warning::Inbox status is unavailable; pending work is unknown")
    else:
        left = sum(not outcome.success for outcome in outcomes.values())
        not_attempted = max(0, pending - left)
    print(
        json.dumps(
            {
                "replay_outcomes": {
                    name: totals[name]
                    for name in ("acknowledged", "deferred", "failed", "parked")
                },
                "still_pending": pending,
                "not_attempted": not_attempted,
            },
            sort_keys=True,
        )
    )

    path = checked_path(repo, CHECKPOINT)
    failures = read_failures(json.loads(path.read_text())) if path.exists() else {}
    parked = {key: failure for key, failure in failures.items() if failure.parked}
    if not_attempted:
        # Known failures back off to the next hour, so a run in between sees none.
        print(
            f"::warning::{not_attempted} pending record(s) were not attempted "
            "in this run; they are waiting for their retry or arrived since"
        )
    for key, failure in parked.items():
        print(
            f"::warning::{label(key)} is parked: {failure.reason}, "
            f"{failure.attempts} attempts since {failure.first_failed_at:%Y-%m-%d}. "
            "It is not synced; retried daily and when it changes"
        )
    if len(parked) > MAX_PARKED:
        print(
            f"::error::{len(parked)} records are parked; this many means a shared cause"
        )

    write_summary(totals, pending, not_attempted, outcomes, failures)
    # Parked records were already loud. Anything else that failed is new.
    return not totals["failed"] and len(parked) <= MAX_PARKED


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    args = parser.parse_args()
    inbox = InboxClient(os.environ["INBOX_URL"], os.environ["INBOX_TOKEN"])
    deadline = time.monotonic() + 180
    if job_deadline := os.environ.get("ISSUECLAW_JOB_DEADLINE"):
        # Discovery/setup already spent part of the same CI job. Preserve time
        # for publishing prepared receipts and ACK; never grant a fresh budget.
        remaining = float(job_deadline) - time.time() - PUBLICATION_RESERVE_SECONDS
        deadline = min(deadline, time.monotonic() + remaining)
    outcomes: dict[str, Outcome] = {}
    for _ in range(10):
        if time.monotonic() >= deadline:
            break
        batch = drain(
            inbox, args.repo_dir, os.environ["LINEAR_API_KEY"], deadline=deadline
        )
        if batch is None:
            break
        outcomes.update({outcome.key: outcome for outcome in batch})
    if not report(inbox, args.repo_dir, outcomes):
        raise SystemExit("Some records failed to sync; see the errors above")


if __name__ == "__main__":
    main()
