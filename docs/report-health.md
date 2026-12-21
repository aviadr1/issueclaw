# When a report does not arrive

People who expect a scheduled report should not have to guess what happened to
it. If it does not arrive, its own Slack channel gets one short apology that says
why, as far as we know, and links to the run.

Two callers share that promise:

- The pipeline runs `apologize` when it knows it has failed.
- The watchdog runs `check` for everything else: a run that never started, hung,
  crashed early or could not get a runner.

Whoever comes first posts. The other finds the message and stays quiet, so a
report gets one apology per local date. If both look in the same second, neither
can see the other's message. Slack then has to drop the repeat itself, which it
does not document, so schedule the watchdog well after the pipeline normally ends.

Both are in `src/issueclaw/report_health.py`. It needs Python 3.10 or newer and no
packages, so it still works when installing packages is what broke.

## Set up the watchdog

Describe the reports in the calling repository, for example in
`.github/report-health.json`:

```json
{
  "timezone": "Europe/Paris",
  "reports": [
    {
      "name": "Daily briefing",
      "channel": "C0EXAMPLE1",
      "weekdays": [0, 1, 2, 3, 4],
      "due": "12:00",
      "evidence": {
        "kind": "state",
        "branch": "briefing-state",
        "path": "briefings/C0EXAMPLE1.json",
        "workflow": "daily-briefing.yaml"
      }
    },
    {
      "name": "Weekly report",
      "channel": "C0EXAMPLE2",
      "weekdays": [4],
      "due": "19:00",
      "skip_dates": ["2027-01-01"],
      "evidence": {"kind": "job", "workflow": "weekly.yaml", "job": "post-to-slack"}
    }
  ]
}
```

Then call the workflow a little after each due time:

```yaml
jobs:
  check:
    permissions:
      actions: read
      contents: read
    uses: aviadr1/issueclaw/.github/workflows/report-health.yml@<commit-sha>
    with:
      config: .github/report-health.json
      tooling-ref: <commit-sha>
    secrets:
      SLACK_BOT_TOKEN: ${{ secrets.SLACK_BOT_TOKEN }}
```

`runner` is optional and takes any runner label. Pick a different kind from the
one your reports use. When their runners are unavailable, a watchdog on the same
runners goes silent too.

| Field | Meaning |
| --- | --- |
| `name` | Shown in the message. Pass the same name to `apologize --report`, or the two callers will not recognize each other's apology |
| `weekdays` | Monday is 0 |
| `due` | Local time in `timezone`. Clock changes are handled |
| `skip_dates` | Optional local dates without a report. Can also be set once, next to `timezone`, for all reports |

A check only covers today's reports whose due time has passed. GitHub can start
scheduled workflows late, so leave room before midnight, or schedule a second
check. Extra checks never repeat an apology.

## How delivery is decided

**`state`** reads `last_cutoff` from a JSON file on a branch. The report is
delivered if that falls on today's local date or later. What the run concluded
does not matter. `workflow` is optional and only makes the message more precise.
Without it, a slow run is described as a failed one.

**`job`** looks at runs of `workflow` created today, scheduled or manual, and
needs one in which `job` succeeded. An earlier attempt of the same run counts.

GitHub shows a job inside a reusable workflow as `caller / job`. `job` matches the
full name, or the whole last part or parts of it: `post` matches `daily / post`,
but not `repost` or `post / verify`. If it matches two different jobs, the check
fails and asks for the full name. It also fails if a successful run has no such
job, because that usually means a misspelled name.

A report that has not been delivered is described by what its run is doing:

| Run | Message |
| --- | --- |
| A job is running, or has waited less than 30 minutes for a runner | Running late |
| Nothing has moved for 30 minutes | Stuck waiting for a machine |
| No run, or it ended before any step ran | Never started |
| Ended after doing some work | Something went wrong |

The watchdog cannot tell which job of a `state` report matters. If publishing has
failed and another job is still running, it says "running late".

A "running late" message is that day's one message. If the run fails afterwards,
nothing more is posted, so the text does not promise that the report will come.

The check exits with an error if it could not work out a report's status or could
not post. It still checks the other reports first.

## If Slack is unreliable

Each apology carries a hidden key, `report-failure/<report>/<date>`. Before
posting, the script looks for that key in the channel's history. The bot needs
`chat:write` and the matching history scope (`channels:history`, or
`groups:history` for private channels).

- If history cannot be read, it posts anyway. An unexplained gap is worse than a
  possible duplicate.
- If a post gets no clear answer, it looks again and only repeats the post when
  the first one is not there. If it cannot look, it stops with an error.
- If Slack asks it to wait, it waits, up to 90 seconds at a time.

Try it without posting:

```sh
python src/issueclaw/report_health.py apologize --channel C0EXAMPLE1 \
  --report "Daily briefing" --date 2026-12-22 --run-url https://example.com/run \
  --category ai_usage_limit --dry-run
```

`SLACK_API_URL` and `GITHUB_API_URL` point the script at stand-in servers in tests.

## Check that Slack still works the way we need

Slack sometimes answers `ok` and does nothing. `slack-canary.yml` tries each
feature in a test channel, reads the result back, and lists what works on the run
page:

```yaml
jobs:
  canary:
    permissions:
      contents: read
    uses: aviadr1/issueclaw/.github/workflows/slack-canary.yml@<commit-sha>
    with:
      channel: <ID of a test channel the bot is in>
      config: .github/report-health.json
      tooling-ref: <commit-sha>
    secrets:
      SLACK_BOT_TOKEN: ${{ secrets.SLACK_BOT_TOKEN }}
```

It refuses to run in a channel listed in `config`, or if it cannot read `config`.
It deletes the messages, file and Canvas it made, and names anything it could not
delete. Until then they are visible in the channel, so use one nobody relies on. The
bot's private conversation with you works too: its ID starts with `D`.

The run page says how long it took before a new message could be found. A time sent to
Slack may have at most six decimals: with a seventh, Slack answers `ok` and finds
nothing.

Failing to post a message or create a Canvas fails the run. Everything else is a
warning. It tries five ways to show a Canvas card on a message:

| Way | Why try it |
| --- | --- |
| `chat.update` with `file_ids` | What the briefing does today |
| A link in `text`, with previews on | Slack's usual way to preview a link |
| A link in `markdown_text`, with previews on | The smallest change to the briefing |
| A bare link, with previews on | Shows whether link text is what prevents a preview |
| `files.completeUploadExternal` | Documented only for new uploads; one try settles it |

It also attaches an ordinary file with `chat.update`. If that works and the Canvas
does not, the problem is specific to Canvases.
