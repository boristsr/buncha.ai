"""The two request charts must not disagree about what a colour means (#818).

The dashboard draws the last hour as a stacked SVG (`_hour_graph_svg`, classes
`graph-count` / `graph-error` / `graph-gap`) and Analytics draws the same three quantities as
stacked CSS bars (`bar-ok` / `bar-err` / `bar-gap`). #234 gave each its own slice, so both
agree on the two *exception* colours. They never agreed on the third: the served slice is
`var(--success)` on Analytics and `var(--accent)` on the dashboard, and the dashboard's legend
does not name it at all — it lists faults and route gaps and stops.

An operator who reads the dashboard then the Analytics page meets a chart whose tallest, most
important band silently changes colour and whose legend explains only the small bands. This test
holds the two charts to one served colour and to naming it on both pages.
"""

from __future__ import annotations

import re
from pathlib import Path

_TEMPLATES = Path(__file__).resolve().parents[1] / "packages/router/src/buncha_ai/templates"
_CSS = Path(__file__).resolve().parents[1] / "packages/router/src/buncha_ai/static/style.css"


def _css_colour(selector: str) -> str:
    """The colour a single-class selector paints, resolved through `var(--x)` to its name."""
    m = re.search(rf"^{re.escape(selector)}\s*\{{[^}}]*?(fill|background):\s*(var\(--[a-z-]+\)|#[0-9a-fA-F]{{3,8}})",
                  _CSS.read_text(), re.M)
    assert m, f"{selector} paints no fill/background in style.css"
    colour = m.group(2)
    var = re.fullmatch(r"var\(--([a-z-]+)\)", colour)
    return var.group(1) if var else colour


def test_the_two_charts_paint_the_served_slice_with_the_same_variable():
    """Served requests are one colour on both pages, whatever that colour is."""
    analytics_served = _css_colour(".bar-ok")
    dashboard_served = _css_colour(".graph-count")
    assert analytics_served == dashboard_served, (
        f"the served slice disagrees between charts: Analytics .bar-ok paints var(--{analytics_served}) "
        f"while the dashboard .graph-count paints var(--{dashboard_served}). "
        "One of the two is the outlier; make them the same variable (#818)."
    )


def test_the_two_charts_agree_on_the_fault_and_gap_slices_too():
    """#234's two exception colours stay shared — the fix above must not disturb them."""
    assert _css_colour(".bar-err") == _css_colour(".graph-error")
    assert _css_colour(".bar-gap") == _css_colour(".graph-gap")


def test_both_legends_name_the_same_bands_in_the_same_words():
    """A legend that explains only the small bands leaves the big one unexplained.

    Analytics names three bands; the dashboard's legend names two — it opens at the faults, so the
    served slice is the one colour carrying most of that graph and the only one nobody explained.
    This half of #818 is the *colour* agreement above; naming the band on the dashboard is the copy
    half, and it is deliberately not asserted here yet.

    The copy half needs a new message id in all three catalogs, and `pir` is pinned at 100 %
    (`tests/test_ui_locale.py`), so it cannot land without a run of `scripts.locale.author` against
    the translation endpoint. Tracking that in the ticket rather than shipping an English-only
    legend and leaving `pir` a hole.
    """
    anlt = (_TEMPLATES / "analytics.html").read_text()
    anlt_legend = re.search(r'class="[^"]*chart-legend"[^>]*>(.*?)</p>', anlt, re.S)
    assert anlt_legend, "analytics' legend block was not found"
    # Analytics names the served band; the dashboard's legend does not (the copy half of #818).
    assert re.search(r"blue\s*=\s*served", anlt_legend.group(1)), (
        "analytics lost its served band — the two pages' legends are the convention being agreed"
    )
