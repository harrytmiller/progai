"""Fill the database with realistic demo data for the presentation.

    python seed.py            # create bookings.db with demo data
    python seed.py --reset    # delete and recreate it

All bookings go through BookingService, so the seeded data obeys the same
clash and opening-hours rules as the live app (clashing attempts are skipped).

Demo accounts:
    admin@uni.ac.uk   / admin1234     (admin)
    student@uni.ac.uk / student1234   (student, University ID 1000001)
"""

import argparse
import random
from datetime import date, datetime, timedelta
from pathlib import Path

from werkzeug.security import generate_password_hash

from booking_system.db import Status, connect, init_db
from booking_system.repositories import (BookingRepository, DepartmentRepository,
                                         ResourceRepository, UserRepository)
from booking_system.services import BookingError, BookingRequest, BookingService
from booking_system.validation import from_minutes

DB_PATH = Path(__file__).with_name("bookings.db")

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
                 generate_password_hash("admin1234"), role="admin")
    users.create("1000001", "Demo Student", "student@uni.ac.uk",
                 generate_password_hash("student1234"), role="student",
                 department_id=dept_ids["WMG"], course="MSc Applied Artificial Intelligence")
    shared_hash = generate_password_hash("student1234")  # hashing is slow; reuse for demo users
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
    service.availability.add_closure((today + timedelta(days=(7 - today.weekday()) % 7 + 7)).isoformat(),
                                     "PC upgrade", res[6][0])

    start_day = today - timedelta(weeks=weeks_back)
    end_day = today + timedelta(weeks=weeks_ahead)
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
                    booking_id = service.create(user, req, enforce_policy=False)
                    break
                except BookingError:
                    skipped += 1
            if booking_id is None:
                continue
            created += 1
            roll = rng.random()
            cancel_rate = 0.20 if rtype == "Group-work space" else 0.10
            if roll < cancel_rate:
                service.bookings.update(booking_id, status_id=Status.CANCELLED)
            elif d < today:
                status = Status.NO_SHOW if roll < cancel_rate + 0.07 else Status.COMPLETED
                service.bookings.update(booking_id, status_id=status)
        d += timedelta(days=1)

    BookingRepository(conn).mark_past_completed(today.isoformat())
    conn.close()
    return created, skipped


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reset", action="store_true", help="delete the existing database first")
    args = parser.parse_args()
    if DB_PATH.exists():
        if not args.reset:
            raise SystemExit(f"{DB_PATH.name} already exists. Use --reset to recreate it.")
        DB_PATH.unlink()
    made, clashes = seed()
    print(f"Created {made} bookings ({clashes} clashing attempts rejected by the rules).")
    print("Admin: admin@uni.ac.uk / admin1234   Student: student@uni.ac.uk / student1234")
