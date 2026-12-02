"""Fill a DEVELOPMENT database with realistic, made-up demo data.

    python seed.py            # create bookings.db with demo data
    python seed.py --reset    # delete and recreate it

Never run against real data: it refuses when APP_ENV=production, and it only
creates a database that doesn't exist yet (or one you asked it to --reset).
Every person, ID and email here is fictional; the institutional directory it
fills is a stand-in for the university's real student and staff records.
It is deterministic (fixed random seed), so two runs on the same day give the
same data.

All bookings and every status change go through BookingService, so the seeded
data obeys the same rules as the live app (clashing attempts are skipped), and
the audit log and the directory's no-show counters are consistent.

Demo accounts (passwords meet the password policy):
    admin@uni.ac.uk   / Admin-demo-2026     (staff S800000, Learning Resources; an admin
                                             because ADMIN_EMAILS in .env lists it)
    staff@uni.ac.uk   / Staff-demo-2026     (staff S800001, WMG)
    student@uni.ac.uk / Student-demo-2026   (student 1000001)
Directory people without an account, to try registration and guest booking:
    staff   S800003 harrytmiller42@gmail.com (Harry Miller: register as staff; listed in
                                             ADMIN_EMAILS, so the account is an admin)
    student 1000002 priya.shah@uni.ac.uk    (has 2 guest bookings: register to link them)
    student 1000003 tom.reed@uni.ac.uk      (no bookings: register or book as a guest)
    staff   S800002 dr.lena.fox@uni.ac.uk   (no account yet)
    student 1000004 max.cole@uni.ac.uk      (restricted by an admin)
Codes are "emailed" to the server log and the admin Outbox page in development.
Admin access comes only from ADMIN_EMAILS: if there is no .env file yet, this
script creates one from .env.example (which lists both admin addresses).

Availability (what an admin sets; a new database has none): hourly slots for the
study rooms, group-work spaces, labs and classrooms, all inside 08:00-20:00, and
opening hours for specialist equipment and support sessions. Devices need none:
they are collected and returned between 09:00 and 16:00 on any day.
"""

import argparse
import json
import os
import random
from datetime import date, datetime, time, timedelta
from pathlib import Path

from booking_system import database_path, load_env_file
from booking_system.db import Status, connect, init_db, transaction
from booking_system.passwords import hash_password
from booking_system.permissions import (
    admin_emails,
    configure_admins,
    parse_admin_emails,
)
from booking_system.repositories import (
    AvailabilityRepository,
    DepartmentRepository,
    DirectoryRepository,
    ResourceRepository,
    UserRepository,
    WaitlistRepository,
)
from booking_system.services import BookingError, BookingRequest, BookingService
from booking_system.timeutil import utc_stamp
from booking_system.validation import from_minutes, to_minutes

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"
ADMIN_EMAIL = "admin@uni.ac.uk"
# The project owner's admin address: a staff record (no account), so registering
# as staff with it - and listing it in ADMIN_EMAILS - gives an admin account
OWNER_STAFF = ("S800003", "harrytmiller42@gmail.com", "Harry Miller", "Learning Resources")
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
    # (later additions are appended at the end so the indexes below stay put)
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
    # Phase 1: classrooms for staff events, and individually numbered devices
    # (weight 0: the random history doesn't book them; the demo extras do)
    ("Teaching Room R0.12", "Classroom", None, "Rootes Building R0.12", 40, True, 0),
    ("Seminar Room S1.04", "Classroom", "WMG", "IMC S1.04", 25, True, 0),
    *[(f"Laptop {n:02d}", "Computer", None, "IT Services desk", 1, True, 0) for n in range(1, 11)],
    *[(f"Camera {n:02d}", "Camera", None, "Media Loans desk", 1, True, 0) for n in range(1, 11)],
    *[(f"Audio Kit {n:02d}", "Audio kit", None, "Media Loans desk", 1, True, 0)
      for n in range(1, 9)],
    ("Old Study Room 9", "Study room", None, "Library, Floor 4 (closed)", 4, True, 0),
    ("Library Ground Floor Study Room", "Study room", None, "Library, Ground floor", 4, True, 3),
]
INACTIVE = {"Old Study Room 9", "Laptop 10"}

TYPE_REASONS = {
    "Study room": ["Individual study", "Revision / exam preparation", "Coursework or assignment",
                   "Group project work", "Accessibility requirement"],
    "Computer lab": ["Coursework or assignment", "Practical / lab work", "Group project work"],
    "Specialist equipment": ["Practical / lab work", "Coursework or assignment", "Other"],
    "Academic support session": ["Academic support appointment"],
    "Group-work space": ["Group project work", "Revision / exam preparation", "Other"],
}
# Availability slots for the rooms: one-hour slots, all inside 08:00-20:00 (the
# only times rooms can be available). {weekday: (first start, last end)}
WEEKDAYS = range(5)
ROOM_SLOTS = {"Study room": {**{d: ("08:00", "20:00") for d in WEEKDAYS}, 5: ("10:00", "17:00")},
              "Group-work space": {**{d: ("08:00", "20:00") for d in WEEKDAYS},
                                   5: ("10:00", "17:00")},
              "Classroom": {d: ("09:00", "18:00") for d in WEEKDAYS},
              "Computer lab": {d: ("09:00", "18:00") for d in WEEKDAYS}}
OWN_SLOTS = {"Engineering Design Lab": {d: ("10:00", "18:00") for d in WEEKDAYS}}
# Devices: collected and returned on weekdays, at any time 09:00-16:00
DEVICE_DAYS = WEEKDAYS
# Opening hours, for specialist equipment and support sessions (rooms use their
# slots; devices their collection days): (weekday, opens, closes, closed)
OPENING_HOURS = [(0, "08:00", "21:00", 0), (1, "08:00", "21:00", 0), (2, "08:00", "21:00", 0),
                 (3, "08:00", "21:00", 0), (4, "08:00", "19:00", 0), (5, "10:00", "17:00", 0),
                 (6, "10:00", "17:00", 1)]
# How many back-to-back one-hour slots a booking of that type takes, and weights
SLOT_COUNTS = {"Study room": ([1, 2], [3, 2]), "Group-work space": ([1, 2], [2, 3]),
               "Classroom": ([1, 2], [2, 1]), "Computer lab": ([1, 2, 3], [2, 3, 1])}
# What each loanable device is: units differ, so people choose the spec they need
DEVICE_SPECS = {
    "Laptop": lambda n: {"Model": "Dell Latitude 7440", "Processor": "Intel Core i7",
                         "Memory": "32 GB" if n > 6 else "16 GB",
                         "Storage": "1 TB SSD" if n > 6 else "512 GB SSD",
                         "System": "Windows 11"},
    "Camera": lambda n: {"Model": "Canon EOS R50" if n <= 6 else "Sony ZV-E10",
                         "Lens": "RF-S 18-45 mm" if n <= 6 else "E 16-50 mm",
                         "Video": "4K", "Batteries": "2"},
    "Audio Kit": lambda n: {"Recorder": "Zoom H5", "Microphones": "2 lavalier" if n <= 4
                            else "1 shotgun + 1 lavalier", "Headphones": "Sony MDR-7506"},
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


def seed(db_path=None, today=None, weeks_back=9, weeks_ahead=2, rng_seed=42):
    """Admin decisions in the demo history are made by the demo admin, so it has
    admin access while seeding (as ADMIN_EMAILS gives it in the running app)."""
    configured = admin_emails()
    configure_admins(configured | {ADMIN_EMAIL})
    try:
        return _seed(db_path or database_path(), today, weeks_back, weeks_ahead, rng_seed)
    finally:
        configure_admins(configured)


def _seed(db_path, today, weeks_back, weeks_ahead, rng_seed):
    rng = random.Random(rng_seed)
    today = today or date.today()
    conn = connect(str(db_path))
    init_db(conn)

    depts = DepartmentRepository(conn)
    dept_ids = {name: depts.get_or_create(name) for name in DEPARTMENTS}

    users = UserRepository(conn)
    directory = DirectoryRepository(conn)
    verified = utc_stamp(datetime.combine(today, datetime.min.time()))   # UTC, as stored

    def student(number, name, email, course, password_hash="", department=None):
        """A directory record plus a linked account (password_hash None: record only)."""
        directory.add("student", number, email, name, course, department)  # never overwrites
        if password_hash is None:
            return None
        return users.create(number, name, email, password_hash, role="student",
                            department_id=dept_ids.get(department), course=course,
                            student_number=number, verified_at=verified)

    # The admin is a member of staff (Learning Resources) like any other; being
    # listed in ADMIN_EMAILS is what gives the account admin access.
    directory.add("staff", "S800000", ADMIN_EMAIL, "Alex Morgan", "Learning Resources")
    admin_id = users.create("S800000", "Alex Morgan", ADMIN_EMAIL, hash_password(ADMIN_PASSWORD),
                            role="staff", department_id=depts.get_or_create("Learning Resources"),
                            staff_id="S800000", verified_at=verified)
    directory.add("staff", "S800001", "staff@uni.ac.uk", "Sam Okafor", "WMG")
    staff_id = users.create("S800001", "Sam Okafor", "staff@uni.ac.uk",
                            hash_password(STAFF_PASSWORD), role="staff",
                            department_id=dept_ids["WMG"], staff_id="S800001",
                            verified_at=verified)
    demo_id = student("1000001", "Demo Student", "student@uni.ac.uk",
                      "MSc Applied Artificial Intelligence", hash_password(STUDENT_PASSWORD),
                      "WMG")
    # Directory people with no account yet (registration, guest booking, linking)
    student("1000002", "Priya Shah", "priya.shah@uni.ac.uk", "BSc Computer Science", None)
    student("1000003", "Tom Reed", "tom.reed@uni.ac.uk", "BA History", None)
    student("1000004", "Max Cole", "max.cole@uni.ac.uk", "BSc Management", None)
    directory.add("staff", "S800002", "dr.lena.fox@uni.ac.uk", "Dr Lena Fox",
                  "Computer Science")
    directory.add("staff", *OWNER_STAFF)          # no account: its owner registers
    directory.set_restricted("student", "1000004", True)
    shared_hash = hash_password(STUDENT_PASSWORD)  # hashing is slow on purpose; reuse it
    student_ids = []
    dept_weights = {"WMG": 6, "Computer Science": 4, "Engineering": 3, "Business School": 3,
                    "Life Sciences": 2, "History": 1}
    for i in range(160):
        dept = rng.choices(list(dept_weights), list(dept_weights.values()))[0]
        first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
        uid = f"{2100000 + i * 7:07d}"
        student_ids.append(student(uid, f"{first} {last}",
                                   f"{first.lower()}.{last.lower()}.{i}@uni.ac.uk",
                                   rng.choice(DEPARTMENTS[dept]), shared_hash, dept))
    # Staff who teach in the labs and classrooms (only staff can book those)
    staff_ids = []
    for i in range(12):
        dept = rng.choice(list(DEPARTMENTS))
        first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
        number, email = f"S81{i:04d}", f"{first.lower()}.{last.lower()}.s{i}@uni.ac.uk"
        directory.add("staff", number, email, f"Dr {first} {last}", dept)
        staff_ids.append(users.create(number, f"Dr {first} {last}", email, shared_hash,
                                      role="staff", department_id=dept_ids[dept],
                                      staff_id=number, verified_at=verified))
    # A few people book much more than others (realistic skew)
    keen = rng.sample(student_ids, 25)

    resources = ResourceRepository(conn)
    type_ids = {t["name"]: t["type_id"] for t in resources.types()}
    res = []
    for name, rtype, dept, loc, cap, acc, weight in RESOURCES:
        rid = resources.create(name, type_ids[rtype], loc, cap, acc,
                               dept_ids.get(dept) if dept else None,
                               active=name not in INACTIVE)
        res.append((rid, rtype, cap, weight))
    hours = AvailabilityRepository(conn)
    for dow, opens, closes, closed in OPENING_HOURS:
        hours.set_hours(dow, opens, closes, closed)
    # Fixed "now" so seeded future bookings are always in the future.
    service = BookingService(conn, clock=lambda: datetime.combine(today, datetime.min.time()))
    next_monday = today + timedelta(days=(7 - today.weekday()) % 7 + 7)
    service.availability.add_closure(next_monday.isoformat(), "PC upgrade", res[6][0])
    service.availability.add_closure((next_monday + timedelta(days=2)).isoformat(), "Fire drill",
                                     None, "12:00", "13:00")
    _add_slots(conn, res)
    for rid, *_ in res:
        if ResourceRepository(conn).get(rid)["category"] == "physical_device":
            hours.set_device_days(rid, DEVICE_DAYS)
    for name, *_ in RESOURCES:
        family, _, number = name.rpartition(" ")
        if family in DEVICE_SPECS:
            conn.execute("UPDATE resources SET attributes = ? WHERE name = ?",
                         (json.dumps(DEVICE_SPECS[family](int(number))), name))

    start_day = today - timedelta(weeks=weeks_back)
    end_day = today + timedelta(weeks=weeks_ahead)
    with transaction(conn):        # one transaction for the whole run: much faster
        created, skipped = _bookings(conn, service, rng, res, student_ids, keen, start_day,
                                     end_day, today, staff_ids, admin_id)
        _demo_extras(conn, service, res, staff_id, demo_id, today)
        _phase1_extras(conn, res, staff_id, demo_id, student_ids, today)
    conn.close()
    return created, skipped


LAB_TYPES = {"Computer lab", "Classroom"}


def _add_slots(conn, res):
    """One-hour availability slots for every study room, group-work space, lab and
    classroom (what an admin sets on the Manage resources page), inside 08:00-20:00."""
    hours = AvailabilityRepository(conn)
    names = {row[0]: name for row, (name, *_rest) in zip(res, RESOURCES, strict=True)}
    for rid, rtype, _cap, _weight in res:
        pattern = OWN_SLOTS.get(names[rid]) or ROOM_SLOTS.get(rtype)
        for dow, (first, last) in (pattern or {}).items():
            at = to_minutes(first)
            while at + 60 <= to_minutes(last):
                hours.add_slot(rid, dow, from_minutes(at), from_minutes(at + 60))
                at += 60


def _bookings(conn, service, rng, res, student_ids, keen, start_day, end_day, today, staff_ids,
              admin_id):
    """Booking history. Each person misses at most one booking in the history
    (realistic under the no-show rule: a second missed day suspends booking);
    the demo scenarios add the suspensions on purpose."""
    created = skipped = 0
    missed = set()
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
            if rtype in LAB_TYPES:              # labs and classrooms are staff-only
                user = rng.choice(staff_ids)
            else:
                user = rng.choice(keen) if rng.random() < 0.35 else rng.choice(student_ids)
            attendees = 1 if cap == 1 else rng.randint(1, min(cap, 6))
            reason = rng.choice(TYPE_REASONS[rtype])
            booking_id = None
            slots = service.availability.slots(rid, d.weekday())
            for _attempt in range(4):  # if the time is taken, a student tries another time
                if rtype in ROOM_SLOTS:
                    if not slots:
                        break
                    counts, weights = SLOT_COUNTS[rtype]
                    k = rng.choices(counts, weights)[0]
                    first = rng.randrange(max(len(slots) - k + 1, 1))
                    run = slots[first:first + k]
                    start, end = to_minutes(run[0]["start_time"]), to_minutes(run[-1]["end_time"])
                else:
                    hour = rng.choices(list(HOUR_WEIGHT), list(HOUR_WEIGHT.values()))[0]
                    start = hour * 60 + rng.choice([0, 30])
                    end = start + duration
                req = BookingRequest(rid, d, from_minutes(start), from_minutes(end), reason,
                                     attendees)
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
            hour, minute = rng.randint(8, 20), rng.randint(0, 59)     # local time it was made
            made = utc_stamp(datetime.combine(d - timedelta(days=lead), time(hour, minute)))
            conn.execute("UPDATE bookings SET created_at = ? WHERE booking_id = ?",
                         (made, booking_id))
            roll = rng.random()
            cancel_rate = 0.20 if rtype == "Group-work space" else 0.10
            booking = service.bookings.get(booking_id)
            if booking["booking_type"] == "equipment_request" and roll >= cancel_rate:
                booking = service.transition(booking, Status.CONFIRMED, admin_id,
                                             "approved for demo data", admin=True)
            if roll < cancel_rate:          # cancelled in advance: replayed the day before
                before = datetime.combine(min(today, d - timedelta(days=1)), datetime.min.time())
                BookingService(conn, clock=lambda t=before: t)._cancel(
                    booking, user, "plans changed", notify=False)
            elif d < today:
                if roll < cancel_rate + 0.07 and user not in missed:
                    missed.add(user)
                    service.record_no_show(booking)
                else:
                    service.bookings.update(booking_id,
                                            checked_in_at=f"{d}T{from_minutes(start)}")
                    service.complete(service.bookings.get(booking_id))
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
                    service.bookings.update(bid, checked_in_at=f"{day}T{hour:02d}:00")
                    service.complete(service.bookings.get(bid))
                elif status == Status.NO_SHOW:
                    service.record_no_show(service.bookings.get(bid))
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
    taken = service.bookings.active_on(tomorrow.isoformat(), res[1][0])
    if taken:                          # the demo student waits for the busiest study room
        b = taken[0]
        WaitlistRepository(conn).add(demo_id, res[1][0], tomorrow.isoformat(), b["start_time"],
                                     b["end_time"], "Individual study", 1)


def _phase1_extras(conn, res, staff_id, demo_id, student_ids, today):
    """Scenarios for the Phase 1 features: computer requests in every state,
    device loans (out, overdue, returned late), staff events with sign-ups,
    guest bookings waiting to be linked, an appeal and a restriction."""
    from booking_system.services.accounts import AccountService
    from booking_system.services.appeals import AppealService
    from booking_system.services.events import EventService

    def at(day, hhmm="00:00"):
        return datetime.combine(day, datetime.min.time()) + timedelta(
            minutes=int(hhmm[:2]) * 60 + int(hhmm[3:]))

    class Clock:            # the seed moves its own clock to replay events in order
        now = at(today)

        def __call__(self):
            return self.now

    clock = Clock()
    service = BookingService(conn, clock=clock)

    def weekday(offset):
        day = today + timedelta(days=offset)
        while day.weekday() >= 5:
            day += timedelta(days=1 if offset > 0 else -1)
        return day

    def weekday_on_or_after(day, days_later=0):
        day = date.fromisoformat(str(day)) + timedelta(days=days_later)
        while day.weekday() not in DEVICE_DAYS:
            day += timedelta(days=1)
        return day

    by_name = {name: rid for (name, *_), (rid, *_) in zip(RESOURCES, res, strict=True)}
    past2, past1 = weekday(-4), weekday(-2)
    soon, later = weekday(1), weekday(6)
    # The random history can leave someone suspended: these scenarios only use
    # people who can book (the seed must work whatever day it is run).
    clock.now = at(today)
    student_ids = [u for u in student_ids if not service.no_show_status(u)["restricted"]]

    def book(user, name, day, start, end, reason="Coursework or assignment", **kw):
        clock.now = at(day) - timedelta(days=2)
        return service.create(user, BookingRequest(by_name[name], day, start, end, reason,
                                                   **kw), enforce_policy=False, notify=False)

    # Computer requests: one waiting for approval, one approved, one declined
    book(demo_id, "Laptop 01", soon, "10:00", "12:00")
    approved = book(student_ids[3], "Laptop 02", soon, "13:00", "15:00")
    service.approve(approved, _admin(conn))
    declined = book(student_ids[4], "Laptop 03", past1, "10:00", "11:00")
    service.reject(declined, _admin(conn), "That laptop is reserved for an exam that day")
    assert service.bookings.get(declined)["status_id"] == Status.REJECTED

    # Device loans: returned a day late, still out and overdue, due for collection
    late = book(student_ids[5], "Camera 01", past2, "10:00", "12:00")
    clock.now = at(past2, "09:55")
    service.check_out(late, staff_id)
    clock.now = at(past2 + timedelta(days=1), "12:30")      # 24 h after it was due
    service.return_device(late, staff_id)
    overdue = book(student_ids[6], "Camera 02", past1, "14:00", "16:00")
    clock.now = at(past1, "13:50")
    service.check_out(overdue, staff_id)
    uncollected = book(student_ids[7], "Camera 03", past2, "10:00", "12:00")
    clock.now = at(past2, "10:00") + timedelta(hours=48)      # never collected: released
    service.collection_checks()
    assert service.bookings.get(uncollected)["status_id"] == Status.RELEASED
    book(demo_id, "Audio Kit 01", soon, "14:00", "16:00", reason="Practical / lab work")

    # A camera loan of most of a week, collected, with an extension request waiting
    # (devices are collected and returned on weekdays, so both ends are weekdays)
    week_loan = book(student_ids[8], "Camera 04", past1, "10:00", "16:00",
                     end_date=weekday_on_or_after(past1 + timedelta(days=5)),
                     reason="Group project work")
    clock.now = at(past1, "09:55")
    service.check_out(week_loan, staff_id)
    clock.now = at(today)
    service.request_extension(
        week_loan, student_ids[8], "until",
        "Our filming day moved because the location wasn't available.",
        until=f"{weekday_on_or_after(service.bookings.get(week_loan)['end_date'], 2)}T16:00")
    # An open-ended audio-kit loan an admin approved (with what will end it)
    long_loan = book(student_ids[9], "Audio Kit 02", past2, "11:00", "16:00",
                     end_date=past2 + timedelta(days=7), reason="Practical / lab work")
    clock.now = at(past2, "10:55")
    service.check_out(long_loan, staff_id)
    clock.now = at(past2, "15:00")
    ext = service.request_extension(long_loan, student_ids[9], "open_ended",
                                    "I record interviews for my dissertation over the term.",
                                    end_condition="my dissertation is handed in")
    service.decide_extension(ext, _admin(conn), True, "Bring it back for a check monthly.")

    # Staff can have three devices at a time: a member of staff with three for a
    # workshop asks for a fourth, which waits for an admin
    for name in ("Camera 05", "Camera 06", "Audio Kit 03"):
        book(staff_id, name, later, "09:00", "16:00", reason="Teaching or workshop")
    clock.now = at(today)
    service.create(staff_id, BookingRequest(by_name["Camera 07"], later, "09:00", "16:00",
                                            "Teaching or workshop"), role="staff", notify=False,
                   request_note="A field-recording workshop with four groups: each group "
                                "needs a camera.")

    # A student at their study-room allowance who asks for an extra hour
    clock.now = at(today)
    def two_hours_then_a_request(student):
        """Two back-to-back study-room hours (the daily allowance), then a request
        for one more, on the first day and rooms where that fits."""
        rooms = ("Library Study Room 3", "Library Study Room 1", "Library Quiet Pod A",
                 "Library Quiet Pod B", "Library Study Room 2")
        for day in (later, later + timedelta(days=1), soon):
            for room in rooms:
                for hour in range(9, 17):
                    times = [(f"{h:02d}:00", f"{h + 1:02d}:00") for h in (hour, hour + 1)]
                    try:
                        with transaction(conn):
                            for start, end in times:
                                book(student, room, day, start, end,
                                     reason="Revision / exam preparation")
                    except BookingError:
                        continue
                    for other in rooms:
                        try:
                            return service.create(student, BookingRequest(
                                by_name[other], day, f"{hour + 3:02d}:00",
                                f"{hour + 4:02d}:00", "Revision / exam preparation"),
                                enforce_policy=False, notify=False,
                                request_note="My exam is the next morning and I need a "
                                             "quiet space to revise.")
                        except BookingError:
                            continue
        return None

    clock.now = at(today)
    two_hours_then_a_request(student_ids[11])

    # Staff events with sign-ups (one is full)
    events = EventService(conn, clock)
    big = book(staff_id, "Teaching Room R0.12", later, "14:00", "16:00",
               reason="Teaching or workshop", booking_type="staff_event", event_capacity=20,
               event_title="Data analysis with Python",
               event_description="Hands-on session: bring your university login.")
    small = book(staff_id, "Seminar Room S1.04", soon, "11:00", "12:00",
                 reason="Teaching or workshop", booking_type="staff_event", event_capacity=2,
                 event_title="Dissertation writing clinic")
    clock.now = at(today)
    def sign_up(event, candidates, places):
        """Sign the first `places` free candidates up (busy ones are refused, as live)."""
        for user in candidates:
            if places == 0:
                return
            try:
                events.register(event, user)
                places -= 1
            except BookingError:
                continue

    sign_up(big, [demo_id, *student_ids[10:40]], 5)
    sign_up(small, student_ids[40:80], 2)
    # A private staff booking turned into an event afterwards, and one left private
    hosted = book(staff_id, "Teaching Room R0.12", soon, "09:00", "10:00",
                  reason="Teaching or workshop", booking_type="staff_private")
    clock.now = at(today)
    service.host_event(hosted, staff_id, 12, "Intro to Git and GitHub",
                       "Bring a laptop; we'll set up your first repository.")
    sign_up(hosted, student_ids[80:100], 3)
    book(staff_id, "Seminar Room S1.04", later, "10:00", "11:00",
         reason="Teaching or workshop", booking_type="staff_private")

    # Guest bookings by a directory student with no account: registering links them
    clock.now = at(today)
    accounts = AccountService(conn, clock)
    guest_id, _record = accounts.guest_identity("student", "1000002", "priya.shah@uni.ac.uk")
    clock.now = at(today)
    for day in (soon, later):
        for hour in range(10, 18):          # the first free hour that day
            try:
                service.create(guest_id, BookingRequest(
                    by_name["Library Study Room 3"], day, f"{hour:02d}:00", f"{hour + 1:02d}:00",
                    "Group project work"), enforce_policy=False, notify=False, guest=True)
                break
            except BookingError:
                continue

    # The no-show rule: a student who missed bookings on two different days is
    # suspended (their upcoming bookings cancelled) and has appealed
    clock.now = at(today)
    appellant = next((u for u in student_ids if service.no_show_status(u)["count"]), None)
    if appellant:
        for day in (weekday(-1), weekday(-5)):
            try:
                missed = book(appellant, "Library Quiet Pod B", day, "15:00", "16:00",
                              reason="Individual study")
            except BookingError:
                continue
            clock.now = at(day, "23:00")
            service.record_no_show(service.bookings.get(missed))
            clock.now = at(today)
            if service.no_show_status(appellant)["restricted"]:
                break
        AppealService(conn, clock).submit(
            appellant, "I was unwell on those days and couldn't get online to cancel.")

    conn.execute("DELETE FROM notifications")   # seeding shouldn't leave a pile of alerts
    conn.execute("DELETE FROM notification_logs")


def _admin(conn):
    return conn.execute("SELECT user_id FROM users WHERE email = ?", (ADMIN_EMAIL,)).fetchone()[0]


def _ensure_env_file(env_path=None, example=None):
    """The demo admin only has admin access if ADMIN_EMAILS lists it. Create .env
    from .env.example when there is none; never change an existing one.
    Returns True when it created the file."""
    env_path, example = Path(env_path or ENV_PATH), Path(example or ENV_EXAMPLE)
    if not env_path.exists():
        env_path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"Created .env from .env.example: ADMIN_EMAILS lists {ADMIN_EMAIL} and "
              f"{OWNER_STAFF[1]}.")
        return True
    from dotenv import dotenv_values
    listed = os.environ.get("ADMIN_EMAILS") or dotenv_values(
        env_path, encoding="utf-8-sig").get("ADMIN_EMAILS")
    try:
        listed = parse_admin_emails(listed)
    except ValueError:
        listed = frozenset()
    missing = [e for e in (ADMIN_EMAIL, OWNER_STAFF[1]) if e not in listed]
    if missing:
        print(f"Note: ADMIN_EMAILS in .env doesn't list {' or '.join(missing)}, so "
              f"{'that account' if len(missing) == 1 else 'those accounts'} can't open the "
              "admin pages. Add them (comma-separated) if you want them to.")
    return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reset", action="store_true", help="delete the existing database first")
    args = parser.parse_args()
    load_env_file(ENV_PATH)            # BOOKING_DB and APP_ENV, as the app reads them
    if os.environ.get("APP_ENV", "development") == "production":
        raise SystemExit("seed.py only creates demo data; it refuses to run with "
                         "APP_ENV=production.")
    db_path = database_path()
    if db_path.exists():
        if not args.reset:
            raise SystemExit(f"{db_path} already exists. Use  python seed.py --reset  to "
                             "replace it with fresh demo data.")
        # WAL mode keeps two side files next to the database; remove them too,
        # or SQLite could replay stale changes into the fresh database.
        try:
            for suffix in ("", "-wal", "-shm"):
                Path(f"{db_path}{suffix}").unlink(missing_ok=True)
        except PermissionError:
            raise SystemExit(f"{db_path.name} is in use - stop the web server (Ctrl+C in its "
                             "window) and run this again.") from None
    print(f"Creating demo data in {db_path} (this takes a few seconds)...")
    made, clashes = seed(db_path)
    print(f"Created {made} bookings ({clashes} clashing attempts rejected by the rules).")
    print("Dates are relative to today: run this again right before a demo.")
    print(f"Your admin account: register as staff {OWNER_STAFF[0]} with {OWNER_STAFF[1]} "
          "(the code is printed in the server console until SMTP is set up).")
    print(f"Admin: admin@uni.ac.uk / {ADMIN_PASSWORD}   Staff: staff@uni.ac.uk / "
          f"{STAFF_PASSWORD}   Student: student@uni.ac.uk / {STUDENT_PASSWORD}")
    print("Try registering as student 1000002 / priya.shah@uni.ac.uk: her 2 guest bookings "
          "are linked to the new account.")
    _ensure_env_file()
