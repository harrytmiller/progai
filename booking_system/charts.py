"""Small, dependency-free SVG charts rendered on the server.

Why not a JavaScript chart library? The demo then works offline, the page keeps
its strict Content-Security-Policy, and the charts can be unit-tested as text.

Design rules followed (see the analytics section of the README):
* one hue for magnitude (blue ramp), never a rainbow; colours come from CSS
  classes, so light and dark mode are defined in style.css, not here;
* thin bars with a rounded data end, 2 px lines, 8 px markers, recessive grid;
* every mark has a <title> so hovering shows its exact value;
* every chart has role="img" + a text title, and the page shows the same
  numbers in a table, so nothing depends on seeing colour.
"""

import math
from html import escape

DAY_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _svg_open(width, height, title, desc=""):
    t = escape(title)
    return (f'<svg class="viz" viewBox="0 0 {width} {height}" width="100%" role="img" '
            f'aria-label="{t}" preserveAspectRatio="xMinYMin meet" '
            f'xmlns="http://www.w3.org/2000/svg"><title>{t}</title>'
            + (f"<desc>{escape(desc)}</desc>" if desc else ""))


def _fmt(value_format, value):
    try:
        return value_format.format(value)
    except (ValueError, TypeError):
        return str(value)


def _bar_path(x, y, width, height, radius=4):
    """A bar anchored at x with only its data end (right side) rounded."""
    if width <= 0:
        return ""
    r = min(radius, width, height / 2)
    return (f"M{x:.1f},{y:.1f} h{width - r:.1f} a{r},{r} 0 0 1 {r},{r} "
            f"v{height - 2 * r:.1f} a{r},{r} 0 0 1 -{r},{r} h-{width - r:.1f} Z")


def bar_chart(rows, title, value_format="{:,}", max_value=None, width=640, label_width=236):
    """Horizontal bars. rows: [{'label': str, 'value': number, 'hint': optional str}]."""
    bar_h, gap, top = 18, 12, 8
    height = top + max(len(rows), 1) * (bar_h + gap) + 4
    plot_w = width - label_width - 70
    peak = max_value or max((r["value"] for r in rows), default=0) or 1
    out = [_svg_open(width, height, title)]
    for i, row in enumerate(rows):
        y = top + i * (bar_h + gap)
        w = max(0.0, plot_w * row["value"] / peak)
        label = escape(str(row["label"]))
        value = escape(_fmt(value_format, row["value"]))
        hint = escape(row.get("hint") or f"{row['label']}: {_fmt(value_format, row['value'])}")
        out.append(f'<g class="viz-row"><title>{hint}</title>'
                   f'<text class="viz-label" x="{label_width - 8}" y="{y + bar_h - 3}" '
                   f'text-anchor="end">{label}</text>'
                   f'<rect class="viz-track" x="{label_width}" y="{y}" width="{plot_w}" '
                   f'height="{bar_h}" rx="4"/>')
        if w:
            out.append(f'<path class="viz-bar" d="{_bar_path(label_width, y, w, bar_h)}"/>')
        out.append(f'<text class="viz-value" x="{label_width + w + 6:.1f}" y="{y + bar_h - 3}">'
                   f'{value}</text></g>')
    if not rows:
        out.append(f'<text class="viz-label" x="{label_width}" y="22">No data for this period</text>')
    out.append("</svg>")
    return "".join(out)


def _nice_step(peak, ticks=4):
    """A round axis step (1, 2 or 5 x a power of ten) giving about `ticks` steps."""
    raw = max(peak, 1) / ticks
    magnitude = 10 ** math.floor(math.log10(raw))
    return next(m * magnitude for m in (1, 2, 5, 10) if m * magnitude >= raw)


def line_chart(rows, title, value_format="{:,}", width=640, height=220):
    """One series over time. rows: [{'label': str, 'value': number}] in order."""
    left, right, top, bottom = 44, 16, 14, 34
    plot_w, plot_h = width - left - right, height - top - bottom
    highest = max((r["value"] for r in rows), default=0)
    step = _nice_step(highest)
    steps = max(1, math.ceil(highest / step))
    peak = step * steps
    n = len(rows)
    out = [_svg_open(width, height, title)]
    for i in range(steps + 1):                            # recessive grid + y labels
        value = step * i
        y = top + plot_h - plot_h * i / steps
        out.append(f'<line class="viz-gridline" x1="{left}" x2="{width - right}" y1="{y:.1f}" '
                   f'y2="{y:.1f}"/><text class="viz-axis" x="{left - 6}" y="{y + 4:.1f}" '
                   f'text-anchor="end">{escape(_fmt(value_format, round(value)))}</text>')
    points = []
    for i, row in enumerate(rows):
        x = left + (plot_w * i / (n - 1) if n > 1 else plot_w / 2)
        y = top + plot_h - plot_h * row["value"] / peak
        points.append((x, y, row))
    if points:
        out.append('<polyline class="viz-line" points="'
                   + " ".join(f"{x:.1f},{y:.1f}" for x, y, _ in points) + '"/>')
    step = max(1, n // 8)
    for i, (x, y, row) in enumerate(points):
        tip = escape(f"{row['label']}: {_fmt(value_format, row['value'])}")
        out.append(f'<g class="viz-point"><title>{tip}</title>'
                   f'<rect class="viz-hit" x="{x - 12:.1f}" y="{top}" width="24" height="{plot_h}"/>'
                   f'<circle class="viz-marker" cx="{x:.1f}" cy="{y:.1f}" r="4"/></g>')
        if i % step == 0 or i == n - 1:
            out.append(f'<text class="viz-axis" x="{x:.1f}" y="{height - 12}" '
                       f'text-anchor="middle">{escape(str(row["label"]))}</text>')
    if not rows:
        out.append(f'<text class="viz-label" x="{left}" y="{top + 20}">No data for this period</text>')
    out.append("</svg>")
    return "".join(out)


def heatmap(cells, title, hours=range(8, 21), day_labels=DAY_SHORT, steps=6):
    """cells[weekday][hour] = count. Darker = busier (one-hue sequential ramp)."""
    hours = list(hours)
    cell_w, cell_h, gap, left, top = 34, 24, 2, 44, 22
    width = left + len(hours) * (cell_w + gap) + 8
    height = top + 7 * (cell_h + gap) + 30
    peak = max((cells[d][h] for d in range(7) for h in hours), default=0)
    out = [_svg_open(width, height, title, "Rows are weekdays, columns are hours of the day.")]
    for j, hour in enumerate(hours):
        out.append(f'<text class="viz-axis" x="{left + j * (cell_w + gap) + cell_w / 2:.0f}" '
                   f'y="{top - 8}" text-anchor="middle">{hour:02d}</text>')
    for d in range(7):
        y = top + d * (cell_h + gap)
        out.append(f'<text class="viz-axis" x="{left - 8}" y="{y + cell_h - 7}" '
                   f'text-anchor="end">{day_labels[d]}</text>')
        for j, hour in enumerate(hours):
            count = cells[d][hour]
            level = 0 if not count or not peak else max(1, round(steps * count / peak))
            x = left + j * (cell_w + gap)
            tip = escape(f"{day_labels[d]} {hour:02d}:00: {count} booking{'s' if count != 1 else ''}")
            out.append(f'<rect class="viz-cell viz-cell-{level}" x="{x}" y="{y}" width="{cell_w}" '
                       f'height="{cell_h}" rx="3"><title>{tip}</title></rect>')
    ly = top + 7 * (cell_h + gap) + 10
    out.append(f'<text class="viz-axis" x="{left}" y="{ly + 11}">Fewer</text>')
    for level in range(steps + 1):
        out.append(f'<rect class="viz-cell viz-cell-{level}" x="{left + 40 + level * 18}" '
                   f'y="{ly}" width="16" height="12" rx="2"/>')
    out.append(f'<text class="viz-axis" x="{left + 46 + (steps + 1) * 18}" y="{ly + 11}">More</text>')
    out.append("</svg>")
    return "".join(out)
