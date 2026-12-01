"""Analytics: every number is checked against a small dataset worked out by hand.

Dataset (Mon 2 - Fri 6 Nov 2026, campus hours Mon-Thu 08-21 = 780 min, Fri 08-19 = 660 min,
so each resource is open 4*780 + 660 = 3780 minutes in the period):

  room  Mon 2  10:00-12:00  alice  Completed   booked 3 days ahead
  room  Tue 3  10:00-11:00  alice  Completed   booked same day
  room  Wed 4  10:00-11:00  alice  No-show     booked 1 day ahead
  room  Thu 5  10:00-11:00  alice  Cancelled   booked 10 days ahead
  lab   Mon 2  14:00-16:00  bob    Completed   booked 20 days ahead
"""

import re
from datetime import date

import pytest

from booking_system.charts import bar_chart, heatmap, line_chart
from booking_system.db import Status
from booking_system.repositories import BookingRepository
from booking_system.services.analytics import AnalyticsService

FROM, TO = date(2026, 11, 2), date(2026, 11, 6)


@pytest.fixture
def dataset(conn, data):
    repo = BookingRepository(conn)
    rows = [("alice", "room", "2026-11-02", "10:00", "12:00", Status.COMPLETED, "2026-10-30"),
            ("alice", "room", "2026-11-03", "10:00", "11:00", Status.COMPLETED, "2026-11-03"),
            ("alice", "room", "2026-11-04", "10:00", "11:00", Status.NO_SHOW, "2026-11-03"),
            ("alice", "room", "2026-11-05", "10:00", "11:00", Status.CANCELLED, "2026-10-26"),
            ("bob", "lab", "2026-11-02", "14:00", "16:00", Status.COMPLETED, "2026-10-13")]
    for user, res, day, start, end, status, created in rows:
        bid = repo.create(data[user], data[res], day, start, end, "Individual study",
                          status_id=status)
        conn.execute("UPDATE bookings SET created_at = ? WHERE booking_id = ?",
                     (created + " 09:00:00", bid))
    return data


@pytest.fixture
def report(conn, dataset):
    return AnalyticsService(conn).report(FROM, TO)


def test_summary(report):
    s = report["summary"]
    assert (s["total"], s["completed"], s["no_shows"], s["cancelled"]) == (5, 3, 1, 1)
    assert s["cancellation_rate"] == pytest.approx(0.20)
    assert s["no_show_rate"] == pytest.approx(0.25)          # 1 of 4 that weren't cancelled
    assert s["booked_hours"] == pytest.approx(6.0)
    assert s["people"] == 2


def test_utilisation_by_resource(report, dataset):
    util = {r["resource_id"]: r for r in report["utilisation"]}
    assert util[dataset["room"]]["booked_minutes"] == 240
    assert util[dataset["room"]]["open_minutes"] == 3780
    assert util[dataset["room"]]["utilisation"] == pytest.approx(240 / 3780)
    assert util[dataset["lab"]]["utilisation"] == pytest.approx(120 / 3780)
    assert util[dataset["gpu"]]["utilisation"] == 0
    assert report["utilisation"][0]["resource_id"] == dataset["room"]     # busiest first


def test_utilisation_ignores_closed_days(conn, dataset):
    conn.execute("INSERT INTO closures (closure_date, resource_id, reason) VALUES "
                 "('2026-11-06', ?, 'x')", (dataset["room"],))
    util = {r["resource_id"]: r for r in AnalyticsService(conn).report(FROM, TO)["utilisation"]}
    assert util[dataset["room"]]["open_minutes"] == 3780 - 660


def test_peak_times_heatmap(report):
    grid = report["heatmap"]["cells"]               # grid[weekday][hour]
    assert grid[0][10] == 1 and grid[0][11] == 1 and grid[0][14] == 1 and grid[0][15] == 1
    assert grid[1][10] == 1 and grid[2][10] == 1    # no-shows still occupied the slot
    assert grid[3][10] == 0                          # the cancelled one did not
    assert report["heatmap"]["peak"] == {"weekday": 0, "hour": 10, "count": 1}


def test_by_type_and_department(report):
    by_type = {r["label"]: r["count"] for r in report["by_type"]}
    assert by_type == {"Study room": 3, "Computer lab": 1}
    by_dept = {r["label"]: r["count"] for r in report["by_department"]}
    assert by_dept == {"WMG": 3, "Computer Science": 1}


def test_no_show_rate_by_resource(report, dataset):
    rates = {r["label"]: r for r in report["no_shows_by_resource"]}
    assert rates["Study Room 1"]["rate"] == pytest.approx(1 / 3)
    assert rates["Lab 1"]["rate"] == 0


def test_weekly_trend(report):
    week = FROM.isocalendar()
    assert report["weekly"] == [{"label": f"{week.year}-W{week.week:02d}",
                                 "week_start": "2026-11-02", "count": 4, "cancelled": 1,
                                 "partial": True}]          # Mon-Fri only: not a full week


def test_full_weeks_are_not_partial(conn, dataset):
    weekly = AnalyticsService(conn).report(date(2026, 11, 2), date(2026, 11, 15))["weekly"]
    assert [w["partial"] for w in weekly] == [False, False]


def test_status_breakdown(report):
    assert {r["label"]: r["count"] for r in report["by_status"]} == {
        "Completed": 3, "No-show": 1, "Cancelled": 1}


def test_lead_time_buckets(report):
    buckets = {r["label"]: r["count"] for r in report["lead_time"]}
    assert buckets == {"Same day": 1, "1-2 days": 1, "3-7 days": 1, "8-14 days": 1, "15+ days": 1}


def test_filters(conn, dataset):
    only_cs = AnalyticsService(conn).report(FROM, TO, department_id=dataset["cs"])
    assert only_cs["summary"]["total"] == 1
    only_rooms = AnalyticsService(conn).report(FROM, TO,
                                               type_id=dataset["types"]["Study room"])
    assert only_rooms["summary"]["total"] == 4


def test_insights_point_out_the_least_used_resource(conn, dataset):
    # the spare study room in the shared fixtures is closed here, so GPU 1 is least used
    conn.execute("UPDATE resources SET active = 0 WHERE name = 'Study Room 2'")
    text = " ".join(AnalyticsService(conn).report(FROM, TO)["insights"])
    assert "GPU 1" in text and "Monday" in text


def test_empty_period_does_not_divide_by_zero(conn, data):
    report = AnalyticsService(conn).report(date(2026, 1, 5), date(2026, 1, 9))
    assert report["summary"]["total"] == 0 and report["summary"]["no_show_rate"] == 0


# ---------------------------------------------------------------- charts
def test_bar_chart_is_accessible_svg():
    svg = bar_chart([{"label": "Room A", "value": 0.5}, {"label": "Room B", "value": 0.25}],
                    title="Utilisation", value_format="{:.0%}")
    assert svg.startswith("<svg") and 'role="img"' in svg and "<title>Utilisation</title>" in svg
    assert "Room A" in svg and "50%" in svg and "25%" in svg


def test_chart_labels_are_escaped():
    svg = bar_chart([{"label": "<script>x</script>", "value": 1}], title="t")
    assert "<script>" not in svg and "&lt;script&gt;" in svg


def test_line_chart_uses_round_axis_steps():
    svg = line_chart([{"label": "W1", "value": 3}, {"label": "W2", "value": 249}], title="t")
    labels = [int(x) for x in re.findall(r'text-anchor="end">(\d+)<', svg)]
    assert labels == [0, 100, 200, 300]


def test_line_chart_and_heatmap():
    line = line_chart([{"label": "W1", "value": 3}, {"label": "W2", "value": 5}], title="Weekly")
    assert "<polyline" in line and "W2" in line
    cells = [[0] * 24 for _ in range(7)]
    cells[2][14] = 4
    grid = heatmap(cells, title="Peak times", hours=range(8, 21))
    assert grid.count("<rect") >= 7 * 13 and "Wed" in grid and "4 bookings" in grid


# ---------------------------------------------------------------- pages
def test_admin_analytics_page(client, login, dataset):
    login("admin@uni.ac.uk")
    html = client.get("/admin/analytics?from=2026-11-02&to=2026-11-06").get_data(as_text=True)
    assert "<svg" in html and "Utilisation" in html and "6.3%" in html and "25%" in html


def test_analytics_csv_export(client, login, dataset):
    login("admin@uni.ac.uk")
    res = client.get("/admin/analytics/export/utilisation.csv?from=2026-11-02&to=2026-11-06")
    text = res.get_data(as_text=True)
    assert res.mimetype == "text/csv" and text.startswith("resource,") and "Study Room 1" in text
    assert client.get("/admin/analytics/export/nonsense.csv").status_code == 404


def test_students_cannot_see_analytics(client, login, dataset):
    login("alice@uni.ac.uk")
    assert client.get("/admin/analytics").status_code == 403
