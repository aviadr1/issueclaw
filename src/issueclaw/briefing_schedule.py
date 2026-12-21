"""Plan scheduled exceptions and early manual delivery before collecting evidence.

This entry point uses only the standard library so the reusable workflow can skip
a scheduled exception without installing reporting or model dependencies.
"""

import argparse
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING or __package__:
    from .briefing_config import load_config
else:
    from briefing_config import load_config


def plan(config, now, event, *, early=False):
    if early and event != "workflow_dispatch":
        raise ValueError("An early briefing requires a manual workflow dispatch")
    date = now.astimezone(ZoneInfo(config["timezone"])).date().isoformat()
    excluded = event == "schedule" and date in config.get("skip_scheduled_dates", [])
    return {
        "enabled": not excluded,
        "cutoff": now.astimezone(timezone.utc).isoformat() if early else "",
    }


def report_identity(config, now, cutoff=""):
    """Name the report a run is for, so a failure notice can say what is missing.

    The date is the report's own local date: the cutoff's when recovering an older
    window, otherwise the day the run started. Values stay on one line because they
    become workflow outputs.
    """
    moment = datetime.fromisoformat(cutoff) if cutoff else now
    if moment.tzinfo is None:
        raise ValueError("cutoff must be timezone-aware")
    return {
        "date": moment.astimezone(ZoneInfo(config["timezone"])).date().isoformat(),
        "channel": config.get("channel", ""),
        "title": " ".join(config.get("title", "Daily learning briefing").split()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--event", required=True)
    parser.add_argument("--early", action="store_true")
    parser.add_argument("--cutoff", default="")
    args = parser.parse_args()
    config = load_config(args.config)
    now = datetime.now(timezone.utc)
    result = plan(config, now, args.event, early=args.early)
    identity = report_identity(config, now, args.cutoff)
    print(f"enabled={str(result['enabled']).lower()}")
    print(f"cutoff={result['cutoff']}")
    for name, value in identity.items():
        print(f"{name}={value}")


if __name__ == "__main__":
    main()
