"""Claude Code usage and estimated cost, read from ~/.claude/projects/**/*.jsonl."""
import glob
import json
import os
import re
import sqlite3
import threading
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

ROOT = os.environ.get("CLAUDE_PROJECTS_DIR", os.path.expanduser("~/.claude/projects"))
PRICES_FILE = os.environ.get("PRICES_FILE", "/config/prices.json")
DEFAULT_TZ = os.environ.get("DEFAULT_TZ", "UTC")
DB_FILE = os.environ.get("USAGE_DB", "/data/usage.db")

# Colour slot per model family: fixed by entity so a filter never repaints a model.
FAMILY_SLOTS = {"opus": 1, "sonnet": 2, "haiku": 3, "fable": 4, "mythos": 5}


def _slot(model: str) -> int:
    for fam, slot in FAMILY_SLOTS.items():
        if fam in model:
            return slot
    return 7  # anything else: violet


# Cost by skill, plugin, MCP tool and agent type, from the name tags Claude Code puts on each API call.
# Only plain names are kept; anything else in a tag is dropped. Tool inputs and results are never read,
# except the skill name of a Skill call.
DIMENSIONS = (("skill", "skill"), ("plugin", "plugin"), ("mcp", "MCP tool"), ("agent", "agent type"))
_NAME = re.compile(r"^[A-Za-z0-9_.:@/+\- ]{1,100}$")


def _name(v):
    return v if isinstance(v, str) and _NAME.match(v) else None


def _server(raw: str) -> str:
    # "plugin:acme:acme-mcp-server", "plugin_acme_acme-mcp-server" and "Acme MCP Server" are all "acme-mcp-server".
    s = re.sub(r"^plugin[:_][^:_]+[:_]", "", raw).lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def _tags(d):
    """The call's names per dimension. An MCP tag needs both a server and a tool."""
    tags = {}
    for dim, field in (("skill", "attributionSkill"), ("plugin", "attributionPlugin"), ("agent", "attributionAgent")):
        v = _name(d.get(field))
        if v:
            tags[dim] = v
    server, tool = _name(d.get("attributionMcpServer")), _name(d.get("attributionMcpTool"))
    if server and tool and _server(server):
        tags["mcp"] = f"{_server(server)}/{tool}"
    return tags


def _uses(content):
    """Skill and MCP tool calls in a message, as (dimension, name, tool_use id); each also counts for its plugin."""
    out = []
    for b in content if isinstance(content, list) else ():
        if not isinstance(b, dict) or b.get("type") != "tool_use" or not isinstance(b.get("id"), str):
            continue
        name, uid = b.get("name"), b["id"]
        if name == "Skill":
            skill = _name((b.get("input") or {}).get("skill") if isinstance(b.get("input"), dict) else None)
            if skill:
                out.append(("skill", skill, uid))
                if ":" in skill and _name(skill.split(":", 1)[0]):
                    out.append(("plugin", skill.split(":", 1)[0], uid))
            continue
        m = re.match(r"^mcp__(.+?)__(.+)$", name or "")
        if m and _server(m[1]) and _name(m[2]):
            out.append(("mcp", f"{_server(m[1])}/{m[2]}", uid))
            p = re.match(r"^plugin_([^_]+)_", m[1])
            if p and _name(p[1]):
                out.append(("plugin", p[1], uid))
    return out


def _project_label(d: str) -> str:
    # "c--git-cedar-creek" -> "cedar-creek", "C--Users-x-AppData-Local-Temp" -> "Users-x-AppData-Local-Temp"
    return re.sub(r"^[A-Za-z]--(git-)?", "", d) or d


class _LogCache:
    """Parses each .jsonl once, re-parses only files whose mtime/size changed, and keeps every request in SQLite."""

    def __init__(self):
        self.files = {}  # path -> (mtime, size, records, entrypoints, uses)
        self.lock = threading.Lock()
        self.store = _UsageStore(DB_FILE)
        self.rows = None  # what the database holds, reloaded after each write

    @staticmethod
    def _parse(path, project):
        recs, eps, uses = [], {}, []
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"usage"' not in line and '"entrypoint"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                sid = d.get("sessionId")
                if d.get("entrypoint") and sid:
                    eps.setdefault(sid, d["entrypoint"])
                m = d.get("message") or {}
                u = m.get("usage")
                if not u or m.get("role") != "assistant" or m.get("model") == "<synthetic>":
                    continue
                # One API call can span several lines (one per content block), so tool calls are
                # collected from every line and de-duplicated by tool_use id, not by API call.
                for dim, name, uid in _uses(m.get("content")):
                    uses.append((d.get("timestamp") or "", dim, name, uid))
                tags = _tags(d)
                cc = u.get("cache_creation") or {}
                w = u.get("cache_creation_input_tokens", 0) or 0
                w1h = min(cc.get("ephemeral_1h_input_tokens", 0) or 0, w)
                recs.append({
                    "key": (m.get("id"), d.get("requestId")) if m.get("id") else None,
                    "ts": d.get("timestamp") or "",
                    "session": sid,
                    "project": project,
                    "model": m.get("model") or "unknown",
                    "in": u.get("input_tokens", 0) or 0,
                    "out": u.get("output_tokens", 0) or 0,
                    "read": u.get("cache_read_input_tokens", 0) or 0,
                    "w5m": w - w1h,
                    "w1h": w1h,
                    "tags": tags,
                    # A subagent run, counted once per agentId as a use of its agent type.
                    "agent_run": d.get("agentId") if "agent" in tags and isinstance(d.get("agentId"), str) else None,
                })
        return recs, eps, uses

    def load(self):
        """Parses changed log files, stores their requests in the database, and returns everything stored.

        Returns (records, entrypoint per session, tool uses, stats) where stats counts what is kept
        only in the database because its log file is gone.
        """
        with self.lock:
            paths = glob.glob(os.path.join(ROOT, "**", "*.jsonl"), recursive=True)
            live = set(paths)
            for p in list(self.files):
                if p not in live:
                    del self.files[p]
            changed = []
            for p in paths:
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                cached = self.files.get(p)
                if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
                    continue
                project = os.path.relpath(p, ROOT).split(os.sep)[0]
                try:
                    recs, eps, uses = self._parse(p, project)
                except OSError:
                    continue
                self.files[p] = (st.st_mtime, st.st_size, recs, eps, uses)
                changed.append((recs, eps, uses))
            if changed or self.rows is None:
                self.store.save(changed)
                self.rows = self.store.load()
            records, entry, all_uses = self.rows
            on_disk = {_key(r) for f in self.files.values() for r in f[2]}
            gone = [r for r in records if r["dbkey"] not in on_disk]
            stats = {"stored": len(records), "gone": len(gone),
                     "gone_sessions": len({r["session"] for r in gone}),
                     "oldest": min((r["ts"] for r in records), default="")}
            return records, entry, all_uses, stats


def _key(r):
    """Database key of a request: the API message and request ids, or a fallback for lines without them."""
    if r["key"]:
        return f"{r['key'][0]}|{r['key'][1]}"
    return f"nokey|{r['project']}|{r['session']}|{r['ts']}|{r['model']}|{r['out']}"


class _UsageStore:
    """SQLite copy of every request ever parsed, so usage survives when Claude Code deletes old logs.

    Only the numbers and names the dashboard uses are stored; no prompts, replies or tool inputs.
    The first copy of a request wins, as in the parser, so stored and parsed totals stay identical.
    """

    def __init__(self, path):
        self.path = path
        self.db = None

    def _conn(self):
        if self.db is None:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            self.db = sqlite3.connect(self.path, check_same_thread=False)
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS requests (
                    key TEXT PRIMARY KEY, ts TEXT NOT NULL, session TEXT, project TEXT, model TEXT NOT NULL,
                    input INTEGER NOT NULL, output INTEGER NOT NULL, cache_read INTEGER NOT NULL,
                    cache_write_5m INTEGER NOT NULL, cache_write_1h INTEGER NOT NULL,
                    tags TEXT NOT NULL DEFAULT '{}', agent_run TEXT);
                CREATE INDEX IF NOT EXISTS requests_ts ON requests(ts);
                CREATE TABLE IF NOT EXISTS sessions (session TEXT PRIMARY KEY, entrypoint TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tool_uses (
                    dim TEXT NOT NULL, use_id TEXT NOT NULL, name TEXT NOT NULL, ts TEXT NOT NULL,
                    PRIMARY KEY (dim, use_id));
            """)
        return self.db

    def save(self, parsed):
        db = self._conn()
        with db:  # one transaction
            for recs, eps, uses in parsed:
                db.executemany("INSERT OR IGNORE INTO sessions VALUES (?, ?)", eps.items())
                db.executemany("INSERT OR IGNORE INTO tool_uses VALUES (?, ?, ?, ?)",
                               [(dim, uid, name, ts) for ts, dim, name, uid in uses])
                db.executemany("INSERT OR IGNORE INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                               [(_key(r), r["ts"], r["session"], r["project"], r["model"], r["in"], r["out"],
                                 r["read"], r["w5m"], r["w1h"], json.dumps(r["tags"]), r["agent_run"]) for r in recs])

    def load(self):
        db = self._conn()
        records = []
        for (k, ts, sid, proj, model, i, o, rd, w5, w1, tags, run) in db.execute(
                "SELECT key, ts, session, project, model, input, output, cache_read, cache_write_5m,"
                " cache_write_1h, tags, agent_run FROM requests ORDER BY ts"):
            records.append({"dbkey": k, "key": None if k.startswith("nokey|") else tuple(k.split("|", 1)),
                            "ts": ts, "session": sid, "project": proj, "model": model, "in": i, "out": o,
                            "read": rd, "w5m": w5, "w1h": w1, "tags": json.loads(tags), "agent_run": run})
        entry = dict(db.execute("SELECT session, entrypoint FROM sessions"))
        uses = [(ts, dim, name, uid) for dim, uid, name, ts in db.execute("SELECT dim, use_id, name, ts FROM tool_uses")]
        return records, entry, uses


def _load_prices():
    """Returns (prices per model, billing factor). The factor scales list-price cost to the billed cost."""
    try:
        with open(PRICES_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}, 1.0
    try:
        factor = float(raw.get("_billing_factor", 1.0))
    except (TypeError, ValueError):
        factor = 1.0
    return {k: v for k, v in raw.items() if not k.startswith("_")}, factor


def _cost(r, p):
    return (r["in"] * p.get("input", 0) + r["out"] * p.get("output", 0)
            + r["read"] * p.get("cache_read", 0) + r["w5m"] * p.get("cache_write_5m", 0)
            + r["w1h"] * p.get("cache_write_1h", 0)) / 1e6


def _resolve_tz(name):
    try:
        return ZoneInfo(name), name
    except Exception:
        return ZoneInfo("UTC"), "UTC"


class ClaudeUsage:
    id = "claude-usage"
    title = "Claude Code usage"
    description = "Tokens and estimated cost from local Claude Code session logs"
    group = "AI tools"

    def __init__(self):
        self.cache = _LogCache()

    def compute(self, params):
        tz, tzname = _resolve_tz(params.get("tz") or DEFAULT_TZ)
        try:
            days = max(0, int(params.get("days", 30)))
        except ValueError:
            days = 30
        records, entry, uses, stored = self.cache.load()
        prices, factor = _load_prices()
        today = datetime.now(tz).date()
        # Window: `days` days starting at `start` (YYYY-MM-DD), or ending today when no start is given.
        # days=0 means all time; days=1 is a single day, bucketed by hour.
        try:
            start = date.fromisoformat(params.get("start") or "") if days else None
        except ValueError:
            start = None
        if days and not start:
            start = today - timedelta(days=days - 1)
        end = start + timedelta(days=days - 1) if days else today
        hourly = days == 1

        unpriced = set()
        day_model = defaultdict(float)
        by_project = defaultdict(lambda: [0.0, 0])
        by_client = defaultdict(lambda: [0.0, 0])
        table = defaultdict(lambda: defaultdict(float))
        tot = defaultdict(float)
        models = set()
        first_day = None
        # dimension -> name -> [cost, API calls, uses]; agent uses are distinct agentIds
        by_tag = {dim: defaultdict(lambda: [0.0, 0, 0]) for dim, _ in DIMENSIONS}
        agent_runs = defaultdict(set)

        def in_window(ts):
            try:
                local = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz)
            except ValueError:
                return None
            day = local.date()
            return None if (start and day < start) or day > end else local

        for ts, dim, name, _ in uses:
            if dim != "agent" and in_window(ts):
                by_tag[dim][name][2] += 1

        for r in records:
            local = in_window(r["ts"])
            if local is None:
                continue
            day = local.date()
            p = prices.get(r["model"])
            if p is None:
                unpriced.add(r["model"])
            c = _cost(r, p) if p else 0.0
            client = entry.get(r["session"], "unknown")
            proj = _project_label(r["project"])
            models.add(r["model"])
            first_day = day if first_day is None or day < first_day else first_day
            day_model[(local.hour if hourly else day, r["model"])] += c
            by_project[proj][0] += c
            by_project[proj][1] += 1
            by_client[client][0] += c
            by_client[client][1] += 1
            row = table[(proj, r["model"], client)]
            for k in ("in", "out", "read", "w5m", "w1h"):
                row[k] += r[k]
                tot[k] += r[k]
            row["msgs"] += 1
            row["cost"] += c
            tot["msgs"] += 1
            tot["cost"] += c
            for dim, name in r["tags"].items():
                by_tag[dim][name][0] += c
                by_tag[dim][name][1] += 1
            if r["agent_run"]:
                agent_runs[r["tags"]["agent"]].add(r["agent_run"])

        for name, ids in agent_runs.items():
            by_tag["agent"][name][2] = len(ids)

        # Continuous day axis, zero-filled, so gaps read as gaps.
        if hourly:
            cats = list(range(24))
        else:
            cats = []
            d = start or first_day or today
            while d <= end:
                cats.append(d)
                d += timedelta(days=1)
        model_list = sorted(models, key=lambda m: (_slot(m), m))
        series = [{"name": m.replace("claude-", ""), "slot": _slot(m),
                   "values": [round(day_model.get((d, m), 0.0), 4) for d in cats]}
                  for m in model_list]

        day_totals = {d: sum(day_model.get((d, m), 0.0) for m in models) for d in cats}
        busiest = max(day_totals.items(), key=lambda kv: kv[1], default=(None, 0))
        inputs = tot["in"] + tot["read"] + tot["w5m"] + tot["w1h"]
        def dm(d):
            return f"{d.day:02d}. {d.strftime('%b')}"
        if not days:
            span = "all time"
        elif hourly:
            span = dm(start)
        elif end == today:
            span = f"last {days} days"
        else:
            span = f"{dm(start)} – {dm(end)}"

        tiles = [
            {"label": "Estimated cost", "value": round(tot["cost"], 2), "unit": "usd", "sub": f"{span}, list prices"},
        ]
        if factor != 1.0:
            tiles.append({"label": "Estimated bill", "value": round(tot["cost"] * factor, 2), "unit": "usd",
                          "sub": f"list × {factor:g}, from your billed usage"})
        tiles += [
            {"label": "Requests", "value": int(tot["msgs"]), "unit": "count", "sub": f"{len(by_project)} projects"},
            {"label": "Output tokens", "value": int(tot["out"]), "unit": "tokens"},
            {"label": "Cache hit rate", "value": round(tot["read"] / inputs, 4) if inputs else 0, "unit": "pct",
             "sub": "cache reads ÷ all input"},
            {"label": "Busiest hour" if hourly else "Busiest day",
             "value": (f"{busiest[0]:02d}:00" if hourly else f"{busiest[0].strftime('%a')} {dm(busiest[0])}") if busiest[1] else "–",
             "unit": "text",
             "sub": f"${busiest[1]:,.2f}" if busiest[1] else ""},
        ]

        def bar_rows(src):
            return [{"label": k, "value": round(v[0], 2), "detail": f"{v[1]:,} requests"}
                    for k, v in sorted(src.items(), key=lambda kv: -kv[1][0])]

        def tag_chart(dim, label, top=12):
            names = sorted(by_tag[dim].items(), key=lambda kv: (-kv[1][0], -kv[1][2], kv[0]))
            use_word = "run" if dim == "agent" else "call"
            rows = []
            for name, (c, n, u) in names[:top]:
                server, _, tool = name.partition("/") if dim == "mcp" else ("", "", name)
                share = f" · {c / tot['cost']:.0%} of cost" if tot["cost"] else ""
                rows.append({"label": tool, "value": round(c, 2),
                             "detail": (f"{server} · " if server else "")
                             + f"{u:,} {use_word}{'' if u == 1 else 's'} · {n:,} API requests{share}"})
            rest = names[top:]
            if rest:
                rows.append({"label": f"{len(rest)} more", "value": round(sum(v[0] for _, v in rest), 2),
                             "detail": f"{sum(v[1] for _, v in rest):,} API requests"})
            tagged = sum(v[0] for v in by_tag[dim].values())
            pct = f"{tagged / tot['cost']:.0%}" if tot["cost"] else "0%"
            return {"id": f"cost-by-{dim}", "title": f"Estimated cost by {label}", "type": "bar", "unit": "usd",
                    "subtitle": f"USD. {pct} of the cost is tagged with one; the rest is the main conversation",
                    "rows": rows}

        charts = [
            {"id": "cost-per-day", "title": "Estimated cost per hour" if hourly else "Estimated cost per day",
             "subtitle": f"USD by model, {'hours' if hourly else 'days'} in {tzname}",
             "type": "stacked-column", "unit": "usd", "series": series,
             # Hourly categories are "YYYY-MM-DDTHH"; the page labels them "HH:00".
             "categories": [f"{start.isoformat()}T{h:02d}" for h in cats] if hourly else [d.isoformat() for d in cats]},
            {"id": "cost-by-project", "title": "Estimated cost by project", "subtitle": "USD",
             "type": "bar", "unit": "usd", "rows": bar_rows(by_project)},
            {"id": "cost-by-client", "title": "Estimated cost by client", "subtitle": "USD, from each session's entrypoint",
             "type": "bar", "unit": "usd", "rows": bar_rows(by_client)},
        ]
        charts += [tag_chart(dim, label) for dim, label in DIMENSIONS]

        cols = [
            {"key": "project", "label": "Project"}, {"key": "model", "label": "Model"},
            {"key": "client", "label": "Client"}, {"key": "msgs", "label": "Requests", "unit": "count"},
            {"key": "in", "label": "Input", "unit": "tokens"}, {"key": "out", "label": "Output", "unit": "tokens"},
            {"key": "read", "label": "Cache read", "unit": "tokens"},
            {"key": "write", "label": "Cache write", "unit": "tokens"},
            {"key": "cost", "label": "Est. cost", "unit": "usd"},
        ]
        rows = [{"project": p, "model": m.replace("claude-", ""), "client": cl, "msgs": int(v["msgs"]),
                 "in": int(v["in"]), "out": int(v["out"]), "read": int(v["read"]),
                 "write": int(v["w5m"] + v["w1h"]), "cost": round(v["cost"], 2)}
                for (p, m, cl), v in sorted(table.items(), key=lambda kv: -kv[1]["cost"])]

        notes = ["Estimates at API list prices from prices.json. The claude.ai usage page can lag by a day or two."]
        if factor != 1.0:
            notes.append(f"Estimated bill = list-price estimate × {factor:g} (_billing_factor in prices.json), calibrated against the claude.ai usage page.")
        if unpriced:
            notes.append("No price for " + ", ".join(sorted(unpriced)) + "; counted as $0.")
        if stored["gone"]:
            notes.append(f"{stored['gone']:,} of {stored['stored']:,} stored requests ({stored['gone_sessions']} session{'' if stored['gone_sessions'] == 1 else 's'})"
                         " come from the usage database only; their log files have been deleted.")
        if not records:
            notes.append(f"No session logs found under {ROOT}. Check the volume mount.")

        return {"tiles": tiles, "charts": charts,
                "range": {"start": (start or (cats[0] if cats else today)).isoformat(),
                          "end": end.isoformat(), "today": today.isoformat()},
                "table": {"title": "Usage by project, model and client", "columns": cols, "rows": rows},
                "notes": notes, "tz": tzname, "generated": datetime.now(tz).strftime("%Y-%m-%d %H:%M")}
