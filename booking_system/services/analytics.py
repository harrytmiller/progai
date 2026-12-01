"""Analytics for decision-making.

Definitions (also shown on the page, so readers know what each number means):

* Booking      - any booking in the period, including cancelled ones.
* Held a slot  - not cancelled (confirmed, completed or no-show). Used for
                 utilisation, peak times and breakdowns by type/department.
* Cancellation rate = cancelled / all bookings.
* No-show rate      = no-shows / (completed + no-shows), i.e. of the bookings
                      whose outcome is known, how many were wasted.
* Utilisation       = minutes held / minutes the resource was open, after
                      campus or resource hours and closures.
* Most booked       = confirmed, checked-out, completed and returned bookings
                      (what people actually reserved and kept).
* When bookings start (demand) counts each booking once, at its start hour,
  cancelled ones included (someone wanted that time); Busiest times
  (occupancy) counts every hour a booking that held its slot covered.
* Outcome rates by category use RESOLVED outcomes only as the denominator:
  completed/returned, no-show, released, cancelled (user / admin / closure /
  other). Bookings still to happen (confirmed, pending, out) and declined
  requests are left out, so future bookings can't dilute the rates. A device
  released because it wasn't collected is counted once, as an uncollected
  release (it also carries a no-show penalty, but is not a second row).
* Underused resources: occupied time / available time over the 30 days
  before today (see ``underused``).

Simple counts and breakdowns are SQL GROUP BY queries; utilisation needs the
calendar (opening hours and closures per day), so it is computed in Python.
"""

from collections import defaultdict
from datetime import date, datetime, time, timedelta

from ..db import CATEGORY_LABELS, Status
from ..repositories import ResourceRepository
from ..validation import iso, to_minutes
from .booking import BookingService

DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
LEAD_BUCKETS = [("Same day", 0, 0), ("1-2 days", 1, 2), ("3-7 days", 3, 7),
                ("8-14 days", 8, 14), ("15+ days", 15, 10_000)]

DATASETS = {   # name -> (CSV header, function that turns a report into rows)
    "utilisation": (["resource", "type", "booked_minutes", "open_minutes", "utilisation"],
                    lambda r: [[u["name"], u["resource_type"], u["booked_minutes"],
                                u["open_minutes"], f"{u['utilisation']:.4f}"]
                               for u in r["utilisation"]]),
    "by_type": (["type", "bookings"], lambda r: [[x["label"], x["count"]] for x in r["by_type"]]),
    "by_department": (["department", "bookings"],
                      lambda r: [[x["label"], x["count"]] for x in r["by_department"]]),
    "by_status": (["status", "bookings"],
                  lambda r: [[x["label"], x["count"]] for x in r["by_status"]]),
    "weekly": (["week", "week_start", "bookings", "cancelled"],
               lambda r: [[w["label"], w["week_start"], w["count"], w["cancelled"]]
                          for w in r["weekly"]]),
    "no_shows": (["resource", "no_shows", "resolved_bookings", "no_show_rate"],
                 lambda r: [[x["label"], x["no_shows"], x["resolved"], f"{x['rate']:.4f}"]
                            for x in r["no_shows_by_resource"]]),
    "peak_times": (["weekday", "hour", "bookings"],
                   lambda r: [[DAY_NAMES[d], f"{h:02d}:00", r["heatmap"]["cells"][d][h]]
                              for d in range(7) for h in range(24)
                              if r["heatmap"]["cells"][d][h]]),
    "lead_time": (["booked_ahead", "bookings"],
                  lambda r: [[x["label"], x["count"]] for x in r["lead_time"]]),
}


# Outcomes known after the time has passed: attended (completed / returned) or not
RESOLVED_SQL = f"({Status.COMPLETED}, {Status.RETURNED}, {Status.NO_SHOW})"

def _minutes(r):
    """Booked minutes of a row, across days for multi-day loans."""
    days = (date.fromisoformat(r["end_date"]) - date.fromisoformat(r["booking_date"])).days
    return days * 24 * 60 + to_minutes(r["end_time"]) - to_minutes(r["start_time"])

def _rate(part, whole):
    return part / whole if whole else 0.0


class AnalyticsService:
    def __init__(self, conn, clock=None):
        self.conn = conn
        self.service = BookingService(conn, clock) if clock else BookingService(conn)
        self.resources = ResourceRepository(conn)

    # ----------------------------------------------------------------- filters
    def _where(self, date_from, date_to, department_id, type_id, resource_department_id,
               category=None):
        clauses = ["b.booking_date BETWEEN ? AND ?"]
        params = [iso(date_from), iso(date_to)]
        for column, value in (("u.department_id", department_id), ("r.type_id", type_id),
                              ("r.department_id", resource_department_id),
                              ("r.category", category)):
            if value:
                clauses.append(f"{column} = ?")
                params.append(value)
        return " WHERE " + " AND ".join(clauses), params

    _FROM = (" FROM bookings b JOIN users u ON u.user_id = b.user_id"
             " JOIN resources r ON r.resource_id = b.resource_id"
             " JOIN resource_types t ON t.type_id = r.type_id"
             " LEFT JOIN departments d ON d.department_id = u.department_id"
             " JOIN booking_statuses s ON s.status_id = b.status_id")

    def _query(self, select, where, params, tail=""):
        return self.conn.execute(f"SELECT {select}{self._FROM}{where}{tail}", params).fetchall()

    # ------------------------------------------------------------------ report
    def report(self, date_from, date_to, department_id=None, type_id=None,
               resource_department_id=None, category=None):
        where, params = self._where(date_from, date_to, department_id, type_id,
                                    resource_department_id, category)
        held = f" AND b.status_id NOT IN {Status.NON_BLOCKING_SQL}"   # used the space
        rows = self._query("b.booking_id, b.user_id, b.resource_id, b.booking_date, b.start_time,"
                           " b.end_time, b.end_date, b.status_id,"
                           " date(b.created_at) AS created_on",
                           where, params)
        rows = self._open_ended_until_now(rows)
        summary = self._summary(rows)
        report = {
            "summary": summary,
            "utilisation": self._utilisation(rows, date_from, date_to, type_id,
                                             resource_department_id),
            "heatmap": self._heatmap(rows),
            "starts_heatmap": self._starts(rows),
            "most_booked": [{"label": r[0], "category": r[1], "count": r[2]} for r in self._query(
                "r.name, r.category, COUNT(*)", where + f" AND b.status_id IN"
                f" ({Status.CONFIRMED}, {Status.CHECKED_OUT}, {Status.COMPLETED},"
                f" {Status.RETURNED})", params,
                " GROUP BY r.resource_id ORDER BY 3 DESC, 1 LIMIT 15")],
            "outcomes_by_category": self._outcomes(where, params),
            "by_type": [{"label": r[0], "count": r[1]} for r in self._query(
                "t.name, COUNT(*)", where + held, params, " GROUP BY t.type_id ORDER BY 2 DESC, 1")],
            "by_department": [{"label": r[0], "count": r[1]} for r in self._query(
                "IFNULL(d.name, 'Not stated'), COUNT(*)", where + held, params,
                " GROUP BY d.department_id ORDER BY 2 DESC, 1")],
            "by_status": [{"label": r[0], "count": r[1]} for r in self._query(
                "s.name, COUNT(*)", where, params, " GROUP BY s.status_id ORDER BY s.status_id")],
            "no_shows_by_resource": [
                {"label": r[0], "no_shows": r[1], "resolved": r[2], "rate": _rate(r[1], r[2])}
                for r in self._query(
                    f"r.name, SUM(b.status_id = {Status.NO_SHOW}),"
                    f" SUM(b.status_id IN {RESOLVED_SQL})",
                    where, params,
                    f" GROUP BY r.resource_id HAVING SUM(b.status_id IN {RESOLVED_SQL}) > 0"
                    " ORDER BY 2 DESC, 1")],
            "weekly": self._weekly(rows, date_from, date_to),
            "lead_time": self._lead_time(rows),
            "date_from": iso(date_from), "date_to": iso(date_to),
        }
        report["insights"] = self._insights(report)
        return report

    def _summary(self, rows):
        count = defaultdict(int)
        for r in rows:
            count[r["status_id"]] += 1
        held = [r for r in rows if r["status_id"] not in Status.NON_BLOCKING]
        minutes = sum(_minutes(r) for r in held)
        attended = count[Status.COMPLETED] + count[Status.RETURNED]   # a returned loan was used
        resolved = attended + count[Status.NO_SHOW]
        return {"total": len(rows), "confirmed": count[Status.CONFIRMED],
                "completed": count[Status.COMPLETED], "no_shows": count[Status.NO_SHOW],
                "attended": attended,
                "cancelled": count[Status.CANCELLED],
                "cancellation_rate": _rate(count[Status.CANCELLED], len(rows)),
                "no_show_rate": _rate(count[Status.NO_SHOW], resolved),
                "booked_hours": minutes / 60, "people": len({r["user_id"] for r in rows})}

    def _calendar(self, date_from, date_to):
        """Opening hours and closures for the whole period, loaded once (3 queries)."""
        availability = self.service.availability
        closures = defaultdict(list)
        for c in availability.closures_between(iso(date_from), iso(date_to)):
            closures[c["closure_date"]].append(c)
        return {"campus": {h["day_of_week"]: h for h in availability.opening_hours()},
                "own": availability.all_resource_hours(), "closures": closures}

    @staticmethod
    def _merged_minutes(intervals):
        """Total length of possibly-overlapping (start, end) intervals."""
        total, current_end = 0, -1
        for start, end in sorted(intervals):
            if start > current_end:
                total += end - start
                current_end = end
            elif end > current_end:
                total += end - current_end
                current_end = end
        return total

    def _open_minutes(self, resource_id, date_from, date_to, calendar):
        """Minutes the resource was open: its own or the campus hours each day,
        minus closures (overlapping part-day closures are counted once)."""
        total, day = 0, date_from
        while day <= date_to:
            dow = day.weekday()
            hours = calendar["own"].get((resource_id, dow)) or calendar["campus"].get(dow)
            todays = [c for c in calendar["closures"].get(day.isoformat(), [])
                      if c["resource_id"] in (None, resource_id)]
            if hours and not hours["is_closed"] and not any(c["start_time"] is None
                                                            for c in todays):
                opens, closes = to_minutes(hours["open_time"]), to_minutes(hours["close_time"])
                closed = [(max(to_minutes(c["start_time"]), opens),
                           min(to_minutes(c["end_time"]), closes)) for c in todays]
                total += closes - opens - self._merged_minutes([(a, b) for a, b in closed if b > a])
            day += timedelta(days=1)
        return total

    def _utilisation(self, rows, date_from, date_to, type_id, resource_department_id):
        booked = defaultdict(int)
        for r in rows:
            if r["status_id"] not in Status.NON_BLOCKING:
                booked[r["resource_id"]] += _minutes(r)
        result = []
        calendar = self._calendar(date_from, date_to)
        for res in self.resources.list(type_id=type_id, department_id=resource_department_id):
            if not res["active"] and not booked[res["resource_id"]]:
                continue
            open_minutes = self._open_minutes(res["resource_id"], date_from, date_to, calendar)
            result.append({"resource_id": res["resource_id"], "name": res["name"],
                           "resource_type": res["resource_type"],
                           "booked_minutes": booked[res["resource_id"]],
                           "open_minutes": open_minutes,
                           "utilisation": _rate(booked[res["resource_id"]], open_minutes)})
        return sorted(result, key=lambda u: (-u["utilisation"], u["name"]))

    def _open_ended_until_now(self, rows):
        """An open-ended loan counts as held up to now (or its start, if later),
        never to its placeholder end date."""
        now = self.service.clock()
        out = []
        for r in rows:
            r = dict(r)
            if r["end_date"] == "9999-12-31":
                start = datetime.fromisoformat(f"{r['booking_date']}T{r['start_time']}")
                end = max(now, start + timedelta(minutes=1))
                r["end_date"], r["end_time"] = end.date().isoformat(), end.strftime("%H:%M")
            out.append(r)
        return out

    def _heatmap(self, rows):
        """cells[weekday][hour] = how many bookings held that hour (any part of it)."""
        cells = [[0] * 24 for _ in range(7)]
        for r in rows:
            if r["status_id"] == Status.CANCELLED:
                continue
            first, last = date.fromisoformat(r["booking_date"]), date.fromisoformat(
                r["end_date"])
            day = first
            while day <= last:              # an overnight booking or loan spans days
                start = to_minutes(r["start_time"]) if day == first else 0
                end = to_minutes(r["end_time"]) if day == last else 24 * 60
                for hour in range(start // 60, (end - 1) // 60 + 1):
                    cells[day.weekday()][hour] += 1
                day += timedelta(days=1)
        peak = None
        for d in range(7):
            for h in range(24):
                if cells[d][h] and (peak is None or cells[d][h] > peak["count"]):
                    peak = {"weekday": d, "hour": h, "count": cells[d][h]}
        return {"cells": cells, "peak": peak}

    def _starts(self, rows):
        """cells[weekday][hour] = bookings starting then (demand, cancellations
        included; declined requests are not demand that was ever accepted)."""
        cells = [[0] * 24 for _ in range(7)]
        for r in rows:
            if r["status_id"] != Status.REJECTED:
                cells[date.fromisoformat(r["booking_date"]).weekday()][
                    to_minutes(r["start_time"]) // 60] += 1
        return {"cells": cells}

    OUTCOMES = ("completed", "no_shows", "uncollected", "released_other", "user_cancelled",
                "admin_cancelled", "closure_cancelled", "other_cancelled")

    def _outcomes(self, where, params):
        penalised = ("EXISTS (SELECT 1 FROM no_show_events e WHERE e.source_type = 'booking'"
                     " AND e.source_id = b.booking_id)")
        resolved = (Status.CANCELLED, Status.COMPLETED, Status.NO_SHOW, Status.RETURNED,
                    Status.RELEASED)
        rows = self._query(
            f"""r.category,
                SUM(b.status_id IN ({Status.COMPLETED}, {Status.RETURNED})),
                SUM(b.status_id = {Status.NO_SHOW}),
                SUM(b.status_id = {Status.RELEASED} AND {penalised}),
                SUM(b.status_id = {Status.RELEASED} AND NOT {penalised}),
                SUM(b.status_id = {Status.CANCELLED} AND b.cancel_source = 'user'),
                SUM(b.status_id = {Status.CANCELLED} AND b.cancel_source = 'admin'),
                SUM(b.status_id = {Status.CANCELLED} AND b.cancel_source = 'closure'),
                SUM(b.status_id = {Status.CANCELLED} AND (b.cancel_source IS NULL
                                                          OR b.cancel_source = 'system'))""",
            where + f" AND b.status_id IN {resolved}", params, " GROUP BY r.category")
        order = list(CATEGORY_LABELS)
        result = []
        for row in sorted(rows, key=lambda r: order.index(r[0]) if r[0] in order else 99):
            counts = dict(zip(self.OUTCOMES, row[1:], strict=True))
            total = sum(counts.values())
            result.append({"category": row[0], "label": CATEGORY_LABELS.get(row[0], row[0]),
                           **counts, "resolved": total,
                           "rates": {k: _rate(v, total) for k, v in counts.items()}})
        return result

    def kpis(self, date_from, date_to):
        """The headline numbers: the period's bookings, and the live state now."""
        where, params = self._where(date_from, date_to, None, None, None)
        total, completed, cancelled, resolved = self._query(
            f"COUNT(*), IFNULL(SUM(b.status_id IN ({Status.COMPLETED}, {Status.RETURNED})), 0),"
            f" IFNULL(SUM(b.status_id = {Status.CANCELLED}), 0),"
            f" IFNULL(SUM(b.status_id IN ({Status.CANCELLED}, {Status.COMPLETED},"
            f" {Status.NO_SHOW}, {Status.RETURNED}, {Status.RELEASED})), 0)", where, params)[0]
        now_text = self.service.clock().isoformat(timespec="minutes")
        live = self.conn.execute(
            f"""SELECT
              (SELECT COUNT(*) FROM bookings WHERE status_id IN ({Status.CONFIRMED},
                 {Status.PENDING_APPROVAL}) AND booking_date || 'T' || start_time > :now),
              (SELECT COUNT(*) FROM resources WHERE active = 1),
              (SELECT COUNT(*) FROM bookings WHERE status_id = {Status.PENDING_APPROVAL}),
              (SELECT COUNT(*) FROM bookings WHERE status_id = {Status.CHECKED_OUT}),
              (SELECT COUNT(*) FROM bookings WHERE status_id = {Status.CHECKED_OUT}
                 AND end_date != '9999-12-31'
                 AND (CASE WHEN end_time = '24:00' THEN date(end_date, '+1 day') || 'T00:00'
                      ELSE end_date || 'T' || end_time END) < :now),
              (SELECT COUNT(*) FROM institutional_students WHERE is_restricted = 1)
                + (SELECT COUNT(*) FROM institutional_staff WHERE is_restricted = 1),
              (SELECT COUNT(*) FROM no_show_appeals WHERE status = 'pending')""",
            {"now": now_text}).fetchone()
        keys = ("upcoming", "active_resources", "pending_requests", "checked_out", "overdue",
                "restricted", "pending_appeals")
        return {"total": total, "completed": completed, "cancelled": cancelled,
                "resolved": resolved, "cancellation_rate": _rate(cancelled, resolved),
                **dict(zip(keys, live, strict=True))}

    def underused(self, today, limit=10):
        """Active resources with the lowest utilisation over the 30 days before
        today: occupied time / available time.

        Rooms, labs and in-place equipment: occupied = bookings that used the
        space (completed, or still confirmed); no-shows and cancellations didn't
        occupy it. Available = opening hours (own or campus) minus closures.
        Devices: occupied = the time they were physically out (collected ->
        returned, or until now); available = the whole window, because loans run
        day and night. The window starts on the day the resource was created
        (from the audit log) if that is later. A resource with no available time
        is not ranked (no division by zero)."""
        start, end = today - timedelta(days=30), today - timedelta(days=1)
        calendar = self._calendar(start, end)
        created = {}
        for target, at in self.conn.execute(
                "SELECT target_id, MIN(created_at) FROM audit_logs WHERE action ="
                " 'resource_created' AND target_type = 'resource' GROUP BY target_id"):
            if str(target).isdigit():
                created[int(target)] = date.fromisoformat(at[:10])
        used = defaultdict(int)
        for r in self.conn.execute(
                "SELECT resource_id, booking_date, end_date, start_time, end_time FROM bookings"
                f" WHERE status_id IN ({Status.CONFIRMED}, {Status.COMPLETED})"
                " AND booking_type NOT IN ('device_loan', 'computer_request')"
                " AND booking_date BETWEEN ? AND ?", (iso(start), iso(end))):
            used[r["resource_id"]] += _minutes(r)
        window = (datetime.combine(start, time()), datetime.combine(end + timedelta(days=1),
                                                                     time()))
        now = self.service.clock()
        for r in self.conn.execute(
                "SELECT resource_id, collected_at, actual_return_at FROM bookings"
                f" WHERE status_id IN ({Status.CHECKED_OUT}, {Status.RETURNED})"
                " AND collected_at IS NOT NULL AND collected_at < ?",
                (window[1].isoformat(timespec="minutes"),)):
            out = max(datetime.fromisoformat(r["collected_at"]), window[0])
            back = min(datetime.fromisoformat(r["actual_return_at"]) if r["actual_return_at"]
                       else now, window[1])
            used[r["resource_id"]] += max(0, int((back - out).total_seconds() // 60))
        result = []
        for res in self.resources.list(active_only=True):
            first = max(start, created.get(res["resource_id"], start))
            if first > end:
                continue
            if res["category"] == "physical_device":
                available = ((end - first).days + 1) * 24 * 60
            else:
                available = self._open_minutes(res["resource_id"], first, end, calendar)
            if not available:
                continue
            result.append({"resource_id": res["resource_id"], "name": res["name"],
                           "category": res["category"], "resource_type": res["resource_type"],
                           "occupied_minutes": used[res["resource_id"]],
                           "open_minutes": available,
                           "utilisation": used[res["resource_id"]] / available})
        return sorted(result, key=lambda u: (u["utilisation"], u["name"]))[:limit]

    def _weekly(self, rows, date_from, date_to):
        weeks = {}
        monday = date_from - timedelta(days=date_from.weekday())
        while monday <= date_to:
            iso_week = monday.isocalendar()
            covered = sum(1 for i in range(7)
                          if date_from <= monday + timedelta(days=i) <= date_to)
            weeks[monday] = {"label": f"{iso_week.year}-W{iso_week.week:02d}",
                             "week_start": monday.isoformat(), "count": 0, "cancelled": 0,
                             "partial": covered < 7}
            monday += timedelta(weeks=1)
        for r in rows:
            d = date.fromisoformat(r["booking_date"])
            week = weeks[d - timedelta(days=d.weekday())]
            week["cancelled" if r["status_id"] == Status.CANCELLED else "count"] += 1
        return list(weeks.values())

    def _lead_time(self, rows):
        counts = {label: 0 for label, _, _ in LEAD_BUCKETS}
        for r in rows:
            days = (date.fromisoformat(r["booking_date"]) - date.fromisoformat(r["created_on"])).days
            days = max(days, 0)
            for label, low, high in LEAD_BUCKETS:
                if low <= days <= high:
                    counts[label] += 1
                    break
        return [{"label": label, "count": counts[label]} for label, _, _ in LEAD_BUCKETS]

    def _insights(self, report):
        """Plain-language findings for the Learning Resources team."""
        out = []
        util = [u for u in report["utilisation"] if u["open_minutes"]]
        if len(util) >= 2:
            top, low = util[0], util[-1]
            out.append(f"{top['name']} was the busiest resource ({top['utilisation']:.0%} of its "
                       "open hours).")
            out.append(f"{low['name']} was the least used resource ({low['utilisation']:.0%} of "
                       "open hours) - consider promoting it, changing its hours or repurposing it.")
        peak = report["heatmap"]["peak"]
        if peak:
            out.append(f"The busiest time was {DAY_NAMES[peak['weekday']]} around "
                       f"{peak['hour']:02d}:00 ({peak['count']} bookings held that hour).")
        s = report["summary"]
        if s["no_show_rate"] >= 0.1:
            out.append(f"{s['no_show_rate']:.0%} of bookings with a known outcome were no-shows; "
                       "reminders and the no-show limit are designed to reduce this.")
        if s["cancellation_rate"] >= 0.15:
            out.append(f"{s['cancellation_rate']:.0%} of bookings were cancelled.")
        if not s["total"]:
            out.append("There were no bookings in this period.")
        return out
