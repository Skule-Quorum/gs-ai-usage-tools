# AI usage tools

Tools for tracking Claude Code usage and estimated cost on your own computer.
They only read the session logs Claude Code keeps under `~/.claude/projects`:
token counts, model names, timestamps and plain skill, tool and agent names.
Prompts, replies and tool inputs are never read.

Nothing is sent anywhere. Everything runs locally.

| Tool | What it does |
|------|--------------|
| [`stats-app/`](stats-app/) | Dashboard in Docker with usage and cost per day, model, project, client, skill, plugin, MCP tool and agent type |
| [`usage_by_project.py`](usage_by_project.py) | Command-line report of tokens (and optionally cost) per project, model, day and client, and a JSON export for all projects |
| [`usage_export.py`](usage_export.py) | JSON export of usage and cost for the projects and period you choose |
| [`Set-ClaudeRetention.ps1`](Set-ClaudeRetention.ps1) | Makes Claude Code keep its session logs longer, so there is more history to report on |

Run the Python scripts in your own terminal. Claude Code may block itself from
reading `~/.claude/projects`, so asking Claude to run them may fail.

## stats-app

A small web dashboard (FastAPI, Docker) at http://localhost:8088, bound to
localhost only. It shows Claude Code usage and estimated cost, and the same
logs costed by [ccusage](https://github.com/ryoppippi/ccusage) for comparison.
Usage is also stored in a local database, so history survives after Claude
Code deletes old logs.

```
cd stats-app
docker compose up -d --build
```

See [stats-app/README.md](stats-app/README.md) for settings and how to add a
statistic.

## usage_by_project.py

Prints tables per project: messages and tokens, tokens per model, the last 14
active days, and optionally usage per client (`--by-client`, `--pivot`) and
estimated cost (`--cost`). It also writes `claude-usage-<date>.json` for all
projects, in the same format as `usage_export.py`.

```
python usage_by_project.py --cost --tz local
python usage_by_project.py --no-json                         # tables only
python usage_by_project.py --group "web=C--git-web*" --by-client --pivot
```

Days are in UTC unless `--tz` says otherwise (`local`, `+1`, or an IANA name
such as `Europe/Oslo`; on Windows IANA names need `pip install tzdata`).

## usage_export.py

Writes one JSON file with totals and lists ranked by cost: per project, model,
client, day, skill, plugin, MCP tool and agent type, plus project × model ×
client detail. Without `--projects` it lists your projects and asks.

```
python usage_export.py --list
python usage_export.py --projects all --days 30 --out usage.json
python usage_export.py --projects 1,3-5 --start 2026-12-01 --end 2026-12-15 --tz Europe/Oslo
```

Skill, plugin, MCP tool and agent costs overlap (a request counts toward every
tag it has), so don't add them up.

## Set-ClaudeRetention.ps1

Claude Code deletes session logs after 30 days by default. This script sets
`cleanupPeriodDays` in `~/.claude/settings.json` (default 180), after backing
the file up. It changes only that key, and does nothing if the value is already
as high. Logs that are already deleted can't be recovered.

```
.\Set-ClaudeRetention.ps1 -DryRun
.\Set-ClaudeRetention.ps1
.\Set-ClaudeRetention.ps1 -Days 365
```

## Prices and estimated bill

Costs are estimates at API list prices, from
[`stats-app/config/prices.json`](stats-app/config/prices.json) (USD per
million tokens per model). `_billing_factor` scales the estimate to what you
are actually billed: set it to billed Claude Code spend divided by the
estimate for the same period. Models without a price count as $0 and are
listed in the output. The text tables of `usage_by_project.py --cost` use the
prices built into that script.

## Requirements

- Python 3.9 or later; the scripts use only the standard library.
- Docker (Rancher Desktop works) for stats-app.
- Windows PowerShell 5.1 or PowerShell 7 for the retention script.
