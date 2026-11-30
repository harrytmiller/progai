"""Fill the database with realistic demo data for the presentation.

    python seed.py            # create bookings.db with demo data
    python seed.py --reset    # delete and recreate it

All bookings go through BookingService, so the seeded data obeys the same
clash and opening-hours rules as the live app (clashing attempts are skipped).

Demo accounts (passwords meet the password policy):
    admin@uni.ac.uk   / Admin-demo-2026     (admin)
    staff@uni.ac.uk   / Staff-demo-2026     (staff, WMG)
    student@uni.ac.uk / Student-demo-2026   (student, University ID 1000001)
"""

import argparse
import random
from datetime import date, datetime, timedelta
from pathlib import Path

from werkzeug.security import generate_password_hash

from booking_system.db import Status, connect, init_db, transaction
from booking_system.repositories import (AvailabilityRepository, DepartmentRepository,
                                         ResourceRepository, UserRepository,
                                         WaitlistRepository)
from booking_system.services import BookingError, BookingRequest, BookingService
from booking_system.validation import from_minutes

DB_PATH = Path(__file__).with_name("bookings.db")
ADMIN_PASSWORD = "Admin-demo-2026"
STAFF_PASSWORD = "Staff-demo-2026"
STUDENT_PASSWORD = "Student-demo-2026"

DEPARTMENTS = {
    "WMG": ["MSc Applied Artificial Intelligence", "MSc Cyber Security Management",
            "MSc Engineering Business Management"],
    "Computer Science": ["BSc Computer Science", "MSc Data Analytics"],
    "Engineering": ["BEng Mechanical Engineering", "MEng Civil Engineering"],
    "Business School": ["BSc Management", "MSc Finance"],
    "Life Sciences": ["BSc Biomedical Science"],
    "History": ["BA History"],
}

# name, type, department (None = shared), location, capacity, step-free, popularity weight
RESOURCES = [
    ("Library Study Room 1", "Study room", None, "Library, Floor 1", 4, True, 9),
    ("Library Study Room 2", "Study room", None, "Library, Floor 1", 4, True, 20),
    ("Library Study Room 3", "Study room", None, "Library, Floor 2", 6, True, 7),
    ("Library Quiet Pod A", "Study room", None, "Library, Floor 3", 1, True, 6),
    ("Library Quiet Pod B", "Study room", None, "Library, Floor 3", 1, False, 3),
    ("IMC Computer Lab 1", "Computer lab", "WMG", "International Manufacturing Centre", 30, True, 6),
    ("CS Lab 0.03", "Computer lab", "Computer Science", "Computer Science 0.03", 40, True, 5),
    ("Engineering Design Lab", "Computer lab", "Engineering", "Engineering F2.10", 24, True, 3),
    ("GPU Workstation 1", "Specialist equipment", "WMG", "IMC 1.21", 1, True, 18),
    ("GPU Workstation 2", "Specialist equipment", "WMG", "IMC 1.21", 1, True, 6),
    ("3D Printer (Ultimaker S5)", "Specialist equipment", "Engineering", "Engineering Makerspace", 1, True, 2),
    ("VR Headset Kit", "Specialist equipment", None, "Library Hub", 2, True, 1),
    ("Podcast Recording Booth", "Specialist equipment", None, "Library Hub", 3, False, 1),
    ("Academic Writing Support", "Academic support session", None, "Library, Floor 1 desk", 1, True, 5),
    ("Maths & Stats Drop-in", "Academic support session", None, "Library, Floor 2 desk", 1, True, 4),
    ("Python Programming Clinic", "Academic support session", "WMG", "IMC 0.08", 1, True, 4),
    ("Group Space Oculus 1", "Group-work space", None, "Oculus Building", 8, True, 8),
    ("Group Space Oculus 2", "Group-work space", None, "Oculus Building", 8, True, 7),
    ("Teaching Grid Pod", "Group-work space", None, "Library, Floor 2", 10, True, 4),
    ("Business School Syndicate Room", "Group-work space", "Business School", "WBS 2.006", 12, False, 2),
    ("Humanities Seminar Room", "Group-work space", "History", "Humanities H0.52", 15, True, 1),
]

TYPE_REASONS = {
    "Study room": ["Individual study", "Revision / exam preparation", "Coursework or assignment",
                   "Group project work", "Accessibility requirement"],
    "Computer lab": ["Coursework or assignment", "Practical / lab work", "Group project work"],
    "Specialist equipment": ["Practical / lab work", "Coursework or assignment", "Other"],
    "Academic support session": ["Academic support appointment"],
    "Group-work space": ["Group project work", "Revision / exam preparation", "Other"],
}
TYPE_DURATIONS = {  # minutes and weights
    "Study room": ([60, 90, 120, 180], [3, 2, 4, 2]),
    "Computer lab": ([60, 120, 180], [2, 4, 2]),
    "Specialist equipment": ([60, 120, 180], [3, 3, 2]),
    "Academic support session": ([30], [1]),
    "Group-work space": ([60, 90, 120], [3, 2, 3]),
}
FIRST_NAMES = ["Aisha", "Ben", "Chen", "Daniel", "Elena", "Farah", "George", "Hana", "Ibrahim",
               "Jade", "Kofi", "Lucy", "Mohammed", "Nina", "Oliver", "Priya", "Qasim", "Rosa",
               "Sam", "Tariq", "Uma", "Victor", "Wei", "Yusuf", "Zara", "Amara", "Leo", "Mei"]
LAST_NAMES = ["Ahmed", "Brown", "Chen", "Davies", "Evans", "Fernandes", "Garcia", "Hughes",
              "Iqbal", "Jones", "Kaur", "Li", "Mensah", "Nowak", "Okafor", "Patel", "Roberts",
              "Singh", "Taylor", "Wang", "Williams", "Zhang"]
WEEKDAY_WEIGHT = [9, 11, 12, 10, 6, 3, 0]          # Mon..Sun
HOUR_WEIGHT = {8: 1, 9: 4, 10: 7, 11: 8, 12: 6, 13: 7, 14: 9, 15: 8, 16: 6, 17: 5, 18: 4, 19: 3}


def seed(db_path=DB_PATH, today=None, weeks_back=9, weeks_ahead=2, rng_seed=42):
    rng = random.Random(rng_seed)
    today = today or date.today()
    conn = connect(str(db_path))
    init_db(conn)

    depts = DepartmentRepository(conn)
    dept_ids = {name: depts.get_or_create(name) for name in DEPARTMENTS}

    users = UserRepository(conn)
    users.create("9000001", "Learning Resources Admin", "admin@uni.ac.uk",
                 generate_password_hash(ADMIN_PASSWORD), role="admin")
    staff_id = users.create("8000001", "Sam Okafor", "staff@uni.ac.uk",
                            generate_password_hash(STAFF_PASSWORD), role="staff",
                            department_id=dept_ids["WMG"])
    demo_id = users.create("1000001", "Demo Student", "student@uni.ac.uk",
                           generate_password_hash(STUDENT_PASSWORD), role="student",
                           department_id=dept_ids["WMG"],
                           course="MSc Applied Artificial Intelligence")
    shared_hash = generate_password_hash(STUDENT_PASSWORD)  # hashing is slow; reuse it
    student_ids = []
    dept_weights = {"WMG": 6, "Computer Science": 4, "Engineering": 3, "Business School": 3,
                    "Life Sciences": 2, "History": 1}
    for i in range(160):
        dept = rng.choices(list(dept_weights), list(dept_weights.values()))[0]
        first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
        uid = f"{2100000 + i * 7:07d}"
        student_ids.append(users.create(
            uid, f"{first} {last}", f"{first.lower()}.{last.lower()}.{i}@uni.ac.uk",
            shared_hash, role="student", department_id=dept_ids[dept],
            course=rng.choice(DEPARTMENTS[dept])))
    # A few people book much more than others (realistic skew)
    keen = rng.sample(student_ids, 25)

    resources = ResourceRepository(conn)
    type_ids = {t["name"]: t["type_id"] for t in resources.types()}
    res = []
    for name, rtype, dept, loc, cap, acc, weight in RESOURCES:
        rid = resources.create(name, type_ids[rtype], loc, cap, acc,
                               dept_ids.get(dept) if dept else None)
        res.append((rid, rtype, cap, weight))

    # Fixed "now" so seeded future bookings are always in the future.
    service = BookingService(conn, clock=lambda: datetime.combine(today, datetime.min.time()))
    next_monday = today + timedelta(days=(7 - today.weekday()) % 7 + 7)
    service.availability.add_closure(next_monday.isoformat(), "PC upgrade", res[6][0])
    service.availability.add_closure((next_monday + timedelta(days=2)).isoformat(), "Fire drill",
                                     None, "12:00", "13:00")
    # The Engineering Design Lab keeps shorter hours than the campus (per-resource hours)
    hours = AvailabilityRepository(conn)
    for dow in range(5):
        hours.set_resource_hours(res[7][0], dow, "10:00", "18:00", False)
    for dow in (5, 6):
        hours.set_resource_hours(res[7][0], dow, "10:00", "17:00", True)

    start_day = today - timedelta(weeks=weeks_back)
    end_day = today + timedelta(weeks=weeks_ahead)
    with transaction(conn):        # one transaction for the whole run: much faster
        created, skipped = _bookings(conn, service, rng, res, student_ids, keen, start_day,
                                     end_day, today)
        _demo_extras(conn, service, res, staff_id, demo_id, today)
    conn.close()
    return created, skipped


def _bookings(conn, service, rng, res, student_ids, keen, start_day, end_day, today):
    created = skipped = 0
    d = start_day
    while d <= end_day:
        # demand ramps up towards the end of term (coursework deadlines)
        progress = (d - start_day).days / max((end_day - start_day).days, 1)
        n = int(WEEKDAY_WEIGHT[d.weekday()] * (4.0 + 4.0 * progress))
        if d > today:
            n = int(n * (0.85 - 0.3 * (d - today).days / 14))  # fewer bookings far ahead
        for _ in range(max(n, 0)):
            rid, rtype, cap, _ = rng.choices(res, [r[3] for r in res])[0]
            durations, weights = TYPE_DURATIONS[rtype]
            duration = rng.choices(durations, weights)[0]
            user = rng.choice(keen) if rng.random() < 0.35 else rng.choice(student_ids)
            attendees = 1 if cap == 1 else rng.randint(1, min(cap, 6))
            reason = rng.choice(TYPE_REASONS[rtype])
            booking_id = None
            for _attempt in range(4):  # if the time is taken, a student tries another time
                hour = rng.choices(list(HOUR_WEIGHT), list(HOUR_WEIGHT.values()))[0]
                start = hour * 60 + rng.choice([0, 30])
                req = BookingRequest(rid, d, from_minutes(start),
                                     from_minutes(start + duration), reason, attendees)
                try:
                    booking_id = service.create(user, req, enforce_policy=False, notify=False)
                    break
                except BookingError:
                    skipped += 1
            if booking_id is None:
                continue
            created += 1
            # realistic lead time: most bookings are made 0-7 days ahead
            lead = min(rng.choices([0, 1, 2, 3, 5, 7, 10, 14], [3, 4, 3, 2, 2, 2, 1, 1])[0],
                       max((d - start_day).days, 0))
            made = f"{d - timedelta(days=lead)} {rng.randint(8, 20):02d}:{rng.randint(0, 59):02d}:00"
            conn.execute("UPDATE bookings SET created_at = ? WHERE booking_id = ?",
                         (made, booking_id))
            roll = rng.random()
            cancel_rate = 0.20 if rtype == "Group-work space" else 0.10
            if roll < cancel_rate:
                service.bookings.update(booking_id, status_id=Status.CANCELLED)
            elif d < today:
                if roll < cancel_rate + 0.07:
                    service.bookings.update(booking_id, status_id=Status.NO_SHOW)
                else:
                    service.bookings.update(booking_id, status_id=Status.COMPLETED,
                                            checked_in_at=f"{d}T{from_minutes(start)}")
            elif d == date.today() and roll > cancel_rate + 0.07 and \
                    datetime.combine(d, datetime.min.time()) + timedelta(minutes=start) <= datetime.now():
                # today's bookings that have already started: most people turned up
                service.bookings.update(booking_id, checked_in_at=f"{d}T{from_minutes(start)}")
        d += timedelta(days=1)
    return created, skipped


def _demo_extras(conn, service, res, staff_id, demo_id, today):
    """Things the demo should show: a no-show counter, a recurring series,
    someone on a waiting list."""
    def book_somewhere(day, status=None):
        """Book the demo student into the first free study space and hour that day."""
        for rid in (res[0][0], res[2][0], res[3][0], res[16][0]):
            for hour in range(9, 19):
                try:
                    bid = service.create(demo_id, BookingRequest(
                        rid, day, f"{hour:02d}:00", f"{hour + 1:02d}:00", "Individual study", 1),
                        enforce_policy=False, notify=False)
                except BookingError:
                    continue
                if status == Status.COMPLETED:
                    service.bookings.update(bid, status_id=status,
                                            checked_in_at=f"{day}T{hour:02d}:00")
                elif status:
                    service.bookings.update(bid, status_id=status)
                return bid
        return None

    def weekday(offset):
        day = today + timedelta(days=offset)
        while day.weekday() >= 5:
            day += timedelta(days=1 if offset > 0 else -1)
        return day

    for offset in (-12, -6):           # two completed visits ...
        book_somewhere(weekday(offset), Status.COMPLETED)
    book_somewhere(weekday(-3), Status.NO_SHOW)   # ... one recent no-show (shows the counter)
    # ... and one upcoming booking to reschedule or cancel. Kept to one so that even if
    # the data is seeded days before the demo and it ages into a no-show, the demo
    # student stays below the 3-no-show limit and can still book live.
    book_somewhere(weekday(3))
    first = today + timedelta(days=(3 - today.weekday()) % 7 or 7)   # next Thursday
    try:                               # a weekly Python clinic run by staff
        service.create_series(staff_id, res[15][0], first, "16:00", "17:00", occurrences=6,
                              interval_weeks=1, reason="Teaching or workshop", attendees=1,
                              actor_id=staff_id)
    except BookingError:
        pass
    tomorrow = today + timedelta(days=1)
    taken = service.bookings.for_resource_on(res[1][0], tomorrow.isoformat())
    if taken:                          # the demo student waits for the busiest study room
        b = taken[0]
        WaitlistRepository(conn).add(demo_id, res[1][0], tomorrow.isoformat(), b["start_time"],
                                     b["end_time"], "Individual study", 1)
    conn.execute("DELETE FROM notifications")   # seeding shouldn't leave a pile of alerts
    conn.execute("DELETE FROM emails")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reset", action="store_true", help="delete the existing database first")
    args = parser.parse_args()
    if DB_PATH.exists():
        if not args.reset:
            raise SystemExit(f"{DB_PATH.name} already exists. Use --reset to recreate it.")
        # WAL mode keeps two side files next to the database; remove them too,
        # or SQLite could replay stale changes into the fresh database.
        # (Stop the web server first so it doesn't hold the old files open.)
        for suffix in ("", "-wal", "-shm"):
            Path(f"{DB_PATH}{suffix}").unlink(missing_ok=True)
    made, clashes = seed()
    print(f"Created {made} bookings ({clashes} clashing attempts rejected by the rules).")
    print("Dates are relative to today: run this again right before a demo.")
    print(f"Admin: admin@uni.ac.uk / {ADMIN_PASSWORD}   Staff: staff@uni.ac.uk / "
          f"{STAFF_PASSWORD}   Student: student@uni.ac.uk / {STUDENT_PASSWORD}")
