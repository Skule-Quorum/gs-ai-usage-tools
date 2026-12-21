"""Statistic sources.

A source is any object with `id`, `title`, `description`, an optional
`group` (the menu heading it is listed under; default "Statistics") and a
`compute(params: dict) -> dict` method. The dashboard renders whatever
`compute` returns, as long as it follows this shape:

    {
      "tiles":  [{"label": str, "value": number|str, "unit": "usd"|"count"|"tokens"|"pct"|"text", "sub": str?}],
      "charts": [
        {"id", "title", "subtitle"?, "type": "stacked-column", "unit",
         "categories": [str], "series": [{"name", "slot": 1-8, "values": [number]}]},
        {"id", "title", "subtitle"?, "type": "bar", "unit",
         "rows": [{"label", "value", "detail"?: str}]}
      ],
      "table":  {"title", "columns": [{"key", "label", "unit"?}], "rows": [dict]},
      "notes":  [str]
    }

To add a statistic, write a module with such a class and append an
instance to SOURCES below.
"""
from .ccusage import Ccusage
from .claude_usage import ClaudeUsage

_claude = ClaudeUsage()
SOURCES = [_claude, Ccusage(builtin=_claude)]
BY_ID = {s.id: s for s in SOURCES}
