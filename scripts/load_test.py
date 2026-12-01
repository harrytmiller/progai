"""Exam-week burst: many students book at the same moment.

Runs real bookings through BookingService (the same rules, triggers, audit
entries and queued emails as the website) from many threads against a fresh
SQLite file, and reports how the single writer copes: bookings per second,
how long people wait, how many are refused because someone else got the slot
first (expected), and how many get an error instead of an answer (should be 0).

    python scripts/load_test.py                       # 400 students, 16 workers
    python scripts/load_test.py --students 1000 --workers 32 --rooms 40
    python scripts/load_test.py --admin-exports 2   # plus admins exporting everything

The database file is temporary and deleted afterwards; nothing else is touched.
"""

import argparse
import os
import random
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from booking_system.db import connect, init_db
from booking_system.repositories import (
    BookingRepository,
    DirectoryRepository,
    ResourceRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest, BookingService


def run(students, workers, rooms, slots, seed=7, admin_exports=0):
    path = Path(tempfile.mkdtemp()) / "load.db"
    conn = connect(str(path))
    init_db(conn)
    resources, users, directory = (ResourceRepository(conn), UserRepository(conn),
                                   DirectoryRepository(conn))
    study = {t["name"]: t["type_id"] for t in resources.types()}["Study room"]
    room_ids = [resources.create(f"Load Room {i:02d}", study, capacity=6) for i in range(rooms)]
    people = []
    for i in range(students):
        number = f"9{i:06d}"
        directory.add("student", number, f"s{i}@uni.ac.uk", f"Student {i}", "")
        people.append(users.create(number, f"Student {i}", f"s{i}@uni.ac.uk", "",
                                   student_number=number, verified_at="x"))
    conn.close()

    day = date.today() + timedelta(days=(7 - date.today().weekday()) % 7 + 1)  # a Tuesday
    def clock():                     # the day before: every wish is in the future
        return datetime.combine(day - timedelta(days=1), datetime.min.time())
    rng = random.Random(seed)
    # everyone wants a 1-hour slot between 10:00 and 10:00 + slots hours: popular times
    wishes = [(p, rng.choice(room_ids), 10 + rng.randrange(slots)) for p in people]
    timings, outcomes, lock = [], {"booked": 0, "refused": 0, "error": 0}, threading.Lock()
    errors = []
    barrier = threading.Barrier(workers + admin_exports)
    done = threading.Event()
    exports = []

    def admin():                                        # a broad search + full export, again and again
        c = connect(str(path))
        barrier.wait()
        while not done.is_set():
            started = time.perf_counter()
            rows, _ = BookingRepository(c).search(text="Student", limit=None, order="oldest")
            with lock:
                exports.append((time.perf_counter() - started, len(rows)))
        c.close()

    def worker(share):
        c = connect(str(path))
        service = BookingService(c, clock)
        barrier.wait()                                  # everyone starts at once
        for person, room, hour in share:
            started = time.perf_counter()
            try:
                service.create(person, BookingRequest(room, day, f"{hour:02d}:00",
                                                      f"{hour + 1:02d}:00", "Revision / exam "
                                                      "preparation"), notify=True)
                kind = "booked"
            except BookingError:
                kind = "refused"                        # the slot went first: an answer
            except sqlite3.OperationalError as err:     # "database is locked": no answer
                kind = "error"
                errors.append(str(err))
            with lock:
                timings.append(time.perf_counter() - started)
                outcomes[kind] += 1
        c.close()

    shares = [wishes[i::workers] for i in range(workers)]
    threads = [threading.Thread(target=worker, args=(s,)) for s in shares]
    readers = [threading.Thread(target=admin) for _ in range(admin_exports)]
    began = time.perf_counter()
    for t in threads + readers:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.perf_counter() - began
    done.set()
    for t in readers:
        t.join()
    timings.sort()
    result = {
        "students": students, "workers": workers, "rooms": rooms, "popular_hours": slots,
        "seconds": round(elapsed, 2), "per_second": round(students / elapsed, 1),
        "wait_ms_median": round(statistics.median(timings) * 1000, 1),
        "wait_ms_p95": round(timings[int(len(timings) * 0.95) - 1] * 1000, 1),
        "wait_ms_max": round(timings[-1] * 1000, 1), **outcomes,
        "first_error": errors[0] if errors else None}
    if admin_exports:
        result["admin_exports_run"] = len(exports)
        result["export_ms_median"] = round(statistics.median(t for t, _ in exports) * 1000, 1)
        result["largest_export_rows"] = max(n for _, n in exports)
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(str(path) + suffix)
        except OSError:
            pass
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--students", type=int, default=400)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--rooms", type=int, default=30)
    parser.add_argument("--hours", type=int, default=4, help="popular hours people choose")
    parser.add_argument("--admin-exports", type=int, default=0,
                        help="admins running broad searches and full exports meanwhile")
    args = parser.parse_args()
    result = run(args.students, args.workers, args.rooms, args.hours,
                 admin_exports=args.admin_exports)
    for key, value in result.items():
        print(f"{key:>19}: {value}")
    return 1 if result["error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
