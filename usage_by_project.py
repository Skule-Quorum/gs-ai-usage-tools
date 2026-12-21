"""Report Claude Code token usage (and optionally estimated cost) per project.

Reads every session transcript under ~/.claude/projects/**/*.jsonl. Each top-level
folder there is one project: the working directory with its path separators
replaced, e.g. c--git-ClaudeTools. Subagent transcripts in subfolders count toward
the project they sit in.

For each assistant message that carries a `usage` block it counts input, output,
cache-read and cache-write tokens. A response can appear on several lines and in
several files (for example a resumed session), so messages are counted once per
(message id, requestId).

Output, in order:
  1. One row per project: messages, input, output, cache_read and cache_write,
     sorted by input + output + cache_write.
  2. Tokens per project and model.
  3. The last 14 active days per project (messages / output tokens).
  4. With --by-client: usage per project and client (claude-vscode, cli,
     claude-desktop ...), taken from each session's `entrypoint` tag. Add --pivot
     for a project x client grid.
  5. With --cost: estimated USD per project, per model and per day at the list
     prices in PRICES. Models not in PRICES count as $0 and are listed at the end.

It also writes claude-usage-<today>.json (or --out FILE) for all projects: the same
file as the claude-usage-export skill (see usage_export.py), with days in --tz and
prices from stats-app/config/prices.json. --no-json skips it.

Days are bucketed in UTC unless --tz says otherwise.

Examples:
  python usage_by_project.py
  python usage_by_project.py --cost --tz local
  python usage_by_project.py --group "cedar=c--git-cedar-creek*" --by-client --pivot
"""
import json, sys, glob, os, argparse, fnmatch
from collections import defaultdict
ap = argparse.ArgumentParser(description="Claude Code token usage per project")
ap.add_argument("--group", action="append", default=[], metavar="NAME=PATTERN[,PATTERN...]",
    help="merge project dirs whose name matches a glob (case-insensitive) into NAME, e.g. --group 'cedar=c--git-cedar-creek*'. Repeatable.")
ap.add_argument("--by-client", action="store_true",
    help="also split totals by client (claude-vscode, cli, claude-desktop...) using each session's entrypoint tag")
ap.add_argument("--group-client", action="append", default=[], metavar="NAME=PATTERN[,PATTERN...]",
    help="merge clients into NAME in the --by-client table, e.g. --group-client 'gui=claude-vscode,claude-desktop'. Repeatable.")
ap.add_argument("--pivot", action="store_true",
    help="with --by-client: show one row per project and one column per client (tokens = in+out+cache_write) instead of a long table")
ap.add_argument("--cost", action="store_true",
    help="also print estimated USD cost per project and per model (list prices, see PRICES)")
ap.add_argument("--tz", default="UTC", metavar="TZ",
    help="timezone for bucketing days: 'UTC' (default), 'local' (this machine's timezone), "
         "a fixed offset like '+1' or '--tz=-05:30' (negative offsets need the '=' form), "
         "or an IANA name like 'Europe/Oslo' (needs 'pip install tzdata' on Windows)")
ap.add_argument("--out", metavar="FILE",
    help="JSON file to write (default: claude-usage-<today>.json in the current folder)")
ap.add_argument("--no-json", action="store_true", help="do not write the JSON file")
args = ap.parse_args()
from datetime import datetime, timedelta, timezone
def parse_tz(s):
    if s.upper() == "UTC": return timezone.utc
    if s.lower() == "local": return datetime.now().astimezone().tzinfo
    if s[0] in "+-":
        h, _, mnt = s[1:].partition(":")
        off = timedelta(hours=int(h), minutes=int(mnt or 0))
        return timezone(off if s[0] == "+" else -off)
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(s)
    except Exception as e:
        ap.error(f"unknown --tz '{s}' ({e}); on Windows IANA names need 'pip install tzdata', or use 'local' / '+1'")
TZ = parse_tz(args.tz)
def to_day(ts):
    if not ts: return ""
    try: return datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).astimezone(TZ).strftime("%Y-%m-%d")
    except ValueError: return ts[:10]
# USD per 1M tokens: (input, output, cache_read, cache_write_5m, cache_write_1h)
# input/output/cache_read from Anthropic model table (cached 2026-11-03); cache writes assume
# 1.25x (5m) and 2x (1h) input; haiku cache_read (0.1x input) is an assumption.
PRICES = {
    "claude-opus-5-5":   (4.00, 20.00, 0.20, 5.00, 8.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50, 4.00),
    "claude-haiku-5-5":  (0.10, 0.50, 0.01, 0.125, 0.20),
    "claude-fable-5-2":  (8.00, 40.00, 0.20, 10.00, 16.00),
}
unpriced = set()
def msg_cost(model, u):
    p = PRICES.get(model)
    if not p:
        unpriced.add(model); return 0.0
    cc = u.get("cache_creation") or {}
    w1h = cc.get("ephemeral_1h_input_tokens", 0)
    w5m = u.get("cache_creation_input_tokens", 0) - w1h
    return (u.get("input_tokens",0)*p[0] + u.get("output_tokens",0)*p[1] +
            u.get("cache_read_input_tokens",0)*p[2] + w5m*p[3] + w1h*p[4]) / 1e6
cost_proj = defaultdict(float)
cost_model = defaultdict(float)
cost_day = defaultdict(float)
cgroups = []
for g in args.group_client:
    name, _, pats = g.partition("=")
    cgroups.append((name, [x.strip().lower() for x in pats.split(",") if x.strip()]))
def client_name(c):
    for name, pats in cgroups:
        if any(fnmatch.fnmatch(c.lower(), x) for x in pats): return name
    return c
groups = []
for g in args.group:
    name, _, pats = g.partition("=")
    groups.append((name, [x.strip().lower() for x in pats.split(",") if x.strip()]))
def project_name(d):
    for name, pats in groups:
        if any(fnmatch.fnmatch(d.lower(), x) for x in pats): return name
    return d
root = os.environ.get("CLAUDE_PROJECTS_DIR") or os.path.expanduser("~/.claude/projects")
seen = set()
files = glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)
entry = {}  # sessionId -> entrypoint (only some lines carry it, so resolve per session)
if args.by_client:
    for path in files:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"entrypoint"' not in line: continue
                try: d = json.loads(line)
                except Exception: continue
                if d.get("entrypoint") and d.get("sessionId"): entry.setdefault(d["sessionId"], d["entrypoint"])
byclient = defaultdict(lambda: defaultdict(int))
agg = defaultdict(lambda: defaultdict(int))  # (project) -> counters
bymodel = defaultdict(lambda: defaultdict(int))
days = defaultdict(lambda: defaultdict(int))
for path in files:
    proj = project_name(os.path.relpath(path, root).split(os.sep)[0])
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"usage"' not in line: continue
            try: d = json.loads(line)
            except Exception: continue
            m = d.get("message") or {}
            u = m.get("usage")
            if not u or m.get("role") != "assistant": continue
            key = (m.get("id"), d.get("requestId"))
            if m.get("id") and key in seen: continue
            seen.add(key)
            c = {"in": u.get("input_tokens",0), "out": u.get("output_tokens",0),
                 "cache_read": u.get("cache_read_input_tokens",0),
                 "cache_write": u.get("cache_creation_input_tokens",0), "msgs": 1}
            day = to_day(d.get("timestamp"))
            if args.cost:
                mc = msg_cost(m.get("model"), u)
                cost_proj[proj] += mc; cost_model[(proj, m.get("model"))] += mc; cost_day[day] += mc
            for k,v in c.items():
                if args.by_client: byclient[(proj, client_name(entry.get(d.get("sessionId")) or "unknown"))][k]+=v
                agg[proj][k]+=v; bymodel[(proj,m.get("model"))][k]+=v; days[(proj,day)][k]+=v
def fmt(n): return f"{n:,}"
print(f"{'project':32}{'msgs':>9}{'input':>12}{'output':>12}{'cache_read':>16}{'cache_write':>14}")
for p,c in sorted(agg.items(), key=lambda x:-(x[1]['in']+x[1]['out']+x[1]['cache_write'])):
    print(f"{p:32}{fmt(c['msgs']):>9}{fmt(c['in']):>12}{fmt(c['out']):>12}{fmt(c['cache_read']):>16}{fmt(c['cache_write']):>14}")
print("\nBy project and model (input+output+cache_write, excl. cache reads):")
for (p,mo),c in sorted(bymodel.items()):
    print(f"  {p:30} {str(mo):24} msgs={fmt(c['msgs']):>7} billed-ish tokens={fmt(c['in']+c['out']+c['cache_write'])}")
print("\nLast 14 active days per project (msgs / output tokens):")
for p in agg:
    ds = sorted(k for k in days if k[0]==p)[-14:]
    print(f"  {p}: " + ", ".join(f"{k[1][5:]}:{days[k]['msgs']}/{fmt(days[k]['out'])}" for k in ds))
if args.by_client:
    tok = lambda c: c['in'] + c['out'] + c['cache_write']
    if args.pivot:
        print("\nBy project x client (tokens = input+output+cache_write):")
        clients = sorted({cl for _, cl in byclient})
        projs = sorted({p for p, _ in byclient}, key=lambda p: -sum(tok(c) for (pp, _), c in byclient.items() if pp == p))
        print(f"  {'project':30}" + "".join(f"{cl:>16}" for cl in clients) + f"{'total':>16}")
        for p in projs:
            vals = [tok(byclient[(p, cl)]) if (p, cl) in byclient else 0 for cl in clients]
            print(f"  {p:30}" + "".join(f"{(fmt(v) if v else '-'):>16}" for v in vals) + f"{fmt(sum(vals)):>16}")
        totals = [sum(tok(c) for (_, cc), c in byclient.items() if cc == cl) for cl in clients]
        print(f"  {'TOTAL':30}" + "".join(f"{fmt(v):>16}" for v in totals) + f"{fmt(sum(totals)):>16}")
    else:
        print("\nBy project and client:")
        print(f"  {'project':30} {'client':16}{'msgs':>8}{'output':>12}{'in+out+cache_write':>22}")
        for (p,cl),c in sorted(byclient.items()):
            print(f"  {p:30} {cl:16}{fmt(c['msgs']):>8}{fmt(c['out']):>12}{fmt(tok(c)):>22}")
if args.cost:
    print("\nEstimated cost (USD, list prices):")
    for p, c in sorted(cost_proj.items(), key=lambda x: -x[1]):
        print(f"  {p:30} ${c:>10,.2f}")
        for (pp, mo), mc in sorted(cost_model.items()):
            if pp == p and mc: print(f"      {str(mo):26} ${mc:>10,.2f}")
    print(f"  {'TOTAL':30} ${sum(cost_proj.values()):>10,.2f}")
    print(f"\nEstimated cost per day (USD, days in {args.tz}):")
    for dd, c in sorted(cost_day.items()):
        print(f"  {dd or '(no timestamp)':30} ${c:>10,.2f}")
    if unpriced: print(f"  (no price for: {', '.join(map(str, unpriced))} - counted as $0)")
if not args.no_json:
    import usage_export as ux
    projects = ux.list_projects(root)
    records, jseen, jentry, uses = [], set(), {}, {}
    for p in projects:
        for path in glob.glob(os.path.join(root, p["dir"], "**", "*.jsonl"), recursive=True):
            try: ux.parse_file(path, p["dir"], records, jseen, jentry, uses)
            except OSError as e: print(f"warning: skipped {path}: {e}", file=sys.stderr)
    jprices, factor = ux.load_prices(ux.DEFAULT_PRICES)
    tzname = getattr(TZ, "key", None) or datetime.now(TZ).tzname()
    result = ux.build(records, jentry, uses, projects, jprices, factor, TZ, tzname, None, None)
    out = args.out or f"claude-usage-{datetime.now(TZ).date().isoformat()}.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    t = result["totals"]
    print(f"\nWrote {os.path.abspath(out)}: {len(projects)} projects, {t['requests']:,} requests, "
          f"estimated ${t['cost_usd']:,.2f}")
