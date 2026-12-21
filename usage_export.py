#!/usr/bin/env python3
"""Export Claude Code usage and estimated cost to a JSON file, for the projects you choose.

Reads the session logs under ~/.claude/projects/<project>/**/*.jsonl (the same data as the
stats-app "Claude Code usage" dashboard). Only token counts, model names, timestamps and
plain tool/skill/agent names are read; prompts, replies and tool inputs are not.

A copy of the claude-usage-export skill's script, with prices read from
stats-app/config/prices.json. usage_by_project.py imports it to write the same JSON
for all projects; keep the two copies in step.

Usage:
  python usage_export.py                       # list projects, pick interactively, write JSON
  python usage_export.py --list                # only list projects
  python usage_export.py --projects 1,3,ClaudeTools --days 30 --out usage.json
  python usage_export.py --projects all --start 2026-12-01 --end 2026-12-15
"""
import argparse
import glob
import json
import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.join(os.path.expanduser("~"), ".claude", "projects")
DEFAULT_PRICES = os.path.join(HERE, "stats-app", "config", "prices.json")
_NAME = re.compile(r"^[A-Za-z0-9_.:@/+\- ]{1,100}$")


# ---------- parsing (same rules as stats-app/app/sources/claude_usage.py) ----------

def _name(v):
    return v if isinstance(v, str) and _NAME.match(v) else None


def _server(raw):
    s = re.sub(r"^plugin[:_][^:_]+[:_]", "", raw).lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def _tags(d):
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
    out = []
    for b in content if isinstance(content, list) else ():
        if not isinstance(b, dict) or b.get("type") != "tool_use" or not isinstance(b.get("id"), str):
            continue
        name, uid = b.get("name"), b["id"]
        if name == "Skill":
            inp = b.get("input") if isinstance(b.get("input"), dict) else {}
            skill = _name(inp.get("skill"))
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


def parse_file(path, project, records, seen, entry, uses):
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
                entry.setdefault(sid, d["entrypoint"])
            m = d.get("message") or {}
            u = m.get("usage")
            if not isinstance(m, dict) or not u or m.get("role") != "assistant" or m.get("model") == "<synthetic>":
                continue
            for dim, name, uid in _uses(m.get("content")):
                uses.setdefault((dim, uid), (d.get("timestamp") or "", name))
            # One API call can span several lines; the first copy wins.
            key = (m.get("id"), d.get("requestId")) if m.get("id") else None
            if key:
                if key in seen:
                    continue
                seen.add(key)
            tags = _tags(d)
            cc = u.get("cache_creation") or {}
            w = u.get("cache_creation_input_tokens", 0) or 0
            w1h = min(cc.get("ephemeral_1h_input_tokens", 0) or 0, w)
            records.append({
                "ts": d.get("timestamp") or "", "session": sid, "project": project,
                "model": m.get("model") or "unknown",
                "in": u.get("input_tokens", 0) or 0, "out": u.get("output_tokens", 0) or 0,
                "read": u.get("cache_read_input_tokens", 0) or 0, "w5m": w - w1h, "w1h": w1h,
                "tags": tags,
                "agent_run": d.get("agentId") if "agent" in tags and isinstance(d.get("agentId"), str) else None,
            })


# ---------- projects ----------

def label(dirname):
    """'C--git-ClaudeTools' -> 'ClaudeTools'."""
    return re.sub(r"^[A-Za-z]--(git-)?", "", dirname) or dirname


def encode_path(p):
    """A filesystem path as Claude Code names its project folder: every non-alphanumeric becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(p))


def list_projects(root):
    out = []
    for d in sorted(os.listdir(root), key=str.lower) if os.path.isdir(root) else []:
        full = os.path.join(root, d)
        if not os.path.isdir(full):
            continue
        files = glob.glob(os.path.join(full, "**", "*.jsonl"), recursive=True)
        if not files:
            continue
        last = max(os.path.getmtime(f) for f in files)
        top = [f for f in files if os.path.dirname(f) == full]
        out.append({"dir": d, "label": label(d), "sessions": len(top), "files": len(files),
                    "last_active": datetime.fromtimestamp(last).strftime("%Y-%m-%d")})
    out.sort(key=lambda p: p["last_active"], reverse=True)
    for i, p in enumerate(out, 1):
        p["n"] = i
    return out


def print_projects(projects):
    w = max((len(p["label"]) for p in projects), default=10)
    print(f"{'#':>3}  {'Project':<{w}}  {'Sessions':>8}  Last active  Folder")
    for p in projects:
        print(f"{p['n']:>3}  {p['label']:<{w}}  {p['sessions']:>8}  {p['last_active']}   {p['dir']}")


def resolve(selection, projects):
    """Selection: 'all', or comma-separated numbers, ranges (2-5), labels, folder names or paths."""
    sel = selection.strip()
    if sel.lower() in ("all", "*"):
        return list(projects)
    chosen, missing = [], []
    for tok in (t.strip() for t in sel.split(",")):
        if not tok:
            continue
        hits = []
        if re.fullmatch(r"\d+(-\d+)?", tok):
            a, _, b = tok.partition("-")
            nums = set(range(int(a), int(b or a) + 1))
            hits = [p for p in projects if p["n"] in nums]
        else:
            low, enc = tok.lower(), encode_path(tok).lower() if re.search(r"[\\/:]", tok) else None
            hits = [p for p in projects if low in (p["dir"].lower(), p["label"].lower()) or p["dir"].lower() == enc]
            if not hits:  # partial match on the label
                hits = [p for p in projects if low in p["label"].lower()]
        if not hits:
            missing.append(tok)
        chosen += [p for p in hits if p not in chosen]
    if missing:
        sys.exit("No project matches: " + ", ".join(missing))
    return chosen


# ---------- aggregation ----------

def load_prices(path):
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        print(f"warning: cannot read prices from {path} ({e}); costs will be 0", file=sys.stderr)
        return {}, 1.0
    try:
        factor = float(raw.get("_billing_factor", 1.0))
    except (TypeError, ValueError):
        factor = 1.0
    return {k: v for k, v in raw.items() if not k.startswith("_")}, factor


def cost(r, p):
    return (r["in"] * p.get("input", 0) + r["out"] * p.get("output", 0) + r["read"] * p.get("cache_read", 0)
            + r["w5m"] * p.get("cache_write_5m", 0) + r["w1h"] * p.get("cache_write_1h", 0)) / 1e6


def tzinfo(name):
    if not name:
        return datetime.now().astimezone().tzinfo, datetime.now().astimezone().tzname()
    from zoneinfo import ZoneInfo
    return ZoneInfo(name), name


def build(records, entry, uses, chosen, prices, factor, tz, tzname, start, end):
    def local(ts):
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz)
        except ValueError:
            return None

    def inwin(dt):
        return dt is not None and (start is None or dt.date() >= start) and (end is None or dt.date() <= end)

    def bucket():
        return {"requests": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost_usd": 0.0}

    def add(b, r, c):
        b["requests"] += 1
        b["input"] += r["in"]
        b["output"] += r["out"]
        b["cache_read"] += r["read"]
        b["cache_write"] += r["w5m"] + r["w1h"]
        b["cost_usd"] += c

    tot = bucket()
    groups = {k: defaultdict(bucket) for k in ("project", "model", "client", "day")}
    detail = defaultdict(bucket)
    tagged = {dim: defaultdict(lambda: {"cost_usd": 0.0, "requests": 0, "uses": 0})
              for dim in ("skill", "plugin", "mcp", "agent")}
    runs = defaultdict(set)
    sessions = set()
    unpriced = set()
    first = last = None

    for r in records:
        dt = local(r["ts"])
        if not inwin(dt):
            continue
        p = prices.get(r["model"])
        if p is None:
            unpriced.add(r["model"])
        c = cost(r, p) if p else 0.0
        proj, client, day = label(r["project"]), entry.get(r["session"], "unknown"), dt.date().isoformat()
        sessions.add(r["session"])
        first = day if first is None or day < first else first
        last = day if last is None or day > last else last
        add(tot, r, c)
        for k, v in (("project", proj), ("model", r["model"]), ("client", client), ("day", day)):
            add(groups[k][v], r, c)
        add(detail[(proj, r["model"], client)], r, c)
        for dim, name in r["tags"].items():
            tagged[dim][name]["cost_usd"] += c
            tagged[dim][name]["requests"] += 1
        if r["agent_run"]:
            runs[r["tags"]["agent"]].add(r["agent_run"])
    for (dim, _), (ts, name) in uses.items():
        if dim != "agent" and inwin(local(ts)):
            tagged[dim][name]["uses"] += 1
    for name, ids in runs.items():
        tagged["agent"][name]["uses"] = len(ids)

    def rnd(b):
        b = dict(b)
        b["cost_usd"] = round(b["cost_usd"], 4)
        if factor != 1.0:
            b["estimated_bill_usd"] = round(b["cost_usd"] * factor, 4)
        return b

    def ranked(src, key):
        return [{key: k, **rnd(v)} for k, v in sorted(src.items(), key=lambda kv: -kv[1]["cost_usd"])]

    inputs = tot["input"] + tot["cache_read"] + tot["cache_write"]
    notes = ["Costs are estimates at API list prices from prices.json."]
    if factor != 1.0:
        notes.append(f"estimated_bill_usd = cost_usd x {factor:g} (_billing_factor in prices.json).")
    if unpriced:
        notes.append("No price for " + ", ".join(sorted(unpriced)) + "; counted as $0.")
    notes.append("Skill, plugin, MCP tool and agent costs overlap (a request counts toward every tag it has); "
                 "do not add them up.")

    return {
        "generated_at": datetime.now(tz).isoformat(timespec="seconds"),
        "timezone": tzname,
        "range": {"start": (start.isoformat() if start else first), "end": (end.isoformat() if end else last),
                  "first_activity": first, "last_activity": last},
        "projects_included": [{"label": p["label"], "folder": p["dir"]} for p in chosen],
        "billing_factor": factor,
        "totals": {**rnd(tot), "sessions": len(sessions),
                   "cache_hit_rate": round(tot["cache_read"] / inputs, 4) if inputs else 0},
        "by_project": ranked(groups["project"], "project"),
        "by_model": ranked(groups["model"], "model"),
        "by_client": ranked(groups["client"], "client"),
        "by_day": [{"day": k, **rnd(v)} for k, v in sorted(groups["day"].items())],
        "by_skill": ranked(tagged["skill"], "name"),
        "by_plugin": ranked(tagged["plugin"], "name"),
        "by_mcp_tool": ranked(tagged["mcp"], "name"),
        "by_agent_type": ranked(tagged["agent"], "name"),
        "detail": [{"project": p, "model": m, "client": cl, **rnd(v)}
                   for (p, m, cl), v in sorted(detail.items(), key=lambda kv: -kv[1]["cost_usd"])],
        "notes": notes,
    }


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list projects and exit")
    ap.add_argument("--projects", help="'all', or comma-separated numbers, ranges, names or paths; "
                                       "omit to choose interactively")
    ap.add_argument("--days", type=int, help="last N days including today (default: all time)")
    ap.add_argument("--start", help="first day, YYYY-MM-DD")
    ap.add_argument("--end", help="last day, YYYY-MM-DD (default: today)")
    ap.add_argument("--tz", help="IANA timezone for days, e.g. Europe/Oslo (default: this computer's)")
    ap.add_argument("--out", help="output file (default: claude-usage-<date>.json in the current folder)")
    ap.add_argument("--prices", default=DEFAULT_PRICES, help="prices.json (USD per 1M tokens per model)")
    ap.add_argument("--root", default=os.environ.get("CLAUDE_PROJECTS_DIR", DEFAULT_ROOT),
                    help="Claude projects folder (default: ~/.claude/projects)")
    a = ap.parse_args()

    projects = list_projects(a.root)
    if not projects:
        sys.exit(f"No session logs found under {a.root}")
    if a.list:
        print_projects(projects)
        return
    sel = a.projects
    if not sel:
        print_projects(projects)
        sel = input("\nProjects to include (numbers, ranges like 2-5, names, or 'all'): ")
    chosen = resolve(sel, projects)
    if not chosen:
        sys.exit("No projects chosen.")

    tz, tzname = tzinfo(a.tz)
    today = datetime.now(tz).date()
    try:
        end = date.fromisoformat(a.end) if a.end else (today if (a.days or a.start) else None)
        start = date.fromisoformat(a.start) if a.start else (today - timedelta(days=a.days - 1) if a.days else None)
    except ValueError as e:
        sys.exit(f"Bad date: {e}")

    records, seen, entry, uses = [], set(), {}, {}
    for p in chosen:
        for f in glob.glob(os.path.join(a.root, p["dir"], "**", "*.jsonl"), recursive=True):
            try:
                parse_file(f, p["dir"], records, seen, entry, uses)
            except OSError as e:
                print(f"warning: skipped {f}: {e}", file=sys.stderr)

    prices, factor = load_prices(a.prices)
    result = build(records, entry, uses, chosen, prices, factor, tz, tzname, start, end)
    out = a.out or f"claude-usage-{today.isoformat()}.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    t = result["totals"]
    print(f"\nWrote {os.path.abspath(out)}")
    print(f"{len(chosen)} project(s), {t['requests']:,} requests, {t['sessions']} session{'' if t['sessions'] == 1 else 's'}, "
          f"estimated ${t['cost_usd']:,.2f}"
          + (f" (bill ~${t['estimated_bill_usd']:,.2f})" if "estimated_bill_usd" in t else ""))


if __name__ == "__main__":
    main()
