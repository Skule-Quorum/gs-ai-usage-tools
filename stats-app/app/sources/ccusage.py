"""Claude Code cost as calculated by ccusage (https://github.com/ryoppippi/ccusage), for comparison.

Runs the ccusage CLI bundled in the image against the same mounted logs, and reshapes its JSON
into the dashboard contract. ccusage has no hourly report, so the 1-day view shows its 5-hour
billing blocks instead.
"""
import json
import os
import subprocess
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta

from .claude_usage import DEFAULT_TZ, _load_prices, _resolve_tz, _slot

CLI = os.environ.get("CCUSAGE_CLI", "/opt/ccusage/src/cli.js")
NODE = os.environ.get("NODE_BIN", "node")
TTL = 30  # seconds; a page load asks for the same reports more than once


def _dm(d):
    return f"{d.day:02d}. {d.strftime('%b')}"


class Ccusage:
    id = "ccusage"
    title = "Claude Code (ccusage)"
    description = "Same logs, cost calculated by the ccusage CLI, compared with the built-in estimate"
    group = "AI tools"

    def __init__(self, builtin=None):
        self.builtin = builtin  # the ClaudeUsage source, for the comparison tile
        self._cache = {}
        self._lock = threading.Lock()

    def _run(self, *args):
        key = args
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < TTL:
                return hit[1]
        env = dict(os.environ, CCUSAGE_TELEMETRY_DISABLED="1", NO_COLOR="1")
        out = subprocess.run([NODE, CLI, *args, "--json", "--offline"], capture_output=True,
                             text=True, timeout=120, env=env)
        if out.returncode != 0:
            raise RuntimeError((out.stderr or out.stdout or "ccusage failed").strip().splitlines()[-1])
        data = json.loads(out.stdout)
        with self._lock:
            self._cache[key] = (time.monotonic(), data)
        return data

    def compute(self, params):
        tz, tzname = _resolve_tz(params.get("tz") or DEFAULT_TZ)
        try:
            days = max(0, int(params.get("days", 30)))
        except ValueError:
            days = 30
        today = datetime.now(tz).date()
        try:
            start = date.fromisoformat(params.get("start") or "") if days else None
        except ValueError:
            start = None
        if days and not start:
            start = today - timedelta(days=days - 1)
        end = start + timedelta(days=days - 1) if days else today
        single = days == 1
        generated = datetime.now(tz).strftime("%Y-%m-%d %H:%M")
        rng = {"start": (start or today).isoformat(), "end": end.isoformat(), "today": today.isoformat()}

        try:
            # Ask for the whole history and filter here, so the cache serves every window.
            daily = self._run("daily", "--breakdown", "--timezone", tzname)["daily"]
            blocks = self._run("blocks")["blocks"]
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
            return {"tiles": [], "charts": [], "range": rng, "tz": tzname, "generated": generated,
                    "notes": [f"Could not run ccusage: {e}"]}

        rows = [r for r in daily
                if (not start or date.fromisoformat(r["period"]) >= start) and date.fromisoformat(r["period"]) <= end]
        if not start and rows:
            start_axis = date.fromisoformat(rows[0]["period"])
            rng["start"] = start_axis.isoformat()
        else:
            start_axis = start or today

        day_model = defaultdict(float)
        by_model = defaultdict(lambda: defaultdict(float))
        tot = defaultdict(float)
        for r in rows:
            d = date.fromisoformat(r["period"])
            for m in r.get("modelBreakdowns", []):
                name = m["modelName"]
                day_model[(d, name)] += m["cost"]
                bm = by_model[name]
                bm["cost"] += m["cost"]
                bm["in"] += m["inputTokens"]
                bm["out"] += m["outputTokens"]
                bm["read"] += m["cacheReadTokens"]
                bm["write"] += m["cacheCreationTokens"]
                bm["w1h"] += m.get("cacheCreation1hTokens", 0)
                bm["days"] += 1
            for k in ("totalCost", "inputTokens", "outputTokens", "cacheReadTokens", "cacheCreationTokens"):
                tot[k] += r[k]

        # 5-hour billing blocks that start inside the window (gaps left out).
        win_blocks = []
        for b in blocks:
            if b.get("isGap"):
                continue
            st = datetime.fromisoformat(b["startTime"].replace("Z", "+00:00")).astimezone(tz)
            if (start and st.date() < start) or st.date() > end:
                continue
            win_blocks.append((st, b))

        cats = []
        d = start_axis
        while d <= end:
            cats.append(d)
            d += timedelta(days=1)
        models = sorted(by_model, key=lambda m: (_slot(m), m))
        series = [{"name": m.replace("claude-", ""), "slot": _slot(m),
                   "values": [round(day_model.get((c, m), 0.0), 4) for c in cats]} for m in models]

        if not days:
            span = "all time"
        elif single:
            span = _dm(start)
        elif end == today:
            span = f"last {days} days"
        else:
            span = f"{_dm(start)} – {_dm(end)}"

        cost = tot["totalCost"]
        _, factor = _load_prices()
        tiles = [{"label": "ccusage cost", "value": round(cost, 2), "unit": "usd", "sub": f"{span}, LiteLLM prices"}]
        if factor != 1.0:
            tiles.append({"label": "Estimated bill", "value": round(cost * factor, 2), "unit": "usd",
                          "sub": f"ccusage × {factor:g}, same factor as the built-in tab"})
        if self.builtin is not None:
            try:
                ours = next(t["value"] for t in self.builtin.compute(params)["tiles"] if t["label"] == "Estimated cost")
                diff = round(cost - ours, 2) + 0.0  # + 0.0 turns -0.0 into 0.0
                same = abs(diff) < 0.01
                tiles.append({"label": "vs built-in estimate", "value": 0.0 if same else diff, "unit": "usd",
                              "sub": f"built-in ${ours:,.2f}" + (", identical to the cent" if same
                                                                  else f" ({diff / ours:+.1%})" if ours else "")})
            except Exception:  # the comparison is a nicety; never let it break this tab
                pass
        active = [b for _, b in win_blocks]
        tiles += [
            {"label": "Output tokens", "value": int(tot["outputTokens"]), "unit": "tokens"},
            {"label": "5-hour blocks", "value": len(active), "unit": "count",
             "sub": f"avg ${cost / len(active):,.2f} per block" if active else ""},
        ]
        if active:
            top = max(win_blocks, key=lambda sb: sb[1]["costUSD"])
            tiles.append({"label": "Costliest block", "value": f"{top[0].strftime('%a')} {_dm(top[0])} {top[0]:%H}:00",
                          "unit": "text", "sub": f"${top[1]['costUSD']:,.2f}"})

        def block_label(st, b):
            en = datetime.fromisoformat((b.get("actualEndTime") or b["endTime"]).replace("Z", "+00:00")).astimezone(tz)
            return (f"{st:%H:%M}–{en:%H:%M}" if single else f"{st.strftime('%a')} {_dm(st)} {st:%H:%M}–{en:%H:%M}")

        ranked = win_blocks if single else sorted(win_blocks, key=lambda sb: -sb[1]["costUSD"])[:12]
        block_rows = [{"label": block_label(st, b), "value": round(b["costUSD"], 2),
                       "detail": f"{b['entries']:,} requests · " + ", ".join(m.replace("claude-", "") for m in b["models"])}
                      for st, b in ranked]

        charts = []
        if not single:
            charts.append({"id": "cc-cost-per-day", "title": "ccusage cost per day",
                           "subtitle": f"USD by model, days in {tzname}", "type": "stacked-column", "unit": "usd",
                           "series": series, "categories": [c.isoformat() for c in cats]})
        charts += [
            {"id": "cc-blocks", "title": "Cost per 5-hour block" if single else "Costliest 5-hour blocks",
             "subtitle": "USD. ccusage groups usage into the 5-hour windows that subscription limits use"
                         + ("" if single else "; top 12, local start–last activity"),
             "type": "bar", "unit": "usd", "rows": block_rows},
            {"id": "cc-by-model", "title": "ccusage cost by model", "subtitle": "USD", "type": "bar", "unit": "usd",
             "rows": [{"label": m.replace("claude-", ""), "value": round(v["cost"], 2),
                       "detail": f"{int(v['days'])} active day{'s' if v['days'] != 1 else ''}"}
                      for m, v in sorted(by_model.items(), key=lambda kv: -kv[1]["cost"])]},
        ]

        cols = [
            {"key": "model", "label": "Model"}, {"key": "in", "label": "Input", "unit": "tokens"},
            {"key": "out", "label": "Output", "unit": "tokens"}, {"key": "read", "label": "Cache read", "unit": "tokens"},
            {"key": "write", "label": "Cache write", "unit": "tokens"},
            {"key": "w1h", "label": "of which 1h", "unit": "tokens"}, {"key": "cost", "label": "Cost", "unit": "usd"},
        ]
        trows = [{"model": m.replace("claude-", ""), "in": int(v["in"]), "out": int(v["out"]), "read": int(v["read"]),
                  "write": int(v["write"]), "w1h": int(v["w1h"]), "cost": round(v["cost"], 2)}
                 for m, v in sorted(by_model.items(), key=lambda kv: -kv[1]["cost"])]

        notes = [
            "Calculated by ccusage with its bundled LiteLLM price table (--offline), from the same session logs as the built-in tab.",
            "ccusage only sees log files still on disk; the built-in tab also counts requests kept in its usage database"
            " after Claude Code deletes old logs, so the difference tile grows once that happens.",
            "ccusage has no per-project, client, skill or MCP breakdown and no hourly report; the 1-day view shows its 5-hour blocks.",
        ]
        if factor != 1.0:
            notes.append(f"Estimated bill uses the _billing_factor ({factor:g}) from prices.json, the same one the built-in tab uses.")
        if not rows:
            notes.append("ccusage found no usage in this window.")

        return {"tiles": tiles, "charts": charts, "range": rng,
                "table": {"title": "ccusage usage by model", "columns": cols, "rows": trows},
                "notes": notes, "tz": tzname, "generated": generated}
