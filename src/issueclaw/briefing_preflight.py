"""Stop a briefing before the expensive work when the AI key cannot pay for it.

Collecting evidence takes minutes, so one tiny request settles first whether the key
works and has budget. A run that needs no new draft is never blocked by it.
"""

import argparse
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from issueclaw import report_evidence as report
from issueclaw.briefing_config import load_config
from issueclaw.daily_briefing import StateStore, window

URL = "https://api.anthropic.com/v1/messages"
# Spend limits belong to the organization or workspace, never to one model, so the
# cheapest model answers for the whole key.
MODEL = "claude-haiku-5-5"
# https://platform.claude.com/docs/en/api/rate-limits: a limit the customer set is a
# 400, the tier's monthly cap is a 429, and both carry this wording.
USAGE_LIMIT = re.compile(
    r"reached your (specified )?(workspace )?API usage limits|credit balance is too low",
    re.I,
)


def already_arrived(config, state, now, cutoff=""):
    """Whether readers already have the briefing of the date this run is for."""
    if not state.get("last_cutoff"):
        return False
    zone = ZoneInfo(config["timezone"])
    due = report.instant(cutoff) if cutoff else now
    last = report.instant(state["last_cutoff"])
    return last.astimezone(zone).date() >= due.astimezone(zone).date()


def needs_model(config, state, now, cutoff=""):
    """Whether this run must write a new draft, given the delivery checkpoint."""
    zone = ZoneInfo(config["timezone"])
    pending = state.get("pending")
    if pending and (
        report.instant(pending["cutoff"]).astimezone(zone).date()
        >= now.astimezone(zone).date()
    ):
        return False
    if not state.get("last_cutoff"):
        return True
    end = (
        report.instant(cutoff)
        if cutoff
        else window(now, config["timezone"], config["hour"], config.get("weekdays"))[1]
    )
    return report.instant(state["last_cutoff"]) < end


def probe(key, post=httpx.post):
    """Return (failure category, reason), or (None, warning) when nothing blocks.

    Only a definite refusal blocks. An outage, a rate limit or an unfamiliar answer
    must not cancel a briefing that Claude Code's own retries could still finish.
    """
    try:
        response = post(
            URL,
            headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
            json={
                "model": MODEL,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "Reply with OK."}],
            },
            timeout=60,
        )
    except httpx.HTTPError as error:
        return None, f"The AI service could not be checked ({type(error).__name__})"
    if response.is_success:
        return None, ""
    try:
        reason = str(response.json()["error"]["message"])
    except (ValueError, KeyError, TypeError):
        reason = "no reason given"
    reason = f"HTTP {response.status_code}: {' '.join(reason.split())[:300]}"
    if response.status_code == 402 or USAGE_LIMIT.search(reason):
        return "ai_usage_limit", reason
    if response.status_code in (401, 403):
        return "ai_error", reason
    return None, f"The AI service check was inconclusive ({reason})"


def write_output(name, value):
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as output:
            output.write(f"{name}={value}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--cutoff", default="")
    parser.add_argument(
        "--isolated", action="store_true", help="Preview; ignore delivery checkpoint"
    )
    args = parser.parse_args()
    if not args.isolated:
        config = load_config(args.config)
        state = StateStore(
            os.environ["GITHUB_REPOSITORY"],
            config.get("state_branch", "briefing-state"),
            config["channel"],
        ).read()
        now = datetime.now(timezone.utc)
        if already_arrived(config, state, now, args.cutoff):
            # A second run for this date must not apologize for a missing briefing.
            write_output("already_arrived", "true")
        if not needs_model(config, state, now, args.cutoff):
            print("No new draft is needed, so the AI service was not checked")
            return
    category, reason = probe(os.environ["ANTHROPIC_API_KEY"])
    if category:
        write_output("failure_category", category)
        print(f"::error::The AI service refused this key. {reason}")
        raise SystemExit(1)
    print(f"::warning::{reason}" if reason else "The AI key works and has budget")


if __name__ == "__main__":
    main()
