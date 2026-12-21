# Usage stats

A small dashboard, run in Docker (Rancher Desktop works), that presents
statistics. The first statistic is Claude Code usage and estimated cost, read
from `~/.claude/projects/**/*.jsonl`.

## Run

```
docker compose up -d --build
```

Open http://localhost:8088. The port is bound to localhost only, because the
session logs are private.

| Variable      | Default                  | Purpose                                    |
|---------------|--------------------------|--------------------------------------------|
| `STATS_PORT`  | `8088`                   | Host port                                  |
| `CLAUDE_HOME` | `%USERPROFILE%\.claude`  | Where the Claude logs live (mounted read-only) |
| `DEFAULT_TZ`  | `Europe/Oslo`            | Timezone used if the browser sends none    |

Prices live in `config/prices.json`, which is mounted into the container.
Edit the file and press Refresh; no rebuild is needed.

The cost-by-skill, plugin, MCP tool and agent type charts use the name tags
Claude Code puts on each API call (`attributionSkill`, `attributionPlugin`,
`attributionMcpServer` + `attributionMcpTool`, `attributionAgent`). A call
counts in full toward every tag it has: a tool's cost is the request that
called it plus the requests that read its result. The dimensions overlap, so
don't add them up. "Calls" counts Skill and MCP tool calls by `tool_use` id;
for agent types it counts subagent runs (distinct `agentId`). Only plain
names are read; tool inputs and results are not, apart from a Skill call's
skill name. MCP server spellings are merged (`plugin:acme:acme-mcp-server`,
`Acme MCP Server` → `acme-mcp-server`).

## Add a statistic

1. Create `app/sources/<name>.py` with a class that has `id`, `title`,
   `description`, an optional `group` (the menu heading it is listed under)
   and `compute(params) -> dict`. The dict shape is documented
   in `app/sources/__init__.py`. Tiles, stacked-column charts, bar charts and
   a table are rendered generically.
2. Append an instance to `SOURCES` in `app/sources/__init__.py`.
3. If it reads new data, add a read-only volume in `docker-compose.yml`.
4. Run `docker compose up -d --build`. The new source appears in the left
   menu under its group, and opens at `http://localhost:8088/#/<id>`.

API: `GET /api/sources`, `GET /api/sources/{id}?days=30&tz=Europe/Oslo`, and
interactive docs at `/api/docs`.

For Claude Code usage, `days=1` shows a single day in hours, and `start=YYYY-MM-DD`
sets the first day of the window (default: the window ends today). In the page,
use ‹ › to step one period back or forward, the date box to pick a start date,
and Today to return to the period ending today.

Every request the Claude Code tab parses is also stored in `data/usage.db` (SQLite,
`USAGE_DB`), and the tab reads from there. Claude Code deletes session logs after 30 days
(`cleanupPeriodDays`), but their usage stays in the database; a note says how many
requests come from the database only. It holds token counts, model, timestamps, session,
project, entrypoint and skill/MCP/agent names, no prompts or replies. Back up `data/` to
keep the history; deleting `usage.db` rebuilds it from whatever logs remain.

**Claude Code (ccusage)** (`/api/sources/ccusage`) calculates the same logs with
[ccusage](https://github.com/ryoppippi/ccusage) (pinned to 20.1.1 in the Dockerfile,
run with `--offline` and telemetry off). It shows cost per day and model, the 5-hour
billing blocks, and a tile with the difference from the built-in estimate. It takes
the same `days`/`start`/`tz` parameters; the 1-day view shows 5-hour blocks, since
ccusage has no hourly report. To upgrade ccusage, change the version in the
Dockerfile and rebuild.

## Settings

Choices made in the app (the chosen statistic, date range and timezone) are
saved through `PUT /api/settings` to `data/settings.json`. The `data/` folder is a
writable volume, so settings survive rebuilds and apply in every browser.
Delete the file to go back to the defaults.
