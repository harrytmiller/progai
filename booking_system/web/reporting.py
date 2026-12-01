"""Reporting shared by the admin and staff areas: the analytics filters from
the query string, the charts (each with the same numbers as a table) and CSV
downloads. Access rules stay in each blueprint (admin: everything; staff:
their department), so the two areas can evolve separately."""

import csv
import io
from datetime import timedelta

from flask import Response, flash, request

from ..charts import bar_chart, heatmap, line_chart
from ..db import CATEGORY_LABELS
from ..validation import (
    ValidationError,
    parse_optional_date,
    parse_optional_int,
    safe_csv_cell,
)
from . import now


def _today():
    return now().date()


def csv_response(filename, header, rows):
    """Sent a line at a time, so a large export is never one big string in memory."""
    def lines():
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(header)
        for row in rows:
            writer.writerow([safe_csv_cell(v) for v in row])
            if out.tell() > 64_000:
                yield out.getvalue()
                out.seek(0)
                out.truncate()
        yield out.getvalue()
    return Response(lines(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


def analytics_filters(default_days=28):
    """Date range (default: the last 4 weeks) and optional filters."""
    today = _today()
    try:
        date_from = parse_optional_date(request.args.get("from"), "From date") \
            or today - timedelta(days=default_days - 1)
        date_to = parse_optional_date(request.args.get("to"), "To date") or today
        if date_to < date_from:
            raise ValidationError("The end date must be after the start date.")
        if (date_to - date_from).days > 366:
            raise ValidationError("Choose a period of at most one year.")
        department_id = parse_optional_int(request.args.get("department_id"), "Department", 1)
        type_id = parse_optional_int(request.args.get("type_id"), "Type", 1)
    except ValidationError as err:
        flash(str(err), "error")
        date_from, date_to = today - timedelta(days=default_days - 1), today
        department_id = type_id = None
    category = request.args.get("category")
    return {"date_from": date_from, "date_to": date_to, "department_id": department_id,
            "type_id": type_id, "category": category if category in CATEGORY_LABELS else None}


def build_charts(report):
    """Each chart with the same numbers as a table (so nothing relies on seeing the chart)."""
    util, weekly = report["utilisation"], report["weekly"]
    nos, lead = report["no_shows_by_resource"], report["lead_time"]
    by_type, by_dept = report["by_type"], report["by_department"]
    return {
        "utilisation": {
            "svg": bar_chart([{"label": u["name"], "value": u["utilisation"],
                               "hint": f"{u['name']}: {u['utilisation']:.1%} "
                                       f"({u['booked_minutes'] / 60:.1f} of "
                                       f"{u['open_minutes'] / 60:.0f} open hours)"} for u in util],
                             "Utilisation by resource", value_format="{:.1%}",
                             max_value=max([u["utilisation"] for u in util] + [0.01])),
            "headers": ["Resource", "Type", "Hours held", "Open hours", "Utilisation"],
            "rows": [[u["name"], u["resource_type"], f"{u['booked_minutes'] / 60:.1f}",
                      f"{u['open_minutes'] / 60:.0f}", f"{u['utilisation']:.1%}"] for u in util]},
        "heatmap": {"svg": heatmap(report["heatmap"]["cells"],
                                   "Busiest times (bookings held per hour)"),
                    "headers": [], "rows": []},
        "weekly": {"svg": line_chart([{"label": w["label"][-3:] + ("*" if w["partial"] else ""),
                                       "value": w["count"]} for w in weekly],
                                     "Bookings per week"),
                   "headers": ["Week", "Starts", "Bookings", "Cancelled", "Full week?"],
                   "rows": [[w["label"], w["week_start"], w["count"], w["cancelled"],
                             "partial" if w["partial"] else "yes"] for w in weekly]},
        "no_shows": {"svg": bar_chart([{"label": r["label"], "value": r["rate"],
                                        "hint": f"{r['label']}: {r['no_shows']} of {r['resolved']}"}
                                       for r in nos], "No-show rate by resource",
                                      value_format="{:.0%}", max_value=1),
                     "headers": ["Resource", "No-shows", "Known outcomes", "Rate"],
                     "rows": [[r["label"], r["no_shows"], r["resolved"], f"{r['rate']:.0%}"]
                              for r in nos]},
        "by_type": {"svg": bar_chart([{"label": r["label"], "value": r["count"]} for r in by_type],
                                     "Bookings by resource type"),
                    "headers": ["Type", "Bookings"],
                    "rows": [[r["label"], r["count"]] for r in by_type]},
        "by_department": {"svg": bar_chart([{"label": r["label"], "value": r["count"]}
                                            for r in by_dept], "Bookings by department"),
                          "headers": ["Department", "Bookings"],
                          "rows": [[r["label"], r["count"]] for r in by_dept]},
        "most_booked": {"svg": bar_chart([{"label": r["label"], "value": r["count"],
                                           "hint": f"{r['label']}: {r['count']} bookings"}
                                          for r in report["most_booked"]],
                                         "Most booked resources"),
                        "headers": ["Rank", "Resource", "Category", "Bookings"],
                        "rows": [[i, r["label"], CATEGORY_LABELS.get(r["category"], r["category"]),
                                  r["count"]] for i, r in enumerate(report["most_booked"], 1)]},
        "starts": {"svg": heatmap(report["starts_heatmap"]["cells"],
                                  "When bookings start (demand)"), "headers": [], "rows": []},
        "lead_time": {"svg": bar_chart([{"label": r["label"], "value": r["count"]} for r in lead],
                                       "How far ahead people book"),
                      "headers": ["Booked", "Bookings"],
                      "rows": [[r["label"], r["count"]] for r in lead]},
    }
