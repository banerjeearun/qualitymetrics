"""Chart generation: guarded result -> Vega-Lite spec (rendered in the browser with vega-embed).

Deterministic, no LLM. Masked (small-cell) groups are drawn as a grey placeholder labelled "<11".
"""

from __future__ import annotations

from app.guardrails.sql_guard import GuardedResult, MIN_CELL


def build_chart(result: GuardedResult, group_col: str | None, title: str) -> dict | None:
    if not group_col or group_col not in result.columns:
        return None
    i_g = result.columns.index(group_col)
    i_r = result.columns.index("rate_pct")
    i_n = result.columns.index("numerator")
    i_d = result.columns.index("denominator")
    values = []
    for r in result.rows:
        masked = r[i_r] is None and r[i_d] is None
        values.append({
            "group": str(r[i_g]),
            "rate": r[i_r],
            "label": f"<{MIN_CELL}" if masked else (f"{r[i_r]}%" if r[i_r] is not None else "n/a"),
            "numerator": "masked" if masked else r[i_n],
            "denominator": "masked" if masked else r[i_d],
            "masked": masked,
        })
    return {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "title": title,
        "width": "container",
        "height": 300,
        "data": {"values": values},
        "encoding": {
            "x": {"field": "group", "type": "nominal", "sort": "-y", "title": group_col.replace("_", " "),
                  "axis": {"labelAngle": -30}},
        },
        "layer": [
            {"mark": {"type": "bar", "cornerRadiusEnd": 3},
             "encoding": {
                 "y": {"field": "rate", "type": "quantitative", "title": "rate (%)",
                       "scale": {"domain": [0, 100]}},
                 "color": {"value": "#2f6fdf"},
                 "tooltip": [{"field": "group"}, {"field": "label", "title": "rate"},
                             {"field": "numerator"}, {"field": "denominator"}]}},
            {"mark": {"type": "text", "dy": -8, "fontSize": 11},
             "encoding": {
                 "y": {"field": "rate", "type": "quantitative"},
                 "text": {"field": "label"}},
             "transform": [{"filter": "!datum.masked"}]},
            {"mark": {"type": "text", "fontSize": 11, "color": "#888", "dy": -8},
             "encoding": {"y": {"datum": 0}, "text": {"field": "label"}},
             "transform": [{"filter": "datum.masked"}]},
        ],
    }
