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
    if group_col != "age_band":  # age bands keep their natural order; others: highest rate first, hidden last
        values.sort(key=lambda v: (v["masked"], -(v["rate"] if v["rate"] is not None else -1)))
    teal, grey = "#0f766e", "#8a96a3"
    return {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "width": "container",
        "height": {"step": 30},
        "data": {"values": values},
        "config": {"view": {"stroke": None}, "font": "IBM Plex Sans, system-ui, sans-serif",
                   "axis": {"labelColor": "#3b4652", "titleColor": "#5b6670", "gridColor": "#e6eaee",
                            "domainColor": "#c9d1d8", "tickColor": "#c9d1d8", "labelFontSize": 12, "titleFontSize": 12}},
        "encoding": {
            "y": {"field": "group", "type": "nominal", "title": None,
                  "sort": None,
                  "axis": {"labelLimit": 220}},
        },
        "layer": [
            {"mark": {"type": "bar", "cornerRadiusEnd": 3, "height": {"band": 0.62}},
             "encoding": {
                 "x": {"field": "rate", "type": "quantitative", "title": "rate (%)", "scale": {"domain": [0, 100]},
                       "axis": {"values": [0, 25, 50, 75, 100]}},
                 "color": {"value": teal},
                 "tooltip": [{"field": "group", "title": group_col.replace("_", " ")}, {"field": "label", "title": "rate"},
                             {"field": "numerator"}, {"field": "denominator"}]}},
            {"mark": {"type": "text", "align": "left", "dx": 5, "fontSize": 12, "color": "#16212b"},
             "encoding": {"x": {"field": "rate", "type": "quantitative"}, "text": {"field": "label"}},
             "transform": [{"filter": "!datum.masked"}]},
            {"mark": {"type": "text", "align": "left", "dx": 4, "fontSize": 12, "color": grey, "fontStyle": "italic"},
             "encoding": {"x": {"datum": 0}, "text": {"value": "hidden: fewer than 11 patients"}},
             "transform": [{"filter": "datum.masked"}]},
        ],
    }
